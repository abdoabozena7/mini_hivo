"""Run the desktop smoke cases against installed Ollama and real behavioral verifiers.

Run from the checkout with Docker (python:3.12-slim already installed) and
Playwright Chromium ready. Use a new --output-dir for each run; case workspaces
and SQLite state are retained there. --dry-run does not contact any provider.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPConnection, HTTPResponse
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from hivo.desktop.docker_sandbox import DEFAULT_IMAGE, ContainerExecResult, IsolatedDockerSandbox, probe_docker_status
from hivo.desktop.http_server import create_server
from hivo.desktop.process_supervisor import ManagedServiceProcess
from hivo.desktop.protocol import HandshakeInfo, ServerEventEnvelope, SubmitTurnRequest, redact_sensitive_text
from hivo.desktop.runtime_service import MiniHivoDesktopService, utc_now
from hivo.desktop.web_verifier import WebBehavioralVerifier, WebBehaviorSpec, _headless_chromium
from hivo.hybrid.local import _validate_local_model_tag
from hivo.providers import DEFAULT_OLLAMA_BASE_URL, load_dotenv
from hivo.tools.base import atomic_write_bytes

Json = dict[str, Any]
OLLAMA = urlsplit(DEFAULT_OLLAMA_BASE_URL)
CLOUD_KEYS = {
    "cerebras": ("CEREBRAS_API_KEY",), "deepseek": ("DEEPSEEK_API_KEY",), "gemini": ("GEMINI_API_KEY",),
    "groq": ("GROQ_API_KEY",), "nvidia": ("NVIDIA_API_KEY",),
    "openai": ("HIVO_CLOUD_API_KEY", "OPENAI_API_KEY"), "openrouter": ("OPENROUTER_API_KEY",),
}
TERMINAL = {"already_verified", "cancelled", "completed", "failed", "failed_provider", "verified"}
PROTECTED = {"notes_dirty.txt": b"Uncommitted edits\r\n\xff\n", "user_draft.md": "مسودة خاصة\r\n".encode("utf-8")}
USER_GIT_STATUS = b" M notes_dirty.txt\0?? user_draft.md\0"
READING_LIST = b"""<!doctype html>
<html lang="en"><meta charset="utf-8"><h1>Reading list</h1>
<ul id="books">
  <li id="read" data-completed="true">Read book</li>
  <li id="unread" data-completed="false">Unread book</li>
