"""Offline unit and boundary tests for Layer 5 browser verification."""

from __future__ import annotations

import ast
import base64
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from hivo.hybrid.browser_verifier import (
    DEFAULT_BROWSER_IMAGE,
    GENERIC_BROWSER_SCRIPT,
    BrowserCheckResult,
    run_browser_check,
    verify_browser_app,
)
from hivo.hybrid.swarm_types import LayerVerdict, UISmokeAction


_VALID_REPO_DIGEST = "localhost:5000/hivo/chromium@sha256:" + ("b" * 64)
_SAMPLE_FILES = {
    "index.html": (
        b"<!doctype html><html><head>"
        b'<link rel="stylesheet" href="styles.css">'
        b"</head><body><button id=\"add-btn\">Add</button>"
        b'<script src="store.js"></script><script src="app.js"></script>'
        b"</body></html>"
    ),
    "styles.css": b"body { margin: 0; }",
    "store.js": b"window.Store = {};\n",
    "app.js": b"document.getElementById('add-btn').onclick = () => {};\n",
}


def _json_stdout(
    *,
    passed: bool = True,
    desktop_layout_ok: bool = True,
    mobile_layout_ok: bool = True,
    asset_errors: list[str] | None = None,
    runtime_errors: list[str] | None = None,
    layout_issues: list[str] | None = None,
    interaction_issues: list[str] | None = None,
    skipped_actions: list[str] | None = None,
    error: str | None = None,
) -> bytes:
    payload = {
        "passed": passed,
        "desktop_layout_ok": desktop_layout_ok,
        "mobile_layout_ok": mobile_layout_ok,
        "asset_errors": asset_errors or [],
        "runtime_errors": runtime_errors or [],
        "layout_issues": layout_issues or [],
        "interaction_issues": interaction_issues or [],
        "skipped_actions": skipped_actions or [],
        "error": error,
    }
    return (json.dumps(payload) + "\n").encode("utf-8")


