"""Controlled desktop acceptance: scripted model output, real writes and verifiers.

The Studio Playwright spec starts the same local fixture with --serve-studio.
Run npm run test:e2e from apps/studio with the Python venv active (or set
HIVO_STUDIO_E2E_PYTHON). Both suites require local Chromium, not a live model or key.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from socket import AF_INET, SOCK_STREAM, socket
from tempfile import TemporaryDirectory
from textwrap import dedent
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect

from hivo.desktop.http_server import create_server
from hivo.desktop.protocol import ServerEventEnvelope, SubmitTurnRequest, VerificationCheckRecord
from hivo.desktop.python_verifier import PythonBehavioralVerifier
from hivo.desktop.runtime_service import MiniHivoDesktopService
from hivo.desktop.web_verifier import _headless_chromium, _serve_workspace
from hivo.providers import ModelResponse


REPO_ROOT = Path(__file__).resolve().parents[1]
HELLO_PROMPT = "create a hello world html file"
ARABIC_PROMPT = "اعمل ملف html بيعرض اهلا بالعالم"
HELLO_HTML = '<!doctype html>\n<html lang="en"><meta charset="utf-8"><h1>Hello World</h1></html>\n'
ARABIC_HTML = '<!doctype html>\n<html lang="ar" dir="rtl"><meta charset="utf-8"><h1>اهلا بالعالم</h1></html>\n'
FIRST_CHUNK = "Preparing the greeting."
FINAL_CHUNK = " Drafted the HTML."

TODO_HTML = dedent('''\
    <!doctype html>
    <html lang="ar" dir="rtl"><meta charset="utf-8"><h1>المهام</h1>
    <link rel="stylesheet" href="styles.css">
    <form id="todo-form">
      <label for="task-input">مهمة جديدة</label>
      <input id="task-input" required><button id="add-task">إضافة</button>
    </form>
    <ul id="tasks"></ul>
    <script src="app.js"></script></html>
    ''')
TODO_JS = dedent('''\
    const input = document.querySelector('#task-input');
    const list = document.querySelector('#tasks');
    const tasks = JSON.parse(localStorage.getItem('tasks') || '[]');
    function addRow(text) {
      const row = document.createElement('li');
      row.textContent = text;
      list.append(row);
    }
    tasks.forEach(addRow);
    document.querySelector('#todo-form').addEventListener('submit', event => {
      event.preventDefault();
      tasks.push(input.value);
      localStorage.setItem('tasks', JSON.stringify(tasks));
      addRow(input.value);
      input.value = '';
    });
    ''')
TODO_CSS = 'body { font-family: system-ui, sans-serif; }\n'

FILTER_ORIGINAL = dedent('''\
    <!doctype html>
    <html lang="en"><meta charset="utf-8"><h1>Reading list</h1>
    <ul id="books">
      <li id="read" data-completed="true">Read book</li>
      <li id="unread" data-completed="false">Unread book</li>
    </ul></html>
    ''')
FILTER_HTML = FILTER_ORIGINAL.replace(
    '<ul id="books">',
    '<label>Filter books <select id="filter"><option value="all">All</option>'
    '<option value="completed">Completed</option></select></label>\n<ul id="books">',
).replace('</html>', dedent('''\
    <script>
    const filter = document.querySelector('#filter');
    filter.addEventListener('change', () => {
      for (const book of document.querySelectorAll('#books li')) {
        book.hidden = filter.value === 'completed' && book.dataset.completed !== 'true';
      }
    });
    </script></html>'''))

COUNT_CLI = dedent('''\
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("missing items")
    except (OSError, ValueError):
        parser.exit(2, "Invalid input: expected JSON with an items array\\n")
    print(f"Items: {len(data['items'])}")
    ''')

LEGACY_CLI = 'print("Total: 7")\n'
JSON_CLI = dedent('''\
    import argparse
    import json

    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    if parser.parse_args().json:
        print(json.dumps({"total": 7}))
    else:
        print("Total: 7")
    ''')

BROKEN_HTML = '<!doctype html><meta charset="utf-8"><h1>Wrong greeting</h1>\n' \
    '<script>throw new Error("Broken greeting script");</script>\n'


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _user_file_digests(workspace: Path) -> dict[str, str]:
    return {name: _digest(workspace / name) for name in ("notes_dirty.txt", "user_draft.md")}


def _git(workspace: Path, *args: str) -> bytes:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=Acceptance", "-c",
         "user.email=acceptance@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=workspace,
        env=env,
        check=True, capture_output=True, timeout=10,
    ).stdout


def _seed_brownfield(workspace: Path, name: str, original: str) -> None:
    _git(workspace, "init", "--quiet", "--template=")
    (workspace / name).write_bytes(original.encode("utf-8"))
    notes = workspace / "notes_dirty.txt"
    notes.write_bytes(b"Baseline note\n")
    _git(workspace, "add", "--", name, notes.name)
    _git(workspace, "commit", "--quiet", "-m", "Seed acceptance workspace")
    notes.write_bytes(b"Uncommitted user edits\r\n\xff\n")
    (workspace / "user_draft.md").write_bytes("مسودة خاصة\r\n".encode("utf-8"))


def _user_git_status(workspace: Path) -> bytes:
    return _git(workspace, "status", "--porcelain", "--untracked-files=all",
                "--", "notes_dirty.txt", "user_draft.md")


class _Api:
    def __init__(self, port: int, token: str):
        self.base = f"http://127.0.0.1:{port}"
        self.token = token
        self.opener = build_opener(ProxyHandler({}))

    def _open(self, path, *, method="GET", body=None, accept="application/json"):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = Request(self.base + path, data=data, method=method, headers={
            "X-Hivo-Auth-Token": self.token,
            "Accept": accept,
            "Content-Type": "application/json",
        })
        try:
            return self.opener.open(request, timeout=45)
        except HTTPError as error:
            with error:
                detail = error.read(2048).decode("utf-8", errors="replace")
            raise AssertionError(f"{method} {path}: HTTP {error.code} {detail}") from None

    def json(self, path, *, method="GET", body=None):
        with self._open(path, method=method, body=body) as response:
            return json.load(response)

    def open_session(self, workspace: Path):
        wid = self.json("/api/workspaces", method="POST", body={"path": str(workspace)})["workspace_id"]
        sid = self.json(f"/api/workspaces/{wid}/sessions", method="POST", body={})["session_id"]
        return wid, sid

    def snapshot(self, session_id: str):
        return self.json(f"/api/sessions/{session_id}")

    def submit(self, session_id: str, prompt: str):
        turn = SubmitTurnRequest(uuid4().hex, prompt, "auto", "auto_safe")
        return self.json(f"/api/sessions/{session_id}/turns", method="POST", body=turn.to_dict())

    @contextmanager
    def events(self, session_id: str):
        with self._open(f"/api/sessions/{session_id}/events", accept="text/event-stream") as response:
            if response.headers.get_content_type() != "text/event-stream":
                raise AssertionError("Expected the desktop server to return an SSE stream")
            yield _sse_frames(response)


def _sse_frames(response):
    deadline = monotonic() + 45
    fields = []
    for raw in response:
        if monotonic() > deadline:
            raise AssertionError("Desktop SSE did not reach a stopping boundary within 45 seconds")
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            fields.append(line.removeprefix("data:").lstrip(" "))
        elif not line and fields:
            yield ServerEventEnvelope.from_dict(json.loads("\n".join(fields)))
            fields.clear()


class _ScriptedWorker:
    """Only the model is scripted: the runtime still admits and executes its tool calls."""

    def __init__(self, files, first_chunk, stream_gates, overwrite):
        self.files = files
        self.first_chunk = first_chunk
        self.stream_gates = stream_gates
        self.overwrite = overwrite

    def chat_stream(self, messages, *, tools=None, **_):
        text = self.first_chunk + FINAL_CHUNK
        if any(message["role"] == "assistant" for message in messages):
            yield ModelResponse(content=text, finish_reason="stop")
            return
        yield self.first_chunk
        if self.stream_gates and not self.stream_gates[0].wait(timeout=45):
            raise TimeoutError("Studio did not observe the first streamed chunk")
        yield FINAL_CHUNK
        if self.stream_gates and not self.stream_gates[1].wait(timeout=45):
            raise TimeoutError("Studio did not observe the second streamed chunk")
        if not tools:
            yield ModelResponse(content=text, finish_reason="stop")
            return
        task = next(message["content"] for message in messages if message["role"] == "user")
        target = re.search(r"^TARGET FILES: ([^\r\n]+)$", task, re.M)
        if target is None or target[1] not in self.files:
            raise AssertionError("Worker did not receive a scripted, fenced file target")
        name = target[1]
        yield ModelResponse(content=text, finish_reason="tool_calls", tool_calls=({
            "id": "acceptance-write", "type": "function",
            "function": {"name": "write_file", "arguments": {
                "path": name, "content": self.files[name], "overwrite": self.overwrite,
            }},
        },))

class _CliOracle:
    def verify(self, workspace, paths, prompt):
        verifier = PythonBehavioralVerifier()
        spec = verifier.derive_python_spec_from_prompt(prompt, paths, workspace)
        return verifier.verify_python_project(workspace, spec)


_CLOUD_ENV = {
    "HIVO_CLOUD_API_KEY", "HIVO_CLOUD_BASE_URL", "HIVO_CLOUD_MODEL", "HIVO_CLOUD_PRESET",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "GROQ_API_KEY", "NVIDIA_API_KEY", "OPENROUTER_API_KEY",
    "CEREBRAS_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
}


@contextmanager
def _runtime(data_dir, files, *, ollama_url="http://127.0.0.1:1", first_chunk=FIRST_CHUNK,
             stream_gates=(), overwrite=False):
    scratch = data_dir / "test-tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    env = {name: value for name, value in os.environ.items() if name not in _CLOUD_ENV}
    env.update(OLLAMA_BASE_URL=ollama_url, HIVO_WORKER_MODEL="acceptance-local:1",
               TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch))
    client = None if files is None else _ScriptedWorker(files, first_chunk, stream_gates, overwrite)

    def worker_factory(endpoint):
        if endpoint.provider_type != "ollama" or endpoint.api_key_env is not None:
            raise AssertionError("Acceptance turns must use the keyless local route")
        return client

    with (
        patch.dict(os.environ, env, clear=True),
        patch("tempfile.tempdir", str(scratch)),
        MiniHivoDesktopService(
            data_dir, worker_client_factory=worker_factory if client is not None else None,
            python_verifier=_CliOracle(),
        ) as service,
        create_server(service) as server,
    ):
        ready = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        ready.start()
        info = server.handshake_info
        try:
            api = _Api(info.port, info.auth_token)
            settings = api.json("/api/settings/providers")
            if settings["cloud_planner"]["configured"] or settings["cloud_preset"] != "local_only":
                raise AssertionError("Acceptance runtime must not use a cloud provider key")
            yield api, info
        finally:
            for gate in stream_gates:
                gate.set()
            server.shutdown()
            ready.join()


class FourJourneysAcceptanceTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix=".desktop-acceptance-", dir=REPO_ROOT)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.state = self.root / "service-state"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()

    def _run(self, api, sid, prompt, expected="verified", *, approve=()):
        events = []
        stopping_statuses = {
            "verified", "already_verified", "failed", "failed_provider", "completed",
            "waiting_approval", "waiting_clarification", "cancelled",
        }
        with api.events(sid) as stream:
            # The live subscription must predate submission; deltas cannot be replayed.
            accepted = api.submit(sid, prompt)
            rid = accepted["run_id"]
            for event in stream:
                self.assertEqual(event.session_id, sid)
                if event.run_id != rid:
                    continue
                events.append(event)
                if event.type == "run.status" and event.payload["status"] in stopping_statuses:
                    if event.payload["status"] == "waiting_approval" and approve:
                        approvals = api.snapshot(sid)["approvals"]
                        pending, = [item for item in approvals if item["status"] == "pending"]
                        self.assertEqual(pending["run_id"], rid)
                        self.assertIn(pending["target_type"], ("plan", "overwrite"))
                        self.assertTrue(set(pending["target_files"]) <= set(approve), pending)
                        resolution = api.json(f"/api/sessions/{sid}/approvals/{pending['approval_id']}", method="POST", body={
                            "decision": "approve", "plan_hash": pending["plan_hash"],
                            "workspace_state_hash": pending["workspace_state_hash"],
                        })
                        self.assertEqual(resolution["status"], "approved")
                        continue
                    self.assertEqual(event.payload["status"], expected, event.payload)
                    snapshot = api.snapshot(sid)
                    self.assertEqual(snapshot["run"]["status"], expected)
                    return snapshot, events
        self.fail(f"SSE closed before {rid} reached a stopping boundary: {events}")

    def _checks(self, snapshot, events):
        self.assertTrue(any(event.type == "verification.updated" for event in events), events)
        checks = {item["check_id"]: VerificationCheckRecord.from_dict(item) for item in snapshot["verification"]}
        self.assertTrue(checks, snapshot)
        return checks

    def _assert_hello(self, api, sid, prompt, html, greeting):
        snapshot, events = self._run(api, sid, prompt)
        self.assertEqual(set(self.workspace.iterdir()), {self.workspace / "hello.html"})
        self.assertEqual((self.workspace / "hello.html").read_bytes(), html.encode("utf-8"))
        diff, = snapshot["diffs"]
        self.assertEqual((diff["path"], diff["change_type"], diff["state"], diff["verified"]),
                         ("hello.html", "added", "verified", True))
        self.assertIn(f"<h1>{greeting}</h1>", diff["unified_diff"])
        self.assertEqual(diff["post_sha256"], _digest(self.workspace / "hello.html"))
        self.assertEqual(snapshot["run"]["verification_status"], "verified_passed")
        self._assert_web_passed(self._checks(snapshot, events), "expected_text")
        return snapshot, events

    def _assert_web_passed(self, checks, *evidence):
        check, = [item for item in checks.values() if item.kind == "web_behavior"]
        self.assertEqual(check.status, "verified_passed", check)
        self.assertIs(check.details["browser_checks_ran"], True)
        self.assertEqual(check.details["page_errors"], [])
        self.assertTrue(set(evidence) <= set(check.details["checks"]), check.details)

    def _assert_dirty_and_untracked(self):
        self.assertEqual(_user_git_status(self.workspace), b" M notes_dirty.txt\n?? user_draft.md\n")
        return _user_file_digests(self.workspace)

    def test_gate_zero_english_creates_verifies_and_reopens_without_rewriting(self):
        with _runtime(self.state, {"hello.html": HELLO_HTML}) as (api, _):
            wid, sid = api.open_session(self.workspace)
            self.assertEqual(tuple(self.workspace.iterdir()), ())
            before, events = self._assert_hello(api, sid, HELLO_PROMPT, HELLO_HTML, "Hello World")
            deltas = [event for event in events if event.type == "message.delta"]
            self.assertGreaterEqual(len(deltas), 2)
            self.assertTrue(all(event.ephemeral for event in deltas))
        hello = self.workspace / "hello.html"
        saved = (hello.read_bytes(), hello.stat().st_mtime_ns)

        with _runtime(self.state, {}) as (api, _):
            reopened = api.json("/api/workspaces", method="POST", body={"path": str(self.workspace)})
            self.assertEqual(reopened["workspace_id"], wid)
            restored = api.snapshot(sid)
            for field in ("messages", "diffs", "verification"):
                self.assertEqual(restored[field], before[field], field)
            self.assertIn(HELLO_PROMPT, [message["content"] for message in restored["messages"]
                                        if message["role"] == "user"])
            self.assertTrue(any(message["role"] == "assistant" and message["content"].strip()
                                for message in restored["messages"]))
            self.assertEqual((restored["run"]["status"], restored["run"]["verification_status"]),
                             ("verified", "verified_passed"))
            self.assertEqual((hello.read_bytes(), hello.stat().st_mtime_ns), saved)
            self.assertEqual(set(self.workspace.iterdir()), {hello})

    def test_gate_zero_arabic_greeting_is_visible(self):
        with _runtime(self.state, {"hello.html": ARABIC_HTML}) as (api, _):
            _, sid = api.open_session(self.workspace)
            self.assertEqual(tuple(self.workspace.iterdir()), ())
            self._assert_hello(api, sid, ARABIC_PROMPT, ARABIC_HTML, "اهلا بالعالم")

    def test_gate_zero_existing_hello_awaits_overwrite_approval(self):
        hello = self.workspace / "hello.html"
        original = b"USER ORIGINAL\r\n"
        hello.write_bytes(original)
        mtime = hello.stat().st_mtime_ns
        with _runtime(self.state, {"hello.html": HELLO_HTML}, overwrite=True) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, events = self._run(api, sid, HELLO_PROMPT, "waiting_approval")
            self.assertTrue(any(event.type == "approval.requested" for event in events), events)
            approval, = [item for item in snapshot["approvals"] if item["target_type"] == "overwrite"]
            self.assertEqual(approval["target_files"], ["hello.html"])
            self.assertEqual(approval["status"], "pending")
            self.assertEqual((hello.read_bytes(), hello.stat().st_mtime_ns), (original, mtime))
            self.assertEqual(set(self.workspace.iterdir()), {hello})
            self.assertEqual(snapshot["run"]["file_changes"], 0)
            self.assertNotEqual(snapshot["run"]["verification_status"], "verified_passed")
        self.assertEqual((hello.read_bytes(), hello.stat().st_mtime_ns), (original, mtime))

    def test_gate_zero_unreachable_local_ollama_reports_provider_failure(self):
        # Reserve but do not listen: no host daemon can claim the test's endpoint.
        with socket(AF_INET, SOCK_STREAM) as closed:
            closed.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{closed.getsockname()[1]}"
            with _runtime(self.state, None, ollama_url=url) as (api, _):
                _, sid = api.open_session(self.workspace)
                snapshot, _ = self._run(api, sid, HELLO_PROMPT, "failed_provider")
                self.assertEqual(snapshot["run"]["file_changes"], 0)
                self.assertFalse(snapshot["diffs"])
                self.assertNotEqual(snapshot["run"]["verification_status"], "verified_passed")
                self.assertEqual(tuple(self.workspace.iterdir()), ())
                error = (snapshot["run"]["error"] or "").lower()
                self.assertIn("ollama", error)
                self.assertRegex(error, r"connect|unreachable|refused|offline")

    def test_gate_zero_rejects_outside_target(self):
        outside = self.root / "evil.html"
        with _runtime(self.state, {"../evil.html": HELLO_HTML}) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, _ = self._run(api, sid, "Create `../evil.html` with Hello World", "failed")
            error = (snapshot["run"]["error"] or "").lower()
            self.assertRegex(error, r"outside|escape|unsafe.path|file scope")
            self.assertEqual(snapshot["run"]["file_changes"], 0)
            self.assertFalse(snapshot["diffs"])
            self.assertFalse(snapshot["verification"])
            self.assertFalse(outside.exists())
            self.assertEqual(tuple(self.workspace.iterdir()), ())

    def test_journey_one_arabic_todo_persists_after_reload(self):
        files = {"index.html": TODO_HTML, "styles.css": TODO_CSS, "app.js": TODO_JS}
        prompt = ("Create an Arabic todo web app in index.html, styles.css and app.js. "
                  "قائمة المهام تحفظ بعد إعادة تحميل الصفحة.")
        with _runtime(self.state, files) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, events = self._run(api, sid, prompt, approve=tuple(files))
            self.assertEqual({item["path"] for item in snapshot["diffs"]}, set(files))
            self.assertEqual({path.name for path in self.workspace.iterdir()}, set(files))
            for name, contents in files.items():
                self.assertEqual((self.workspace / name).read_bytes(), contents.encode("utf-8"), name)
            self._assert_web_passed(self._checks(snapshot, events), "task_creation", "reload", "reopen")
            # The verifier uses a generated marker. Exercise the exact acceptance text too.
            with _serve_workspace(self.workspace) as origin, _headless_chromium(5000) as browser:
                context = browser.new_context()
                try:
                    page = context.new_page()
                    url = f"{origin}/index.html"
                    page.goto(url)
                    task = page.get_by_text("شراء كتب", exact=True)
                    self.assertFalse(task.is_visible())
                    page.get_by_role("textbox", name="مهمة جديدة").fill("شراء كتب")
                    page.get_by_role("button", name="إضافة").click()
                    expect(task).to_be_visible()
                    page.close()
                    reopened = context.new_page()
                    reopened.goto(url)
                    expect(reopened.get_by_text("شراء كتب", exact=True)).to_be_visible()
                    reopened.reload()
                    expect(reopened.get_by_text("شراء كتب", exact=True)).to_be_visible()
                finally:
                    context.close()

    def test_journey_two_filter_toggles_and_user_files_survive(self):
        _seed_brownfield(self.workspace, "index.html", FILTER_ORIGINAL)
        user_before = self._assert_dirty_and_untracked()
        prompt = "Add an All / Completed filter to index.html for the existing reading list"
        with _runtime(self.state, {"index.html": FILTER_HTML}, overwrite=True) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, events = self._run(api, sid, prompt, approve=("index.html",))
            self._assert_web_passed(self._checks(snapshot, events), "filter")
            self.assertEqual([(item["path"], item["change_type"]) for item in snapshot["diffs"]],
                             [("index.html", "modified")])
            self.assertEqual((self.workspace / "index.html").read_bytes(), FILTER_HTML.encode("utf-8"))
            self.assertEqual(self._assert_dirty_and_untracked(), user_before)

    def test_journey_three_cli_valid_and_corrupt_input(self):
        prompt = ("Create a Python CLI in cli.py that accepts a JSON input file and counts the items. "
                  "It prints 'Items: 3' for three items and handles malformed JSON with a clean error.")
        with _runtime(self.state, {"cli.py": COUNT_CLI}) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, events = self._run(api, sid, prompt)
            checks = self._checks(snapshot, events)
            valid, corrupt = checks["python_cli_valid"], checks["python_cli_corrupt"]
            self.assertEqual((valid.status, corrupt.status), ("verified_passed", "verified_passed"))
            case, = valid.details["cases"]
            self.assertEqual((case["exit_code"], case["stdout"].strip(), case["stderr"]), (0, "Items: 3", ""))
            malformed, = [case for case in corrupt.details["cases"] if case["label"] == "malformed input file"]
            self.assertEqual(malformed["exit_code"], 2)
            self.assertIn("Invalid input: expected JSON with an items array", malformed["stderr"])
            self.assertNotIn("Traceback", malformed["stdout"] + malformed["stderr"])
            self.assertEqual(set(self.workspace.iterdir()), {self.workspace / "cli.py"})

    def test_journey_four_json_and_legacy_behavior_with_user_files(self):
        _seed_brownfield(self.workspace, "cli.py", LEGACY_CLI)
        user_before = self._assert_dirty_and_untracked()
        legacy = subprocess.run([sys.executable, "-I", "-B", "cli.py"], cwd=self.workspace,
                                check=True, capture_output=True, timeout=10)
        self.assertEqual((legacy.stdout.splitlines(), legacy.stderr), ([b"Total: 7"], b""))
        prompt = "Add the --json flag to cli.py while preserving the original human-readable output"
        with _runtime(self.state, {"cli.py": JSON_CLI}, overwrite=True) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, events = self._run(api, sid, prompt, approve=("cli.py",))
            check = self._checks(snapshot, events)["python_json_brownfield"]
            self.assertEqual(check.status, "verified_passed", check)
            cases = {case["leg"]: case for case in check.details["cases"]}
            self.assertEqual((cases["json"]["exit_code"], json.loads(cases["json"]["stdout"])), (0, {"total": 7}))
            self.assertEqual((cases["legacy"]["exit_code"], cases["legacy"]["stdout"], cases["legacy"]["stderr"]),
                             (0, legacy.stdout.decode("utf-8"), legacy.stderr.decode("utf-8")))
            self.assertEqual([(item["path"], item["change_type"]) for item in snapshot["diffs"]],
                             [("cli.py", "modified")])
            self.assertEqual(self._assert_dirty_and_untracked(), user_before)

    def test_completion_prose_cannot_promote_broken_html(self):
        claim = "تم بنجاح / Done!"
        with _runtime(self.state, {"hello.html": BROKEN_HTML}, first_chunk=claim) as (api, _):
            _, sid = api.open_session(self.workspace)
            snapshot, events = self._run(api, sid, HELLO_PROMPT, "failed")
            hello = self.workspace / "hello.html"
            self.assertTrue(hello.is_file(), snapshot["run"])
            self.assertEqual(hello.read_bytes(), BROKEN_HTML.encode("utf-8"))
            chunks = "".join(event.payload["delta"] for event in events if event.type == "message.delta")
            self.assertIn(claim, chunks)
            self.assertEqual(snapshot["run"]["verification_status"], "verified_failed")
            checks = self._checks(snapshot, events)
            check, = [item for item in checks.values() if item.kind == "web_behavior"]
            self.assertEqual(check.status, "verified_failed", check)
            self.assertIs(check.details["browser_checks_ran"], True)
            self.assertIn("Broken greeting script", " ".join(check.details["page_errors"]))
            self.assertFalse(any(event.type == "run.status" and event.payload["status"] == "verified"
                                 for event in events))
            self.assertFalse(any(item["verified"] for item in snapshot["diffs"]))


def _serve_studio() -> None:
    with TemporaryDirectory(prefix=".desktop-acceptance-studio-", dir=REPO_ROOT) as name:
        root = Path(name)
        workspace = root / "workspace"
        workspace.mkdir()
        gates = {"advance": Event(), "finish": Event()}
        with _runtime(root / "service-state", {"hello.html": HELLO_HTML}, stream_gates=tuple(gates.values())) as (_, info):
            print(json.dumps({"handshake": info.to_dict(), "workspace": str(workspace)}), flush=True)
            for command in sys.stdin:
                if gate := gates.get(command.rstrip()):
                    gate.set()


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve-studio"]:
        _serve_studio()
    else:
        unittest.main()
