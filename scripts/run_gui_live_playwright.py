"""Run live Studio GUI workflows in Chromium against the real service and local Ollama.

The built Studio bundle is served by `hivo.desktop.http_server --allow-browser-bootstrap`, which uses the
installed Ollama model. Playwright (apps/studio/e2e/live_ollama.spec.ts) opens it through the single-use
`#hivo_bootstrap=<ticket>` URL. Use a fresh --output-dir for each run: `results.json`, `playwright-metrics.json`
and PNG screenshots are written there, while workspaces and SQLite state are retained in `run-*`.
Case 4 (mid-run clarification, cancel/retry and a brownfield edit) verifies Python artifacts through the same
isolated Docker sandbox as the service, so the preflight requires Docker and its Python image.
--dry-run only checks syntax, imports and spec/runner agreement; it makes no probes, files, builds or model calls.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
STUDIO = ROOT / "apps" / "studio"
SPEC = STUDIO / "e2e" / "live_ollama.spec.ts"
if __name__ == "__main__":
    sys.dont_write_bytecode = True
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from hivo.desktop.docker_sandbox import DEFAULT_IMAGE as DOCKER_IMAGE  # noqa: E402
from hivo.desktop.docker_sandbox import IsolatedDockerSandbox, probe_docker_status  # noqa: E402
from hivo.desktop.process_supervisor import spawn_managed_process, terminate_process_tree  # noqa: E402
from hivo.desktop.protocol import HandshakeInfo  # noqa: E402
from hivo.providers import DEFAULT_OLLAMA_BASE_URL  # noqa: E402

Json = dict[str, Any]
# Runs a command in the isolated sandbox over a workspace copy and returns (exit code or None, stdout).
Executor = Callable[[Path, list[str]], tuple[int | None, str]]
OLLAMA = urlsplit(DEFAULT_OLLAMA_BASE_URL)
CASE_IDS = (
    "case1_english_hello",
    "case2_arabic_hello",
    "case3_full_orchcode_component_and_swarm_showcase",
    "case4_midrun_clarification_retry_and_brownfield",
)
# Case N runs in HIVO_LIVE_WORKSPACE_N; the spec reads the same names.
WORKSPACE_ENV = tuple(f"HIVO_LIVE_WORKSPACE_{number}" for number in range(1, len(CASE_IDS) + 1))
STARTUP_TIMEOUT_SEC = 30
CASE3_SEED_README = (
    "# OrchCode Showcase Workspace\n\n"
    "Seed Git repository for Mini Hivo Studio live component and 5-layer swarm verification.\n"
)
CASE3_SCREENSHOT_COUNT = 11
# A verified 2-module swarm reports exactly these agents: no wrapper node stands in for the whole swarm.
CASE3_SWARM_NODE_IDS = (
    "orchestrator", "swarm:planner", "swarm:worker:calc_core.py", "swarm:worker:cli.py",
    "swarm:falsifier", "swarm:integration", "swarm:verifier",
)
# Existing files are offered as clarification options, so they must be present and stay byte-identical.
CASE4_SEED_FILES = {
    "helper.py": b'def shout(text: str) -> str:\n    """Return the text in upper case with an exclamation mark."""\n    return text.upper() + "!"\n',
    "notes.txt": b"Studio live Case 4 seed notes.\nExisting files are offered as clarification options.\n",
}
CASE4_FILES = tuple(sorted((*CASE4_SEED_FILES, "triple_mod.py", "str_ops.py", "app_rev.py")))
CASE4_SCREENSHOT_COUNT = 6
CASE4_TITLE_PLACEHOLDER = "New chat"


class GuiLiveError(RuntimeError):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise GuiLiveError(message)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def report_bytes(report: Json) -> bytes:
    return (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def write_report(path: Path, report: Json) -> None:
    scratch = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    scratch.write_bytes(report_bytes(report))
    os.replace(scratch, path)


def request(port: int, path: str, *, method: str = "GET", body: Json | None = None, token: str | None = None,
            timeout: float = 15) -> Json:
    headers = {"Accept": "application/json", "Connection": "close"}
    data = None
    if token:
        headers["X-Hivo-Auth-Token"] = token
    if method != "GET":
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=data, headers=headers)
        with connection.getresponse() as response:
            payload = response.read(4 * 1024 * 1024)
            require(200 <= response.status < 300, f"{method} {path}: HTTP {response.status}")
    finally:
        connection.close()
    parsed = json.loads(payload)
    require(isinstance(parsed, dict), f"{method} {path} did not return a JSON object.")
    return parsed


def preflight_ollama(model: str) -> Json:
    connection = HTTPConnection(OLLAMA.hostname, OLLAMA.port, timeout=5)
    try:
        connection.request("GET", "/api/tags", headers={"Connection": "close"})
        with connection.getresponse() as response:
            require(response.status == 200, f"Ollama /api/tags returned HTTP {response.status}.")
            tags = json.loads(response.read(1024 * 1024))["models"]
    except (OSError, ValueError, KeyError) as error:
        raise GuiLiveError(f"Ollama /api/tags is unavailable or invalid ({type(error).__name__}).") from None
    finally:
        connection.close()
    wanted = {model.casefold()} | ({f"{model.casefold()}:latest"} if ":" not in model else set())
    for row in tags if isinstance(tags, list) else ():
        if isinstance(row, dict) and any(str(row.get(field, "")).casefold() in wanted for field in ("name", "model")):
            require(not (row.get("remote_host") or row.get("remote_model")), "The Ollama tag refers to a remote model.")
            return {"status": "passed", "model": model, "base_url": DEFAULT_OLLAMA_BASE_URL}
    raise GuiLiveError(f"Ollama is reachable, but {model} is not installed. Pull it before running.")


def preflight_tooling(skip_build: bool) -> Json:
    node, npm, npx = (shutil.which(name) for name in ("node", "npm", "npx"))
    require(node and npm and npx, "Node.js, npm and npx are required on PATH.")
    require((STUDIO / "node_modules" / "@playwright" / "test").is_dir(),
            "Studio dependencies are missing; run `npm ci` in apps/studio.")
    if skip_build:
        require((STUDIO / "dist" / "index.html").is_file(), "--skip-build needs an existing apps/studio/dist build.")
    return {"status": "passed", "node": node, "build": "skipped" if skip_build else "npm run build"}


def preflight_service_chromium() -> Json:
    # The service's own web verifier launches Chromium through Python Playwright.
    from hivo.desktop.web_verifier import _headless_chromium
    try:
        with _headless_chromium(5000) as browser:
            page = browser.new_page()
            page.set_content("<h1>ready</h1>", timeout=5000)
            require(page.get_by_role("heading", name="ready").is_visible(), "Chromium did not render the probe.")
            return {"status": "passed", "version": browser.version}
    except Exception as error:
        raise GuiLiveError(f"Service Chromium readiness failed ({type(error).__name__}); run "
                           "`python -m playwright install chromium`.") from None


def preflight_docker() -> Json:
    # Case 4 saves Python files whose only independent oracle is a run in the isolated Docker sandbox.
    status = probe_docker_status()
    require(status.available, f"Docker is required to verify Python artifacts: {status.detail}")
    image = os.environ.get("HIVO_DOCKER_SANDBOX_IMAGE") or DOCKER_IMAGE
    try:
        inspected = subprocess.run(["docker", "image", "inspect", image], stdin=subprocess.DEVNULL,
                                   capture_output=True, check=False, timeout=15)
    except (OSError, subprocess.SubprocessError) as error:
        raise GuiLiveError(f"Docker image inspection failed ({type(error).__name__}).") from None
    require(inspected.returncode == 0, f"Docker image {image} is not installed; run `docker pull {image}`.")
    return {"status": "passed", "server_version": status.server_version, "image": image}


def build_studio() -> None:
    result = subprocess.run([shutil.which("npm") or "npm", "run", "build"], cwd=STUDIO, check=False)
    require(result.returncode == 0, f"`npm run build` failed (exit {result.returncode}).")
    require((STUDIO / "dist" / "index.html").is_file(), "Studio build did not produce dist/index.html.")


def service_environment(scratch: Path, model: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if not (name.upper().endswith("_API_KEY") or name.upper().startswith("HIVO_CLOUD_")
                   or name.upper().startswith("HIVO_LIVE_") or name == "HIVO_STUDIO_BOOTSTRAP_TICKET")}
    env.pop("OPENAI_BASE_URL", None)
    env.update(OLLAMA_BASE_URL=DEFAULT_OLLAMA_BASE_URL, HIVO_WORKER_MODEL=model, PYTHONDONTWRITEBYTECODE="1",
               PYTHONIOENCODING="utf-8", TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch))
    return env


def start_service(state: Path, handshake_path: Path, env: dict[str, str]):
    process, job = spawn_managed_process(
        [sys.executable, "-B", "-m", "hivo.desktop.http_server", "--host", "127.0.0.1", "--port", "0",
         "--handshake-file", str(handshake_path), "--app-data-dir", str(state), "--allow-browser-bootstrap"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
    try:
        while time.monotonic() < deadline:
            require(process.poll() is None, f"Desktop service exited before readiness (exit code {process.poll()}).")
            try:
                handshake = HandshakeInfo.from_dict(json.loads(handshake_path.read_text(encoding="utf-8")))
                health = request(handshake.port, "/api/health", token=handshake.auth_token, timeout=2)
            except (OSError, ValueError, GuiLiveError):
                time.sleep(0.1)
                continue
            if health.get("ok"):
                return process, job, handshake
        raise GuiLiveError(f"Desktop service was not healthy within {STARTUP_TIMEOUT_SEC}s.")
    except BaseException:
        terminate_process_tree(process, job=job)
        raise


def configure_local_ollama(handshake: HandshakeInfo, model: str) -> Json:
    request(handshake.port, "/api/settings/providers", method="POST", token=handshake.auth_token, body={
        "cloud_preset": "local_only", "mode": "local_only",
        "ollama": {"base_url": DEFAULT_OLLAMA_BASE_URL, "model": model},
    })
    settings = request(handshake.port, "/api/settings/providers", token=handshake.auth_token)
    require(settings["mode"] == "local_only" and settings["cloud_preset"] == "local_only"
            and not settings["keys_saved"] and settings["ollama"] == {"base_url": DEFAULT_OLLAMA_BASE_URL, "model": model},
            "The service is not configured for local Ollama only.")
    return {"mode": settings["mode"], "ollama": settings["ollama"]}


def write_playwright_config(path: Path, run_root: Path, turn_timeout_sec: float) -> None:
    # Reuse apps/studio/playwright.config.ts (cached Chromium discovery) without its Vite dev server.
    studio = STUDIO.as_posix()
    path.write_text("\n".join([
        f"import base from {json.dumps(f'{studio}/playwright.config.ts')};",
        "export default {",
        "  ...base,",
        f"  testDir: {json.dumps(f'{studio}/e2e')},",
        f"  testMatch: {json.dumps(SPEC.name)},",
        f"  outputDir: {json.dumps((run_root / 'playwright-artifacts').as_posix())},",
        f"  timeout: {int(turn_timeout_sec * 1000) + 240_000},",
        "  retries: 0,",
        "  webServer: undefined,",
        f"  reporter: [[\"list\"], [\"json\", {{ outputFile: {json.dumps((run_root / 'playwright-report.json').as_posix())} }}]],",
        "};",
        "",
    ]), encoding="utf-8")


def seed_git_workspace(folder: Path) -> None:
    git = shutil.which("git")
    require(git, "git is required on PATH to initialize the Case 3 workspace.")
    (folder / "README.md").write_bytes(CASE3_SEED_README.encode("utf-8"))
    init = subprocess.run([git, "init", "-b", "main"], cwd=folder, check=False, capture_output=True, text=True)
    if init.returncode != 0:
        init = subprocess.run([git, "init"], cwd=folder, check=False, capture_output=True, text=True)
    require(init.returncode == 0, f"git init failed in {folder.name}: {init.stderr.strip()[:200]}")
    add = subprocess.run(
        [git, "-c", "core.autocrlf=false", "add", "README.md"],
        cwd=folder, check=False, capture_output=True, text=True,
    )
    require(add.returncode == 0, f"git add failed in {folder.name}: {add.stderr.strip()[:200]}")
    commit = subprocess.run(
        [git, "-c", "core.autocrlf=false", "-c", "user.name=Mini Hivo", "-c", "user.email=hivo@localhost",
         "-c", "commit.gpgsign=false", "commit", "-m", "Initial seed commit"],
        cwd=folder, check=False, capture_output=True, text=True,
    )
    require(commit.returncode == 0, f"git commit failed in {folder.name}: {commit.stderr.strip()[:200]}")


def seed_case4_workspace(folder: Path) -> None:
    for name, data in CASE4_SEED_FILES.items():
        (folder / name).write_bytes(data)


def sha256_file(path: Path) -> str | None:
    return sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def nested(value: Any, *keys: str) -> Any:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def same(left: Any, right: Any) -> bool:
    # A missing artifact and a missing metric must never count as equal.
    return left is not None and left == right


def docker_executor(staging_root: Path) -> Executor:
    staging_root.mkdir(parents=True, exist_ok=True)
    sandbox = IsolatedDockerSandbox(staging_root=staging_root)
    image = os.environ.get("HIVO_DOCKER_SANDBOX_IMAGE") or DOCKER_IMAGE

    def execute(folder: Path, command: list[str]) -> tuple[int | None, str]:
        result = sandbox.run_in_container(folder, command, image=image, timeout_sec=60)
        return (result.exit_code if result.available and not result.timed_out else None), result.stdout

    return execute


def check_case4_behavior(folder: Path, execute: Executor) -> Json:
    """Re-run the retained Python artifacts, instead of trusting the run's own verdicts."""
    probes = {
        "triple_mod.py": (
            ["python3", "-B", "-c", "import triple_mod as m; "
             "print('RESULT', m.triple(7), m.triple(-2), m.quadruple(7), m.quadruple(-2))"],
            lambda out: "RESULT 21 -6 28 -8" in out.splitlines(),
        ),
        "str_ops.py": (
            ["python3", "-B", "-c", "import str_ops as m; print('RESULT', m.reverse_text('hivo'), m.reverse_text('ab'))"],
            lambda out: "RESULT ovih ba" in out.splitlines(),
        ),
        "app_rev.py": (["python3", "-B", "app_rev.py", "hivo"], lambda out: "ovih" in out),
    }
    results: Json = {}
    for name, (command, accepts) in probes.items():
        code, stdout = execute(folder, command)
        results[name] = {"exit_code": code, "passed": code == 0 and bool(accepts(stdout))}
    return {"probes": results, "passed": all(item["passed"] for item in results.values())}