class _RecordingRunner:
    def __init__(
        self,
        returncode: int = 0,
        stdout: bytes | None = None,
        stderr: bytes = b"",
        exc: BaseException | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = _json_stdout() if stdout is None else stdout
        self.stderr = stderr
        self.exc = exc
        self.calls: list[tuple[tuple[str, ...], bytes, float]] = []

    def __call__(
        self,
        cmd: tuple[str, ...],
        stdin_bytes: bytes,
        timeout_sec: float,
    ) -> tuple[int, bytes, bytes]:
        self.calls.append((tuple(cmd), stdin_bytes, timeout_sec))
        if self.exc is not None:
            raise self.exc
        return self.returncode, self.stdout, self.stderr


class HybridBrowserVerifierTests(unittest.TestCase):
    def test_docker_security_flags_and_stdin_payload_contract(self) -> None:
        runner = _RecordingRunner()
        actions = tuple(
            UISmokeAction(action="click", selector=f"#btn-{idx}") for idx in range(15)
        )
        verdict = verify_browser_app(
            _SAMPLE_FILES,
            entry_html="index.html",
            smoke_actions=actions,
            browser_image=_VALID_REPO_DIGEST,
            timeout_sec=18.5,
            runner=runner,
        )
        self.assertEqual(
            verdict,
            LayerVerdict(layer="layer5_browser", passed=True, issues=(), target_file=None),
        )
        self.assertEqual(len(runner.calls), 1)
        cmd, stdin_bytes, timeout = runner.calls[0]
        self.assertEqual(timeout, 18.5)
        self.assertEqual(cmd[:2], ("docker", "run"))
        required_flags = {
            "--rm",
            "--interactive",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--tmpfs=/tmp:rw,noexec,nosuid,size=64m,mode=1777",
            "--shm-size=128m",
            "--memory=768m",
        }
        self.assertTrue(required_flags <= set(cmd), set(cmd))
        self.assertFalse(
            any(
                arg.startswith(("--mount", "--volume", "-v", "--privileged", "--device"))
                for arg in cmd
            )
        )
        self.assertEqual(cmd[-4:], (_VALID_REPO_DIGEST, "node", "-e", GENERIC_BROWSER_SCRIPT))

        self.assertIn("/opt/hivo-browser/node_modules/playwright-core", GENERIC_BROWSER_SCRIPT)
        self.assertIn("https://hivo-local.test", GENERIC_BROWSER_SCRIPT)
        self.assertNotIn("board.cjs", GENERIC_BROWSER_SCRIPT)
        self.assertNotIn("cart.cjs", GENERIC_BROWSER_SCRIPT)
        self.assertNotIn("/oracles/", GENERIC_BROWSER_SCRIPT)

        decoded = json.loads(stdin_bytes.decode("utf-8"))
        self.assertEqual(set(decoded.keys()), {"files", "entry", "actions"})
        self.assertEqual(decoded["entry"], "index.html")
        self.assertEqual(
            {k: base64.b64decode(v) for k, v in decoded["files"].items()},
            _SAMPLE_FILES,
        )
        self.assertEqual(len(decoded["actions"]), 12)
        self.assertEqual(
            decoded["actions"][0],
            {"action": "click", "selector": "#btn-0", "value": ""},
        )

    def test_nonfatal_skipped_smoke_selector_passes_when_no_runtime_errors(self) -> None:
        runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=True,
                skipped_actions=["action[0] (click '#bad-selector'): Timeout 1200ms exceeded"],
            )
        )
        check = run_browser_check(
            _SAMPLE_FILES,
            smoke_actions=(UISmokeAction("click", "#bad-selector"),),
            runner=runner,
        )
        self.assertEqual(
            check,
            BrowserCheckResult(
                passed=True,
                desktop_layout_ok=True,
                mobile_layout_ok=True,
                runtime_errors=(),
                layout_issues=(),
                interaction_issues=(),
                suspected_file=None,
            ),
        )

    def test_layout_overflow_and_overlap_route_target_file_to_styles_css(self) -> None:
        for desktop_ok, mobile_ok, issue in (
            (
                True,
                False,
                "mobile (390x844): horizontal overflow (scrollWidth=540 > 392)",
            ),
            (
                False,
                True,
                "desktop (1280x800): controls overlap (<input#a> and <button#b> overlap by 24.0px x 32.0px)",
            ),
        ):
            with self.subTest(issue=issue):
                runner = _RecordingRunner(
                    stdout=_json_stdout(
                        passed=False,
                        desktop_layout_ok=desktop_ok,
                        mobile_layout_ok=mobile_ok,
                        layout_issues=[issue],
                    )
                )
                verdict = verify_browser_app(_SAMPLE_FILES, runner=runner)
                self.assertFalse(verdict.passed)
                self.assertEqual(verdict.layer, "layer5_browser")
                self.assertEqual(verdict.target_file, "styles.css")
                self.assertEqual(verdict.issues, (issue,))

        custom_css_files = {
            "index.html": b'<!doctype html><link rel="stylesheet" href="ui/theme.css"><button>Go</button>',
            "ui/theme.css": b"button { width: 900px; }",
        }
        custom_runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                desktop_layout_ok=True,
                mobile_layout_ok=False,
                layout_issues=["mobile (390x844): control <button> overflows right"],
            )
        )
        self.assertEqual(
            verify_browser_app(custom_css_files, runner=custom_runner).target_file,
            "ui/theme.css",
        )

    def test_uncaught_typeerror_and_console_error_route_target_file_to_app_js(self) -> None:
        click_error_runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                desktop_layout_ok=True,
                mobile_layout_ok=False,
                runtime_errors=["TypeError: Board.add is not a function"],
                layout_issues=["mobile (390x844): horizontal overflow (scrollWidth=500 > 392)"],
                interaction_issues=[
                    "action[0] (click '#add-btn') triggered runtime error: TypeError: Board.add is not a function"
                ],
            )
        )
        verdict = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=(UISmokeAction("click", "#add-btn"),),
            runner=click_error_runner,
        )
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.target_file, "app.js")
        self.assertIn("TypeError: Board.add is not a function", verdict.issues)

        console_err_runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                runtime_errors=["console.error: Unhandled state invariant"],
                skipped_actions=["action[0] (click '#missing'): Timeout 1200ms exceeded"],
            )
        )
        console_verdict = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=(UISmokeAction("click", "#missing"),),
            runner=console_err_runner,
        )
        self.assertFalse(console_verdict.passed)
        self.assertEqual(console_verdict.target_file, "app.js")
        self.assertEqual(console_verdict.issues, ("console.error: Unhandled state invariant",))

        custom_js_files = {
            "index.html": (
                b"<!doctype html><body>"
                b'<script src="core/model.js"></script><script src="ui/controller.js"></script>'
                b"</body>"
            ),
            "core/model.js": b"window.Model = {};",
            "ui/controller.js": b"window.Model.missing();",
        }
        custom_js_runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                runtime_errors=["TypeError: Cannot set properties of null (setting 'textContent')"],
            )
        )
        self.assertEqual(
            verify_browser_app(custom_js_files, runner=custom_js_runner).target_file,
            "ui/controller.js",
        )

    def test_document_or_asset_load_failure_routes_target_file_to_entry_html(self) -> None:
        runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                asset_errors=["missing_asset: typo.js (script)"],
                runtime_errors=["ReferenceError: Store is not defined"],
            )
        )
        check = run_browser_check(_SAMPLE_FILES, runner=runner)
        self.assertFalse(check.passed)
        self.assertEqual(check.suspected_file, "index.html")
        self.assertIn("missing_asset: typo.js (script)", check.runtime_errors)

    def test_invalid_inputs_fail_closed_without_invoking_runner(self) -> None:
        cases: tuple[tuple[str, dict[str, object], str | None], ...] = (
            ("tag_image", {"browser_image": "chromium:latest"}, None),
            ("short_digest", {"browser_image": "sha256:" + ("a" * 63)}, None),
            ("flag_injection_image", {"browser_image": "--privileged@sha256:" + ("a" * 64)}, None),
            ("missing_index_html", {"files": {"styles.css": b"body{}"}}, "index.html"),
            ("empty_files", {"files": {}}, "index.html"),
            ("traversal_parent", {"files": {"index.html": b"<p>x</p>", "../secret.js": b"x"}}, None),
            ("traversal_nested", {"files": {"index.html": b"<p>x</p>", "a/../../secret.js": b"x"}}, None),
            ("absolute_path", {"files": {"/index.html": b"<p>x</p>"}}, None),
            ("windows_backslash", {"files": {"index.html": b"<p>x</p>", "js\\app.js": b"x"}}, None),
            ("hidden_dotfile", {"files": {"index.html": b"<p>x</p>", ".env.js": b"x"}}, None),
            ("disallowed_ext", {"files": {"index.html": b"<p>x</p>", "data.json": b"{}"}}, None),
            ("case_collision", {"files": {"index.html": b"1", "Index.html": b"2"}}, None),
            ("non_bytes_value", {"files": {"index.html": "<p>not bytes</p>"}}, None),
            (
                "oversized_file",
                {"files": {"index.html": b"x" * (512 * 1024 + 1)}},
                None,
            ),
            ("zero_timeout", {"timeout_sec": 0}, None),
            ("nan_timeout", {"timeout_sec": float("nan")}, None),
            ("bool_timeout", {"timeout_sec": True}, None),
            ("bad_action_type", {"smoke_actions": ("click #btn",)}, None),
        )
        for label, overrides, expected_target in cases:
            with self.subTest(case=label):
                runner = _RecordingRunner()
                kwargs: dict[str, object] = {
                    "files": _SAMPLE_FILES,
                    "browser_image": DEFAULT_BROWSER_IMAGE,
                    "runner": runner,
                }
                kwargs.update(overrides)
                verdict = verify_browser_app(**kwargs)  # type: ignore[arg-type]
                self.assertFalse(verdict.passed)
                self.assertTrue(verdict.issues)
                self.assertEqual(verdict.target_file, expected_target)
                self.assertEqual(runner.calls, [])

    def test_container_crash_timeout_and_bad_stdout_fail_closed(self) -> None:
        failure_runners = (
            _RecordingRunner(returncode=137, stdout=b"", stderr=b"Killed"),
            _RecordingRunner(
                exc=subprocess.TimeoutExpired(cmd=["docker", "run"], timeout=30.0)
            ),
            _RecordingRunner(exc=TimeoutError("deadline exceeded")),
            _RecordingRunner(exc=OSError("docker daemon unreachable")),
            _RecordingRunner(returncode=0, stdout=b""),
            _RecordingRunner(returncode=0, stdout=b"not-json\n"),
            _RecordingRunner(returncode=0, stdout=_json_stdout() + b"extra-line\n"),
            _RecordingRunner(
                returncode=0,
                stdout=_json_stdout(passed=False, error="browser_runtime_failure: launch crashed"),
            ),
            _RecordingRunner(returncode=0, stdout=_json_stdout(passed=False)),
        )
        for idx, runner in enumerate(failure_runners):
            with self.subTest(runner_case=idx):
                verdict = verify_browser_app(_SAMPLE_FILES, runner=runner)
                self.assertFalse(verdict.passed)
                self.assertTrue(verdict.issues)
                self.assertIsNone(verdict.target_file)

    def test_module_imports_only_stdlib_and_swarm_types(self) -> None:
        source_path = (
            Path(__file__).resolve().parents[1] / "hivo" / "hybrid" / "browser_verifier.py"
        )
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        stdlib = sys.stdlib_module_names
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)

        for mod in imported:
            top = mod.split(".", 1)[0]
            self.assertTrue(
                mod == "hivo.hybrid.swarm_types" or top in stdlib,
                f"Disallowed dependency imported in browser_verifier.py: {mod}",
            )

    def test_expected_globals_payload_routing_and_validation(self) -> None:
        kanban_files = {
            "index.html": (
                b"<!doctype html><html><body><main id=\"board\"></main>"
                b'<script defer src="engine.js"></script>'
                b'<script defer src="metrics.js"></script>'
                b'<script defer src="app.js"></script>'
                b"</body></html>"
            ),
            "engine.js": b"globalThis.KanbanEngine = { MOVES: [] };\n",
            "metrics.js": b"globalThis.KanbanMetrics = { computeMetrics() {} };\n",
            "app.js": b"document.getElementById('board');\n",
        }
        runner = _RecordingRunner()
        verdict = verify_browser_app(
            kanban_files,
            expected_globals={
                "KanbanEngine": ("MOVES", "addTask"),
                "KanbanMetrics": ("KanbanMetrics.computeMetrics",),
            },
            runner=runner,
        )
        self.assertTrue(verdict.passed)
        decoded = json.loads(runner.calls[0][1].decode("utf-8"))
        self.assertEqual(
            decoded["expected_globals"],
            {
                "KanbanEngine": ["MOVES", "addTask"],
                "KanbanMetrics": ["computeMetrics"],
            },
        )

        # Missing export on `window.KanbanEngine` routes directly to `engine.js` (not `app.js`)
        missing_export_runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                runtime_errors=[
                    "Missing export 'window.KanbanEngine.addTask' at runtime (typeof window.KanbanEngine.addTask is undefined)."
                ],
            )
        )
        missing_export_verdict = verify_browser_app(
            kanban_files,
            expected_globals={"KanbanEngine": ("MOVES", "addTask")},
            runner=missing_export_runner,
        )
        self.assertFalse(missing_export_verdict.passed)
        self.assertEqual(missing_export_verdict.target_file, "engine.js")

        # Missing global namespace when `<script src="engine.js">` was omitted from HTML routes to `index.html`
        unlinked_html_files = {
            **kanban_files,
            "index.html": (
                b"<!doctype html><html><body><main id=\"board\"></main>"
                b'<script defer src="app.js"></script></body></html>'
            ),
        }
        missing_ns_runner = _RecordingRunner(
            stdout=_json_stdout(
                passed=False,
                runtime_errors=[
                    "Missing global namespace 'window.KanbanEngine' at runtime (check <script> tag in HTML and globalThis.KanbanEngine assignment)."
                ],
            )
        )
        missing_ns_verdict = verify_browser_app(
            unlinked_html_files,
            expected_globals={"KanbanEngine": ("MOVES",)},
            runner=missing_ns_runner,
        )
        self.assertFalse(missing_ns_verdict.passed)
        self.assertEqual(missing_ns_verdict.target_file, "index.html")

        # Invalid expected_globals shapes fail closed without invoking runner
        for bad_globals in (
            ["KanbanEngine"],
            {"KanbanEngine": "MOVES"},
            {"bad-ns!": ["MOVES"]},
            {"KanbanEngine": ["bad member!"]},
        ):
            bad_runner = _RecordingRunner()
            bad_verdict = verify_browser_app(
                kanban_files,
                expected_globals=bad_globals,  # type: ignore[arg-type]
                runner=bad_runner,
            )
            self.assertFalse(bad_verdict.passed)
            self.assertEqual(bad_runner.calls, [])

    @unittest.skipUnless(shutil.which("node") is not None, "Node.js required for GENERIC_BROWSER_SCRIPT execution test")
    def test_generic_browser_script_enforces_expected_globals_and_reload_persistence_hydration(self) -> None:
        node_exe = shutil.which("node")
        assert node_exe is not None

        # Harness mocking playwright-core in-memory so GENERIC_BROWSER_SCRIPT executes end-to-end in Node V8
        harness_js = r"""
const Module = require("node:module");
const scenario = process.env.HIVO_TEST_SCENARIO;

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "/opt/hivo-browser/node_modules/playwright-core") {
    return {
      chromium: {
        async launch() {
          return {
            async newContext() {
              const store = {};
              let state = {
                mainText: "Empty board",
                itemCount: 0,
                win: {},
              };
              function applyPageLoad() {
                if (scenario === "missing_ns") {
                  state.win = {};
                } else if (scenario === "missing_export") {
                  state.win = { KanbanEngine: { MOVES: ["todo", "done"] } };
                } else {
                  state.win = { KanbanEngine: { MOVES: ["todo", "done"], addTask() {} } };
                }
                if (scenario === "persisted_ok" && store.kanban_tasks && store.kanban_tasks !== "[]") {
                  state.mainText = "Sample Item";
                  state.itemCount = 1;
                } else {
                  state.mainText = "Empty board";
                  state.itemCount = 0;
                }
              }
              return {
                async addInitScript() {},
                async route() {},
                async close() {},
                async newPage() {
                  const page = {
                    on() {},
                    async goto() {
                      applyPageLoad();
                      return { status: () => 200 };
                    },
                    async reload() {
                      applyPageLoad();
                    },
                    locator(sel) {
                      return {
                        first() {
                          return {
                            async fill() {},
                            async selectOption() {},
                            async check() {},
                            async uncheck() {},
                            async click() {
                              if (sel === "#add-btn") {
                                state.mainText = "Sample Item";
                                state.itemCount = 1;
                                if (scenario !== "stateless_no_storage") {
                                  store.kanban_tasks = JSON.stringify([{ title: "Sample Item" }]);
                                }
                              }
                            },
                          };
                        },
                      };
                    },
                    async evaluate(fn, arg) {
                      const fnSrc = String(fn);
                      if (fnSrc.includes("requestAnimationFrame")) return undefined;
                      if (fnSrc.includes("getElementById")) return [];
                      if (fnSrc.includes("scrollWidth")) return [];
                      globalThis.window = {
                        ...state.win,
                        localStorage: store,
                        getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
                      };
                      const mainNode = {
                        innerText: state.mainText,
                        textContent: state.mainText,
                        querySelectorAll: () => new Array(state.itemCount).fill({}),
                      };
                      globalThis.document = {
                        documentElement: { scrollWidth: 320 },
                        body: mainNode,
                        getElementById: () => ({}),
                        querySelector: (q) => (q === "main" ? mainNode : null),
                        querySelectorAll: () => [],
                      };
                      return fn(arg);
                    },
                  };
                  return page;
                },
              };
            },
            async close() {},
          };
        },
      },
    };
  }
  return origLoad.apply(this, arguments);
};

eval(process.env.HIVO_BROWSER_SCRIPT);
"""

        def make_scenario_runner(scenario_name: str):
            def _run(_cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
                import os

                env = dict(os.environ)
                env["HIVO_TEST_SCENARIO"] = scenario_name
                env["HIVO_BROWSER_SCRIPT"] = GENERIC_BROWSER_SCRIPT
                completed = subprocess.run(
                    [node_exe, "-e", harness_js],
                    input=stdin_bytes,
                    env=env,
                    capture_output=True,
                    timeout=timeout_sec,
                    check=False,
                )
                return completed.returncode, completed.stdout, completed.stderr

            return _run

        smoke = (
            UISmokeAction("fill", "#title-input", "Sample Item"),
            UISmokeAction("click", "#add-btn", ""),
            UISmokeAction("reload", "", ""),
        )
        globals_contract = {"KanbanEngine": ("MOVES", "addTask")}

        # 1. Missing global namespace `window.KanbanEngine`
        v_ns = verify_browser_app(
            _SAMPLE_FILES,
            expected_globals=globals_contract,
            runner=make_scenario_runner("missing_ns"),
        )
        self.assertFalse(v_ns.passed)
        self.assertIn(
            "Missing global namespace 'window.KanbanEngine' at runtime (check <script> tag in HTML and globalThis.KanbanEngine assignment).",
            v_ns.issues,
        )

        # 2. Missing export `window.KanbanEngine.addTask`
        v_exp = verify_browser_app(
            _SAMPLE_FILES,
            expected_globals=globals_contract,
            runner=make_scenario_runner("missing_export"),
        )
        self.assertFalse(v_exp.passed)
        self.assertIn(
            "Missing export 'window.KanbanEngine.addTask' at runtime (typeof window.KanbanEngine.addTask is undefined).",
            v_exp.issues,
        )

        # 3. Broken persistence hydration across reload (saved to localStorage, <main> reverted to empty initial state)
        v_broken_persist = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            expected_globals=globals_contract,
            runner=make_scenario_runner("broken_persistence"),
        )
        self.assertFalse(v_broken_persist.passed)
        self.assertEqual(v_broken_persist.target_file, "app.js")
        self.assertIn(
            "State persistence failure across page reload: data was saved to localStorage (kanban_tasks), "
            "but after reload <main> reverted to its empty initial state instead of rendering saved state on startup.",
            v_broken_persist.issues,
        )

        # 4. Working persistence hydration across reload -> PASS
        v_ok_persist = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            expected_globals=globals_contract,
            runner=make_scenario_runner("persisted_ok"),
        )
        self.assertTrue(v_ok_persist.passed, v_ok_persist.issues)

        # 5. Stateless UI (never writes localStorage) -> zero false-positive persistence failures!
        v_stateless = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            expected_globals=globals_contract,
            runner=make_scenario_runner("stateless_no_storage"),
        )
        self.assertTrue(v_stateless.passed, v_stateless.issues)

    @unittest.skipUnless(shutil.which("node") is not None, "Node.js required for GENERIC_BROWSER_SCRIPT geometry test")
    def test_generic_browser_script_flags_collapsed_interactive_hit_targets_in_main(self) -> None:
        node_exe = shutil.which("node")
        assert node_exe is not None

        geometry_harness_js = r"""
const Module = require("node:module");
const scenario = process.env.HIVO_GEOM_SCENARIO;

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "/opt/hivo-browser/node_modules/playwright-core") {
    return {
      chromium: {
        async launch() {
          return {
            async newContext() {
              return {
                async addInitScript() {},
                async route() {},
                async close() {},
                async newPage() {
                  return {
                    on() {},
                    async goto() {
                      return { status: () => 200 };
                    },
                    async evaluate(fn, arg) {
                      const fnSrc = String(fn);
                      if (fnSrc.includes("requestAnimationFrame")) return undefined;
                      if (fnSrc.includes("getElementById")) return [];
                      const mainEl = { tagName: "MAIN", nodeType: 1 };
                      const mkCtrl = (tag, id, w, h, insideMain, topPx = 20) => ({
                        tagName: tag,
                        id,
                        type: tag === "INPUT" ? "text" : "",
                        className: "",
                        hidden: false,
                        nodeType: 1,
                        parentElement: null,
                        contains: () => false,
                        closest: (sel) => (sel === "main" && insideMain ? mainEl : null),
                        checkVisibility: () => true,
                        getBoundingClientRect: () => ({
                          width: w,
                          height: h,
                          left: 12,
                          right: 12 + w,
                          top: topPx,
                          bottom: topPx + h,
                        }),
                      });
                      const controls =
                        scenario === "collapsed_in_main"
                          ? [mkCtrl("BUTTON", "add-btn", 48.2, 12.4, true, 20)]
                          : [
                              mkCtrl("BUTTON", "header-chip", 48, 12, false, 12),
                              mkCtrl("INPUT", "tx-title", 185, 21.5, true, 48),
                              mkCtrl("INPUT", "card-title", 180, 34, true, 96),
                            ];
                      globalThis.window = {
                        getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
                      };
                      globalThis.document = {
                        documentElement: { scrollWidth: 320 },
                        body: {},
                        querySelectorAll: () => controls,
                      };
                      return fn(arg);
                    },
                  };
                },
              };
            },
            async close() {},
          };
        },
      },
    };
  }
  return origLoad.apply(this, arguments);
};

eval(process.env.HIVO_BROWSER_SCRIPT);
"""

        def make_geom_runner(scenario_name: str):
            def _run(_cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
                import os

                env = dict(os.environ)
                env["HIVO_GEOM_SCENARIO"] = scenario_name
                env["HIVO_BROWSER_SCRIPT"] = GENERIC_BROWSER_SCRIPT
                completed = subprocess.run(
                    [node_exe, "-e", geometry_harness_js],
                    input=stdin_bytes,
                    env=env,
                    capture_output=True,
                    timeout=timeout_sec,
                    check=False,
                )
                return completed.returncode, completed.stdout, completed.stderr

            return _run

        v_collapsed = verify_browser_app(
            _SAMPLE_FILES,
            runner=make_geom_runner("collapsed_in_main"),
        )
        self.assertFalse(v_collapsed.passed)
        self.assertEqual(v_collapsed.target_file, "styles.css")
        self.assertEqual(
            v_collapsed.issues,
            (
                "[desktop (1280x800)] Interactive control <button#add-btn> in styles.css has collapsed size (48x12px < 16x16px); add padding and border in styles.css.",
                "[mobile (390x844)] Interactive control <button#add-btn> in styles.css has collapsed size (48x12px < 16x16px); add padding and border in styles.css.",
            ),
        )

        v_valid = verify_browser_app(
            _SAMPLE_FILES,
            runner=make_geom_runner("valid_sizes"),
        )
        self.assertTrue(v_valid.passed, v_valid.issues)

    @unittest.skipUnless(shutil.which("node") is not None, "Node.js required for GENERIC_BROWSER_SCRIPT smoke probe test")
    def test_generic_browser_script_catches_destructive_select_filter_and_dynamic_button_pageerror(self) -> None:
        node_exe = shutil.which("node")
        assert node_exe is not None

        probe_harness_js = r"""
const Module = require("node:module");
const scenario = process.env.HIVO_PROBE_SCENARIO;

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "/opt/hivo-browser/node_modules/playwright-core") {
    return {
      chromium: {
        async launch() {
          return {
            async newContext() {
              const store = {};
              let cards = [];
              let activeFilter = "all";

              function hydrateFromStorage() {
                cards = store.kanban_cards ? JSON.parse(store.kanban_cards) : [];
                activeFilter = "all";
              }

              function visibleCards() {
                return activeFilter === "all"
                  ? cards
                  : cards.filter((c) => c.col === activeFilter);
              }

              function currentMainText() {
                const shown = visibleCards();
                return shown.length > 0
                  ? shown.map((c) => `${c.title} [${c.col}]`).join(" | ")
                  : "Empty board";
              }

              return {
                async addInitScript() {},
                async route() {},
                async close() {},
                async newPage() {
                  const listeners = {};
                  function emitEvent(name, arg) {
                    for (const fn of listeners[name] || []) fn(arg);
                  }

                  function buildMainButtons() {
                    const btns = [
                      {
                        tagName: "BUTTON",
                        id: "add-btn",
                        disabled: false,
                        hidden: false,
                        textContent: "Add Card",
                        getAttribute: (k) => (k === "id" ? "add-btn" : null),
                        checkVisibility: () => true,
                        getBoundingClientRect: () => ({ width: 88, height: 32 }),
                      },
                    ];
                    if (visibleCards().length > 0) {
                      btns.push({
                        tagName: "BUTTON",
                        id: "",
                        disabled: false,
                        hidden: false,
                        textContent: scenario === "delete_only_button" ? "Remove" : "Delete",
                        getAttribute: () => null,
                        checkVisibility: () => true,
                        getBoundingClientRect: () => ({ width: 64, height: 28 }),
                      });
                      if (scenario !== "delete_only_button") {
                        btns.push({
                          tagName: "BUTTON",
                          id: "",
                          disabled: false,
                          hidden: false,
                          textContent: "Doing",
                          getAttribute: () => null,
                          checkVisibility: () => true,
                          getBoundingClientRect: () => ({ width: 64, height: 28 }),
                        });
                      }
                    }
                    return btns;
                  }

                  async function clickMainButtonAtIndex(idx) {
                    const btns = buildMainButtons();
                    const target = btns[idx];
                    if (!target) return;
                    if (target.id === "add-btn") {
                      cards = [...cards, { title: "Sample Item", col: "todo" }];
                      store.kanban_cards = JSON.stringify(cards);
                      return;
                    }
                    if (/delete|remove|clear|reset/i.test(target.textContent)) {
                      cards = [];
                      store.kanban_cards = JSON.stringify(cards);
                      return;
                    }
                    if (target.textContent === "Doing") {
                      if (scenario === "crashing_dynamic_button") {
                        const err = new Error("Cannot access 'boardState' before initialization");
                        err.name = "ReferenceError";
                        err.stack =
                          "ReferenceError: Cannot access 'boardState' before initialization\n" +
                          "    at HTMLButtonElement.<anonymous> (https://hivo-local.test/app.js:42:9)";
                        emitEvent("pageerror", err);
                      } else {
                        cards = cards.map((c) => ({ ...c, col: "doing" }));
                        store.kanban_cards = JSON.stringify(cards);
                      }
                    }
                  }

                  async function applyFilterSelect(sel, val) {
                    if (sel !== "#column-filter") return;
                    activeFilter = val;
                    if (scenario === "destructive_filter") {
                      if (val !== "all") {
                        cards = cards.filter((c) => c.col === val);
                      }
                      store.kanban_cards = JSON.stringify(cards);
                    }
                  }

                  return {
                    on(ev, cb) {
                      (listeners[ev] ||= []).push(cb);
                    },
                    async goto() {
                      hydrateFromStorage();
                      return { status: () => 200 };
                    },
                    async reload() {
                      hydrateFromStorage();
                    },
                    async selectOption(sel, val) {
                      await applyFilterSelect(sel, val);
                    },
                    locator(sel) {
                      return {
                        first() {
                          return {
                            async fill() {},
                            async selectOption(val) {
                              await applyFilterSelect(sel, val);
                            },
                            async check() {},
                            async uncheck() {},
                            async click() {
                              if (sel === "#add-btn") {
                                await clickMainButtonAtIndex(0);
                              } else if (sel === "main button") {
                                await clickMainButtonAtIndex(0);
                              }
                            },
                          };
                        },
                        nth(idx) {
                          return {
                            async click() {
                              if (sel === "main button") {
                                await clickMainButtonAtIndex(idx);
                              }
                            },
                            async selectOption(val) {
                              await applyFilterSelect("#column-filter", val);
                            },
                          };
                        },
                      };
                    },
                    async evaluate(fn, arg) {
                      const fnSrc = String(fn);
                      if (fnSrc.includes("requestAnimationFrame")) return undefined;
                      if (fnSrc.includes("getElementById")) return [];
                      if (fnSrc.includes("scrollWidth")) return [];
                      const filterSelect = {
                        tagName: "SELECT",
                        id: "column-filter",
                        disabled: false,
                        hidden: false,
                        options: [
                          { value: "all", disabled: false },
                          { value: "todo", disabled: false },
                          { value: "done", disabled: false },
                        ],
                        checkVisibility: () => true,
                        getBoundingClientRect: () => ({ width: 140, height: 30 }),
                      };
                      const mainText = currentMainText();
                      const shownCount = visibleCards().length;
                      const mainNode = {
                        innerText: mainText,
                        textContent: mainText,
                        querySelectorAll(q) {
                          if (q === "select") return [filterSelect];
                          if (q === "button") return buildMainButtons();
                          return new Array(shownCount).fill({});
                        },
                      };
                      globalThis.window = {
                        localStorage: store,
                        getComputedStyle: () => ({
                          display: "block",
                          visibility: "visible",
                          opacity: "1",
                        }),
                      };
                      globalThis.document = {
                        documentElement: { scrollWidth: 320 },
                        body: mainNode,
                        querySelector: (q) => (q === "main" ? mainNode : null),
                        querySelectorAll: () => [],
                      };
                      return fn(arg);
                    },
                  };
                },
              };
            },
            async close() {},
          };
        },
      },
    };
  }
  return origLoad.apply(this, arguments);
};

eval(process.env.HIVO_BROWSER_SCRIPT);
"""

        def make_probe_runner(scenario_name: str):
            def _run(_cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
                import os

                env = dict(os.environ)
                env["HIVO_PROBE_SCENARIO"] = scenario_name
                env["HIVO_BROWSER_SCRIPT"] = GENERIC_BROWSER_SCRIPT
                completed = subprocess.run(
                    [node_exe, "-e", probe_harness_js],
                    input=stdin_bytes,
                    env=env,
                    capture_output=True,
                    timeout=timeout_sec,
                    check=False,
                )
                return completed.returncode, completed.stdout, completed.stderr

            return _run

        smoke = (
            UISmokeAction("fill", "#card-title", "Sample Item"),
            UISmokeAction("click", "#add-btn", ""),
            UISmokeAction("reload", "", ""),
        )

        # 1. Destructive <select#column-filter> overwrites state when selecting last non-'all' option ('done')
        v_destructive = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            runner=make_probe_runner("destructive_filter"),
        )
        self.assertFalse(v_destructive.passed)
        self.assertEqual(v_destructive.target_file, "app.js")
        self.assertIn(
            "Destructive filter bug in app.js: selecting a filter option on <select#column-filter> "
            "and returning to 'all' permanently erased items from state (keep the full master items/cards "
            "array separate from filtered rendering and never overwrite state/localStorage with filter results).",
            v_destructive.issues,
        )

        # 2. Non-destructive <select#column-filter> + working dynamic button ('Doing') -> PASS
        v_nondestructive = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            runner=make_probe_runner("nondestructive_filter"),
        )
        self.assertTrue(v_nondestructive.passed, v_nondestructive.issues)

        # 3. Dynamic button ('Doing') skips #add-btn and 'Delete', clicks 'Doing', and catches uncaught pageerror
        v_dyn_crash = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            runner=make_probe_runner("crashing_dynamic_button"),
        )
        self.assertFalse(v_dyn_crash.passed)
        self.assertEqual(v_dyn_crash.target_file, "app.js")
        self.assertIn(
            "ReferenceError: Cannot access 'boardState' before initialization [at app.js line 42]",
            v_dyn_crash.issues,
        )

        # 4. Delete/Remove-only un-ID'd button is skipped so items are not erased before reload
        v_delete_skipped = verify_browser_app(
            _SAMPLE_FILES,
            smoke_actions=smoke,
            runner=make_probe_runner("delete_only_button"),
        )
        self.assertTrue(v_delete_skipped.passed, v_delete_skipped.issues)


if __name__ == "__main__":
    unittest.main()