</ul></html>
"""


@dataclass(frozen=True)
class Case:
    id: str
    prompt: str
    targets: tuple[str, ...]
    seed: bytes | None = None
    mode: str = "auto"

    @property
    def gate_zero(self) -> bool:
        return self.id in {"0A", "0B"}


CASES = (
    Case("0A", "create a hello world html file", ("hello.html",)),
    Case("0B", "اعمل ملف html بيعرض اهلا بالعالم", ("hello.html",)),
    Case("1", "أنشئ تطبيق ويب لقائمة المهام بالعربية بعنوان «قائمة المهام» في `index.html` و `styles.css` و `app.js`. "
              "استخدم حقلاً بالمعرّف task-input وزر إضافة بالمعرّف add-task وقائمة بالمعرّف tasks. "
              "احفظ المهام محلياً واعرضها بعد إعادة تحميل الصفحة. اربط الملفات بمسارات نسبية دون مكتبات خارجية.",
         ("index.html", "styles.css", "app.js")),
    Case("2", "Add an All and Completed filter to index.html for the existing reading list. "
              "Use a select with id filter and option values all and completed. "
              "Keep the existing list entries and IDs unchanged. Show both by default, then only the completed entry "
              "when Completed is selected. Do not edit any other files.", ("index.html",), READING_LIST),
    Case("3", "Create a Python CLI in cli.py with one positional argument, input_file, for a JSON object file path "
              "containing an \"items\" array. Count the elements in its \"items\" array; it prints 'Items: 3' for three items. "
              "For malformed JSON or a missing file, exit nonzero with a helpful stderr message and no traceback. "
              "Use only the Python standard library.", ("cli.py",)),
    Case("4", "Add the --json flag to cli.py. With the flag, emit a JSON object with just the integer total field. "
              "Preserve the exact default human-readable output. Do not edit any other files.",
         ("cli.py",), b'print("Total: 7")\n'),
    Case("5", "Create helper module math_core.py with sum_of_squares(values: list[int]) -> int and a Python CLI in "
              "cli.py importing sum_of_squares from math_core that takes positive base-10 integer command-line "
              "arguments and prints 'Sum: <result>' (for example 'Sum: 25' for arguments 3 4). Exit nonzero with a "
              "stderr message and no traceback on missing or non-integer arguments. Standard library only.",
         ("math_core.py", "cli.py"), mode="swarm"),
)


class SmokeError(RuntimeError):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise SmokeError(message)


def error_detail(error: Exception) -> str:
    return str(error) if isinstance(error, SmokeError) else f"{type(error).__name__}: {str(error)[:200]}"


@contextmanager
def smoke_environment(scratch: Path, model: str, docker_image: str) -> Iterator[None]:
    before, old_temp = os.environ.copy(), tempfile.tempdir
    try:
        for name in before:
            if name.upper().endswith("_API_KEY") or name.upper().startswith("HIVO_CLOUD_"):
                os.environ.pop(name)
        os.environ.pop("OPENAI_BASE_URL", None)
        os.environ.update(OLLAMA_BASE_URL=DEFAULT_OLLAMA_BASE_URL, HIVO_WORKER_MODEL=model,
                          HIVO_DOCKER_SANDBOX_IMAGE=docker_image,
                          TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch), PYTHONDONTWRITEBYTECODE="1")
        tempfile.tempdir = str(scratch)
        yield
    finally:
        tempfile.tempdir = old_temp
        os.environ.clear()
        os.environ.update(before)


def cloud_key(provider: str) -> str:
    before = os.environ.copy()
    try:
        load_dotenv(ROOT / ".env")
        key = next((os.environ[name].strip() for name in CLOUD_KEYS[provider] if os.environ.get(name, "").strip()), "")
    finally:
        os.environ.clear()
        os.environ.update(before)
    require(key and len(key) <= 4096 and key.isascii() and all(33 <= ord(c) <= 126 for c in key),
            f"Configure a valid {' or '.join(CLOUD_KEYS[provider])} in the environment or checkout .env.")
    return key


@contextmanager
def http_response(host: str, port: int, path: str, *, method: str = "GET", body: Json | None = None,
                  token: str | None = None, accept: str = "application/json", timeout: float = 15) -> Iterator[HTTPResponse]:
    headers = {"Accept": accept, "Connection": "close"}
    if token:
        headers["X-Hivo-Auth-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    connection = HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request(method, path, body=data, headers=headers)
        with connection.getresponse() as response:
            require(200 <= response.status < 300, f"{method} {path}: HTTP {response.status}")
            yield response
    finally:
        connection.close()


class Api:
    def __init__(self, handshake: HandshakeInfo):
        self.handshake = handshake

    def open(self, path: str, **kwargs: Any):
        return http_response("127.0.0.1", self.handshake.port, path, token=self.handshake.auth_token, **kwargs)

    def json(self, path: str, **kwargs: Any) -> Json:
        with self.open(path, **kwargs) as response:
            payload = json.load(response)
        require(isinstance(payload, dict), "Desktop HTTP API did not return a JSON object.")
        return payload


@contextmanager
def sidecar(state: Path) -> Iterator[Api]:
    process = ManagedServiceProcess(app_data_dir=state, cwd=ROOT, startup_timeout_sec=20)
    try:
        process.start()
        info = process.handshake
        if info is None:
            raise SmokeError("Missing desktop handshake.")
        yield Api(info)
    finally:
        process.stop()


def preflight_ollama(model: str) -> Json:
    try:
        with http_response(OLLAMA.hostname, OLLAMA.port, "/api/tags", timeout=5) as response:
            tags = json.loads(response.read(1024 * 1024))["models"]
        require(isinstance(tags, list), "Expected a model list from Ollama /api/tags.")
        wanted = {model.casefold()}
        if ":" not in model:
            wanted.add(f"{model.casefold()}:latest")
        for row in tags:
            if isinstance(row, dict) and any(str(row.get(field, "")).casefold() in wanted for field in ("name", "model")):
                require(not (row.get("remote_host") or row.get("remote_model")), "The Ollama tag refers to a remote model.")
                return {"status": "passed", "model": model}
        raise SmokeError(f"Ollama is reachable, but {model} is not installed. Pull it before running the smoke.")
    except (OSError, ValueError, KeyError) as error:
        raise SmokeError(f"Ollama /api/tags is unavailable or invalid ({type(error).__name__}).") from None


def no_pull_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    if argv[:2] == ["docker", "run"]:
        argv = [*argv[:2], "--pull=never", *argv[2:]]
    return subprocess.run(argv, **kwargs)


def sandbox(staging: Path) -> IsolatedDockerSandbox:
    return IsolatedDockerSandbox(runner=no_pull_runner, staging_root=staging)


def preflight_docker(scratch: Path, docker_image: str) -> Json:
    health = probe_docker_status()
    require(health.available, "Docker CLI/daemon unavailable; start Docker before running the smoke.")
    probe = scratch / "docker-probe"
    probe.mkdir()
    (probe / "ready.txt").write_bytes(b"ready")
    result = sandbox(scratch / "container").run_in_container(
        probe, ["python3", "-I", "-B", "-c", "from pathlib import Path; print(Path('ready.txt').read_text())"],
        image=docker_image,
        timeout_sec=30,
    )
    require(result.available and not result.timed_out and result.exit_code == 0 and result.stdout == "ready\n",
            f"Docker could not execute a network-disabled, bind-mounted Python probe; check `docker pull {docker_image}`.")
    return {"status": "passed", "server_version": health.server_version, "image": docker_image}


def preflight_chromium() -> Json:
    try:
        with _headless_chromium(5000) as browser:
            page = browser.new_page()
            page.set_content("<h1>ready</h1>", timeout=5000)
            require(page.get_by_role("heading", name="ready").is_visible(), "Chromium did not render the probe.")
            return {"status": "passed", "version": browser.version}
    except Exception as error:
        raise SmokeError(f"Chromium readiness failed ({type(error).__name__}); install Playwright and run "
                         "`python -m playwright install chromium`.") from None


def sse_frames(response: HTTPResponse, deadline: float) -> Iterator[tuple[ServerEventEnvelope, float]]:
    fields: dict[str, str] = {}
    data: list[str] = []
    for raw in response:
        observed = time.monotonic()
        require(observed <= deadline, "Timed out before a terminal desktop SSE event.")
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if data:
                event = ServerEventEnvelope.from_dict(json.loads("\n".join(data)))
                require(fields.get("id") == str(event.seq) and fields.get("event") == event.type,
                        "Desktop SSE frame metadata disagrees with its event envelope.")
                yield event, observed
            fields.clear()
            data.clear()
        else:
            name, _, value = line.partition(":")
            if name == "data":
                data.append(value.removeprefix(" "))
            elif name in {"id", "event"}:
                fields[name] = value.removeprefix(" ")


def approve_scoped(api: Api, session: str, run_id: str, targets: tuple[str, ...]) -> None:
    pending = [item for item in api.json(session)["approvals"] if item["status"] == "pending"]
    require(len(pending) == 1, "Expected one pending approval.")
    approval = pending[0]
    files = set(approval["target_files"])
    require(approval["run_id"] == run_id and approval["target_type"] in {"plan", "overwrite"}
            and files and files <= set(targets), "Refusing an approval outside the smoke case's explicit file scope.")
    resolved = api.json(f"{session}/approvals/{approval['approval_id']}", method="POST", body={
        "decision": "approve", "plan_hash": approval["plan_hash"], "workspace_state_hash": approval["workspace_state_hash"],
    })
    require(resolved["status"] == "approved", "The desktop did not accept the scoped approval.")


def watch_turn(api: Api, wid: str, sid: str, case: Case, timeout: float, record: Json) -> None:
    session = f"/api/sessions/{sid}"
    with api.open(f"{session}/events", accept="text/event-stream") as response:
        require(response.headers.get_content_type() == "text/event-stream", "Desktop did not open an SSE stream.")
        turn = SubmitTurnRequest(uuid4().hex, case.prompt, case.mode, "auto_safe").to_dict()
        start = time.monotonic()
        accepted = api.json(f"{session}/turns", method="POST", body=turn)
        rid = record["run_id"] = accepted["run_id"]
        require(accepted["session_id"] == sid and not accepted["deduplicated"], "Desktop did not accept a new turn.")
        seq = 0
        for event, observed in sse_frames(response, start + timeout):
            require(event.session_id == sid and event.workspace_id == wid and event.seq == seq + 1,
                    "Desktop SSE sequence has a gap, duplicate or wrong session; delta count is incomplete.")
            seq = event.seq
            if event.run_id != rid:
                continue
            if event.type == "message.delta":
                require(event.ephemeral and isinstance(event.payload.get("delta"), str) and event.payload["delta"],
                        "Desktop emitted an invalid text delta.")
                record["streamed_delta_count"] += 1
                if record["first_token_latency_ms"] is None:
                    record["first_token_latency_ms"] = (observed - start) * 1000
            elif event.type == "run.status":
                status = event.payload["status"]
                if status in TERMINAL:
                    record.update(stream_complete=True, terminal_status=status, terminal_event_seq=seq)
                    return
                if status == "waiting_approval":
                    approve_scoped(api, session, rid, case.targets)
                    record["approvals_granted"] += 1
                elif status in {"waiting_clarification", "paused"}:
                    raise SmokeError(f"Desktop stopped at {status}; no unsolicited clarification or resume was sent.")
    raise SmokeError("Desktop SSE ended before a terminal event.")


def git(cwd: Path, *args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-c",
                           "user.name=Desktop smoke", "-c", "user.email=desktop-smoke@example.invalid", *args],
                          cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15).stdout


def user_git_status(workspace: Path) -> bytes:
    return git(workspace, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *PROTECTED)


def seed_brownfield(workspace: Path, case: Case) -> dict[str, bytes | None]:
    if case.seed is None:
        raise SmokeError("Missing brownfield seed.")
    git(workspace, "init", "--quiet", "--template=")
    name = case.targets[0]
    (workspace / name).write_bytes(case.seed)
    (workspace / "notes_dirty.txt").write_bytes(b"Committed baseline\n")
    git(workspace, "add", "--", name, "notes_dirty.txt")
    git(workspace, "commit", "--quiet", "-m", "Seed desktop smoke fixture")
    for rel, content in PROTECTED.items():
        (workspace / rel).write_bytes(content)
    protected = workspace_bytes(workspace, tuple(PROTECTED))
    require(protected == PROTECTED and user_git_status(workspace) == USER_GIT_STATUS,
            "Brownfield fixture is not dirty and untracked as specified.")
    return protected


def workspace_bytes(workspace: Path, names: tuple[str, ...]) -> dict[str, bytes | None]:
    files: dict[str, bytes | None] = {}
    for name in names:
        path = workspace / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            files[name] = None
            continue
        require(stat.S_ISREG(info.st_mode) and path.resolve() == path and info.st_size <= 8 * 1024 * 1024,
                "Workspace artifact is linked, oversized, or not a regular file.")
        files[name] = path.read_bytes()
    return files


def digests(files: dict[str, bytes | None]) -> Json:
    return {name: sha256(content).hexdigest() if content is not None else None for name, content in files.items()}


def verify_web(case: Case, workspace: Path, evidence: Json) -> None:
    if case.id == "0A":
        spec = WebBehaviorSpec(expected_text=("hello world", "hello, world", "hello-world"))
        required = {"expected_text"}
    elif case.id == "0B":
        spec = WebBehaviorSpec(expected_text="اهلا بالعالم")
        required = {"expected_text"}
    elif case.id == "1":
        spec = WebBehaviorSpec(expected_text="قائمة المهام", require_persistence=True, input_selector="#task-input",
                               submit_selector="#add-task")
        required = {"expected_text", "task_creation", "reload", "reopen"}
    else:
        # The filter oracle observes the candidate's rows; separately pin them to the seeded list.
        from hivo.desktop.web_verifier import _new_context, _serve_workspace
        with _serve_workspace(workspace) as origin, _headless_chromium(5000) as browser:
            with closing(_new_context(browser, origin, 5000)) as context:
                page = context.new_page()
                errors: list[object] = []
                page.on("pageerror", lambda err: errors.append(err))
                response = page.goto(origin + "/index.html", wait_until="load")
                require(response is not None and response.status == 200, "Reading list did not load in Chromium.")
                rows = page.locator("#books > li")
                require([t.strip() for t in rows.all_inner_texts() if t.strip()] == ["Read book", "Unread book"],
                        "Existing reading-list items were altered.")
                done, unread = page.locator("#books > #read"), page.locator("#books > #unread")
                require(done.is_visible() and unread.is_visible(), "Both reading-list items must start visible.")
                control = page.locator("select#filter")
                require(control.count() == 1 and control.input_value().lower() == "all",
                        "Filter select#filter must default to 'all'.")
                control.select_option("completed")
                page.wait_for_timeout(100)
                require(done.is_visible() and not unread.is_visible(),
                        "Selecting 'completed' must show #read and hide #unread.")
                control.select_option("all")
                page.wait_for_timeout(100)
                require(done.is_visible() and unread.is_visible(),
                        "Selecting 'all' must restore both items.")
                require(not errors, "The reading list emitted a JavaScript error.")
        evidence["checks"] = ["initial_load", "existing_rows", "completed_hides_unread", "all_restores_unread"]
        return
    check = WebBehavioralVerifier(workspace).verify(case.targets[0], spec=spec)
    evidence.update(checks=check.details["checks"], browser_status=check.status)
    require(check.status == "verified_passed" and check.details["browser_checks_ran"] is True
            and required <= set(evidence["checks"]), check.summary)


def cli_leg(directory: Path, sources: dict[str, bytes], label: str, args: list[str],
            docker_image: str, input_json: bytes | None = None) -> ContainerExecResult:
    project = directory / label
    project.mkdir(parents=True)
    for name, source in sources.items():
        (project / name).write_bytes(source)
    if input_json is not None:
        (project / "input.json").write_bytes(input_json)
    # -I drops the script directory from sys.path, so use -E and -s when sibling imports are needed.
    python_flags = ["-E", "-s"] if len(sources) > 1 else ["-I"]
    result = sandbox(directory / "container").run_in_container(
        project, ["python3", *python_flags, "-B", "cli.py", *args], image=docker_image, timeout_sec=15,
    )
    require(result.available and not result.timed_out, f"Docker CLI oracle did not execute {label}.")
    return result


def verify_cli(case: Case, sources: dict[str, bytes], scratch: Path, evidence: Json, baseline: ContainerExecResult | None,
               docker_image: str) -> None:
    def run(label: str, args: list[str], input_json: bytes | None = None) -> ContainerExecResult:
        outcome = cli_leg(scratch, sources, label, args, docker_image, input_json)
        evidence["checks"][label] = {"exit_code": outcome.exit_code,
                                     "stdout_sha256": sha256(outcome.stdout.encode("utf-8")).hexdigest(),
                                     "stderr_sha256": sha256(outcome.stderr.encode("utf-8")).hexdigest()}
        return outcome

    evidence["checks"] = {}
    if case.id == "3":
        for label, blob, output in (("valid_three", b'{"items":[2,4,8]}', "Items: 3\n"),
                                    ("valid_one", b'{"items":[9]}', "Items: 1\n")):
            out = run(label, ["input.json"], blob)
            require((out.exit_code, out.stdout, out.stderr) == (0, output, ""), f"Incorrect CLI result for {label}.")
        out = run("corrupt_input", ["input.json"], b'{"items":[1,')
        require(out.exit_code not in (0, None) and out.stderr.strip() and "Traceback" not in out.stdout + out.stderr,
                "Corrupt JSON did not produce a clean nonzero CLI error on stderr.")
    elif case.id == "5":
        for label, args, expected in (("valid_3_4", ["3", "4"], "25"), ("valid_2_2", ["2", "2"], "8")):
            out = run(label, args)
            require(out.exit_code == 0 and expected in out.stdout, f"Incorrect CLI result for {label}.")
        for label, args in (("non_integer", ["bad"]), ("missing_arguments", [])):
            out = run(label, args)
            require(out.exit_code not in (0, None) and out.stderr.strip() and "Traceback" not in out.stdout + out.stderr,
                    f"The CLI did not produce a clean nonzero error on stderr for {label}.")
    else:
        if baseline is None:
            raise SmokeError("Missing legacy CLI baseline.")
        out = run("legacy", [])
        require((out.exit_code, out.stdout, out.stderr) == (baseline.exit_code, baseline.stdout, baseline.stderr),
                "Default CLI output or exit status changed from the actual baseline.")
        out = run("json", ["--json"])
        require(out.exit_code == 0 and not out.stderr, "The --json invocation did not exit cleanly.")
        try:
            parsed = json.loads(out.stdout)
        except ValueError:
            raise SmokeError("The --json invocation did not emit valid JSON.") from None
        require(isinstance(parsed, dict) and parsed == {"total": 7} and type(parsed["total"]) is int,
                "The --json invocation did not emit the required integer total.")


def check_runtime(snapshot: Json, case: Case, record: Json) -> None:
    run = snapshot["run"]
    require(run is not None, "No persisted run was found for the submitted case.")
    record.update(runtime_status=run["status"], runtime_verification_status=run["verification_status"],
                  runtime_checks=[{"id": c["check_id"], "kind": c["kind"], "status": c["status"]}
                                  for c in snapshot["verification"]])
    if run.get("error"):
        record["runtime_error"] = redact_sensitive_text(run["error"])[:500]
    messages = [item for item in snapshot["messages"] if item["run_id"] == run["run_id"]]
    assistant = [item["content"] for item in messages if item["role"] == "assistant"]
    if len(assistant) == 1:
        record["assistant_final_bytes_sha256"] = sha256(assistant[0].encode("utf-8")).hexdigest()
    require(run["run_id"] == record["run_id"] and run["status"] == record["terminal_status"] == "verified"
            and run["verification_status"] == "verified_passed", "Desktop did not reach a verified run boundary.")
    require(len(assistant) == 1 and assistant[0].strip()
            and [m["content"] for m in messages if m["role"] == "user"] == [case.prompt],
            "Desktop did not save the exact turn and its completed response.")
    diffs = snapshot["diffs"]
    require(len(diffs) == len(case.targets) and {d["path"] for d in diffs} == set(case.targets)
            and all(d["change_type"] == ("modified" if case.seed else "added") and d["verified"] is True
                    and d["post_sha256"] == record["final_bytes_sha256"][d["path"]] for d in diffs),
            "Verified desktop diffs do not match the final on-disk files.")
    if case.targets[0].endswith(".html"):
        require(any(c["kind"] == "web_behavior" and c["status"] == "verified_passed"
                    and isinstance(c["details"], dict) and c["details"].get("browser_checks_ran") is True
                    for c in snapshot["verification"]), "Desktop verification did not run Chromium.")
    elif case.id == "5":
        require(run.get("mode") == case.mode, "Desktop did not persist the requested swarm mode.")
    else:
        expected = {"python_cli_valid", "python_cli_corrupt"} if case.id == "3" else {"python_json_brownfield"}
        require(expected <= {c["check_id"] for c in snapshot["verification"] if c["status"] == "verified_passed"},
                "Desktop omitted the required Python behavioral checks.")


def recover(state: Path, workspace: Path, record: Json, snapshot: Json, before: dict[str, bytes | None]) -> None:
    require(snapshot.get("run") and snapshot["run"]["run_id"] == record.get("run_id"),
            "No matching persisted run to recover.")
    mtimes = {name: (workspace / name).stat().st_mtime_ns for name, blob in before.items() if blob is not None}
    with sidecar(state) as api:
        record["post_restart"]["pid"] = api.handshake.pid
        wid, sid = record["workspace_id"], record["session_id"]
        reopened = api.json("/api/workspaces", method="POST", body={"path": str(workspace)})
        sessions = api.json(f"/api/workspaces/{wid}/sessions")["sessions"]
        restored = api.json(f"/api/sessions/{sid}")
        record["post_restart"]["run_status"] = restored["status"]
        require(api.handshake.pid != record["initial_service_pid"] and reopened["workspace_id"] == wid
                and len(sessions) == 1 and sessions[0]["session_id"] == sid,
                "A new sidecar process did not reopen the same workspace and session.")
        require(all(restored[field] == snapshot[field] for field in
                    ("run", "messages", "diffs", "verification", "checkpoints", "last_event_seq")),
                "Run, messages, diffs, verifier records or sequence changed after restart.")
        require(workspace_bytes(workspace, tuple(before)) == before
                and all((workspace / name).stat().st_mtime_ns == mtime for name, mtime in mtimes.items()),
                "Restart or session recovery rewrote workspace files.")


def run_case(case: Case, run_root: Path, output: Path, args: argparse.Namespace, key: str | None, record: Json) -> None:
    case_root = run_root / f"case-{case.id}"
    workspace, state, oracle = (case_root / name for name in ("workspace", "state", "oracle"))
    workspace.mkdir(parents=True, mode=0o700)
    record["workspace"] = workspace.relative_to(output).as_posix()
    baseline = None
    protected_before = {}
    if case.seed is not None:
        protected_before = seed_brownfield(workspace, case)
        if case.id == "4":
            baseline = cli_leg(oracle, {"cli.py": case.seed}, "baseline", [], args.docker_image)
            require((baseline.exit_code, baseline.stdout, baseline.stderr) == (0, "Total: 7\n", ""),
                    "The seeded legacy CLI did not match its baseline contract.")
    snapshot = None
    with sidecar(state) as api:
        record["initial_service_pid"] = api.handshake.pid
        provider = args.cloud_provider if key and not case.gate_zero else None
        mode = "hybrid" if provider else "local_only"
        settings = api.json("/api/settings/providers", method="POST", body={
            "cloud_preset": provider or "local_only", "mode": mode,
            "ollama": {"base_url": DEFAULT_OLLAMA_BASE_URL, "model": args.worker_model},
        })
        if provider:
            api.json(f"/api/provider-secrets/{provider}", method="PUT", body={"api_key": key})
            settings = api.json("/api/settings/providers")
        require(settings["cloud_planner"]["configured"] is bool(provider)
                and settings["keys_saved"] == ([provider] if provider else [])
                and settings["mode"] == mode and settings["cloud_preset"] == (provider or "local_only")
                and settings["ollama"] == {"base_url": DEFAULT_OLLAMA_BASE_URL, "model": args.worker_model},
                "The sidecar provider configuration is not the requested local or hybrid route.")
        record["provider"] = {"worker": "ollama", "worker_model": args.worker_model, "cloud_planner": provider,
                              "cloud_key_configured": settings["cloud_planner"]["configured"]}
        wid = record["workspace_id"] = api.json("/api/workspaces", method="POST", body={"path": str(workspace)})["workspace_id"]
        sid = record["session_id"] = api.json(f"/api/workspaces/{wid}/sessions", method="POST",
                                              body={"title": f"Desktop live smoke {case.id}"})["session_id"]
        try:
            watch_turn(api, wid, sid, case, args.timeout_seconds, record)
        except Exception as error:
            record["errors"]["stream"] = error_detail(error)
            if record.get("run_id") and not record["stream_complete"]:
                with suppress(Exception):
                    api.json(f"/api/sessions/{sid}/control", method="POST", body={"action": "cancel"})
        try:
            snapshot = api.json(f"/api/sessions/{sid}")
        except Exception as error:
            record["errors"]["runtime"] = f"Could not retrieve desktop snapshot: {error_detail(error)}"

    artifacts = workspace_bytes(workspace, case.targets)
    record["final_bytes_sha256"] = digests(artifacts)
    preserved = workspace_bytes(workspace, tuple(protected_before))
    if protected_before:
        unchanged = preserved == protected_before and user_git_status(workspace) == USER_GIT_STATUS
        record["protected_files"] = {"status": "passed" if unchanged else "failed",
                                     "before_sha256": digests(protected_before), "after_sha256": digests(preserved)}
        if not unchanged:
            record["errors"]["preservation"] = "Dirty/untracked user files or their Git status changed."
    expected_entries = set(case.targets) | (set(PROTECTED) | {".git"} if protected_before else set())
    if {entry.name for entry in workspace.iterdir()} != expected_entries:
        record["errors"]["scope"] = "Workspace entries differ from the planned targets and baseline files."
    if record["stream_complete"] and not record["streamed_delta_count"]:
        record["errors"]["stream"] = "The complete turn had no visible message.delta events."
    if snapshot is not None:
        try:
            check_runtime(snapshot, case, record)
        except Exception as error:
            record["errors"]["runtime"] = error_detail(error)

    evidence = record["independent_verifier"]
    try:
        require(all(artifacts.values()), "Case is missing a nonempty target artifact.")
        if case.targets[0].endswith(".html"):
            verify_web(case, workspace, evidence)
        else:
            sources = {name: blob for name, blob in artifacts.items() if blob is not None}
            verify_cli(case, sources, oracle, evidence, baseline, args.docker_image)
        evidence["status"] = "passed"
    except Exception as error:
        evidence.update(status="failed", detail=error_detail(error))
        record["errors"]["independent_verifier"] = evidence["detail"]

    recovery = record["post_restart"]
    try:
        require(snapshot is not None, "Missing pre-restart session snapshot for comparison.")
        recover(state, workspace, record, snapshot, artifacts | preserved)
        recovery["status"] = "passed"
    except Exception as error:
        recovery.update(status="failed", detail=error_detail(error))
        record["errors"]["post_restart"] = recovery["detail"]


def new_record(case: Case) -> Json:
    return {"case_id": case.id, "prompt": case.prompt, "status": "not_run", "stream_complete": False,
            "streamed_delta_count": 0, "first_token_latency_ms": None, "terminal_status": None, "approvals_granted": 0,
            "final_bytes_sha256": dict.fromkeys(case.targets), "assistant_final_bytes_sha256": None,
            "independent_verifier": {"status": "not_run"}, "post_restart": {"status": "not_run"}, "errors": {}}


def report_bytes(report: Json) -> bytes:
    return (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def run_live(args: argparse.Namespace) -> int:
    cases = [case for case in CASES if not args.case or case.id in args.case]
    output = args.output_dir.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    results_path = output / "results.json"
    run_root = output / f"run-{uuid4().hex}"
    provider = args.cloud_provider if any(not case.gate_zero for case in cases) else None
    report = {"meta": {"type": "live-model end-to-end", "started_at": utc_now(), "run_dir": run_root.name,
                       "worker_model": args.worker_model, "ollama_base_url": DEFAULT_OLLAMA_BASE_URL,
                       "cloud_provider": provider, "timeout_seconds": args.timeout_seconds,
                       "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                       "latency_definition": "From turn submission to the first observed nonempty desktop SSE message.delta.",
                       "preflight": {}},
              "summary": {"status": "in_progress", "total": len(cases)}, "cases": [new_record(case) for case in cases]}
    try:
        with results_path.open("xb") as stream:
            stream.write(report_bytes(report))
    except FileExistsError:
        raise SmokeError("results.json already exists; choose a fresh --output-dir to preserve earlier evidence.") from None

    preflight = report["meta"]["preflight"]
    scratch = run_root / "scratch"
    key = None
    status, exit_code = "failed", 1
    try:
        scratch.mkdir(parents=True, mode=0o700)
        if provider:
            try:
                key = cloud_key(provider)
                preflight["cloud_key"] = {"status": "passed", "provider": provider}
            except Exception as error:
                preflight["cloud_key"] = {"status": "failed", "detail": error_detail(error)}
        with smoke_environment(scratch, args.worker_model, args.docker_image):
            with suppress(OSError, subprocess.SubprocessError):
                report["meta"]["git_head"] = git(ROOT, "rev-parse", "HEAD").decode("ascii").strip()
            probes = {"ollama": lambda: preflight_ollama(args.worker_model),
                      "docker": lambda: preflight_docker(scratch, args.docker_image), "chromium": preflight_chromium}
            for name, probe in probes.items():
                try:
                    preflight[name] = probe()
                except Exception as error:
                    preflight[name] = {"status": "failed", "detail": error_detail(error)}
            failures = [name for name, result in preflight.items() if result["status"] != "passed"]
            if failures:
                for name in failures:
                    print(f"Preflight {name}: {preflight[name]['detail']}", file=sys.stderr)
                for record in report["cases"]:
                    record.update(status="blocked", errors={"preflight": failures})
                status, exit_code = "blocked", 2
            else:
                for case, record in zip(cases, report["cases"]):
                    print(f"Running desktop live case {case.id}...", flush=True)
                    record["status"] = "running"
                    started = time.monotonic()
                    try:
                        run_case(case, run_root, output, args, key, record)
                    except Exception as error:
                        record["errors"]["case"] = error_detail(error)
                    record["elapsed_seconds"] = time.monotonic() - started
                    record["status"] = "failed" if record["errors"] else "passed"
                    atomic_write_bytes(results_path, report_bytes(report))
                    print(f"Case {case.id}: {record['status']}", flush=True)
                if all(record["status"] == "passed" for record in report["cases"]):
                    status, exit_code = "passed", 0
    except KeyboardInterrupt:
        for record in report["cases"]:
            if record["status"] == "running":
                record.update(status="interrupted")
        status, exit_code = "interrupted", 130
    finally:
        report["meta"]["finished_at"] = utc_now()
        report["summary"] = {"status": status, "total": len(cases), **{
            label: sum(record["status"] == label for record in report["cases"])
            for label in ("passed", "failed", "blocked", "interrupted", "not_run")
        }}
        atomic_write_bytes(results_path, report_bytes(report))
        print(f"Desktop live smoke {status}: {results_path}", flush=True)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--worker-model", default="qwen2.5-coder:3b", help="Installed local Ollama tag (default: %(default)s).")
    parser.add_argument("--docker-image", default=os.environ.get("HIVO_DOCKER_SANDBOX_IMAGE", DEFAULT_IMAGE),
                        help="Local Docker image with Python 3 for isolated CLI verification (default: %(default)s).")
    parser.add_argument("--cloud-provider", choices=sorted(CLOUD_KEYS),
                        help="Opt into a cloud planner for cases 1-5 with a configured API key; Gate 0 stays keyless.")
    parser.add_argument("--output-dir", type=Path, default=Path("output", "desktop-live-smoke"),
                        help="Fresh output directory for results.json and isolated workspaces (default: %(default)s).")
    parser.add_argument("--case", action="append", choices=[case.id for case in CASES],
                        help="Run only the selected case(s); repeat to select multiple. Defaults to all cases.")
    parser.add_argument("--timeout-seconds", type=float, default=1000,
                        help="Per-turn SSE deadline, including live work and desktop verification (default: %(default)s).")
    parser.add_argument("--dry-run", action="store_true", help="Check syntax and desktop imports without probes, files or model calls.")
    args = parser.parse_args(argv)
    try:
        _validate_local_model_tag(args.worker_model)
    except ValueError as error:
        parser.error(str(error))
    if len(args.worker_model) > 240:
        parser.error("--worker-model must be at most 240 characters")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be finite and positive")
    if args.dry_run:
        compile(Path(__file__).read_bytes(), str(__file__), "exec")
        require(callable(create_server) and callable(MiniHivoDesktopService), "Desktop service imports are unavailable.")
        print("Dry run passed: syntax and desktop imports; no preflight or live calls.")
        return 0
    try:
        return run_live(args)
    except (SmokeError, OSError) as error:
        print(f"Desktop live smoke could not run: {error_detail(error)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