def check_case4(case: Json, folder: Path, session: Json | None, execute: Executor) -> Json:
    """Independently re-read Case 4's workspace, its SQLite-backed session and its retained artifacts."""
    listing = sorted(path.name for path in folder.iterdir())
    digests = {name: sha256_file(folder / name) for name in CASE4_FILES}
    seeds = {name: sha256(data).hexdigest() for name, data in CASE4_SEED_FILES.items()}
    title = nested(case, "session_title", "after")
    diffs = [(item.get("path"), item.get("change_type"), item.get("state")) for item in (session or {}).get("diffs", [])]
    session_ok = (
        session is not None and same(title, session.get("title")) and title != CASE4_TITLE_PLACEHOLDER
        and nested(session, "run", "status") == "verified" and diffs == [("triple_mod.py", "modified", "verified")]
    )
    # Only a workspace holding exactly the expected files is worth executing.
    behavior = (check_case4_behavior(folder, execute) if listing == list(CASE4_FILES)
                else {"passed": False, "skipped": "unexpected workspace files"})
    metrics_match = (
        all(same(digests[name], seed) and same(nested(case, "seed_files", name, "sha256"), seed) for name, seed in seeds.items())
        and same(nested(case, "triple_mod_py", "sha256"), nested(case, "brownfield", "triple_mod_py_before", "sha256"))
        and same(digests["triple_mod.py"], nested(case, "brownfield", "triple_mod_py", "sha256"))
        and digests["triple_mod.py"] != nested(case, "triple_mod_py", "sha256")
        and same(digests["str_ops.py"], nested(case, "swarm_artifacts", "str_ops.py", "sha256"))
        and same(digests["app_rev.py"], nested(case, "swarm_artifacts", "app_rev.py", "sha256"))
        and len(case.get("screenshots", [])) == CASE4_SCREENSHOT_COUNT
    )
    return {
        "workspace_files": listing, "sha256": digests, "session_title": session.get("title") if session else None,
        "session_diffs": diffs, "session_ok": session_ok, "behavior": behavior,
        "matches_gui_metrics": bool(listing == list(CASE4_FILES) and metrics_match and session_ok and behavior["passed"]),
    }


