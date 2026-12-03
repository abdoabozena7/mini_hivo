"""Offline unit, integration, and boundary tests for the 5-Layer Local Swarm Engine."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hivo.hybrid import (
    LocalSwarmResult,
    ModuleSpec,
    SwarmProjectSpec,
    run_local_swarm,
)
from hivo.hybrid.local_swarm import (
    _SwarmTelemetry,
    _format_failing_probe_context,
    _resolve_browser_repair_target,
    _resolve_integration_culprit,
)
from hivo.hybrid.swarm_types import LayerVerdict
from hivo.hybrid.sandbox_verifier import LocalSubprocessSandboxExecutor
from hivo.providers import ModelResponse, ProviderError, TokenUsage


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _resp(
    content: str,
    *,
    prompt_tokens: int = 100,
    completion_tokens: int = 50,
    latency_ms: float = 10.0,
) -> ModelResponse:
    return ModelResponse(
        content=content,
        finish_reason="stop",
        usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
        latency_ms=latency_ms,
        model="qwen3.5:2b",
        provider_type="ollama",
    )


def _code_reply(lang: str, source: str, *, prompt_tokens: int = 120, completion_tokens: int = 60) -> ModelResponse:
    body = source if source.endswith("\n") else f"{source}\n"
    return _resp(
        f"```{lang}\n{body}```",
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _browser_stdout(
    *,
    passed: bool,
    desktop_layout_ok: bool = True,
    mobile_layout_ok: bool = True,
    asset_errors: list[str] | None = None,
    runtime_errors: list[str] | None = None,
    layout_issues: list[str] | None = None,
    interaction_issues: list[str] | None = None,
) -> bytes:
    payload = {
        "passed": passed,
        "desktop_layout_ok": desktop_layout_ok,
        "mobile_layout_ok": mobile_layout_ok,
        "asset_errors": asset_errors or [],
        "runtime_errors": runtime_errors or [],
        "layout_issues": layout_issues or [],
        "interaction_issues": interaction_issues or [],
        "skipped_actions": [],
        "error": None,
    }
    return (json.dumps(payload) + "\n").encode("utf-8")


class _ScriptedSwarmClient:
    """Deterministic offline ModelClient recording every subagent message and call option."""

    def __init__(self, *steps: ModelResponse | BaseException) -> None:
        self._steps = list(steps)
        self.calls: list[tuple[list[dict[str, str]], dict]] = []

    @property
    def remaining_steps(self) -> int:
        return len(self._steps)

    def chat(self, messages, **kwargs) -> ModelResponse:
        self.calls.append((list(messages), dict(kwargs)))
        if not self._steps:
            raise AssertionError(
                f"Unexpected extra LLM call #{len(self.calls)}: {messages[0]['content'][:80]!r}"
            )
        nxt = self._steps.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class HybridLocalSwarmTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory(prefix=".local-swarm-fixture-", dir=_REPO_ROOT)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.sandbox = LocalSubprocessSandboxExecutor(
            timeout_sec=8.0,
            python_executable=sys.executable,
        )

    def test_three_module_python_dag_catches_layer2_and_layer4_and_persists_atomically(self) -> None:
        # Deliberately pass modules in reverse order to verify topological sorting.
        spec = SwarmProjectSpec(
            project_id="invoice_ledger",
            prompt=(
                "Build a 3-module integer-cents invoice ledger:\n"
                "1. money.py: validate_cents(amount: int) -> int rejecting bool and negative ints with "
                "ValueError; add_cents(a: int, b: int) -> int.\n"
                "2. ledger.py: compute_total(items: list[int], discount_cents: int = 0) -> int validating "
                "all amounts and raising ValueError if discount_cents > subtotal.\n"
                "3. cli.py: CLI taking integer cents args, printing total to stdout, or writing usage to "
                "stderr and exiting 2 on zero arguments."
            ),
            modules=(
                ModuleSpec(
                    path="cli.py",
                    responsibility="CLI entrypoint parsing integer cent arguments and printing total.",
                    deps=("ledger.py",),
                    is_cli=True,
                ),
                ModuleSpec(
                    path="ledger.py",
                    responsibility="Invoice subtotal and discount computation over money primitives.",
                    deps=("money.py",),
                    is_cli=False,
                ),
                ModuleSpec(
                    path="money.py",
                    responsibility="Validated non-negative integer cent arithmetic.",
                    deps=(),
                    is_cli=False,
                ),
            ),
            browser_entry=None,
        )

        money_buggy = (
            "def validate_cents(amount: int) -> int:\n"
            "    if not isinstance(amount, int) or amount < 0:\n"
            "        raise ValueError('amount must be a non-negative int')\n"
            "    return amount\n\n"
            "def add_cents(a: int, b: int) -> int:\n"
            "    return validate_cents(a) + validate_cents(b)\n"
        )
        money_probe = (
            "import money\n"
            "assert money.add_cents(120, 80) == 200\n"
            "try:\n"
            "    money.validate_cents(True)\n"
            "    raise AssertionError('bool True must raise ValueError')\n"
            "except ValueError:\n"
            "    pass\n"
        )
        money_repaired = (
            "def validate_cents(amount: int) -> int:\n"
            "    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:\n"
            "        raise ValueError('amount must be a non-negative int')\n"
            "    return amount\n\n"
            "def add_cents(a: int, b: int) -> int:\n"
            "    return validate_cents(a) + validate_cents(b)\n"
        )

        # Layer 2 bug: calls add_cents with 3 arguments instead of 2.
        ledger_buggy_l2 = (
            "from money import add_cents, validate_cents\n\n"
            "def compute_total(items: list[int], discount_cents: int = 0) -> int:\n"
            "    validate_cents(discount_cents)\n"
            "    subtotal = 0\n"
            "    for item in items:\n"
            "        subtotal = add_cents(subtotal, validate_cents(item), 0)\n"
            "    if discount_cents > subtotal:\n"
            "        raise ValueError('discount exceeds subtotal')\n"
            "    return subtotal - discount_cents\n"
        )
        ledger_repaired = (
            "from money import add_cents, validate_cents\n\n"
            "def compute_total(items: list[int], discount_cents: int = 0) -> int:\n"
            "    validate_cents(discount_cents)\n"
            "    subtotal = 0\n"
            "    for item in items:\n"
            "        subtotal = add_cents(subtotal, validate_cents(item))\n"
            "    if discount_cents > subtotal:\n"
            "        raise ValueError('discount exceeds subtotal')\n"
            "    return subtotal - discount_cents\n"
        )
        ledger_probe = (
            "import ledger\n"
            "assert ledger.compute_total([150, 250], 50) == 350\n"
            "try:\n"
            "    ledger.compute_total([100], 200)\n"
            "    raise AssertionError('excess discount must fail')\n"
            "except ValueError:\n"
            "    pass\n"
        )

        cli_source = (
            "import sys\n"
            "from ledger import compute_total\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    args = sys.argv[1:] if argv is None else argv\n"
            "    if not args:\n"
            "        sys.stderr.write('Usage: cli.py <cents>...\\n')\n"
            "        return 2\n"
            "    try:\n"
            "        values = [int(tok) for tok in args]\n"
            "        total = compute_total(values)\n"
            "    except ValueError as exc:\n"
            "        sys.stderr.write(f'Error: {exc}\\n')\n"
            "        return 1\n"
            "    sys.stdout.write(f'{total}\\n')\n"
            "    return 0\n\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n"
        )
        cli_probe = (
            "import subprocess, sys\n"
            "res = subprocess.run([sys.executable, 'cli.py', '150', '250'], capture_output=True, text=True)\n"
            "assert res.returncode == 0 and res.stdout.strip() == '400'\n"
        )

        client = _ScriptedSwarmClient(
            # 1) money.py: checklist -> buggy draft -> falsifier probe -> arbitrator confirms bug -> repair -> falsifier re-probe passes
            _resp("- Export validate_cents(amount) and add_cents(a, b)\n- Reject bool and negative ints"),
            _code_reply("python", money_buggy),
            _code_reply("python", money_probe),
            _resp("CANDIDATE_BUG: validate_cents accepts bool True because bool is a subclass of int."),
            _code_reply("python", money_repaired),
            _code_reply("python", money_probe),
            # 2) ledger.py: checklist -> Layer 2 arity-bug draft (caught at 0 LLM cost!) -> repair -> falsifier probe passes
            _resp("- Export compute_total(items, discount_cents=0)\n- Reject discount > subtotal"),
            _code_reply("python", ledger_buggy_l2),
            _code_reply("python", ledger_repaired),
            _code_reply("python", ledger_probe),
            # 3) cli.py: checklist -> clean draft -> falsifier probe passes
            _resp("- CLI entrypoint reading cents args; exit 2 with stderr message on missing args"),
            _code_reply("python", cli_source),
            _code_reply("python", cli_probe),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertIsNone(result.failed_module)
        self.assertIsNone(result.error)

        self.assertEqual(
            dict(result.role_calls),
            {
                "topology_planner": 0,
                "interface_architect": 0,
                "spec_checklist": 3,
                "leaf_builder": 3,
                "adversarial_falsifier": 4,
                "function_falsifier": 0,
                "integration_verifier": 0,
                "failure_arbitrator": 1,
                "browser_interaction_author": 0,
                "root_cause_diagnostician": 0,
                "diagnostic_repair": 2,
            },
        )
        self.assertEqual(
            dict(result.layer_catches),
            {
                "layer1_syntax": 0,
                "layer2_linker": 1,
                "layer3_sandbox": 0,
                "layer4_falsifier": 1,
                "layer4_5_integration": 0,
                "layer5_browser": 0,
            },
        )
        self.assertEqual(len(result.metrics), 13)
        self.assertEqual(result.total_prompt_tokens, sum(m.prompt_tokens for m in result.metrics))
        self.assertEqual(result.total_completion_tokens, sum(m.completion_tokens for m in result.metrics))
        self.assertGreater(result.elapsed_ms, 0.0)

        # Verify transitive upstream visibility: cli.py (call index 11, 0-based) saw BOTH ledger.py and money.py!
        cli_draft_user_prompt = client.calls[11][0][1]["content"]
        self.assertIn("[money.py] (python)", cli_draft_user_prompt)
        self.assertIn("[ledger.py] (python)", cli_draft_user_prompt)
        self.assertIn("Upstream file `ledger.py` (READ-ONLY):", cli_draft_user_prompt)
        self.assertIn("Upstream file `money.py` (READ-ONLY):", cli_draft_user_prompt)

        # Verify atomic persistence, exact SHA-256 digests, and real functional CLI execution.
        expected_sources = {
            "money.py": money_repaired.encode("utf-8"),
            "ledger.py": ledger_repaired.encode("utf-8"),
            "cli.py": cli_source.encode("utf-8"),
        }
        self.assertEqual(set(result.artifact_sha256), set(expected_sources))
        for rel_path, expected_bytes in expected_sources.items():
            disk_bytes = (self.root / rel_path).read_bytes()
            self.assertEqual(disk_bytes, expected_bytes)
            self.assertEqual(
                result.artifact_sha256[rel_path],
                hashlib.sha256(expected_bytes).hexdigest(),
            )

        proc = subprocess.run(
            [sys.executable, str(self.root / "cli.py"), "150", "250"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "400")

    def test_hallucinated_falsifier_invalid_test_does_not_reject_valid_candidate(self) -> None:
        spec = SwarmProjectSpec(
            project_id="slugger",
            prompt="Implement slug.py with slugify(text: str) -> str returning lowercase hyphenated ASCII words.",
            modules=(
                ModuleSpec(
                    path="slug.py",
                    responsibility="Convert text into lowercase hyphen-separated slug.",
                ),
            ),
        )
        valid_slug_source = (
            "import re\n\n"
            "def slugify(text: str) -> str:\n"
            "    if not isinstance(text, str):\n"
            "        raise TypeError('text must be str')\n"
            "    tokens = re.findall(r'[a-z0-9]+', text.lower())\n"
            "    return '-'.join(tokens)\n"
        )
        hallucinated_probe = (
            "import slug\n"
            "# Contradicts spec by asserting UPPERCASE_UNDERSCORE instead of lowercase-hyphen\n"
            "assert slug.slugify('Hello World') == 'HELLO_WORLD'\n"
        )

        client = _ScriptedSwarmClient(
            _resp("- Export slugify(text: str) -> str returning lowercase hyphen-separated tokens"),
            _code_reply("python", valid_slug_source),
            _code_reply("python", hallucinated_probe),
            _resp(
                "INVALID_TEST: Probe demands 'HELLO_WORLD', contradicting the lowercase hyphenated specification."
            ),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual(result.layer_catches["layer4_falsifier"], 0)
        self.assertEqual(result.role_calls["adversarial_falsifier"], 1)
        self.assertEqual(result.role_calls["failure_arbitrator"], 1)
        self.assertEqual(result.role_calls["diagnostic_repair"], 0)
        self.assertEqual((self.root / "slug.py").read_text(encoding="utf-8"), valid_slug_source)

    def test_browser_app_layer5_catches_css_desktop_overflow_and_repairs_styles_css(self) -> None:
        spec = SwarmProjectSpec(
            project_id="task_board",
            prompt=(
                "Build a responsive task board web app with index.html (#task-input, #add-btn, #task-list), "
                "styles.css, and app.js."
            ),
            modules=(
                ModuleSpec(
                    path="index.html",
                    responsibility="Semantic HTML shell with #task-input, #add-btn, and #task-list inside <main>.",
                    deps=(),
                ),
                ModuleSpec(
                    path="styles.css",
                    responsibility="Responsive layout rules for desktop and mobile viewports.",
                    deps=("index.html",),
                ),
                ModuleSpec(
                    path="app.js",
                    responsibility="DOM event handlers adding items from #task-input to #task-list.",
                    deps=("index.html",),
                ),
            ),
            browser_entry="index.html",
        )

        html_source = (
            "<!DOCTYPE html>\n"
            "<html lang=\"en\">\n"
            "<head>\n"
            "  <meta charset=\"utf-8\">\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            "  <title>Task Board</title>\n"
            "  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            "  <script src=\"app.js\" defer></script>\n"
            "</head>\n"
            "<body>\n"
            "  <main>\n"
            "    <h1>Task Board</h1>\n"
            "    <label for=\"task-input\">New Task</label>\n"
            "    <input id=\"task-input\" type=\"text\">\n"
            "    <button id=\"add-btn\" type=\"button\">Add</button>\n"
            "    <ul id=\"task-list\"></ul>\n"
            "  </main>\n"
            "</body>\n"
            "</html>\n"
        )
        overflow_css = (
            "* { box-sizing: border-box; }\n"
            "main { width: 1600px; padding: 16px; }\n"
            "#task-input, #add-btn { min-height: 36px; }\n"
        )
        repaired_css = (
            "* { box-sizing: border-box; }\n"
            "main { max-width: 720px; width: 100%; margin: 0 auto; padding: 16px; }\n"
            "#task-input, #add-btn { min-height: 36px; max-width: 100%; }\n"
        )
        app_js = (
            "const inputEl = document.getElementById('task-input');\n"
            "const addBtn = document.getElementById('add-btn');\n"
            "const listEl = document.getElementById('task-list');\n"
            "addBtn.addEventListener('click', () => {\n"
            "  const text = inputEl.value.trim();\n"
            "  if (!text) return;\n"
            "  const li = document.createElement('li');\n"
            "  li.textContent = text;\n"
            "  listEl.appendChild(li);\n"
            "  inputEl.value = '';\n"
            "});\n"
        )
        smoke_json = json.dumps(
            {
                "actions": [
                    {"action": "fill", "selector": "#task-input", "value": "Ship v2"},
                    {"action": "click", "selector": "#add-btn", "value": ""},
                ]
            }
        )

        browser_payloads: list[dict] = []

        def fake_browser_runner(cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
            payload = json.loads(stdin_bytes.decode("utf-8"))
            browser_payloads.append(payload)
            css_text = base64.b64decode(payload["files"]["styles.css"]).decode("utf-8")
            if "width: 1600px" in css_text:
                return (
                    0,
                    _browser_stdout(
                        passed=False,
                        desktop_layout_ok=False,
                        mobile_layout_ok=False,
                        layout_issues=[
                            "desktop (1280x800): horizontal overflow (scrollWidth=1600 > 1282)",
                            "mobile (390x844): horizontal overflow (scrollWidth=1600 > 392)",
                        ],
                    ),
                    b"",
                )
            return (0, _browser_stdout(passed=True), b"")

        client = _ScriptedSwarmClient(
            # index.html
            _resp("- Semantic <main>, viewport meta, #task-input, #add-btn, #task-list"),
            _code_reply("html", html_source),
            # styles.css (initially overflows desktop/mobile!)
            _resp("- Responsive layout with box-sizing: border-box"),
            _code_reply("css", overflow_css),
            # app.js
            _resp("- Bind #add-btn click to append #task-input value into #task-list"),
            _code_reply("javascript", app_js),
            # Layer 5 BrowserInteractionAuthor
            _resp(smoke_json),
            # Layer 5 DiagnosticRepairAgent targeting styles.css
            _code_reply("css", repaired_css),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            sandbox_executor=self.sandbox,
            browser_runner=fake_browser_runner,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual(len(browser_payloads), 2)
        self.assertEqual(
            browser_payloads[0]["actions"],
            [
                {"action": "fill", "selector": "#task-input", "value": "Ship v2"},
                {"action": "click", "selector": "#add-btn", "value": ""},
            ],
        )
        # Falsifier must NOT be counted as called when skipped on HTML, CSS, and DOM JS!
        self.assertEqual(result.role_calls["adversarial_falsifier"], 0)
        self.assertEqual(result.role_calls["browser_interaction_author"], 1)
        self.assertEqual(result.role_calls["diagnostic_repair"], 1)
        self.assertEqual(result.layer_catches["layer5_browser"], 1)
        self.assertEqual((self.root / "styles.css").read_text(encoding="utf-8"), repaired_css)
        self.assertEqual((self.root / "index.html").read_text(encoding="utf-8"), html_source)
        self.assertEqual((self.root / "app.js").read_text(encoding="utf-8"), app_js)

    def test_whole_project_crosscheck_repairs_missing_script_ref_in_html(self) -> None:
        spec = SwarmProjectSpec(
            project_id="mini_ui",
            prompt="Build index.html and app.js.",
            modules=(
                ModuleSpec(path="index.html", responsibility="HTML shell loading app.js."),
                ModuleSpec(path="app.js", responsibility="Controller script.", deps=("index.html",)),
            ),
            browser_entry="index.html",
        )
        html_wrong_script = (
            "<!DOCTYPE html>\n"
            "<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
            "<script src=\"missing.js\" defer></script></head>"
            "<body><main><h1>Mini UI</h1><button id=\"go-btn\">Go</button></main></body></html>\n"
        )
        html_fixed_script = html_wrong_script.replace("missing.js", "app.js")
        app_js = "document.getElementById('go-btn').addEventListener('click', () => {});\n"

        client = _ScriptedSwarmClient(
            _resp("- Load app.js with defer"),
            _code_reply("html", html_wrong_script),
            _resp("- Attach click handler to #go-btn"),
            _code_reply("javascript", app_js),
            # Whole-project cross-check catches missing.js in index.html and repairs index.html!
            _code_reply("html", html_fixed_script),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_browser_layer=False,
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.layer_catches["layer2_linker"], 1)
        self.assertEqual(result.role_calls["diagnostic_repair"], 1)
        self.assertIn('src="app.js"', (self.root / "index.html").read_text(encoding="utf-8"))

    def test_unrecoverable_leaf_failure_writes_zero_files_to_workspace(self) -> None:
        spec = SwarmProjectSpec(
            project_id="two_mod_fail",
            prompt="Build good.py and broken.py.",
            modules=(
                ModuleSpec(path="good.py", responsibility="Working upstream helper."),
                ModuleSpec(path="broken.py", responsibility="Downstream module.", deps=("good.py",)),
            ),
        )
        good_py = "def ok() -> int:\n    return 42\n"
        # Layer 3 side-effect failure: prints to stdout on import!
        impure_py = "import good\nprint('unexpected import side effect')\ndef run() -> int:\n    return good.ok()\n"

        client = _ScriptedSwarmClient(
            # good.py succeeds and is staged in memory
            _resp("- Export ok() -> int"),
            _code_reply("python", good_py),
            # broken.py: checklist -> prose-only non-fenced draft (Layer 1) -> repair 1 has top-level print (Layer 3) -> exhausted!
            _resp("- Export run() -> int with pure import"),
            _resp("Here is my prose thoughts without any fenced code block."),
            _code_reply("python", impure_py),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            max_repairs_per_module=1,
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.stop_reason, "leaf_verification_failed")
        self.assertEqual(result.failed_module, "broken.py")
        self.assertEqual(result.artifact_sha256, {})
        self.assertEqual(result.layer_catches["layer1_syntax"], 1)
        self.assertEqual(result.layer_catches["layer3_sandbox"], 1)
        # Crucial invariant: ZERO files (not even good.py!) written to workspace_root!
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unrecoverable_browser_failure_writes_zero_files_to_workspace(self) -> None:
        spec = SwarmProjectSpec(
            project_id="bad_ui",
            prompt="Build index.html and app.js.",
            modules=(
                ModuleSpec(path="index.html", responsibility="HTML shell."),
                ModuleSpec(path="app.js", responsibility="App logic.", deps=("index.html",)),
            ),
            browser_entry="index.html",
        )
        html_src = (
            "<!DOCTYPE html><html><head>"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
            "<script src=\"app.js\" defer></script></head>"
            "<body><main><h1>App</h1><button id=\"btn\">Run</button></main></body></html>\n"
        )
        crash_js = "document.getElementById('btn').addEventListener('click', () => { throw new Error('boom'); });\n"

        def failing_browser_runner(cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
            return (
                0,
                _browser_stdout(
                    passed=False,
                    interaction_issues=["action[0] (click '#btn') triggered runtime error: Error: boom"],
                ),
                b"",
            )

        client = _ScriptedSwarmClient(
            _resp("- HTML with #btn"),
            _code_reply("html", html_src),
            _resp("- Click handler"),
            _code_reply("javascript", crash_js),
            _resp(json.dumps({"actions": [{"action": "click", "selector": "#btn", "value": ""}]})),
            _code_reply("javascript", crash_js),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            max_browser_repair_rounds=1,
            sandbox_executor=self.sandbox,
            browser_runner=failing_browser_runner,
            client=client,
        )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.stop_reason, "browser_verification_failed")
        self.assertEqual(result.failed_module, "app.js")
        self.assertEqual(result.layer_catches["layer5_browser"], 2)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_raw_string_prompt_invokes_topology_planner_and_synthesizes_project(self) -> None:
        topo_json = json.dumps(
            {
                "browser_entry": None,
                "modules": [
                    {
                        "path": "math_util.py",
                        "responsibility": "Provide clamp(val, lo, hi).",
                        "deps": [],
                        "is_cli": False,
                    }
                ],
            }
        )
        clamp_src = (
            "def clamp(val: int, lo: int, hi: int) -> int:\n"
            "    if lo > hi:\n"
            "        raise ValueError('lo > hi')\n"
            "    return max(lo, min(hi, val))\n"
        )
        client = _ScriptedSwarmClient(
            _resp(topo_json),
            _resp("- Export clamp(val, lo, hi) raising ValueError when lo > hi"),
            _code_reply("python", clamp_src),
        )

        result = run_local_swarm(
            self.root,
            "Create math_util.py with clamp(val, lo, hi).",
            model="qwen3.5:2b",
            target_files=["math_util.py"],
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual(result.role_calls["topology_planner"], 1)
        self.assertTrue((self.root / "math_util.py").is_file())

    def test_raw_string_prompt_topology_planner_failure_returns_topology_failed(self) -> None:
        client = _ScriptedSwarmClient(
            _resp("not valid json"),
            _resp("still not valid json"),
        )
        result = run_local_swarm(
            self.root,
            "Build a multi-file tool without target_files fallback.",
            model="qwen3.5:2b",
            sandbox_executor=self.sandbox,
            client=client,
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.stop_reason, "topology_failed")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_security_gates_raise_value_error_before_contacting_client(self) -> None:
        spec = SwarmProjectSpec(
            project_id="sec",
            prompt="Build a.py",
            modules=(ModuleSpec(path="a.py", responsibility="noop"),),
        )
        client = _ScriptedSwarmClient()

        for bad_url in (
            "https://api.openai.com/v1",
            "http://localhost:11434",
            "http://192.168.1.10:11434",
            "http://127.0.0.1",
            "http://127.0.0.1:11434/v1",
        ):
            with self.subTest(base_url=bad_url):
                with self.assertRaises(ValueError):
                    run_local_swarm(self.root, spec, model="qwen3.5:2b", base_url=bad_url, client=client)

        for bad_model in ("qwen3.5:cloud", "deepseek-cloud", "", "qwen 3.5:2b"):
            with self.subTest(model=bad_model):
                with self.assertRaises(ValueError):
                    run_local_swarm(self.root, spec, model=bad_model, client=client)

        self.assertEqual(len(client.calls), 0)

    def test_cyclic_topology_invalid_config_output_conflict_and_deadline(self) -> None:
        client = _ScriptedSwarmClient()

        # 1) Cyclic SwarmProjectSpec -> topology_failed
        cyclic_spec = SwarmProjectSpec(
            project_id="cycle",
            prompt="Cycle test",
            modules=(
                ModuleSpec(path="a.py", responsibility="A", deps=("b.py",)),
                ModuleSpec(path="b.py", responsibility="B", deps=("a.py",)),
            ),
        )
        res_cycle = run_local_swarm(self.root, cyclic_spec, model="qwen3.5:2b", client=client)
        self.assertEqual(res_cycle.status, "failed")
        self.assertEqual(res_cycle.stop_reason, "topology_failed")

        # 2) Invalid browser_entry -> topology_failed
        bad_browser_spec = SwarmProjectSpec(
            project_id="bad_entry",
            prompt="Browser entry mismatch",
            modules=(ModuleSpec(path="app.js", responsibility="JS only"),),
            browser_entry="index.html",
        )
        res_entry = run_local_swarm(self.root, bad_browser_spec, model="qwen3.5:2b", client=client)
        self.assertEqual(res_entry.status, "failed")
        self.assertEqual(res_entry.stop_reason, "topology_failed")

        # 3) Bad budgets / traversal / secret path -> invalid_configuration
        valid_spec = SwarmProjectSpec(
            project_id="ok",
            prompt="Build mod.py",
            modules=(ModuleSpec(path="mod.py", responsibility="Helper"),),
        )
        res_ctx = run_local_swarm(
            self.root, valid_spec, model="qwen3.5:2b", num_ctx=4096, max_tokens=4096, client=client
        )
        self.assertEqual(res_ctx.stop_reason, "invalid_configuration")

        traversal_spec = SwarmProjectSpec(
            project_id="trav",
            prompt="Escape",
            modules=(ModuleSpec(path="../outside.py", responsibility="Escape"),),
        )
        res_trav = run_local_swarm(self.root, traversal_spec, model="qwen3.5:2b", client=client)
        self.assertEqual(res_trav.stop_reason, "invalid_configuration")

        secret_spec = SwarmProjectSpec(
            project_id="sec_env",
            prompt="Env",
            modules=(ModuleSpec(path=".env", responsibility="Secrets"),),
        )
        res_sec = run_local_swarm(self.root, secret_spec, model="qwen3.5:2b", client=client)
        self.assertEqual(res_sec.stop_reason, "invalid_configuration")

        # 4) Existing file in workspace_root -> output_conflict without touching existing file
        existing = self.root / "mod.py"
        existing.write_bytes(b"ORIGINAL = True\n")
        res_conflict = run_local_swarm(self.root, valid_spec, model="qwen3.5:2b", client=client)
        self.assertEqual(res_conflict.status, "failed")
        self.assertEqual(res_conflict.stop_reason, "output_conflict")
        self.assertEqual(res_conflict.failed_module, "mod.py")
        self.assertEqual(existing.read_bytes(), b"ORIGINAL = True\n")
        existing.unlink()

        self.assertEqual(len(client.calls), 0)

        # 5) Deadline exceeded inside subagent call -> deadline_exceeded with zero files written
        timeout_client = _ScriptedSwarmClient(
            ProviderError("Sub-agent deadline exceeded.", deadline_exceeded=True)
        )
        res_deadline = run_local_swarm(
            self.root,
            valid_spec,
            model="qwen3.5:2b",
            sandbox_executor=self.sandbox,
            client=timeout_client,
        )
        self.assertEqual(res_deadline.status, "failed")
        self.assertEqual(res_deadline.stop_reason, "deadline_exceeded")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_default_client_factory_uses_non_thinking_ollama_worker(self) -> None:
        spec = SwarmProjectSpec(
            project_id="factory_check",
            prompt="Create one.py returning 1.",
            modules=(ModuleSpec(path="pkg/one.py", responsibility="Return 1."),),
        )
        default_mock_client = _ScriptedSwarmClient(
            _resp("- Export one() -> int"),
            _code_reply("python", "def one() -> int:\n    return 1\n"),
        )
        with patch("hivo.hybrid.local_swarm.create_client", return_value=default_mock_client) as default_factory:
            default_res = run_local_swarm(
                self.root,
                spec,
                model="qwen3.5:2b",
                base_url="http://127.0.0.1:11434",
                enable_falsifier=False,
                sandbox_executor=self.sandbox,
            )

        self.assertEqual(default_res.status, "verified")
        default_factory.assert_called_once()
        default_cfg = default_factory.call_args.args[0]
        self.assertEqual(default_cfg.num_ctx, 8192)
        self.assertEqual(default_cfg.max_tokens, 2048)
        self.assertFalse(default_cfg.think)
        (self.root / "pkg" / "one.py").unlink()

        mock_client = _ScriptedSwarmClient(
            _resp("- Export one() -> int"),
            _code_reply("python", "def one() -> int:\n    return 1\n"),
        )
        with patch("hivo.hybrid.local_swarm.create_client", return_value=mock_client) as mock_factory:
            result = run_local_swarm(
                self.root,
                spec,
                model="qwen3.5:2b",
                base_url="http://127.0.0.1:11434",
                num_ctx=4096,
                max_tokens=1536,
                enable_falsifier=False,
                sandbox_executor=self.sandbox,
            )

        self.assertEqual(result.status, "verified")
        mock_factory.assert_called_once()
        cfg = mock_factory.call_args.args[0]
        self.assertEqual(cfg.provider_type, "ollama")
        self.assertEqual(cfg.model, "qwen3.5:2b")
        self.assertEqual(cfg.num_ctx, 4096)
        self.assertEqual(cfg.max_tokens, 1536)
        self.assertFalse(cfg.think)
        self.assertTrue((self.root / "pkg" / "one.py").is_file())

    def test_layer5_repair_rechecks_whole_project_links_and_non_dom_runtime(self) -> None:
        spec = SwarmProjectSpec(
            project_id="quote_ui",
            prompt=(
                "Build a quote calculator web app with index.html (#qty-input, #calc-btn, #total-out), "
                "calc.js exporting globalThis.Calc.computeTotal(qty), and ui.js wiring #calc-btn."
            ),
            modules=(
                ModuleSpec(
                    path="index.html",
                    responsibility="Semantic HTML shell with #qty-input, #calc-btn, and #total-out.",
                    deps=(),
                ),
                ModuleSpec(
                    path="calc.js",
                    responsibility="Pure calculation helper exporting globalThis.Calc.computeTotal(qty).",
                    deps=("index.html",),
                ),
                ModuleSpec(
                    path="ui.js",
                    responsibility="DOM controller calling Calc.computeTotal on #calc-btn click.",
                    deps=("index.html", "calc.js"),
                ),
            ),
            browser_entry="index.html",
        )

        html_src = (
            "<!DOCTYPE html>\n"
            "<html lang=\"en\">\n"
            "<head>\n"
            "  <meta charset=\"utf-8\">\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            "  <title>Quote</title>\n"
            "  <script src=\"calc.js\" defer></script>\n"
            "  <script src=\"ui.js\" defer></script>\n"
            "</head>\n"
            "<body>\n"
            "  <main>\n"
            "    <h1>Quote Calculator</h1>\n"
            "    <label for=\"qty-input\">Qty</label>\n"
            "    <input id=\"qty-input\" type=\"number\">\n"
            "    <button id=\"calc-btn\" type=\"button\">Calculate</button>\n"
            "    <output id=\"total-out\"></output>\n"
            "  </main>\n"
            "</body>\n"
            "</html>\n"
        )
        # Initial calc.js passes Layers 1-3, but fails in Layer 5 browser smoke check.
        calc_initial = (
            "globalThis.Calc = {\n"
            "  computeTotal(qty) {\n"
            "    throw new Error('calc.js unimplemented');\n"
            "  }\n"
            "};\n"
        )
        # Repair 1 renames computeTotal -> sumTotal: valid in calc.js alone, but breaks ui.js link!
        calc_broken_downstream_link = (
            "globalThis.Calc = {\n"
            "  sumTotal(qty) {\n"
            "    return Number(qty) * 250;\n"
            "  }\n"
            "};\n"
        )
        # Repair 2 keeps computeTotal, but crashes on module load at top-level (caught by Layer 3 runtime)!
        calc_broken_runtime = (
            "throw new Error('top-level init crash');\n"
            "globalThis.Calc = {\n"
            "  computeTotal(qty) {\n"
            "    return Number(qty) * 250;\n"
            "  }\n"
            "};\n"
        )
        # Repair 3 fixes calc.js cleanly while preserving downstream link and runtime purity.
        calc_clean = (
            "globalThis.Calc = {\n"
            "  computeTotal(qty) {\n"
            "    return Number(qty) * 250;\n"
            "  }\n"
            "};\n"
        )
        ui_js = (
            "const qtyEl = document.getElementById('qty-input');\n"
            "const btnEl = document.getElementById('calc-btn');\n"
            "const outEl = document.getElementById('total-out');\n"
            "btnEl.addEventListener('click', () => {\n"
            "  outEl.textContent = String(globalThis.Calc.computeTotal(qtyEl.value));\n"
            "});\n"
        )
        smoke_json = json.dumps(
            {
                "actions": [
                    {"action": "fill", "selector": "#qty-input", "value": "3"},
                    {"action": "click", "selector": "#calc-btn", "value": ""},
                ]
            }
        )

        seen_calc_in_browser: list[str] = []

        def fake_browser_runner(cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
            payload = json.loads(stdin_bytes.decode("utf-8"))
            calc_text = base64.b64decode(payload["files"]["calc.js"]).decode("utf-8")
            seen_calc_in_browser.append(calc_text)
            if "calc.js unimplemented" in calc_text:
                return (
                    0,
                    _browser_stdout(
                        passed=False,
                        runtime_errors=["Uncaught Error: calc.js unimplemented at calc.js:3:11"],
                    ),
                    b"",
                )
            return (0, _browser_stdout(passed=True), b"")

        client = _ScriptedSwarmClient(
            # index.html
            _resp("- Semantic <main> with #qty-input, #calc-btn, #total-out"),
            _code_reply("html", html_src),
            # calc.js
            _resp("- Export globalThis.Calc.computeTotal(qty)"),
            _code_reply("javascript", calc_initial),
            # ui.js
            _resp("- Call globalThis.Calc.computeTotal on #calc-btn click"),
            _code_reply("javascript", ui_js),
            # Layer 5 smoke author
            _resp(smoke_json),
            # Layer 5 repair round 0 -> breaks ui.js link (rejected by whole-project Layer 2!)
            _code_reply("javascript", calc_broken_downstream_link),
            # Layer 5 repair round 1 -> top-level runtime crash (rejected by Layer 3 on non-DOM JS!)
            _code_reply("javascript", calc_broken_runtime),
            # Layer 5 repair round 2 -> clean fix accepted!
            _code_reply("javascript", calc_clean),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            max_browser_repair_rounds=3,
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            browser_runner=fake_browser_runner,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual(result.layer_catches["layer2_linker"], 1)
        self.assertEqual(result.layer_catches["layer3_sandbox"], 1)
        self.assertEqual(result.layer_catches["layer5_browser"], 3)
        self.assertEqual(result.role_calls["diagnostic_repair"], 3)
        # Neither broken repair ever entered staged_files sent to the browser!
        self.assertEqual(len(seen_calc_in_browser), 4)
        for snap in seen_calc_in_browser[:3]:
            self.assertEqual(snap, calc_initial)
        self.assertEqual(seen_calc_in_browser[3], calc_clean)
        self.assertEqual((self.root / "calc.js").read_text(encoding="utf-8"), calc_clean)

    def test_concurrent_output_conflict_rolls_back_and_result_mappings_are_immutable(self) -> None:
        spec = SwarmProjectSpec(
            project_id="race_check",
            prompt="Build first.py and second.py.",
            modules=(
                ModuleSpec(path="first.py", responsibility="First helper."),
                ModuleSpec(path="second.py", responsibility="Second helper.", deps=("first.py",)),
            ),
        )

        class _RacingClient(_ScriptedSwarmClient):
            def __init__(self, root: Path, *steps: ModelResponse) -> None:
                super().__init__(*steps)
                self._ws_root = root

            def chat(self, messages, **kwargs) -> ModelResponse:
                resp = super().chat(messages, **kwargs)
                # Simulate an external writer creating second.py mid-run before atomic installation.
                if len(self.calls) == 4:
                    (self._ws_root / "second.py").write_bytes(b"EXTERNAL_FILE = 1\n")
                return resp

        client = _RacingClient(
            self.root,
            _resp("- Export a()"),
            _code_reply("python", "def a() -> int:\n    return 1\n"),
            _resp("- Export b()"),
            _code_reply("python", "from first import a\ndef b() -> int:\n    return a() + 1\n"),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertIsInstance(result, LocalSwarmResult)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.stop_reason, "output_conflict")
        self.assertEqual(result.failed_module, "second.py")
        self.assertEqual(result.artifact_sha256, {})
        # first.py must NOT be written, and external second.py must remain untouched!
        self.assertFalse((self.root / "first.py").exists())
        self.assertEqual((self.root / "second.py").read_bytes(), b"EXTERNAL_FILE = 1\n")

        with self.assertRaises(TypeError):
            result.role_calls["leaf_builder"] = 99  # type: ignore[index]
        with self.assertRaises(TypeError):
            result.layer_catches["layer1_syntax"] = 99  # type: ignore[index]
        self.assertNotIn("mini", sys.modules)

    def test_interface_architect_and_layer4_5_integration_catches_and_repairs_cross_module_bug(self) -> None:
        spec = SwarmProjectSpec(
            project_id="receipt_pipeline",
            prompt=(
                "Build a 3-module receipt pipeline:\n"
                "1. pricing.py: line_subtotal(unit_cents: int, qty: int) -> dict with key 'subtotal_cents'.\n"
                "2. checkout.py: build_receipt(lines: list[dict]) -> dict with key 'total_cents' summing "
                "each line's 'subtotal_cents'.\n"
                "3. cli.py: CLI accepting '<unit_cents>:<qty>' pairs and printing total_cents on stdout, "
                "or exiting 2 with stderr usage when given zero args."
            ),
            modules=(
                ModuleSpec(
                    path="pricing.py",
                    responsibility="Compute per-line dict {'subtotal_cents': int}.",
                    deps=(),
                ),
                ModuleSpec(
                    path="checkout.py",
                    responsibility="Aggregate line dicts into {'total_cents': int}.",
                    deps=("pricing.py",),
                ),
                ModuleSpec(
                    path="cli.py",
                    responsibility="CLI parsing '<unit>:<qty>' args through pricing and checkout.",
                    deps=("pricing.py", "checkout.py"),
                    is_cli=True,
                ),
            ),
            browser_entry=None,
        )

        contract_doc = (
            "1) Exports: pricing.line_subtotal(unit_cents, qty) -> {'subtotal_cents': int}; "
            "checkout.build_receipt(lines) -> {'total_cents': int}; cli.main(argv=None) -> int.\n"
            "2) Shared shape: every line dict uses exact key 'subtotal_cents' (non-negative int).\n"
            "3) CLI: exit 0 with integer total on valid args; exit 2 to stderr on missing/invalid args."
        )

        pricing_src = (
            "def line_subtotal(unit_cents: int, qty: int) -> dict[str, int]:\n"
            "    if isinstance(unit_cents, bool) or isinstance(qty, bool):\n"
            "        raise ValueError('bool not allowed')\n"
            "    if unit_cents < 0 or qty < 0:\n"
            "        raise ValueError('negative values not allowed')\n"
            "    return {'subtotal_cents': unit_cents * qty}\n"
        )
        pricing_probe = (
            "import pricing\n"
            "assert pricing.line_subtotal(250, 2) == {'subtotal_cents': 500}\n"
        )

        # Subtle cross-module bug: reads 'cents' instead of 'subtotal_cents', while isolated leaf probe mocked 'cents'!
        checkout_buggy = (
            "def build_receipt(lines: list[dict[str, int]]) -> dict[str, int]:\n"
            "    total = sum(int(item.get('cents', 0)) for item in lines)\n"
            "    return {'total_cents': total}\n"
        )
        checkout_isolated_probe = (
            "import checkout\n"
            "assert checkout.build_receipt([{'cents': 300}, {'cents': 200}]) == {'total_cents': 500}\n"
        )
        checkout_repaired = (
            "def build_receipt(lines: list[dict[str, int]]) -> dict[str, int]:\n"
            "    total = sum(int(item['subtotal_cents']) for item in lines)\n"
            "    return {'total_cents': total}\n"
        )

        cli_src = (
            "import sys\n"
            "from pricing import line_subtotal\n"
            "from checkout import build_receipt\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    args = sys.argv[1:] if argv is None else argv\n"
            "    if not args:\n"
            "        sys.stderr.write('Usage: cli.py <unit:qty>...\\n')\n"
            "        return 2\n"
            "    try:\n"
            "        lines = []\n"
            "        for raw in args:\n"
            "            u_str, q_str = raw.split(':', 1)\n"
            "            lines.append(line_subtotal(int(u_str), int(q_str)))\n"
            "        receipt = build_receipt(lines)\n"
            "    except ValueError as exc:\n"
            "        sys.stderr.write(f'Error: {exc}\\n')\n"
            "        return 2\n"
            "    sys.stdout.write(f\"{receipt['total_cents']}\\n\")\n"
            "    return 0\n\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n"
        )
        cli_isolated_probe = (
            "import subprocess, sys\n"
            "res = subprocess.run([sys.executable, 'cli.py'], capture_output=True, text=True)\n"
            "assert res.returncode == 2 and res.stderr.strip() != ''\n"
        )

        integration_probe = (
            "import subprocess, sys\n"
            "import pricing, checkout\n"
            "lines = [pricing.line_subtotal(250, 2), pricing.line_subtotal(100, 3)]\n"
            "assert checkout.build_receipt(lines) == {'total_cents': 800}\n"
            "res = subprocess.run([sys.executable, 'cli.py', '250:2', '100:3'], capture_output=True, text=True)\n"
            "assert res.returncode == 0 and res.stdout.strip() == '800'\n"
        )

        client = _ScriptedSwarmClient(
            # Role 1b: InterfaceContractArchitectAgent
            _resp(contract_doc),
            # pricing.py: checklist -> draft -> falsifier probe
            _resp("- Export line_subtotal(unit_cents, qty) -> {'subtotal_cents': int}"),
            _code_reply("python", pricing_src),
            _code_reply("python", pricing_probe),
            # checkout.py: checklist -> buggy draft -> isolated probe passes!
            _resp("- Export build_receipt(lines) -> {'total_cents': int}"),
            _code_reply("python", checkout_buggy),
            _code_reply("python", checkout_isolated_probe),
            # cli.py: checklist -> draft -> isolated probe passes!
            _resp("- CLI entrypoint exiting 2 on zero args"),
            _code_reply("python", cli_src),
            _code_reply("python", cli_isolated_probe),
            # Layer 4.5 round 0: integration probe fails -> arbitrator confirms bug in checkout.py -> repair checkout.py
            _code_reply("python", integration_probe),
            _resp("CANDIDATE_BUG: checkout.build_receipt reads 'cents' instead of 'subtotal_cents' produced by pricing.line_subtotal."),
            _code_reply("python", checkout_repaired),
            # Layer 4.5 round 1: integration probe passes end-to-end!
            _code_reply("python", integration_probe),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_interface_architect=True,
            enable_integration_layer=True,
            max_integration_repair_rounds=2,
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual(result.role_calls["interface_architect"], 1)
        self.assertEqual(result.role_calls["integration_verifier"], 2)
        self.assertEqual(result.role_calls["failure_arbitrator"], 1)
        self.assertEqual(result.role_calls["diagnostic_repair"], 1)
        self.assertEqual(result.layer_catches["layer4_5_integration"], 1)

        # Verify interface_contract propagated to checklist, builder, falsifier, integration_verifier, and repair!
        for call_idx in (1, 2, 3, 10, 12):
            self.assertIn("Project Interface Contract:", client.calls[call_idx][0][1]["content"])
        # Verify Layer 4.5 localized the cross-module mismatch to checkout.py (NOT cli.py)!
        self.assertIn("Target File: checkout.py", client.calls[12][0][1]["content"])
        self.assertEqual((self.root / "checkout.py").read_text(encoding="utf-8"), checkout_repaired)

        proc = subprocess.run(
            [sys.executable, str(self.root / "cli.py"), "250:2", "100:3"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "800")

    def test_whole_project_html_script_load_order_and_missing_script_auto_repair(self) -> None:
        spec = SwarmProjectSpec(
            project_id="ordered_web",
            prompt="Build index.html, styles.css, store.js (globalThis.Store), and ui.js (uses Store).",
            modules=(
                ModuleSpec(path="index.html", responsibility="HTML shell loading styles.css, store.js, ui.js."),
                ModuleSpec(path="styles.css", responsibility="Responsive layout rules.", deps=("index.html",)),
                ModuleSpec(
                    path="store.js",
                    responsibility="Pure state helper attaching globalThis.Store.",
                    deps=("index.html",),
                ),
                ModuleSpec(
                    path="ui.js",
                    responsibility="DOM controller calling Store.normalize.",
                    deps=("index.html", "store.js"),
                ),
            ),
            browser_entry="index.html",
        )

        # Missing styles.css AND wrong script load order (ui.js before store.js)!
        html_bad_order = (
            "<!DOCTYPE html>\n"
            "<html lang=\"en\">\n"
            "<head>\n"
            "  <meta charset=\"utf-8\">\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            "  <title>Ordered Web</title>\n"
            "  <script defer src=\"ui.js\"></script>\n"
            "</head>\n"
            "<body><main><h1>App</h1><button id=\"run-btn\" type=\"button\">Run</button></main></body>\n"
            "</html>\n"
        )
        html_repaired = (
            "<!DOCTYPE html>\n"
            "<html lang=\"en\">\n"
            "<head>\n"
            "  <meta charset=\"utf-8\">\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            "  <title>Ordered Web</title>\n"
            "  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            "  <script defer src=\"store.js\"></script>\n"
            "  <script defer src=\"ui.js\"></script>\n"
            "</head>\n"
            "<body><main><h1>App</h1><button id=\"run-btn\" type=\"button\">Run</button></main></body>\n"
            "</html>\n"
        )
        css_src = "* { box-sizing: border-box; }\nmain { max-width: 640px; padding: 12px; }\n"
        store_js = "globalThis.Store = { normalize(v) { return String(v).trim(); } };\n"
        ui_js = (
            "const runBtn = document.getElementById('run-btn');\n"
            "runBtn.addEventListener('click', () => {\n"
            "  runBtn.textContent = globalThis.Store.normalize(' ok ');\n"
            "});\n"
        )

        # 1) Auto-repair succeeds in Phase 2 whole-project compositional loop.
        client_ok = _ScriptedSwarmClient(
            _resp("- HTML shell"),
            _code_reply("html", html_bad_order),
            _resp("- CSS rules"),
            _code_reply("css", css_src),
            _resp("- Export globalThis.Store.normalize"),
            _code_reply("javascript", store_js),
            _resp("- Wire #run-btn"),
            _code_reply("javascript", ui_js),
            # Phase 2 whole-project repair for index.html:
            _code_reply("html", html_repaired),
        )
        res_ok = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            enable_browser_layer=False,
            sandbox_executor=self.sandbox,
            client=client_ok,
        )
        self.assertEqual(client_ok.remaining_steps, 0)
        self.assertEqual(res_ok.status, "verified")
        self.assertEqual(res_ok.layer_catches["layer2_linker"], 1)
        self.assertEqual(res_ok.role_calls["diagnostic_repair"], 1)
        repair_prompt = client_ok.calls[-1][0][1]["content"]
        self.assertIn("[store.js] (javascript)", repair_prompt)
        self.assertEqual((self.root / "index.html").read_text(encoding="utf-8"), html_repaired)

        # Clean up files to test unrecoverable Phase 2 compositional link failure in a fresh directory.
        with TemporaryDirectory(prefix=".local-swarm-linkfail-", dir=_REPO_ROOT) as fail_dir:
            fail_root = Path(fail_dir).resolve()
            html_reversed_only = html_repaired.replace(
                '  <script defer src="store.js"></script>\n  <script defer src="ui.js"></script>',
                '  <script defer src="ui.js"></script>\n  <script defer src="store.js"></script>',
            )
            client_fail = _ScriptedSwarmClient(
                _resp("- HTML shell"),
                _code_reply("html", html_reversed_only),
                _resp("- CSS rules"),
                _code_reply("css", css_src),
                _resp("- Export globalThis.Store.normalize"),
                _code_reply("javascript", store_js),
                _resp("- Wire #run-btn"),
                _code_reply("javascript", ui_js),
                # 2 unsuccessful Phase 2 repair rounds keeping reversed script order:
                _code_reply("html", html_reversed_only),
                _code_reply("html", html_reversed_only),
            )
            res_fail = run_local_swarm(
                fail_root,
                spec,
                model="qwen3.5:2b",
                enable_falsifier=False,
                enable_browser_layer=False,
                sandbox_executor=self.sandbox,
                client=client_fail,
            )
            self.assertEqual(client_fail.remaining_steps, 0)
            self.assertEqual(res_fail.status, "failed")
            self.assertEqual(res_fail.stop_reason, "compositional_link_failed")
            self.assertEqual(res_fail.failed_module, "index.html")
            self.assertEqual(list(fail_root.iterdir()), [])

    def test_persistent_validated_probes_and_crash_fast_path_catch_attempt2_crash(self) -> None:
        spec = SwarmProjectSpec(
            project_id="fee_calc",
            prompt=(
                "Implement rates.py with compute_fee(cents: int, bps: int) -> int rejecting bool and "
                "negative integers with ValueError, and returning (cents * bps) // 10000 for all non-negative ints."
            ),
            modules=(
                ModuleSpec(
                    path="rates.py",
                    responsibility="Compute basis-point fee over validated non-negative ints.",
                ),
            ),
        )

        # Attempt 0: forgets bool check (fails probe_1 with AssertionError).
        draft_0 = (
            "def compute_fee(cents: int, bps: int) -> int:\n"
            "    if not isinstance(cents, int) or not isinstance(bps, int) or cents < 0 or bps < 0:\n"
            "        raise ValueError('invalid')\n"
            "    return (cents * bps) // 10000\n"
        )
        probe_1 = (
            "import rates\n"
            "assert rates.compute_fee(10000, 250) == 250\n"
            "try:\n"
            "    rates.compute_fee(True, 100)\n"
            "    raise AssertionError('bool must raise ValueError')\n"
            "except ValueError:\n"
            "    pass\n"
        )

        # Attempt 1: fixes bool check, but forgets bps < 0 check (passes probe_1, fails probe_2).
        draft_1 = (
            "def compute_fee(cents: int, bps: int) -> int:\n"
            "    if isinstance(cents, bool) or isinstance(bps, bool) or cents < 0:\n"
            "        raise ValueError('invalid')\n"
            "    return (cents * bps) // 10000\n"
        )
        probe_2 = (
            "import rates\n"
            "try:\n"
            "    rates.compute_fee(1000, -5)\n"
            "    raise AssertionError('negative bps must raise ValueError')\n"
            "except ValueError:\n"
            "    pass\n"
        )

        # Attempt 2: passes L1-L3 AND probe_1 & probe_2, but introduces a ZeroDivisionError on bps == 10000!
        draft_2_crash = (
            "def compute_fee(cents: int, bps: int) -> int:\n"
            "    if isinstance(cents, bool) or isinstance(bps, bool) or cents < 0 or bps < 0:\n"
            "        raise ValueError('invalid')\n"
            "    if bps == 10000:\n"
            "        return cents // (bps - 10000)\n"
            "    return (cents * bps) // 10000\n"
        )
        probe_3_triggers_crash = (
            "import rates\n"
            "assert rates.compute_fee(500, 10000) == 500\n"
        )

        # Attempt 3: regresses on probe_1 (accepts bool again) -> caught at 0 LLM cost by validated_probes!
        draft_3_regression = draft_0

        # Attempt 4: clean implementation passing probe_1, probe_2, probe_3, and fresh probe_4!
        draft_4_clean = (
            "def compute_fee(cents: int, bps: int) -> int:\n"
            "    if isinstance(cents, bool) or isinstance(bps, bool) or not isinstance(cents, int) or not isinstance(bps, int):\n"
            "        raise ValueError('invalid')\n"
            "    if cents < 0 or bps < 0:\n"
            "        raise ValueError('negative')\n"
            "    return (cents * bps) // 10000\n"
        )
        probe_4 = (
            "import rates\n"
            "assert rates.compute_fee(0, 0) == 0\n"
            "assert rates.compute_fee(20000, 500) == 1000\n"
        )

        client = _ScriptedSwarmClient(
            _resp("- Export compute_fee(cents, bps) -> int"),
            # Attempt 0: draft_0 -> probe_1 -> arbitrator #1 -> repair -> draft_1
            _code_reply("python", draft_0),
            _code_reply("python", probe_1),
            _resp("CANDIDATE_BUG: compute_fee accepts bool True."),
            _code_reply("python", draft_1),
            # Attempt 1: probe_1 passes (0 LLM), fresh probe_2 fails -> arbitrator #2 -> repair -> draft_2_crash
            _code_reply("python", probe_2),
            _resp("CANDIDATE_BUG: compute_fee accepts negative bps."),
            _code_reply("python", draft_2_crash),
            # Attempt 2: probe_1 & probe_2 pass, fresh probe_3 crashes with ZeroDivisionError -> crash fast-path (NO arbitrator call!) -> repair -> draft_3_regression
            _code_reply("python", probe_3_triggers_crash),
            _code_reply("python", draft_3_regression),
            # Attempt 3: validated_probes catches regression on probe_1 with ZERO falsifier/arbitrator LLM calls! -> repair -> draft_4_clean
            _code_reply("python", draft_4_clean),
            # Attempt 4: probe_1, probe_2, probe_3 all pass + fresh probe_4 passes!
            _code_reply("python", probe_4),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            max_repairs_per_module=4,
            sandbox_executor=self.sandbox,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.role_calls["adversarial_falsifier"], 4)
        # Arbitrator was ONLY called twice (attempts 0 & 1), skipped on attempt 2 crash AND attempt 3 regression!
        self.assertEqual(result.role_calls["failure_arbitrator"], 2)
        self.assertEqual(result.role_calls["diagnostic_repair"], 4)
        self.assertEqual(result.layer_catches["layer4_falsifier"], 4)
        self.assertEqual((self.root / "rates.py").read_text(encoding="utf-8"), draft_4_clean)

        # Also verify best_l3_candidate fallback when SemanticSpecAuditor flags a soft defect on a
        # runtime-validated candidate and the final repair attempt introduces an unconditional crash.
        with TemporaryDirectory(prefix=".local-swarm-fallback-", dir=_REPO_ROOT) as fb_dir:
            fb_root = Path(fb_dir).resolve()
            fb_client = _ScriptedSwarmClient(
                _resp("- Export compute_fee(cents, bps) -> int"),
                _code_reply("python", draft_4_clean),
                _code_reply("python", probe_1),
                # Attempt 0 passes probe_1 (score=1), then SemanticSpecAuditor flags a soft defect:
                _resp("DEFECT: add explicit docstring edge note"),
                # Repair 1 introduces unconditional ZeroDivisionError on final attempt (max_repairs_per_module=1):
                _code_reply("python", draft_2_crash),
                _code_reply("python", probe_3_triggers_crash),
            )
            fb_res = run_local_swarm(
                fb_root,
                spec,
                model="qwen3.5:2b",
                max_repairs_per_module=1,
                enable_semantic_auditor=True,
                sandbox_executor=self.sandbox,
                client=fb_client,
            )
            self.assertEqual(fb_client.remaining_steps, 0)
            self.assertEqual(fb_res.status, "verified")
            self.assertEqual((fb_root / "rates.py").read_text(encoding="utf-8"), draft_4_clean)

    def test_layer5_expected_globals_and_pageerror_stack_frame_routes_to_upstream_js(self) -> None:
        spec = SwarmProjectSpec(
            project_id="notes_app",
            prompt="Build index.html (#note-in, #save-btn, #out), store.js (globalThis.Store.saveNote), and app.js.",
            modules=(
                ModuleSpec(path="index.html", responsibility="HTML shell."),
                ModuleSpec(
                    path="store.js",
                    responsibility="State module exporting globalThis.Store.saveNote.",
                    deps=("index.html",),
                ),
                ModuleSpec(
                    path="app.js",
                    responsibility="DOM event controller calling Store.saveNote.",
                    deps=("index.html", "store.js"),
                ),
            ),
            browser_entry="index.html",
        )
        html_src = (
            "<!DOCTYPE html>\n"
            "<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
            "<script defer src=\"store.js\"></script><script defer src=\"app.js\"></script></head>"
            "<body><main><h1>Notes</h1><label for=\"note-in\">Note</label><input id=\"note-in\">"
            "<button id=\"save-btn\" type=\"button\">Save</button><div id=\"out\"></div></main></body></html>\n"
        )
        store_buggy = "globalThis.Store = { saveNote(txt) { return Object.keys(null).join(txt); } };\n"
        store_fixed = "globalThis.Store = { saveNote(txt) { return String(txt).trim(); } };\n"
        app_js = (
            "document.getElementById('save-btn').addEventListener('click', () => {\n"
            "  const val = document.getElementById('note-in').value;\n"
            "  document.getElementById('out').textContent = globalThis.Store.saveNote(val);\n"
            "});\n"
        )
        smoke_json = json.dumps(
            {
                "actions": [
                    {"action": "fill", "selector": "#note-in", "value": "hello"},
                    {"action": "click", "selector": "#save-btn", "value": ""},
                ]
            }
        )

        seen_payloads: list[dict] = []

        def fake_browser_runner(cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
            payload = json.loads(stdin_bytes.decode("utf-8"))
            seen_payloads.append(payload)
            store_text = base64.b64decode(payload["files"]["store.js"]).decode("utf-8")
            if "Object.keys(null)" in store_text:
                return (
                    0,
                    _browser_stdout(
                        passed=False,
                        interaction_issues=[
                            "action[1] (click '#save-btn') triggered runtime error: "
                            "TypeError: Cannot convert undefined or null to object [at store.js line 1 <- app.js line 3]"
                        ],
                    ),
                    b"",
                )
            return (0, _browser_stdout(passed=True), b"")

        client = _ScriptedSwarmClient(
            _resp("- HTML shell"),
            _code_reply("html", html_src),
            _resp("- Export globalThis.Store.saveNote"),
            _code_reply("javascript", store_buggy),
            _resp("- Wire #save-btn"),
            _code_reply("javascript", app_js),
            _resp(smoke_json),
            # Layer 5 routes repair to store.js (innermost frame in formatPageError), NOT app.js!
            _code_reply("javascript", store_fixed),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            browser_runner=fake_browser_runner,
            client=client,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(seen_payloads[0].get("expected_globals"), {"Store": ["saveNote"]})
        self.assertIn("Target File: store.js", client.calls[-1][0][1]["content"])
        self.assertEqual((self.root / "store.js").read_text(encoding="utf-8"), store_fixed)
        self.assertEqual((self.root / "app.js").read_text(encoding="utf-8"), app_js)

        # Validate new configuration flags reject non-booleans / negative ints before client calls.
        noop_client = _ScriptedSwarmClient()
        for bad_kwargs in (
            {"enable_interface_architect": "yes"},
            {"enable_integration_layer": 1},
            {"enable_semantic_auditor": "no"},
            {"max_integration_repair_rounds": -1},
            {"max_integration_repair_rounds": True},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                bad_res = run_local_swarm(
                    self.root,
                    spec,
                    model="qwen3.5:2b",
                    client=noop_client,
                    **bad_kwargs,  # type: ignore[arg-type]
                )
                self.assertEqual(bad_res.status, "failed")
                self.assertEqual(bad_res.stop_reason, "invalid_configuration")
        self.assertEqual(len(noop_client.calls), 0)

    def test_failing_probe_snippet_included_in_diagnostic_repair_prompt(self) -> None:
        twelve_line_probe = "\n".join(
            [
                "import budget",
                "a = budget.remaining(500, 100)",
                "assert a == 400",
                "b = budget.remaining(500, 0)",
                "assert b == 500",
                "c = budget.remaining(250, 250)",
                "assert c == 0",
                "over_cap = budget.remaining(100, 250)",
                "expected_deficit = -150",
                "tag = 'check_deficit'",
                "assert tag == 'check_deficit'",
                "assert over_cap == expected_deficit",
                "assert budget.remaining(10, 5) == 5",
            ]
        )
        stdin_tb = (
            'Traceback (most recent call last):\n'
            '  File "<stdin>", line 12, in <module>\n'
            "AssertionError\n"
        )
        snippet = _format_failing_probe_context(twelve_line_probe, stdin_tb)
        self.assertTrue(snippet.startswith("Failing test snippet: "))
        self.assertIn("> 12| assert over_cap == expected_deficit", snippet)
        self.assertIn("8| over_cap = budget.remaining(100, 250)", snippet)
        self.assertIn("13| assert budget.remaining(10, 5) == 5", snippet)
        self.assertNotIn("3| assert a == 400", snippet)
        self.assertLessEqual(len(" ".join(snippet.split())), 380)

        eval_tb = "[eval]:6\nAssertionError [ERR_ASSERTION]: 1 == 2\n    at [eval]:6:8\n"
        js_probe = "\n".join(f"const x{i} = {i};" for i in range(1, 9))
        js_snippet = _format_failing_probe_context(js_probe, eval_tb)
        self.assertIn("> 6| const x6 = 6;", js_snippet)

        fallback_probe = "\n".join(f"line_{i} = {i}" for i in range(1, 25))
        fb_snippet = _format_failing_probe_context(fallback_probe, "Process exited with return code 1.")
        self.assertTrue(fb_snippet.startswith("Failing test snippet: "))
        self.assertIn("1| line_1 = 1", fb_snippet)
        self.assertIn("18| line_18 = 18", fb_snippet)
        self.assertNotIn("19| line_19 = 19", fb_snippet)
        self.assertLessEqual(len(fb_snippet), 700)

        # End-to-end swarm check: DiagnosticRepairAgent prompt receives the failing probe snippet!
        spec = SwarmProjectSpec(
            project_id="budget_mod",
            prompt="Implement budget.py with remaining(cap: int, spent: int) -> int returning cap - spent.",
            modules=(ModuleSpec(path="budget.py", responsibility="Return cap - spent."),),
        )
        buggy_budget = (
            "def remaining(cap: int, spent: int) -> int:\n"
            "    return max(0, cap - spent)\n"
        )
        fixed_budget = (
            "def remaining(cap: int, spent: int) -> int:\n"
            "    return cap - spent\n"
        )
        client = _ScriptedSwarmClient(
            _resp("- Export remaining(cap, spent) -> cap - spent"),
            _code_reply("python", buggy_budget),
            _code_reply("python", twelve_line_probe),
            _resp("CANDIDATE_BUG: remaining clamped negative deficit to 0 instead of cap - spent."),
            _code_reply("python", fixed_budget),
            _code_reply("python", "import budget\nassert budget.remaining(0, 0) == 0\n"),
        )
        res = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            sandbox_executor=self.sandbox,
            client=client,
        )
        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(res.status, "verified")
        repair_user_prompt = client.calls[4][0][1]["content"]
        self.assertIn("Failing test snippet:", repair_user_prompt)
        self.assertIn("over_cap = budget.remaining(100, 250)", repair_user_prompt)
        self.assertIn("> 12| assert over_cap == expected_deficit", repair_user_prompt)

    def test_candidate_samples_tournament_adopts_clean_second_draft_and_ranks_partial_drafts(self) -> None:
        spec = SwarmProjectSpec(
            project_id="clamp_tournament",
            prompt="Implement util.py with positive_only(n: int) -> int rejecting bool and n <= 0 with ValueError.",
            modules=(ModuleSpec(path="util.py", responsibility="Validate positive strict int."),),
        )
        draft_0_buggy = (
            "def positive_only(n: int) -> int:\n"
            "    if not isinstance(n, int) or n <= 0:\n"
            "        raise ValueError('bad')\n"
            "    return n\n"
        )
        draft_1_clean = (
            "def positive_only(n: int) -> int:\n"
            "    if isinstance(n, bool) or not isinstance(n, int) or n <= 0:\n"
            "        raise ValueError('bad')\n"
            "    return n\n"
        )
        bool_probe = (
            "import util\n"
            "assert util.positive_only(5) == 5\n"
            "try:\n"
            "    util.positive_only(True)\n"
            "    raise AssertionError('bool accepted')\n"
            "except ValueError:\n"
            "    pass\n"
        )
        extra_probe = "import util\nassert util.positive_only(1) == 1\n"

        client = _ScriptedSwarmClient(
            _resp("- Export positive_only(n: int) -> int rejecting bool and <= 0"),
            # Draft 0 (T=0.0) -> fails bool_probe
            _code_reply("python", draft_0_buggy),
            _code_reply("python", bool_probe),
            _resp("CANDIDATE_BUG: positive_only(True) returned 1 instead of raising ValueError."),
            # Candidate sample s=0 (T=0.35) -> passes validated bool_probe AND fresh extra_probe!
            _code_reply("python", draft_1_clean),
            _code_reply("python", extra_probe),
        )
        res = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            candidate_samples=2,
            sandbox_executor=self.sandbox,
            client=client,
        )
        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(res.status, "verified")
        self.assertEqual(res.role_calls["leaf_builder"], 2)
        self.assertEqual(res.role_calls["diagnostic_repair"], 0)
        self.assertEqual(client.calls[1][1]["temperature"], 0.0)
        self.assertEqual(client.calls[4][1]["temperature"], 0.35)
        self.assertEqual((self.root / "util.py").read_text(encoding="utf-8"), draft_1_clean)

        # Also verify tournament prefers L1-L3 passing non-crash draft over L1-L3 failing draft on repair,
        # and rejects out-of-range/non-int candidate_samples.
        with TemporaryDirectory(prefix=".local-swarm-tourney2-", dir=_REPO_ROOT) as t2_dir:
            t2_root = Path(t2_dir).resolve()
            t2_client = _ScriptedSwarmClient(
                _resp("- Export positive_only(n: int) -> int"),
                # Draft 0 fails Layer 1 syntax ("def broken(:")
                _code_reply("python", "def positive_only(:\n"),
                # Sample s=0 passes L1-L3, fails bool_probe -> should win over syntax-broken Draft 0!
                _code_reply("python", draft_0_buggy),
                _code_reply("python", bool_probe),
                _resp("CANDIDATE_BUG: accepts bool True."),
                # DiagnosticRepairAgent repairs draft_0_buggy -> draft_1_clean
                _code_reply("python", draft_1_clean),
                _code_reply("python", extra_probe),
            )
            t2_res = run_local_swarm(
                t2_root,
                spec,
                model="qwen3.5:2b",
                candidate_samples=2,
                sandbox_executor=self.sandbox,
                client=t2_client,
            )
            self.assertEqual(t2_client.remaining_steps, 0)
            self.assertEqual(t2_res.status, "verified")
            repair_prompt = t2_client.calls[5][0][1]["content"]
            self.assertIn("if not isinstance(n, int) or n <= 0:", repair_prompt)
            self.assertNotIn("def positive_only(:", repair_prompt)

        noop_client = _ScriptedSwarmClient()
        for bad_samples in (0, 5, -1, True, "2"):
            with self.subTest(candidate_samples=bad_samples):
                bad_res = run_local_swarm(
                    self.root,
                    spec,
                    model="qwen3.5:2b",
                    candidate_samples=bad_samples,  # type: ignore[arg-type]
                    client=noop_client,
                )
                self.assertEqual(bad_res.status, "failed")
                self.assertEqual(bad_res.stop_reason, "invalid_configuration")
        self.assertEqual(len(noop_client.calls), 0)

    def test_browser_repair_target_routes_domain_error_to_app_js_and_typeerror_to_engine(self) -> None:
        spec = SwarmProjectSpec(
            project_id="kanban_board",
            prompt="Build index.html, board_engine.js, and app.js.",
            modules=(
                ModuleSpec(path="index.html", responsibility="Board HTML markup.", deps=()),
                ModuleSpec(path="board_engine.js", responsibility="Pure board engine.", deps=()),
                ModuleSpec(
                    path="app.js",
                    responsibility="DOM controller wiring index.html to BoardEngine.",
                    deps=("index.html", "board_engine.js"),
                ),
            ),
            browser_entry="index.html",
        )
        mods_by_path = {m.path: m for m in spec.modules}

        domain_verdict = LayerVerdict(
            layer="layer5_browser",
            passed=False,
            issues=(
                "action[1] (click '#add-card') triggered runtime error: "
                "Error: Card title must be a non-empty string [at board_engine.js line 6 <- app.js line 41]",
            ),
            target_file="index.html",
        )
        self.assertEqual(
            _resolve_browser_repair_target(domain_verdict, spec, mods_by_path),
            "app.js",
        )

        type_verdict = LayerVerdict(
            layer="layer5_browser",
            passed=False,
            issues=(
                "action[1] (click '#add-card') triggered runtime error: "
                "TypeError: Cannot read properties of undefined (reading 'trim') "
                "[at board_engine.js line 6 <- app.js line 41]",
            ),
            target_file="index.html",
        )
        self.assertEqual(
            _resolve_browser_repair_target(type_verdict, spec, mods_by_path),
            "board_engine.js",
        )

        # End-to-end Layer 5 repair check: even if app.js only declared deps=('board_engine.js',),
        # index.html is still passed in upstream_files when repairing app.js!
        with TemporaryDirectory(prefix=".local-swarm-kanban-", dir=_REPO_ROOT) as kb_dir:
            kb_root = Path(kb_dir).resolve()
            kb_spec = SwarmProjectSpec(
                project_id="kanban_e2e",
                prompt="Build index.html (#card-title, #add-card, #board-out), board_engine.js, and app.js.",
                modules=(
                    ModuleSpec(path="board_engine.js", responsibility="Pure board engine.", deps=()),
                    ModuleSpec(path="index.html", responsibility="HTML shell.", deps=()),
                    ModuleSpec(
                        path="app.js",
                        responsibility="DOM controller.",
                        deps=("index.html", "board_engine.js"),
                    ),
                ),
                browser_entry="index.html",
            )
            html_src = (
                "<!DOCTYPE html><html><head>"
                "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
                "<script defer src=\"board_engine.js\"></script>"
                "<script defer src=\"app.js\"></script></head>"
                "<body><main><h1>Board</h1><label for=\"card-title\">Title</label>"
                "<input id=\"card-title\"><button id=\"add-card\" type=\"button\">Add</button>"
                "<div id=\"board-out\"></div></main></body></html>\n"
            )
            engine_src = (
                "globalThis.BoardEngine = {\n"
                "  addCard(title) {\n"
                "    if (typeof title !== 'string' || !title.trim()) {\n"
                "      throw new Error('Card title must be a non-empty string');\n"
                "    }\n"
                "    return title.trim();\n"
                "  }\n"
                "};\n"
            )
            app_unguarded = (
                "document.getElementById('add-card').addEventListener('click', () => {\n"
                "  document.getElementById('board-out').textContent = globalThis.BoardEngine.addCard('');\n"
                "});\n"
            )
            app_guarded = (
                "document.getElementById('add-card').addEventListener('click', () => {\n"
                "  const raw = document.getElementById('card-title').value.trim();\n"
                "  if (!raw) return;\n"
                "  document.getElementById('board-out').textContent = globalThis.BoardEngine.addCard(raw);\n"
                "});\n"
            )

            def kb_browser_runner(cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
                payload = json.loads(stdin_bytes.decode("utf-8"))
                app_txt = base64.b64decode(payload["files"]["app.js"]).decode("utf-8")
                if "addCard('')" in app_txt:
                    return (
                        0,
                        _browser_stdout(
                            passed=False,
                            interaction_issues=[
                                "action[0] (click '#add-card') triggered runtime error: "
                                "Error: Card title must be a non-empty string "
                                "[at board_engine.js line 4 <- app.js line 2]"
                            ],
                        ),
                        b"",
                    )
                return (0, _browser_stdout(passed=True), b"")

            kb_client = _ScriptedSwarmClient(
                _resp("- HTML shell with #card-title, #add-card, #board-out"),
                _code_reply("html", html_src),
                _resp("- Export globalThis.BoardEngine.addCard"),
                _code_reply("javascript", engine_src),
                _resp("- Wire #add-card click"),
                _code_reply("javascript", app_unguarded),
                _resp(json.dumps({"actions": [{"action": "click", "selector": "#add-card", "value": ""}]})),
                _code_reply("javascript", app_guarded),
            )
            kb_res = run_local_swarm(
                kb_root,
                kb_spec,
                model="qwen3.5:2b",
                enable_falsifier=False,
                sandbox_executor=self.sandbox,
                browser_runner=kb_browser_runner,
                client=kb_client,
            )
            self.assertEqual(kb_client.remaining_steps, 0)
            self.assertEqual(kb_res.status, "verified")
            repair_prompt = kb_client.calls[-1][0][1]["content"]
            self.assertIn("Target File: app.js", repair_prompt)
            self.assertIn("Upstream file `index.html` (READ-ONLY):", repair_prompt)
            self.assertIn('id="card-title"', repair_prompt)
            self.assertEqual((kb_root / "board_engine.js").read_text(encoding="utf-8"), engine_src)
            self.assertEqual((kb_root / "app.js").read_text(encoding="utf-8"), app_guarded)

        # Also verify TypeError in [at board_engine.js <- app.js] routes to board_engine.js (deps=())
        # AND still includes browser_entry (index.html) in upstream_files!
        with TemporaryDirectory(prefix=".local-swarm-kanban-te-", dir=_REPO_ROOT) as te_dir:
            te_root = Path(te_dir).resolve()
            engine_typeerror = (
                "globalThis.BoardEngine = {\n"
                "  addCard(title) {\n"
                "    return (undefined).trim();\n"
                "  }\n"
                "};\n"
            )

            def te_browser_runner(cmd, stdin_bytes: bytes, timeout_sec: float) -> tuple[int, bytes, bytes]:
                payload = json.loads(stdin_bytes.decode("utf-8"))
                eng_txt = base64.b64decode(payload["files"]["board_engine.js"]).decode("utf-8")
                if "(undefined).trim()" in eng_txt:
                    return (
                        0,
                        _browser_stdout(
                            passed=False,
                            interaction_issues=[
                                "action[1] (click '#add-card') triggered runtime error: "
                                "TypeError: Cannot read properties of undefined (reading 'trim') "
                                "[at board_engine.js line 3 <- app.js line 4]"
                            ],
                        ),
                        b"",
                    )
                return (0, _browser_stdout(passed=True), b"")

            te_client = _ScriptedSwarmClient(
                _resp("- HTML shell"),
                _code_reply("html", html_src),
                _resp("- Export globalThis.BoardEngine.addCard"),
                _code_reply("javascript", engine_typeerror),
                _resp("- Wire #add-card click"),
                _code_reply("javascript", app_guarded),
                _resp(
                    json.dumps(
                        {
                            "actions": [
                                {"action": "type", "selector": "#card-title", "value": "Task 1"},
                                {"action": "click", "selector": "#add-card", "value": ""},
                            ]
                        }
                    )
                ),
                _code_reply("javascript", engine_src),
            )
            te_res = run_local_swarm(
                te_root,
                kb_spec,
                model="qwen3.5:2b",
                enable_falsifier=False,
                sandbox_executor=self.sandbox,
                browser_runner=te_browser_runner,
                client=te_client,
            )
            self.assertEqual(te_client.remaining_steps, 0)
            self.assertEqual(te_res.status, "verified")
            te_repair_prompt = te_client.calls[-1][0][1]["content"]
            self.assertIn("Target File: board_engine.js", te_repair_prompt)
            self.assertIn("Upstream file `index.html` (READ-ONLY):", te_repair_prompt)
            self.assertEqual((te_root / "board_engine.js").read_text(encoding="utf-8"), engine_src)

    def test_dual_client_codet_matrix_selects_peer_draft_with_zero_arbitration_calls(self) -> None:
        spec = SwarmProjectSpec(
            project_id="accounts_codet",
            prompt=(
                "Implement accounts.py with:\n"
                "1) create_account(code: str, name: str) -> dict accepting alphanumeric and digit-only "
                "codes like '1000', returning {'code': code, 'name': name, 'balance_cents': 0}.\n"
                "2) credit_account(acct: dict, cents: int) -> dict rejecting bool and negative ints with "
                "ValueError and returning a NEW dict without mutating acct."
            ),
            modules=(
                ModuleSpec(
                    path="accounts.py",
                    responsibility="Create and immutably credit ledger account dicts.",
                ),
            ),
        )

        # Primary client draft has a classic .isalpha() bug rejecting digit-only code '1000'.
        primary_draft_buggy = (
            "def create_account(code: str, name: str) -> dict:\n"
            "    if not isinstance(code, str) or not code.isalpha():\n"
            "        raise ValueError('bad code')\n"
            "    return {'code': code, 'name': name.strip(), 'balance_cents': 0}\n\n"
            "def credit_account(acct: dict, cents: int) -> dict:\n"
            "    if isinstance(cents, bool) or not isinstance(cents, int) or cents < 0:\n"
            "        raise ValueError('bad cents')\n"
            "    return {**acct, 'balance_cents': acct['balance_cents'] + cents}\n"
        )
        # Peer client draft handles both '1000' and strict int immutability cleanly.
        peer_draft_clean = (
            "def create_account(code: str, name: str) -> dict:\n"
            "    if not isinstance(code, str) or not code.strip() or not code.isalnum():\n"
            "        raise ValueError('bad code')\n"
            "    return {'code': code, 'name': name.strip(), 'balance_cents': 0}\n\n"
            "def credit_account(acct: dict, cents: int) -> dict:\n"
            "    if isinstance(cents, bool) or not isinstance(cents, int) or cents < 0:\n"
            "        raise ValueError('bad cents')\n"
            "    return {**acct, 'balance_cents': acct['balance_cents'] + cents}\n"
        )
        probe_create = (
            "from accounts import create_account\n"
            "a1 = create_account('1000', 'Cash')\n"
            "a2 = create_account('A10', 'Revenue')\n"
            "assert a1 == {'code': '1000', 'name': 'Cash', 'balance_cents': 0}\n"
            "assert a2['code'] == 'A10'\n"
        )
        probe_credit = (
            "from accounts import create_account, credit_account\n"
            "orig = create_account('1000', 'Cash')\n"
            "updated = credit_account(orig, 450)\n"
            "assert updated['balance_cents'] == 450 and orig['balance_cents'] == 0\n"
            "try:\n"
            "    credit_account(orig, True)\n"
            "    raise AssertionError('bool must raise ValueError')\n"
            "except ValueError:\n"
            "    pass\n"
        )

        primary_client = _ScriptedSwarmClient(
            _resp("- Export create_account(code, name) and credit_account(acct, cents)"),
            _code_reply("python", primary_draft_buggy),
            _code_reply("python", probe_create),
            _code_reply("python", probe_credit),
        )
        peer_client = _ScriptedSwarmClient(
            _code_reply("python", peer_draft_clean),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b-q4_K_M",
            peer_model="qwen2.5-coder:3b",
            enable_function_falsifiers=True,
            sandbox_executor=self.sandbox,
            client=primary_client,
            peer_client=peer_client,
        )

        self.assertEqual(primary_client.remaining_steps, 0)
        self.assertEqual(peer_client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual(result.role_calls["leaf_builder"], 2)
        self.assertEqual(result.role_calls["function_falsifier"], 2)
        self.assertEqual(result.role_calls["failure_arbitrator"], 0)
        self.assertEqual(result.role_calls["diagnostic_repair"], 0)
        self.assertEqual(result.layer_catches["layer4_falsifier"], 2)
        self.assertEqual((self.root / "accounts.py").read_text(encoding="utf-8"), peer_draft_clean)

    def test_root_cause_diagnostician_and_alternating_peer_repair(self) -> None:
        spec = SwarmProjectSpec(
            project_id="net_calc",
            prompt=(
                "Implement calc.py with compute_net(gross: int, fee: int) -> int rejecting bool and "
                "negative integers with ValueError, and returning gross - fee."
            ),
            modules=(
                ModuleSpec(
                    path="calc.py",
                    responsibility="Validate strict non-negative ints and return gross - fee.",
                ),
            ),
        )

        # Draft 0 (primary): wrong sign (gross + fee) AND accepts bool.
        draft_0 = (
            "def compute_net(gross: int, fee: int) -> int:\n"
            "    if gross < 0 or fee < 0:\n"
            "        raise ValueError('negative')\n"
            "    return gross + fee\n"
        )
        # Draft 1 (peer): fixes sign (gross - fee), still forgets bool guard.
        draft_1 = (
            "def compute_net(gross: int, fee: int) -> int:\n"
            "    if not isinstance(gross, int) or not isinstance(fee, int) or gross < 0 or fee < 0:\n"
            "        raise ValueError('bad')\n"
            "    return gross - fee\n"
        )
        fn_probe = (
            "from calc import compute_net\n"
            "assert compute_net(500, 120) == 380\n"
            "try:\n"
            "    compute_net(True, 0)\n"
            "    raise AssertionError('bool accepted')\n"
            "except ValueError:\n"
            "    pass\n"
        )
        # Repair attempt 0 (primary client, attempt % 2 == 0): guards gross bool, forgets fee bool!
        repair_0_partial = (
            "def compute_net(gross: int, fee: int) -> int:\n"
            "    if isinstance(gross, bool) or gross < 0:\n"
            "        raise ValueError('bad gross')\n"
            "    return gross + fee\n"
        )
        # Repair attempt 1 (peer client, attempt % 2 == 1): clean fix!
        repair_1_clean = (
            "def compute_net(gross: int, fee: int) -> int:\n"
            "    if isinstance(gross, bool) or isinstance(fee, bool) or not isinstance(gross, int) or not isinstance(fee, int):\n"
            "        raise ValueError('bool or non-int')\n"
            "    if gross < 0 or fee < 0:\n"
            "        raise ValueError('negative')\n"
            "    return gross - fee\n"
        )

        primary_client = _ScriptedSwarmClient(
            # 0) checklist
            _resp("- Export compute_net(gross, fee) -> gross - fee; reject bool and negative ints"),
            # 1) Draft 0 (primary, T=0.0)
            _code_reply("python", draft_0),
            # 2) FunctionFalsifierAgent for compute_net (fails on both Draft 0 and Draft 1)
            _code_reply("python", fn_probe),
            # 3) RootCauseDiagnosticianAgent for attempt=0
            _resp("- Line 2: `isinstance(True, int)` is True in Python.\n- Add `isinstance(gross, bool) or isinstance(fee, bool)` guard."),
            # 4) DiagnosticRepairAgent for attempt=0 (runs on primary_client!)
            _code_reply("python", repair_0_partial),
            # 5) RootCauseDiagnosticianAgent for attempt=1
            _resp("- Line 4: returns `gross + fee` instead of `gross - fee`, and misses `isinstance(fee, bool)`.\n- Fix formula to `gross - fee` and guard both params."),
        )
        peer_client = _ScriptedSwarmClient(
            # 0) Draft 1 (peer, T=0.0)
            _code_reply("python", draft_1),
            # 1) FailureArbitratorAgent (both drafts failed fn_probe -> arbitrated once on peer_client)
            _resp("CANDIDATE_BUG: compute_net accepts bool True instead of raising ValueError."),
            # 2) DiagnosticRepairAgent for attempt=1 (alternates to peer_client!)
            _code_reply("python", repair_1_clean),
        )

        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b-q4_K_M",
            peer_model="qwen2.5-coder:3b",
            max_repairs_per_module=3,
            enable_function_falsifiers=True,
            enable_root_cause_diagnostician=True,
            sandbox_executor=self.sandbox,
            client=primary_client,
            peer_client=peer_client,
        )

        self.assertEqual(primary_client.remaining_steps, 0)
        self.assertEqual(peer_client.remaining_steps, 0)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.role_calls["root_cause_diagnostician"], 2)
        self.assertEqual(result.role_calls["diagnostic_repair"], 2)
        self.assertEqual(result.role_calls["failure_arbitrator"], 1)

        # Verify ROOT-CAUSE PATCH PLAN injected into BOTH primary_client repair #0 and peer_client repair #1!
        primary_repair_prompt = primary_client.calls[4][0][1]["content"]
        peer_repair_prompt = peer_client.calls[2][0][1]["content"]
        self.assertIn("ROOT-CAUSE PATCH PLAN:\n- Line 2:", primary_repair_prompt)
        self.assertIn("ROOT-CAUSE PATCH PLAN:\n- Line 4:", peer_repair_prompt)
        self.assertEqual((self.root / "calc.py").read_text(encoding="utf-8"), repair_1_clean)

        # Verify peer_model security validation and internal peer client .close() cleanup.
        with self.assertRaises(ValueError):
            run_local_swarm(
                self.root,
                spec,
                model="qwen3.5:2b",
                peer_model="qwen3.5:cloud",
                client=primary_client,
            )

        closed_flags: list[str] = []

        class _ClosablePeer(_ScriptedSwarmClient):
            def close(self) -> None:
                closed_flags.append("peer_closed")

        with TemporaryDirectory(prefix=".local-swarm-peerclose-", dir=_REPO_ROOT) as pc_dir:
            pc_root = Path(pc_dir).resolve()
            p_main = _ScriptedSwarmClient(
                _resp("- Export compute_net"),
                _code_reply("python", repair_1_clean),
            )
            p_internal_peer = _ClosablePeer(_code_reply("python", repair_1_clean))
            with patch("hivo.hybrid.local_swarm.create_client", return_value=p_internal_peer) as peer_factory:
                pc_res = run_local_swarm(
                    pc_root,
                    spec,
                    model="qwen3.5:2b",
                    peer_model="qwen2.5-coder:3b",
                    enable_falsifier=False,
                    sandbox_executor=self.sandbox,
                    client=p_main,
                )
            self.assertEqual(pc_res.status, "verified")
            peer_factory.assert_called_once()
            self.assertEqual(peer_factory.call_args.args[0].model, "qwen2.5-coder:3b")
            self.assertEqual(closed_flags, ["peer_closed"])

    def test_best_l3_candidate_monotonic_scoring_preserves_higher_probe_passer(self) -> None:
        spec = SwarmProjectSpec(
            project_id="mono_best",
            prompt="Implement mono.py with double_pos(x: int) -> int rejecting x <= 0 with ValueError.",
            modules=(ModuleSpec(path="mono.py", responsibility="Return 2 * x for positive ints."),),
        )
        good_src = (
            "def double_pos(x: int) -> int:\n"
            "    if isinstance(x, bool) or x <= 0:\n"
            "        raise ValueError('bad')\n"
            "    return x * 2\n"
        )
        regressed_non_crash_src = (
            "def double_pos(x: int) -> int:\n"
            "    return x * 3\n"
        )
        probe_ok = (
            "import mono\n"
            "assert mono.double_pos(4) == 8\n"
        )
        client = _ScriptedSwarmClient(
            _resp("- Export double_pos(x) -> 2 * x"),
            # Attempt 0: passes probe_ok (score_tuple=(1, 1)), then SemanticSpecAuditor flags soft defect
            _code_reply("python", good_src),
            _code_reply("python", probe_ok),
            _resp("DEFECT: add type guard note"),
            # Attempt 1 (final attempt, max_repairs_per_module=1): non-crashing regression (passed_probes=0)!
            _code_reply("python", regressed_non_crash_src),
        )
        res = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            max_repairs_per_module=1,
            enable_semantic_auditor=True,
            sandbox_executor=self.sandbox,
            client=client,
        )
        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(res.status, "verified")
        # Monotonic best_l3_candidate MUST keep good_src ((1, 1)) instead of regressed_non_crash_src ((0, 0))!
        self.assertEqual((self.root / "mono.py").read_text(encoding="utf-8"), good_src)

    def test_resolve_integration_culprit_caller_first_validation_and_rotation(self) -> None:
        js_spec = SwarmProjectSpec(
            project_id="wave_planner",
            prompt="Build graph.js and planner.js.",
            modules=(
                ModuleSpec("graph.js", "Build validated task graph Map.", (), False),
                ModuleSpec("planner.js", "Plan execution waves using graph.js.", ("graph.js",), False),
            ),
            browser_entry=None,
        )

        # 1) Single-line JS domain Error stack trace -> caller planner.js first, then rotates to graph.js!
        inline_err = "Error: Invalid input... at buildTaskGraph (graph.js:4) at planWaves (planner.js:8)"
        blamed: set[str] = set()
        first_hit = _resolve_integration_culprit(inline_err, inline_err, js_spec, "javascript", {}, None, already_blamed=blamed)
        self.assertEqual(first_hit, "planner.js")
        blamed.add(first_hit)
        second_hit = _resolve_integration_culprit(inline_err, inline_err, js_spec, "javascript", {}, None, already_blamed=blamed)
        self.assertEqual(second_hit, "graph.js")
        blamed.add(second_hit)
        third_hit = _resolve_integration_culprit(inline_err, inline_err, js_spec, "javascript", {}, None, already_blamed=blamed)
        self.assertEqual(third_hit, "planner.js")

        # 2) Multi-line Node JS TypeError (genuine engine crash) -> innermost callee graph.js first!
        js_type_err = (
            "TypeError: tasks.forEach is not a function\n"
            "    at buildTaskGraph (/sandbox/graph.js:4:11)\n"
            "    at planWaves (/sandbox/planner.js:8:19)\n"
        )
        self.assertEqual(
            _resolve_integration_culprit(js_type_err, js_type_err, js_spec, "javascript", {}, None, already_blamed=set()),
            "graph.js",
        )
        self.assertEqual(
            _resolve_integration_culprit(js_type_err, js_type_err, js_spec, "javascript", {}, None, already_blamed={"graph.js"}),
            "planner.js",
        )

        # 3) Python ValueError across 2 modules -> outermost caller ledger_cli.py first, then accounts.py!
        py_spec = SwarmProjectSpec(
            project_id="py_ledger",
            prompt="Build accounts.py and ledger_cli.py.",
            modules=(
                ModuleSpec("accounts.py", "Account primitives.", (), False),
                ModuleSpec("ledger_cli.py", "CLI batch runner.", ("accounts.py",), True),
            ),
            browser_entry=None,
        )
        py_val_tb = (
            'Traceback (most recent call last):\n'
            '  File "<stdin>", line 3, in <module>\n'
            '  File "/sandbox/ledger_cli.py", line 14, in run_batch\n'
            '    create_account(raw)\n'
            '  File "/sandbox/accounts.py", line 6, in create_account\n'
            '    raise ValueError("Invalid account code")\n'
            'ValueError: Invalid account code\n'
        )
        self.assertEqual(
            _resolve_integration_culprit(py_val_tb, py_val_tb, py_spec, "python", {}, None, already_blamed=set()),
            "ledger_cli.py",
        )
        self.assertEqual(
            _resolve_integration_culprit(py_val_tb, py_val_tb, py_spec, "python", {}, None, already_blamed={"ledger_cli.py"}),
            "accounts.py",
        )

        # Python genuine engine crash (NameError) -> innermost callee accounts.py first!
        py_crash_tb = py_val_tb.replace(
            'raise ValueError("Invalid account code")\nValueError: Invalid account code',
            "return missing_symbol\nNameError: name 'missing_symbol' is not defined",
        )
        self.assertEqual(
            _resolve_integration_culprit(py_crash_tb, py_crash_tb, py_spec, "python", {}, None, already_blamed=set()),
            "accounts.py",
        )

        # 4) End-to-end Layer 4.5 rotation across rounds on a 2-module JS validation boundary!
        graph_strict = (
            "function buildTaskGraph(tasks) {\n"
            "  if (!Array.isArray(tasks) || tasks.some(t => typeof t.id !== 'string' || !/^[A-Z]+$/.test(t.id))) {\n"
            "    throw new Error('Invalid input: bad task id');\n"
            "  }\n"
            "  const m = new Map();\n"
            "  for (const t of tasks) m.set(t.id, t.deps || []);\n"
            "  return m;\n"
            "}\n"
            "module.exports = { buildTaskGraph };\n"
        )
        graph_fixed = graph_strict.replace("!/^[A-Z]+$/.test(t.id)", "!/^[A-Za-z0-9]+$/.test(t.id)")
        planner_src = (
            "const { buildTaskGraph } = require('./graph.js');\n"
            "function planWaves(tasks) {\n"
            "  const g = buildTaskGraph(tasks);\n"
            "  return [Array.from(g.keys())];\n"
            "}\n"
            "module.exports = { planWaves };\n"
        )
        int_js_probe = (
            "const assert = require('node:assert/strict');\n"
            "const { planWaves } = require('./planner.js');\n"
            "assert.deepEqual(planWaves([{ id: '1000', deps: [] }]), [['1000']]);\n"
        )
        rot_client = _ScriptedSwarmClient(
            _resp("- Export buildTaskGraph(tasks)"),
            _code_reply("javascript", graph_strict),
            _resp("- Export planWaves(tasks)"),
            _code_reply("javascript", planner_src),
            # Layer 4.5 round 0: Error thrown inside buildTaskGraph called by planWaves -> blames caller planner.js first!
            _code_reply("javascript", int_js_probe),
            _resp("CANDIDATE_BUG: digit-only task ID '1000' was rejected."),
            _code_reply("javascript", planner_src),
            # Layer 4.5 round 1: planner.js is now in already_blamed -> automatically rotates to graph.js!
            _code_reply("javascript", int_js_probe),
            _resp("CANDIDATE_BUG: graph.js regex rejects digit-only task ID '1000'."),
            _code_reply("javascript", graph_fixed),
            # Layer 4.5 round 2: integration probe passes!
            _code_reply("javascript", int_js_probe),
        )
        rot_res = run_local_swarm(
            self.root,
            js_spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            enable_integration_layer=True,
            max_integration_repair_rounds=3,
            sandbox_executor=self.sandbox,
            client=rot_client,
        )
        self.assertEqual(rot_client.remaining_steps, 0)
        self.assertEqual(rot_res.status, "verified")
        # Round 0 repair targeted planner.js; Round 1 repair rotated to graph.js!
        self.assertIn("Target File: planner.js", rot_client.calls[6][0][1]["content"])
        self.assertIn("Target File: graph.js", rot_client.calls[9][0][1]["content"])
        self.assertEqual((self.root / "graph.js").read_text(encoding="utf-8"), graph_fixed)

    def test_swarm_passes_is_browser_project_and_enforces_commonjs_exports_and_live_cli(self) -> None:
        import shutil

        if shutil.which("node") is None:
            self.skipTest("Node.js is required for Node CommonJS + dead CLI swarm verification")

        node_spec = SwarmProjectSpec(
            project_id="dag_scheduler",
            prompt="Build manifest_io.js (readManifest) and build_cli.js (CLI entrypoint).",
            modules=(
                ModuleSpec(
                    path="manifest_io.js",
                    responsibility="Export readManifest(raw) returning parsed object.",
                    deps=(),
                    is_cli=False,
                ),
                ModuleSpec(
                    path="build_cli.js",
                    responsibility="CLI entrypoint calling readManifest; exit 2 on stderr when missing args.",
                    deps=("manifest_io.js",),
                    is_cli=True,
                ),
            ),
            browser_entry=None,
        )

        # Bug 1 (Run 13): manifest_io.js attaches to globalThis and leaves module.exports empty `{}`.
        manifest_globalthis_only = (
            "function readManifest(raw) { return JSON.parse(raw); }\n"
            "globalThis.manifest_io = { readManifest };\n"
        )
        manifest_cjs_clean = (
            "function readManifest(raw) { return JSON.parse(raw); }\n"
            "module.exports = { readManifest };\n"
        )

        # Bug 2 (Run 13): build_cli.js defines and exports function without invoking it at top level!
        cli_dead = (
            "const { readManifest } = require('./manifest_io.js');\n"
            "const build_cli = (argv = process.argv.slice(2)) => {\n"
            "  if (!argv.length) { process.stderr.write('Usage: node build_cli.js <json>\\n'); process.exit(2); }\n"
            "  console.log(JSON.stringify(readManifest(argv[0])));\n"
            "};\n"
            "module.exports = build_cli;\n"
        )
        cli_invoked = (
            "const { readManifest } = require('./manifest_io.js');\n"
            "function main(argv = process.argv.slice(2)) {\n"
            "  if (!argv.length) { process.stderr.write('Usage: node build_cli.js <json>\\n'); process.exit(2); }\n"
            "  console.log(JSON.stringify(readManifest(argv[0])));\n"
            "}\n"
            "main();\n"
        )

        node_client = _ScriptedSwarmClient(
            # manifest_io.js: checklist -> globalThis-only draft fails Layer 3 -> repaired to module.exports
            _resp("- Export readManifest via module.exports"),
            _code_reply("javascript", manifest_globalthis_only),
            _code_reply("javascript", manifest_cjs_clean),
            # build_cli.js: checklist -> dead CLI draft fails Layer 3 -> repaired to invoke main() at top level
            _resp("- CLI entrypoint invoking main() at top level"),
            _code_reply("javascript", cli_dead),
            _code_reply("javascript", cli_invoked),
        )

        node_res = run_local_swarm(
            self.root,
            node_spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            client=node_client,
        )
        self.assertEqual(node_client.remaining_steps, 0)
        self.assertEqual(node_res.status, "verified")
        self.assertEqual(node_res.layer_catches["layer3_sandbox"], 2)
        self.assertEqual(node_res.role_calls["diagnostic_repair"], 2)

        # Verify is_browser_project=False runtime rules reached checklist, draft, and repair prompts!
        for idx in (0, 1, 2):
            self.assertIn(
                "Node.js CommonJS module: export ONLY via 'module.exports = { ... }'",
                node_client.calls[idx][0][0]["content"],
            )
        self.assertIn(
            "left module.exports empty",
            node_client.calls[2][0][1]["content"],
        )
        for idx in (3, 4, 5):
            self.assertIn(
                "Invoke the CLI main logic at top level",
                node_client.calls[idx][0][0]["content"],
            )
        self.assertIn(
            "CLI build_cli.js exited 0 with empty stdout and empty stderr on zero arguments",
            node_client.calls[5][0][1]["content"],
        )

        # Verify browser project passes is_browser_project=True and routes collapsed hit-target issues to styles.css!
        with TemporaryDirectory(prefix=".local-swarm-browser-rule-", dir=_REPO_ROOT) as br_dir:
            br_root = Path(br_dir).resolve()
            br_spec = SwarmProjectSpec(
                project_id="sprint_kanban_rule",
                prompt="Build index.html, styles.css, engine.js, and app.js.",
                modules=(
                    ModuleSpec("index.html", "HTML shell.", (), False),
                    ModuleSpec("styles.css", "Board styles.", ("index.html",), False),
                    ModuleSpec("engine.js", "Pure Kanban state attaching globalThis.BoardEngine.", (), False),
                    ModuleSpec("app.js", "DOM controller.", ("index.html", "engine.js"), False),
                ),
                browser_entry="index.html",
            )
            mods_map = {m.path: m for m in br_spec.modules}
            collapsed_verdict = LayerVerdict(
                layer="layer5_browser",
                passed=False,
                issues=(
                    "[desktop (1280x800)] Interactive control <button#add-card> in styles.css has collapsed size (44x16px < 22x22px); add padding and border in styles.css.",
                ),
                target_file="app.js",
            )
            self.assertEqual(
                _resolve_browser_repair_target(collapsed_verdict, br_spec, mods_map),
                "styles.css",
            )

            html_s = (
                "<!DOCTYPE html><html><head>"
                "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
                "<link rel=\"stylesheet\" href=\"styles.css\">"
                "<script defer src=\"engine.js\"></script>"
                "<script defer src=\"app.js\"></script></head>"
                "<body><main><h1>Kanban</h1><button id=\"add-card\" type=\"button\">Add</button></main></body></html>\n"
            )
            css_s = "* { box-sizing: border-box; }\nbutton { padding: 8px 12px; border: 1px solid #333; }\n"
            engine_s = "globalThis.BoardEngine = { count() { return 0; } };\n"
            app_s = (
                "const btn = document.getElementById('add-card');\n"
                "btn.addEventListener('click', () => {\n"
                "  btn.textContent = String(globalThis.BoardEngine.count());\n"
                "});\n"
            )
            # Topological order: index.html (deps=()), engine.js (deps=()), styles.css (deps=('index.html',)), app.js
            br_client = _ScriptedSwarmClient(
                _resp("- HTML shell"),
                _code_reply("html", html_s),
                _resp("- Attach globalThis.BoardEngine"),
                _code_reply("javascript", engine_s),
                _resp("- Styles"),
                _code_reply("css", css_s),
                _resp("- Wire #add-card"),
                _code_reply("javascript", app_s),
            )
            br_res = run_local_swarm(
                br_root,
                br_spec,
                model="qwen3.5:2b",
                enable_falsifier=False,
                enable_browser_layer=False,
                sandbox_executor=self.sandbox,
                client=br_client,
            )
            self.assertEqual(br_client.remaining_steps, 0)
            self.assertEqual(br_res.status, "verified")
            # engine.js (calls 2 and 3) received Browser logic script rule and passed Layer 3 with globalThis-only!
            for idx in (2, 3):
                self.assertIn(
                    "Browser logic script (loaded via <script defer>): attach namespace ONLY via 'globalThis.<Namespace> = { ... }'",
                    br_client.calls[idx][0][0]["content"],
                )

    def test_probe_timeout_infinite_loop_marks_crash_and_never_enters_best_l3_candidate(self) -> None:
        fast_sandbox = LocalSubprocessSandboxExecutor(timeout_sec=0.3)
        spec = SwarmProjectSpec(
            project_id="planner_timeout",
            prompt="Implement planner.py with plan_waves(tasks: list[str]) -> list[list[str]].",
            modules=(
                ModuleSpec(
                    path="planner.py",
                    responsibility="Export plan_waves(tasks) returning wave list.",
                ),
            ),
        )
        infinite_loop_src = (
            "def plan_waves(tasks: list[str]) -> list[list[str]]:\n"
            "    while True:\n"
            "        pass\n"
        )
        valid_probe = (
            "from planner import plan_waves\n"
            "assert plan_waves(['build']) == [['build']]\n"
        )

        # Case A: Function-falsifier matrix (`enable_function_falsifiers=True`) where every attempt hangs!
        # Must count layer4_falsifier, skip FailureArbitratorAgent, and NEVER accept into best_l3_candidate!
        with TemporaryDirectory(prefix=".local-swarm-timeout-fail-", dir=_REPO_ROOT) as td_a:
            root_a = Path(td_a).resolve()
            client_a = _ScriptedSwarmClient(
                _resp("- Export plan_waves(tasks)"),
                _code_reply("python", infinite_loop_src),
                _code_reply("python", valid_probe),
                # Repair attempt 1 also hangs on the validated_probe (0 extra LLM critic/arbitrator calls!)
                _code_reply("python", infinite_loop_src + "# retry\n"),
            )
            res_a = run_local_swarm(
                root_a,
                spec,
                model="qwen3.5:2b",
                max_repairs_per_module=1,
                enable_function_falsifiers=True,
                sandbox_executor=fast_sandbox,
                client=client_a,
            )
            self.assertEqual(client_a.remaining_steps, 0)
            self.assertEqual(res_a.status, "failed")
            self.assertEqual(res_a.stop_reason, "leaf_verification_failed")
            self.assertEqual(res_a.failed_module, "planner.py")
            self.assertEqual(res_a.role_calls["failure_arbitrator"], 0)
            self.assertGreaterEqual(res_a.layer_catches["layer4_falsifier"], 2)
            self.assertIn(
                "Execution timed out (infinite loop) while testing 'planner.py'",
                res_a.error or "",
            )
            self.assertFalse((root_a / "planner.py").exists())

        # Case B: Clean Attempt 0 passes probe + soft audit defect -> Attempt 1 hangs in infinite loop ->
        # best_l3_candidate preserves Attempt 0 and NEVER overwrites with the timed-out Attempt 1!
        clean_src = (
            "def plan_waves(tasks: list[str]) -> list[list[str]]:\n"
            "    return [list(tasks)] if tasks else []\n"
        )
        with TemporaryDirectory(prefix=".local-swarm-timeout-preserve-", dir=_REPO_ROOT) as td_b:
            root_b = Path(td_b).resolve()
            client_b = _ScriptedSwarmClient(
                _resp("- Export plan_waves(tasks)"),
                _code_reply("python", clean_src),
                _code_reply("python", valid_probe),
                _resp("DEFECT: minor docstring/edge check"),
                _code_reply("python", infinite_loop_src),
            )
            res_b = run_local_swarm(
                root_b,
                spec,
                model="qwen3.5:2b",
                max_repairs_per_module=1,
                enable_semantic_auditor=True,
                sandbox_executor=fast_sandbox,
                client=client_b,
            )
            self.assertEqual(client_b.remaining_steps, 0)
            self.assertEqual(res_b.status, "verified")
            self.assertEqual((root_b / "planner.py").read_text(encoding="utf-8"), clean_src)

    def test_probe_self_error_skipped_without_arbitration_and_pytest_raises_probe_succeeds(self) -> None:
        spec = SwarmProjectSpec(
            project_id="self_err_and_pytest",
            prompt="Implement ledger.py with create_account(reg, code, kind) and post_amount(cents).",
            modules=(
                ModuleSpec(
                    path="ledger.py",
                    responsibility=(
                        "Export create_account(reg, code, kind) and post_amount(cents) raising ValueError on <= 0."
                    ),
                ),
            ),
        )
        clean_ledger = (
            "def create_account(reg: dict, code: str, kind: str) -> dict:\n"
            "    if not code or kind not in ('ASSET', 'LIABILITY', 'REVENUE', 'EXPENSE'):\n"
            "        raise ValueError('invalid account')\n"
            "    return {**reg, code: kind}\n\n"
            "def post_amount(cents: int) -> int:\n"
            "    if isinstance(cents, bool) or cents <= 0:\n"
            "        raise ValueError('cents must be positive')\n"
            "    return cents\n"
        )
        # Probe 1 has a probe-author NameError in <probe> -> skipped with 0 arbitration calls!
        broken_self_error_probe = (
            "from ledger import create_account\n"
            "out = undeclared_probe_helper({}, '1000', 'ASSET')\n"
            "assert out == {'1000': 'ASSET'}\n"
        )
        # Probe 2 uses `with pytest.raises(ValueError):` without `import pytest` -> passes via shim!
        pytest_raises_probe = (
            "from ledger import post_amount\n"
            "assert post_amount(1000) == 1000\n"
            "with pytest.raises(ValueError):\n"
            "    post_amount(-250)\n"
        )
        client = _ScriptedSwarmClient(
            _resp("- Export create_account and post_amount"),
            _code_reply("python", clean_ledger),
            _code_reply("python", broken_self_error_probe),
            _code_reply("python", pytest_raises_probe),
        )
        res = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_function_falsifiers=True,
            sandbox_executor=self.sandbox,
            client=client,
        )
        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(res.status, "verified")
        self.assertEqual(res.role_calls["failure_arbitrator"], 0)
        self.assertEqual(res.role_calls["diagnostic_repair"], 0)
        self.assertEqual(res.layer_catches["layer4_falsifier"], 0)

    def test_spec_certificate_alignment_layer2_and_sibling_context_for_zero_dep_modules(self) -> None:
        spec = SwarmProjectSpec(
            project_id="double_entry_siblings",
            prompt=(
                "Build accounts.py, audit.py, and journal.py where journal entries have "
                "{'tx_id': str, 'lines': [{'code': str, 'side': 'DEBIT'|'CREDIT', 'cents': int}]}."
            ),
            modules=(
                ModuleSpec(
                    path="accounts.py",
                    responsibility="Export `create_account(reg, code, kind)` and `get_account(reg, code)`.",
                    deps=(),
                ),
                ModuleSpec(
                    path="audit.py",
                    responsibility="Export `verify_audit_chain(entries)` over ledger transaction dicts.",
                    deps=(),
                ),
                ModuleSpec(
                    path="journal.py",
                    responsibility=(
                        "Export `record_entry(reg, tx_id, lines)` producing `{'tx_id': tx_id, 'lines': lines}` "
                        "with `'DEBIT'` and `'CREDIT'` sides."
                    ),
                    deps=("accounts.py",),
                ),
            ),
        )

        # Draft 0 of accounts.py omits `get_account` explicitly required by responsibility -> Layer 2 catches it!
        accounts_missing_export = (
            "def create_account(reg: dict, code: str, kind: str) -> dict:\n"
            "    return {**reg, code: kind}\n"
        )
        accounts_complete = (
            "def create_account(reg: dict, code: str, kind: str) -> dict:\n"
            "    return {**reg, code: kind}\n\n"
            "def get_account(reg: dict, code: str) -> str:\n"
            "    return reg[code]\n"
        )
        audit_src = (
            "def verify_audit_chain(entries: list[dict]) -> bool:\n"
            "    return all('tx_id' in e and 'lines' in e for e in entries)\n"
        )
        journal_src = (
            "from accounts import get_account\n"
            "def record_entry(reg: dict, tx_id: str, lines: list[dict]) -> dict:\n"
            "    for ln in lines:\n"
            "        get_account(reg, ln['code'])\n"
            "    return {'tx_id': tx_id, 'lines': list(lines)}\n"
        )

        client = _ScriptedSwarmClient(
            # 1) accounts.py: checklist -> missing `get_account` fails Layer 2 spec alignment -> repaired!
            _resp("- Export create_account and get_account"),
            _code_reply("python", accounts_missing_export),
            _code_reply("python", accounts_complete),
            # 2) audit.py (deps=()!): checklist -> clean draft
            _resp("- Export verify_audit_chain(entries)"),
            _code_reply("python", audit_src),
            # 3) journal.py (deps=('accounts.py',)): checklist -> clean draft
            _resp("- Export record_entry(reg, tx_id, lines)"),
            _code_reply("python", journal_src),
        )
        res = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_interface_architect=False,
            enable_falsifier=False,
            enable_integration_layer=False,
            sandbox_executor=self.sandbox,
            client=client,
        )
        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual(res.status, "verified")
        self.assertGreaterEqual(res.layer_catches["layer2_linker"], 1)
        self.assertEqual(res.role_calls["diagnostic_repair"], 1)

        # Verify audit.py (deps=(), calls 3 and 4) saw BOTH verified sibling `[accounts.py]` AND `Peer Module Specs:` for `[journal.py]` without sibling source file bloat!
        audit_draft_user_prompt = client.calls[4][0][1]["content"]
        self.assertIn("[accounts.py] (python)", audit_draft_user_prompt)
        self.assertIn("Peer Module Specs:", audit_draft_user_prompt)
        self.assertIn("[journal.py]", audit_draft_user_prompt)
        self.assertIn("'DEBIT'", audit_draft_user_prompt)
        self.assertNotIn("Upstream file `accounts.py`", audit_draft_user_prompt)

    def _observed_swarm(self, spec: SwarmProjectSpec, steps, **options):
        """Run a scripted swarm and record each event with the state visible when it fired."""
        events: list[tuple[str, dict, bool, bool]] = []
        state = {"returned": False}

        def observe(event: str, payload: dict) -> None:
            # An assertion here would be swallowed by the telemetry guard, so record and assert afterwards.
            events.append((event, payload, any(self.root.iterdir()), state["returned"]))

        client = _ScriptedSwarmClient(*steps)
        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            client=client,
            event_callback=observe,
            **options,
        )
        state["returned"] = True
        self.assertEqual(client.remaining_steps, 0)
        return result, events

    def test_event_callback_streams_stage_and_layer_catch_events_before_artifacts_persist(self) -> None:
        good_py = "def ok() -> int:\n    return 42\n"
        spec = SwarmProjectSpec(
            project_id="observed",
            prompt="Build good.py.",
            modules=(ModuleSpec(path="good.py", responsibility="Working helper."),),
        )
        result, events = self._observed_swarm(
            spec,
            (
                _resp("- Export ok() -> int"),
                _resp("Here is my prose thoughts without any fenced code block."),
                _code_reply("python", good_py),
            ),
        )

        self.assertEqual(result.status, "verified")
        names = [name for name, *_ in events]
        self.assertEqual(events[0][0], "stage_started")
        self.assertEqual(events[0][1]["node_id"], "swarm:planner")

        positions: dict[str, dict[str, int]] = {}
        for index, (name, payload, *_rest) in enumerate(events):
            if name in {"stage_started", "stage_completed"}:
                positions.setdefault(payload["node_id"], {})[name] = index
        self.assertEqual(set(positions), {"swarm:planner", "swarm:worker:good.py", "swarm:verifier"})
        for node_id, seen in positions.items():
            self.assertLess(seen["stage_started"], seen["stage_completed"], node_id)
        self.assertEqual(names.count("stage_started"), names.count("stage_completed"))
        completed = [payload for name, payload, *_rest in events if name == "stage_completed"]
        self.assertEqual({payload["status"] for payload in completed}, {"completed"})
        self.assertEqual({payload["current_action"] for payload in completed}, {""})

        catches = [event for event in events if event[0] == "layer_catch"]
        self.assertEqual(len(catches), 1)
        catch = catches[0][1]
        self.assertEqual((catch["layer"], catch["count"]), ("layer1_syntax", 1))
        self.assertEqual(catch["node_id"], "swarm:worker:good.py")
        self.assertEqual(catch["summary"], "The candidate did not pass syntax checks.")
        self.assertEqual(catch["target_files"], ["good.py"])

        # Live delivery: the catch fires while candidates are still staged in memory, never after the return.
        self.assertFalse(catches[0][2])
        self.assertFalse(any(returned for *_rest, returned in events))
        self.assertEqual((self.root / "good.py").read_text(encoding="utf-8"), good_py)

    def test_event_callback_completes_every_started_stage_as_failed_when_the_swarm_fails(self) -> None:
        spec = SwarmProjectSpec(
            project_id="observed_failure",
            prompt="Build good.py and broken.py.",
            modules=(
                ModuleSpec(path="good.py", responsibility="Working upstream helper."),
                ModuleSpec(path="broken.py", responsibility="Downstream module.", deps=("good.py",)),
            ),
        )
        impure_py = "import good\nprint('unexpected import side effect')\ndef run() -> int:\n    return good.ok()\n"
        result, events = self._observed_swarm(
            spec,
            (
                _resp("- Export ok() -> int"),
                _code_reply("python", "def ok() -> int:\n    return 42\n"),
                _resp("- Export run() -> int with pure import"),
                _resp("Here is my prose thoughts without any fenced code block."),
                _code_reply("python", impure_py),
            ),
            max_repairs_per_module=1,
        )

        self.assertEqual((result.status, result.stop_reason), ("failed", "leaf_verification_failed"))
        started = [payload["node_id"] for name, payload, *_rest in events if name == "stage_started"]
        completed = {payload["node_id"]: payload for name, payload, *_rest in events if name == "stage_completed"}
        self.assertCountEqual(started, list(completed))
        self.assertEqual(len(started), len(set(started)))
        self.assertEqual(completed["swarm:worker:good.py"]["status"], "completed")
        self.assertEqual(completed["swarm:worker:broken.py"]["status"], "failed")
        self.assertEqual(completed["swarm:worker:broken.py"]["summary"], "Leaf verification failed.")
        self.assertEqual(
            [(payload["layer"], payload["count"]) for name, payload, *_rest in events if name == "layer_catch"],
            [("layer1_syntax", 1), ("layer3_sandbox", 1)],
        )
        self.assertEqual(list(self.root.iterdir()), [])

    def test_event_callback_exceptions_never_disturb_the_swarm(self) -> None:
        good_py = "def ok() -> int:\n    return 42\n"
        spec = SwarmProjectSpec(
            project_id="exploding_observer",
            prompt="Build good.py.",
            modules=(ModuleSpec(path="good.py", responsibility="Working helper."),),
        )
        seen: list[str] = []

        def exploding(event: str, payload: dict) -> None:
            seen.append(event)
            raise RuntimeError("PRIVATE_OBSERVER_FAILURE")

        client = _ScriptedSwarmClient(_resp("- Export ok() -> int"), _code_reply("python", good_py))
        result = run_local_swarm(
            self.root,
            spec,
            model="qwen3.5:2b",
            enable_falsifier=False,
            sandbox_executor=self.sandbox,
            client=client,
            event_callback=exploding,
        )

        self.assertEqual(client.remaining_steps, 0)
        self.assertEqual((result.status, result.stop_reason), ("verified", "completed"))
        self.assertIsNone(result.error)
        self.assertEqual((self.root / "good.py").read_text(encoding="utf-8"), good_py)
        # The observer kept being offered every lifecycle event after its first failure.
        self.assertEqual(seen.count("stage_started"), seen.count("stage_completed"))
        self.assertGreaterEqual(len(seen), 6)

    def test_swarm_telemetry_is_inert_without_an_observer_or_an_active_stage(self) -> None:
        silent = _SwarmTelemetry(None)
        silent.start("planner")
        silent.catch("layer1_syntax", 1)
        silent.finish(None)
        self.assertEqual(silent.active, {})

        seen: list[tuple[str, dict]] = []
        observed = _SwarmTelemetry(lambda event, payload: seen.append((event, payload)))
        observed.catch("layer1_syntax", 1)
        observed.complete("planner")
        self.assertEqual(seen, [])

        observed.start("worker", module="a.py")
        observed.start("worker", module="b.py")
        self.assertEqual([event for event, _ in seen], ["stage_started"])
        self.assertEqual(seen[0][1]["target_files"], ["a.py"])

        observed.finish(None)
        self.assertEqual([event for event, _ in seen], ["stage_started", "stage_completed"])
        self.assertEqual((seen[1][1]["status"], seen[1][1]["summary"]), ("failed", "Stage interrupted."))
        self.assertEqual(observed.active, {})


if __name__ == "__main__":
    unittest.main()