def check_case3(case: Json, folder: Path, agent_ids: list[str] | None) -> Json:
    readme, calc_core, cli = (sha256_file(folder / name) for name in ("README.md", "calc_core.py", "cli.py"))
    artifacts = case.get("swarm_artifacts", {})
    expected = sorted(CASE3_SWARM_NODE_IDS)
    matches = (
        same(readme, nested(case, "seed_readme", "sha256"))
        and same(calc_core, nested(artifacts, "calc_core.py", "sha256"))
        and same(cli, nested(artifacts, "cli.py", "sha256"))
        and len(case.get("screenshots", [])) == CASE3_SCREENSHOT_COUNT
        and sorted(case.get("swarm_agent_ids") or []) == expected
        and agent_ids is not None and sorted(agent_ids) == expected
    )
    return {
        "readme_sha256": readme, "calc_core_py_sha256": calc_core, "cli_py_sha256": cli,
        "swarm_agent_ids": agent_ids, "matches_gui_metrics": bool(matches),
    }


def check_hello(case: Json, folder: Path) -> Json:
    digest = sha256_file(folder / "hello.html")
    return {"hello_html_sha256": digest, "matches_gui_metrics": same(digest, nested(case, "hello_html", "sha256"))}


def reread_session(port: int, token: str, session_id: object) -> Json | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        return request(port, f"/api/sessions/{session_id}", token=token)
    except (GuiLiveError, OSError, ValueError):
        return None


def independent_check(case: Json, workspaces: tuple[Path, ...], handshake: HandshakeInfo, staging_root: Path) -> Json:
    index = CASE_IDS.index(case["case_id"])
    folder = workspaces[index]
    if index < 2:
        return check_hello(case, folder)
    session = reread_session(handshake.port, handshake.auth_token, case.get("session_id"))
    if index == 2:
        agents = session.get("active_agents") if session else None
        return check_case3(case, folder, [agent.get("agent_id") for agent in agents] if isinstance(agents, list) else None)
    return check_case4(case, folder, session, docker_executor(staging_root))


def run_playwright(args: argparse.Namespace, output: Path, run_root: Path, handshake: HandshakeInfo,
                   workspaces: tuple[Path, ...], ticket: str) -> int:
    config = run_root / "playwright.live.config.ts"
    write_playwright_config(config, run_root, args.timeout_seconds)
    env = os.environ.copy()
    for name in [name for name in env if name.upper().endswith("_API_KEY")]:
        env.pop(name)
    env.update(
        HIVO_LIVE_OLLAMA_E2E="1", HIVO_LIVE_STUDIO_URL=f"http://127.0.0.1:{handshake.port}",
        HIVO_LIVE_BOOTSTRAP_TICKET=ticket, HIVO_LIVE_OUTPUT_DIR=str(output),
        HIVO_LIVE_TURN_TIMEOUT_MS=str(int(args.timeout_seconds * 1000)), HIVO_LIVE_MODEL=args.worker_model,
        **{name: str(folder) for name, folder in zip(WORKSPACE_ENV, workspaces, strict=True)},
    )
    command = [shutil.which("npx") or "npx", "playwright", "test", "--config", str(config)]
    # Case 4 waits for up to three model turns after its first prompt (retry, brownfield).
    try:
        return subprocess.run(
            command, cwd=STUDIO, env=env, timeout=(len(CASE_IDS) + 2) * args.timeout_seconds + 900, check=False,
        ).returncode
    except subprocess.TimeoutExpired:
        return 124


def collect_cases(output: Path) -> tuple[Json, Json]:
    metrics = json.loads((output / "playwright-metrics.json").read_text(encoding="utf-8"))
    cases = metrics.get("cases", {})
    require(isinstance(cases, dict), "playwright-metrics.json has an invalid cases object.")
    return metrics, cases


def run_live(args: argparse.Namespace) -> int:
    output = args.output_dir.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    results_path = output / "results.json"
    run_root = output / f"run-{uuid4().hex}"
    report: Json = {
        "meta": {
            "type": "live-model end-to-end (real Chromium GUI, real http_server, real Ollama)", "started_at": utc_now(),
            "run_dir": run_root.name, "worker_model": args.worker_model, "ollama_base_url": DEFAULT_OLLAMA_BASE_URL,
            "turn_timeout_seconds": args.timeout_seconds, "spec": SPEC.relative_to(ROOT).as_posix(),
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "spec_sha256": sha256(SPEC.read_bytes()).hexdigest(),
            "latency_definition": {
                "first_stream_visible_ms": "Browser clock from the Enter keydown submitting the prompt to the first "
                                           "nonempty streaming assistant bubble in the Studio conversation.",
                "verified_complete_ms": "Browser clock from the same submission to the toolbar run status becoming 'verified'.",
            },
            "preflight": {},
        },
        "summary": {"status": "in_progress", "total": len(CASE_IDS)},
        "cases": {},
    }
    try:
        with results_path.open("xb") as stream:
            stream.write(report_bytes(report))
    except FileExistsError:
        raise GuiLiveError("results.json already exists; choose a fresh --output-dir to preserve earlier evidence.") from None

    preflight = report["meta"]["preflight"]
    status, exit_code = "failed", 1
    service = None
    try:
        with suppress(OSError, subprocess.SubprocessError):
            report["meta"]["git_head"] = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
        blocked = False
        for name, probe in {"ollama": lambda: preflight_ollama(args.worker_model),
                            "tooling": lambda: preflight_tooling(args.skip_build),
                            "service_chromium": preflight_service_chromium,
                            "docker": preflight_docker}.items():
            try:
                preflight[name] = probe()
            except Exception as error:
                preflight[name] = {"status": "failed", "detail": str(error)[:300]}
                print(f"Preflight {name}: {preflight[name]['detail']}", file=sys.stderr)
                blocked = True
        if blocked:
            status, exit_code = "blocked", 2
        else:
            if not args.skip_build:
                build_studio()
            scratch = run_root / "scratch"
            workspaces = tuple(run_root / f"case-{number}-workspace" for number in range(1, len(CASE_IDS) + 1))
            for folder in (scratch, *workspaces):
                folder.mkdir(parents=True, mode=0o700)
            seed_git_workspace(workspaces[2])
            seed_case4_workspace(workspaces[3])
            process, job, handshake = start_service(run_root / "state", run_root / "handshake.json",
                                                    service_environment(scratch, args.worker_model))
            service = (process, job)
            report["meta"]["service_pid"] = handshake.pid
            report["meta"]["provider"] = configure_local_ollama(handshake, args.worker_model)
            ticket = request(handshake.port, "/api/bootstrap-ticket", method="POST", token=handshake.auth_token)["ticket"]
            print(f"Running Studio GUI live cases against http://127.0.0.1:{handshake.port}/ ...", flush=True)
            playwright_code = run_playwright(args, output, run_root, handshake, workspaces, ticket)
            report["meta"]["playwright_exit_code"] = playwright_code
            try:
                metrics, cases = collect_cases(output)
            except (OSError, ValueError, GuiLiveError) as error:
                cases = {}
                report["meta"]["metrics_error"] = f"Could not read playwright-metrics.json: {error}"
            report["cases"] = {case_id: cases.get(case_id, {"case_id": case_id, "status": "not_run"}) for case_id in CASE_IDS}
            for case in report["cases"].values():
                if case["status"] == "passed":
                    # Independent re-read of the retained workspace artifacts and SQLite state.
                    case["independent_file_check"] = independent_check(
                        case, workspaces, handshake, run_root / "independent-sandbox")
                    case["screenshots_present"] = all((output / name).is_file() for name in case.get("screenshots", []))
                    if not (case["independent_file_check"]["matches_gui_metrics"] and case["screenshots_present"]
                            and case.get("console_error_count") == 0 and case.get("page_error_count") == 0):
                        case["status"] = "failed"
            if playwright_code == 0 and all(case["status"] == "passed" for case in report["cases"].values()):
                status, exit_code = "passed", 0
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
    except (GuiLiveError, OSError, subprocess.SubprocessError, KeyError, ValueError) as error:
        report["meta"]["error"] = str(error)[:500]
        print(f"Studio GUI live run failed: {error}", file=sys.stderr)
    finally:
        if service is not None:
            with suppress(Exception):
                terminate_process_tree(service[0], job=service[1])
        report["meta"]["finished_at"] = utc_now()
        cases = list(report["cases"].values())
        report["summary"] = {"status": status, "total": len(CASE_IDS), **{
            label: sum(case.get("status") == label for case in cases) for label in ("passed", "failed", "not_run")
        }}
        write_report(results_path, report)
        print(f"Studio GUI live run {status}: {results_path}", flush=True)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--worker-model", default="qwen2.5-coder:3b", help="Installed local Ollama tag (default: %(default)s).")
    parser.add_argument("--output-dir", type=Path, default=Path("output", "gui-live-playwright"),
                        help="Fresh output directory for results.json and PNGs (default: %(default)s).")
    parser.add_argument("--timeout-seconds", type=float, default=900,
                        help="Per-turn deadline for live work and verification in the browser (default: %(default)s).")
    parser.add_argument("--skip-build", action="store_true", help="Reuse the existing apps/studio/dist instead of npm run build.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Check syntax, imports and spec/runner agreement without probes, files, builds or model calls.")
    args = parser.parse_args(argv)
    if not args.worker_model or len(args.worker_model) > 240 or not args.worker_model.isprintable() or " " in args.worker_model:
        parser.error("--worker-model must be a printable Ollama tag of at most 240 characters")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be finite and positive")
    if args.dry_run:
        compile(Path(__file__).read_bytes(), str(__file__), "exec")
        require(SPEC.is_file(), f"Missing {SPEC.relative_to(ROOT)}.")
        spec_text = SPEC.read_text(encoding="utf-8")
        require("HIVO_LIVE_OLLAMA_E2E" in spec_text, "The live spec is not gated by HIVO_LIVE_OLLAMA_E2E.")
        missing = [name for name in (*CASE_IDS, *WORKSPACE_ENV) if name not in spec_text]
        require(not missing, f"The live spec does not use: {', '.join(missing)}.")
        print("Dry run passed: syntax, imports, live spec, its cases and workspace variables present; "
              "no preflight, build or live calls.")
        return 0
    try:
        return run_live(args)
    except (GuiLiveError, OSError) as error:
        print(f"Studio GUI live run could not start: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
