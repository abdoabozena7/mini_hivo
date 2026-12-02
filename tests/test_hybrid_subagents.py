"""Offline unit and boundary tests for the Multi-Role Local Sub-Agent Suite."""

from __future__ import annotations

from graphlib import TopologicalSorter
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

from hivo.hybrid.subagents import (
    MAX_CHECKLIST_CHARS,
    MAX_DIAGNOSIS_PLAN_CHARS,
    MAX_FALSIFIER_LINES,
    MAX_INTERFACE_CONTRACT_CHARS,
    MAX_UI_SMOKE_ACTIONS,
    MAX_UPSTREAM_FILE_CHARS,
    MAX_UPSTREAM_TOTAL_CHARS,
    AdversarialFalsifierAgent,
    BrowserInteractionAuthor,
    DiagnosticRepairAgent,
    FailureArbitratorAgent,
    FunctionFalsifierAgent,
    IntegrationVerifierAgent,
    InterfaceContractArchitectAgent,
    LeafBuilderAgent,
    RootCauseDiagnosticianAgent,
    SemanticSpecAuditorAgent,
    SpecChecklistAgent,
    TopologyPlannerAgent,
    _extract_fenced_code,
    _fenced_data,
    arbitrate_probe_failure,
    audit_module_semantics,
    compile_leaf_checklist,
    compile_project_interface_contract,
    diagnose_verification_failure,
    draft_module_source,
    generate_falsification_probe,
    generate_function_falsifier_probe,
    generate_integration_probe,
    generate_ui_smoke_actions,
    plan_project_topology,
    repair_module_source,
)
from hivo.hybrid.swarm_types import ModuleSpec, SwarmProjectSpec, UISmokeAction
from hivo.providers import (
    ModelResponse,
    ProviderError,
    RawHttpResponse,
    TokenUsage,
    create_client,
    groq_orchestrator,
    ollama_worker,
)


def _resp(
    content: str,
    *,
    prompt_tokens: int = 80,
    completion_tokens: int = 40,
    latency_ms: float = 12.5,
    finish_reason: str = "stop",
) -> ModelResponse:
    return ModelResponse(
        content=content,
        finish_reason=finish_reason,
        usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
        latency_ms=latency_ms,
        model="qwen3.5:2b",
        provider_type="ollama",
    )


class _ScriptedLocalClient:
    """Deterministic offline double recording messages and kwargs for every call."""

    def __init__(self, *steps: ModelResponse) -> None:
        self._steps = list(steps)
        self.calls: list[tuple[list[dict[str, str]], dict]] = []

    def chat(self, messages, **kwargs) -> ModelResponse:
        self.calls.append((list(messages), dict(kwargs)))
        if not self._steps:
            raise AssertionError("Unexpected extra LLM call on scripted client.")
        return self._steps.pop(0)


class TestFenceAndExtractionUtilities(unittest.TestCase):
    def test_fenced_data_collision_safe_backticks(self) -> None:
        plain = _fenced_data("x = 1\n")
        self.assertEqual(plain, "```\nx = 1\n```")

        nested = _fenced_data("DOC = '''\n```python\npass\n```\n'''")
        self.assertTrue(nested.startswith("````\n"))
        self.assertTrue(nested.endswith("\n````"))

        deep = _fenced_data("``````")
        self.assertTrue(deep.startswith("```````\n"))
        self.assertTrue(deep.endswith("\n```````"))

    def test_extract_fenced_code_accepts_single_block_and_short_sentence(self) -> None:
        clean = "```python\ndef add(a, b):\n    return a + b\n```"
        self.assertEqual(_extract_fenced_code(clean), "def add(a, b):\n    return a + b\n")

        with_sentence = (
            "Updated `accounts.py` to reject bool values:\n"
            "```python\n"
            "def validate_amount(val: int) -> int:\n"
            "    if isinstance(val, bool) or val < 0:\n"
            "        raise ValueError('bad amount')\n"
            "    return val\n"
            "```\n"
            "All listed layer issues are now fixed."
        )
        extracted = _extract_fenced_code(with_sentence)
        self.assertIsNotNone(extracted)
        assert extracted is not None
        self.assertIn("isinstance(val, bool)", extracted)
        self.assertNotIn("Updated `accounts.py`", extracted)

        four_tick = "````python\nTEMPLATE = '''\n```json\n{}\n```\n'''\n````"
        self.assertEqual(
            _extract_fenced_code(four_tick),
            "TEMPLATE = '''\n```json\n{}\n```\n'''\n",
        )

    def test_extract_fenced_code_rejects_diffs_multiple_blocks_and_unclosed(self) -> None:
        self.assertIsNone(_extract_fenced_code("```diff\n-old\n+new\n```"))
        self.assertIsNone(_extract_fenced_code("```patch\n--- a/x.py\n+++ b/x.py\n```"))
        self.assertIsNone(
            _extract_fenced_code(
                "```python\ndiff --git a/accounts.py b/accounts.py\n--- a/accounts.py\n+++ b/accounts.py\n```"
            )
        )
        self.assertIsNone(
            _extract_fenced_code("```\n--- a/accounts.py\n+++ b/accounts.py\n@@ -1 +1 @@\n-x=1\n+x=2\n```")
        )
        self.assertIsNone(
            _extract_fenced_code("```\n--- accounts.py\n+++ accounts.py\n@@ -1 +1 @@\n-x=1\n+x=2\n```")
        )
        self.assertIsNone(
            _extract_fenced_code("```python\nx = 1\n```\nAnd another:\n```python\ny = 2\n```")
        )
        self.assertIsNone(_extract_fenced_code("```python\ndef incomplete():\n    return 1"))
        self.assertIsNone(_extract_fenced_code("```python\n   \n```"))
        self.assertIsNone(_extract_fenced_code("No code block at all."))


class TestTopologyPlannerAgent(unittest.TestCase):
    def test_orders_acyclic_dag_and_enforces_think_false(self) -> None:
        payload = {
            "browser_entry": None,
            "modules": [
                {
                    "path": "ledger_cli.py",
                    "responsibility": "CLI parser and command dispatcher.",
                    "deps": ["accounts.py", "journal.py"],
                    "is_cli": True,
                },
                {
                    "path": "journal.py",
                    "responsibility": "Double-entry posting rules.",
                    "deps": ["accounts.py"],
                    "is_cli": False,
                },
                {
                    "path": "accounts.py",
                    "responsibility": "Account model and balance invariants.",
                    "deps": [],
                    "is_cli": False,
                },
            ],
        }
        client = _ScriptedLocalClient(_resp(json.dumps(payload), prompt_tokens=110, completion_tokens=55))
        spec, metric = plan_project_topology(
            client,
            "ledger-app",
            "Build a double-entry ledger library and CLI.",
            target_files=("accounts.py", "journal.py", "ledger_cli.py"),
        )

        self.assertEqual([m.path for m in spec.modules], ["accounts.py", "journal.py", "ledger_cli.py"])
        self.assertTrue(spec.modules[-1].is_cli)
        self.assertIsNone(spec.browser_entry)
        self.assertEqual(len(client.calls), 1)
        self.assertIs(client.calls[0][1]["think"], False)
        self.assertEqual(metric.role, "topology_planner")
        self.assertEqual(metric.prompt_tokens, 110)
        self.assertEqual(metric.completion_tokens, 55)

    def test_recovers_from_cycle_via_retry_and_accumulates_metrics(self) -> None:
        cyclic = {
            "browser_entry": None,
            "modules": [
                {"path": "a.py", "responsibility": "Module A", "deps": ["b.py"], "is_cli": False},
                {"path": "b.py", "responsibility": "Module B", "deps": ["a.py"], "is_cli": False},
            ],
        }
        valid = {
            "browser_entry": None,
            "modules": [
                {"path": "a.py", "responsibility": "Module A base", "deps": [], "is_cli": False},
                {"path": "b.py", "responsibility": "Module B consumer", "deps": ["a.py"], "is_cli": False},
            ],
        }
        client = _ScriptedLocalClient(
            _resp(json.dumps(cyclic), prompt_tokens=90, completion_tokens=40, latency_ms=10.0),
            _resp(json.dumps(valid), prompt_tokens=120, completion_tokens=45, latency_ms=15.0),
        )
        spec, metric = TopologyPlannerAgent(client).run("pair", "Build A and B.")
        self.assertEqual([m.path for m in spec.modules], ["a.py", "b.py"])
        self.assertEqual(len(client.calls), 2)
        self.assertIn("cycle", client.calls[1][0][1]["content"].lower())
        self.assertEqual(metric.prompt_tokens, 210)
        self.assertEqual(metric.completion_tokens, 85)
        self.assertEqual(metric.latency_ms, 25.0)

    def test_falls_back_deterministically_when_target_files_supplied_and_model_fails_twice(self) -> None:
        missing_file = {
            "browser_entry": None,
            "modules": [
                {"path": "accounts.py", "responsibility": "Account primitives.", "deps": [], "is_cli": False},
                {"path": "journal.py", "responsibility": "Journal entries.", "deps": ["accounts.py"], "is_cli": False},
            ],
        }
        client = _ScriptedLocalClient(
            _resp(json.dumps(missing_file)),
            _resp("{malformed json"),
        )
        targets = ("accounts.py", "journal.py", "ledger_cli.py")
        spec, _ = plan_project_topology(
            client,
            "ledger-fallback",
            "Build ledger system.",
            target_files=targets,
        )
        self.assertEqual(tuple(m.path for m in spec.modules), targets)
        graph = {m.path: m.deps for m in spec.modules}
        self.assertEqual(list(TopologicalSorter(graph).static_order()), list(targets))
        by_path = {m.path: m for m in spec.modules}
        self.assertEqual(by_path["accounts.py"].responsibility, "Account primitives.")
        self.assertTrue(by_path["ledger_cli.py"].is_cli)

        # Browser target fallback sets browser_entry and depends on HTML entry.
        ui_client = _ScriptedLocalClient(_resp("not-json"), _resp("still-not-json"))
        ui_spec, _ = plan_project_topology(
            ui_client,
            "budget-ui",
            "Build browser budget tracker.",
            target_files=("index.html", "styles.css", "app.js"),
        )
        self.assertEqual(ui_spec.browser_entry, "index.html")
        self.assertEqual({m.path for m in ui_spec.modules}, {"index.html", "styles.css", "app.js"})
        ui_graph = {m.path: m.deps for m in ui_spec.modules}
        self.assertEqual(ui_graph["index.html"], ())
        self.assertIn("index.html", ui_graph["app.js"])

    def test_raises_value_error_after_retry_without_target_files(self) -> None:
        cyclic = {
            "browser_entry": None,
            "modules": [
                {"path": "x.py", "responsibility": "X", "deps": ["y.py"], "is_cli": False},
                {"path": "y.py", "responsibility": "Y", "deps": ["x.py"], "is_cli": False},
            ],
        }
        client = _ScriptedLocalClient(_resp(json.dumps(cyclic)), _resp("invalid json"))
        with self.assertRaises(ValueError):
            plan_project_topology(client, "unbounded-fail", "Build project without target hints.")

    def test_deadline_enforcement_raises_provider_error(self) -> None:
        client = _ScriptedLocalClient(_resp("{}"))
        expired = time.monotonic() - 1.0
        with self.assertRaises(ProviderError) as ctx:
            plan_project_topology(client, "expired", "Build app.", deadline=expired)
        self.assertTrue(ctx.exception.deadline_exceeded)
        self.assertEqual(len(client.calls), 0)


class TestChecklistAndBuilderAgents(unittest.TestCase):
    def test_checklist_compiler_strips_code_and_caps_900_chars(self) -> None:
        raw_checklist = (
            "# Contract Checklist\n"
            "* Export `post_entry(ledger, debit, credit, cents)` returning new dict.\n"
            "* Reject `bool` inputs for `cents` (`isinstance(cents, bool)` -> `TypeError`).\n"
            "```python\n"
            "def post_entry(ledger, debit, credit, cents):\n"
            "    return {}\n"
            "```\n"
            + "\n".join(f"- Extra boundary rule #{i}: validate non-empty UTF-8 account identifiers." for i in range(25))
        )
        mod = ModuleSpec(
            path="journal.py",
            responsibility="Double-entry posting logic.",
            deps=("accounts.py",),
            is_cli=False,
        )
        client = _ScriptedLocalClient(_resp(raw_checklist))
        checklist, metric = SpecChecklistAgent(client).run(
            "Build a double-entry ledger.",
            mod,
            ["accounts.py: exports=('Account', 'validate_cents')"],
        )
        self.assertLessEqual(len(checklist), MAX_CHECKLIST_CHARS)
        self.assertNotIn("```", checklist)
        self.assertNotIn("return {}", checklist)
        self.assertTrue(all(line.startswith("- ") for line in checklist.splitlines()))
        self.assertIs(client.calls[0][1]["think"], False)
        self.assertEqual(metric.role, "spec_checklist")
        checklist_sys = client.calls[0][0][0]["content"]
        self.assertIn("Upstream Certificate Summaries", checklist_sys)
        self.assertIn("count `'done'` separately from `'doing'`", checklist_sys)
        self.assertIn("subtract `totalSpent` from `totalBudget`", checklist_sys)
        self.assertIn("mark a node dirty when any of its upstream `deps` is dirty", checklist_sys)
        self.assertIn("`'1000'.isupper()` is `False`", checklist_sys)
        self.assertIn("`type(x) is int`", checklist_sys)
        self.assertIn("keep the full unfiltered master array in memory/`localStorage`", checklist_sys)
        self.assertIn("event delegation on the parent container", checklist_sys)

    def test_leaf_builder_fences_and_bounds_upstream_files(self) -> None:
        mod = ModuleSpec(
            path="report.py",
            responsibility="Aggregate journal balances.",
            deps=("a.py", "b.py", "c.py"),
        )
        upstream = {
            "a.py": "BACKTICKS = '''\n```python\npass\n```\n'''\n" + ("A = 1\n" * 150),
            "b.py": "B = 2\n" * 150,
            "c.py": "C = 3\n" * 600,
        }
        client = _ScriptedLocalClient(
            _resp("```python\nfrom a import A\nfrom b import B\n\ndef summary() -> int:\n    return A + B\n```")
        )
        source, metric = LeafBuilderAgent(client).run(
            "Build reporting module.",
            mod,
            "- Export `summary() -> int`\n- Do not shadow upstream globals.",
            upstream,
            ["a.py: exports=('A',)", "b.py: exports=('B',)", "c.py: exports=('C',)"],
        )
        self.assertEqual(source, "from a import A\nfrom b import B\n\ndef summary() -> int:\n    return A + B\n")
        self.assertEqual(metric.role, "leaf_builder")
        sent_prompt = client.calls[0][0][1]["content"]
        self.assertIn("NEVER copy upstream modules and NEVER redefine or shadow", sent_prompt)
        # Verify `a.py` with inner triple backticks was wrapped in a 4-backtick fence.
        self.assertIn("````\nBACKTICKS", sent_prompt)
        # Verify per-file fair budget (2000 chars for 3 eligible files) omits oversized `c.py` cleanly.
        from hivo.hybrid.subagents import _format_upstream_files

        formatted = _format_upstream_files(mod, upstream)
        self.assertIn("Upstream file `a.py`", formatted)
        self.assertIn("Upstream file `b.py`", formatted)
        self.assertIn(
            "Upstream file `c.py` (READ-ONLY): (full source omitted; use its Upstream Certificate Summary above)",
            formatted,
        )
        self.assertNotIn("C = 3", formatted)
        self.assertLessEqual(len(formatted), MAX_UPSTREAM_TOTAL_CHARS + 500)

    def test_fair_multi_dependency_upstream_allocation_skips_css_and_prevents_broken_snippets(self) -> None:
        from hivo.hybrid.subagents import (
            _MAX_PROMPT_SPEC_CHARS,
            _MAX_USER_PROMPT_CHARS,
            _format_upstream_files,
        )

        self.assertEqual(_MAX_PROMPT_SPEC_CHARS, 4800)

        js_mod = ModuleSpec(
            path="app.js",
            responsibility="Wire DOM controls to store, filter, and render helpers.",
            deps=("index.html", "styles.css", "store.js", "filters.js", "render.js"),
        )
        long_html = (
            "<!DOCTYPE html>\n<html><body><main>\n"
            + "".join(f"  <section id='sec-{i}'>Item {i}</section>\n" for i in range(90))
            + "</main></body></html>\n"
        )
        css_bloat = "\n".join(
            f"#sec-{i} {{ display: flex; padding: 12px; margin: 4px; }}" for i in range(45)
        )
        store_js = (
            "// store.js\n"
            + ("const STORE_SLOT = 1;\n" * 45)
            + "globalThis.Store = { addItem(list, item) { return [...list, item]; } };\n"
        )
        filters_js = (
            "// filters.js\n"
            + ("const FILTER_SLOT = 2;\n" * 45)
            + "globalThis.Filters = { byQuery(list, q) { return list.filter(Boolean); } };\n"
        )
        render_js = (
            "// render.js\n"
            + ("const RENDER_SLOT = 3;\n" * 45)
            + "globalThis.Render = { mountList(el, items) { el.textContent = String(items.length); } };\n"
        )
        upstream = {
            "index.html": long_html,
            "styles.css": css_bloat,
            "store.js": store_js,
            "filters.js": filters_js,
            "render.js": render_js,
        }

        formatted_js = _format_upstream_files(js_mod, upstream)
        # 1) .css raw rules are skipped for .js/.py targets
        self.assertNotIn("styles.css", formatted_js)
        self.assertNotIn("display: flex", formatted_js)
        # 2) Oversized index.html (> 1500 per_file_cap for 4 eligible files) is omitted cleanly with 1-line note
        self.assertIn(
            "Upstream file `index.html` (READ-ONLY): (full source omitted; use its Upstream Certificate Summary above)",
            formatted_js,
        )
        self.assertNotIn("<section id='sec-0'>", formatted_js)
        self.assertNotIn("[truncated]", formatted_js)
        # 3) All 3 JS dependencies (including 4th eligible file render.js!) retain complete unbroken source
        self.assertIn("globalThis.Store = { addItem", formatted_js)
        self.assertIn("globalThis.Filters = { byQuery", formatted_js)
        self.assertIn("globalThis.Render = { mountList", formatted_js)

        # Also verify .css is skipped for .py target
        py_mod = ModuleSpec(path="server.py", responsibility="Backend handler.", deps=("styles.css", "a.py"))
        formatted_py = _format_upstream_files(
            py_mod,
            {"styles.css": css_bloat, "a.py": "def helper() -> int:\n    return 7\n"},
        )
        self.assertNotIn("styles.css", formatted_py)
        self.assertIn("def helper() -> int:", formatted_py)

        # Verify 4,600-char 5-file spec is NOT truncated mid-sentence and user_prompt stays <= 14,000 chars
        long_spec = (
            "Build a 5-file modular browser application:\n"
            + ("Specification requirement line covering module contracts and UI invariants.\n" * 58)
            + "FINAL_SPEC_SENTENCE: preserve exact integer cent totals across reloads."
        )
        self.assertGreater(len(long_spec), 3600)
        self.assertLessEqual(len(long_spec), 4800)

        cert_summaries = [
            f"[mod_{i}.js] (javascript)\n  exports: fn_{i}(x) — {'detail ' * 55}"
            for i in range(4)
        ]
        heavy_upstream = {
            "u1.js": ("const U1 = 1;\n" * 130) + "globalThis.U1 = { run() { return 1; } };\n",
            "u2.js": ("const U2 = 2;\n" * 130) + "globalThis.U2 = { run() { return 2; } };\n",
            "u3.js": ("const U3 = 3;\n" * 130) + "globalThis.U3 = { run() { return 3; } };\n",
        }
        heavy_mod = ModuleSpec(
            path="main.js",
            responsibility="Coordinate U1, U2, and U3 modules without shadowing.",
            deps=("u1.js", "u2.js", "u3.js"),
        )
        client = _ScriptedLocalClient(
            _resp("```javascript\nglobalThis.Main = { ok: true };\n```"),
            _resp("```javascript\nglobalThis.Main = { ok: true };\n```"),
        )
        draft_module_source(
            client,
            long_spec,
            heavy_mod,
            "- Call U1.run(), U2.run(), and U3.run()\n" * 20,
            heavy_upstream,
            cert_summaries,
        )
        draft_prompt = client.calls[0][0][1]["content"]
        self.assertLessEqual(len(draft_prompt), _MAX_USER_PROMPT_CHARS)
        self.assertIn("FINAL_SPEC_SENTENCE: preserve exact integer cent totals across reloads.", draft_prompt)
        self.assertIn("Coordinate U1, U2, and U3 modules without shadowing.", draft_prompt)
        self.assertIn("[mod_0.js] (javascript)", draft_prompt)

        # Verify repair_module_source also trims optional upstream_files first while keeping spec & issues intact
        prior_big = "function broken() {\n" + ("  const step = 1;\n" * 280) + "  return 0;\n}\n"
        repair_issues = [
            f"Layer {i} defect: preserve exact public contract #{i} without regression."
            for i in range(8)
        ]
        repair_module_source(
            client,
            long_spec,
            heavy_mod,
            "- Preserve Main contract\n" * 20,
            prior_big,
            repair_issues,
            heavy_upstream,
        )
        repair_prompt = client.calls[1][0][1]["content"]
        self.assertLessEqual(len(repair_prompt), _MAX_USER_PROMPT_CHARS)
        self.assertIn("FINAL_SPEC_SENTENCE: preserve exact integer cent totals across reloads.", repair_prompt)
        self.assertIn("Coordinate U1, U2, and U3 modules without shadowing.", repair_prompt)
        self.assertIn("Layer 7 defect: preserve exact public contract #7 without regression.", repair_prompt)
        self.assertNotIn("[truncated]\n```", repair_prompt.split("VERIFICATION DEFECTS TO FIX")[1])


class TestFalsifierAndArbitratorAgents(unittest.TestCase):
    def test_falsifier_skips_html_css_and_dom_js_with_zero_metric(self) -> None:
        client = _ScriptedLocalClient()
        html_mod = ModuleSpec(path="index.html", responsibility="App shell.")
        css_mod = ModuleSpec(path="styles.css", responsibility="Layout styles.", deps=("index.html",))
        dom_js_mod = ModuleSpec(path="app.js", responsibility="UI controller.", deps=("index.html",))

        for mod, src in (
            (html_mod, "<!DOCTYPE html><main id='app'></main>"),
            (css_mod, "#app { display: grid; }"),
            (dom_js_mod, "document.getElementById('app').addEventListener('click', () => {});"),
        ):
            probe, metric = generate_falsification_probe(
                client,
                "Build UI.",
                mod,
                "- Render #app",
                src,
                [],
            )
            self.assertIsNone(probe)
            self.assertEqual(metric.prompt_tokens, 0)
            self.assertEqual(metric.completion_tokens, 0)
            self.assertEqual(metric.latency_ms, 0.0)
        self.assertEqual(len(client.calls), 0)

    def test_falsifier_extracts_valid_python_and_node_probes_and_rejects_bad_syntax(self) -> None:
        py_mod = ModuleSpec(path="accounts.py", responsibility="Validate monetary amounts.")
        py_probe = (
            "Here is the adversarial probe:\n"
            "```python\n"
            "import accounts\n"
            "assert accounts.parse_cents('12.50') == 1250\n"
            "try:\n"
            "    accounts.parse_cents(True)\n"
            "except TypeError:\n"
            "    pass\n"
            "else:\n"
            "    raise AssertionError('Accepted bool')\n"
            "```"
        )
        js_mod = ModuleSpec(path="math_util.js", responsibility="Pure discount helper.")
        js_probe = (
            "```javascript\n"
            "const assert = require('node:assert/strict');\n"
            "const { applyDiscount } = require('./math_util.js');\n"
            "assert.equal(applyDiscount(100, 0), 100);\n"
            "assert.throws(() => applyDiscount(-1, 10));\n"
            "```"
        )
        client = _ScriptedLocalClient(
            _resp(py_probe),
            _resp(js_probe),
            _resp("```python\ndef broken(:\n```"),
        )

        out_py, _ = AdversarialFalsifierAgent(client).run(
            "Parse monetary strings and ints; reject booleans.",
            py_mod,
            "- Export parse_cents\n- Reject bool",
            "def parse_cents(x):\n    return int(x)\n",
            [],
        )
        self.assertIsNotNone(out_py)
        assert out_py is not None
        self.assertIn("accounts.parse_cents(True)", out_py)
        self.assertLessEqual(len(out_py.splitlines()), MAX_FALSIFIER_LINES)
        self.assertIn("Target Public Export Certificate:", client.calls[0][0][1]["content"])
        self.assertIn("parse_cents(x)", client.calls[0][0][1]["content"])
        self.assertNotIn("return int(x)", client.calls[0][0][1]["content"])

        out_js, _ = generate_falsification_probe(
            client,
            "Compute non-negative discounts.",
            js_mod,
            "- Export applyDiscount",
            "function applyDiscount(p, d) { return p - d; }\nmodule.exports = { applyDiscount };\n",
            [],
        )
        self.assertIsNotNone(out_js)
        assert out_js is not None
        self.assertIn("node:assert/strict", out_js)

        bad_py, _ = generate_falsification_probe(
            client,
            "Spec",
            py_mod,
            "- Export parse_cents",
            "def parse_cents(x): return 0\n",
            [],
        )
        self.assertIsNone(bad_py)

    def test_arbitrator_distinguishes_candidate_bug_vs_invalid_test(self) -> None:
        mod = ModuleSpec(path="accounts.py", responsibility="Validate monetary amounts.")
        client = _ScriptedLocalClient(
            _resp("CANDIDATE_BUG: `parse_cents(True)` returned 1 instead of raising TypeError because bool subclasses int."),
            _resp("**INVALID_TEST**: Probe called `accounts.format_eur()` which is never mentioned in the specification."),
            _resp("Unclear failure without verdict label."),
        )

        (is_bug_1, diag_1), metric_1 = FailureArbitratorAgent(client).run(
            "Reject boolean inputs with TypeError.",
            mod,
            "def parse_cents(x): return int(x)",
            "import accounts; accounts.parse_cents(True)",
            "AssertionError: bool was accepted",
        )
        self.assertTrue(is_bug_1)
        self.assertIn("TypeError", diag_1)
        self.assertEqual(metric_1.role, "failure_arbitrator")

        (is_bug_2, diag_2), _ = arbitrate_probe_failure(
            client,
            "Only implement parse_cents(x).",
            mod,
            "def parse_cents(x): ...",
            "import accounts; accounts.format_eur(10)",
            "AttributeError: module 'accounts' has no attribute 'format_eur'",
        )
        self.assertFalse(is_bug_2)
        self.assertIn("format_eur", diag_2)

        (is_bug_3, _), _ = arbitrate_probe_failure(
            client,
            "Only implement parse_cents(x).",
            mod,
            "def parse_cents(x): ...",
            "assert False",
            "AssertionError",
        )
        self.assertFalse(is_bug_3)


class TestBrowserAuthorAndDiagnosticRepairAgents(unittest.TestCase):
    def test_ui_smoke_author_filters_unknown_selectors_caps_at_8_and_handles_malformed_json(self) -> None:
        html_cert = (
            "ArtifactCertificate(path='index.html', language='html', "
            "dom_ids=('task-input', 'priority-select', 'done-toggle', 'add-btn', 'clear-btn'), "
            "has_main=True, has_viewport=True)"
        )
        raw_actions = {
            "actions": [
                {"action": "fill", "selector": "#task-input", "value": "Ship v2"},
                {"action": "select", "selector": "#priority-select", "value": "high"},
                {"action": "check", "selector": "#done-toggle", "value": "ignored"},
                {"action": "click", "selector": "#add-btn", "value": ""},
                {"action": "click", "selector": "#hallucinated-id", "value": ""},
                {"action": "click", "selector": ".btn-primary", "value": ""},
                {"action": "hover", "selector": "#add-btn", "value": ""},
                {"action": "reload", "selector": "", "value": ""},
                {"action": "fill", "selector": "#task-input", "value": "Second"},
                {"action": "click", "selector": "#add-btn", "value": ""},
                {"action": "click", "selector": "#clear-btn", "value": ""},
                {"action": "fill", "selector": "#task-input", "value": "Ninth should be capped"},
            ]
        }
        client = _ScriptedLocalClient(
            _resp(json.dumps(raw_actions)),
            _resp("{malformed json output"),
        )

        actions, metric = BrowserInteractionAuthor(client).run("Build task board UI.", html_cert)
        self.assertEqual(metric.role, "browser_interaction_author")
        self.assertEqual(metric.target_file, "index.html")
        self.assertEqual(len(actions), MAX_UI_SMOKE_ACTIONS)
        self.assertEqual(
            actions[:5],
            (
                UISmokeAction(action="fill", selector="#task-input", value="Ship v2"),
                UISmokeAction(action="select", selector="#priority-select", value="high"),
                UISmokeAction(action="check", selector="#done-toggle", value=""),
                UISmokeAction(action="click", selector="#add-btn", value=""),
                UISmokeAction(action="reload", selector="", value=""),
            ),
        )
        for act in actions:
            if act.action != "reload":
                self.assertIn(
                    act.selector,
                    {"#task-input", "#priority-select", "#done-toggle", "#add-btn", "#clear-btn"},
                )

        empty_actions, _ = generate_ui_smoke_actions(client, "Build task board UI.", html_cert)
        self.assertEqual(empty_actions, ())

    def test_diagnostic_repair_places_fenced_prior_source_first_and_issues_last_and_rejects_diffs(self) -> None:
        mod = ModuleSpec(
            path="journal.py",
            responsibility="Post balanced ledger entries.",
            deps=("accounts.py",),
        )
        prior_source = "EXAMPLE = '''\n```text\nraw\n```\n'''\ndef post_entry(x):\n    return x\n"
        issues = [
            "Layer 2 Contract: missing required parameter `cents` in `post_entry`.",
            "Layer 4 Falsifier: boolean `True` was accepted instead of raising `TypeError`.",
        ]
        repaired_reply = (
            "Fixed both issues:\n"
            "```python\n"
            "from accounts import validate_cents\n\n"
            "def post_entry(account: str, cents: int) -> dict:\n"
            "    return {'account': account, 'cents': validate_cents(cents)}\n"
            "```"
        )
        diff_reply = (
            "```diff\n"
            "--- a/journal.py\n"
            "+++ b/journal.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-def post_entry(x):\n"
            "+def post_entry(account, cents):\n"
            "```"
        )
        client = _ScriptedLocalClient(_resp(repaired_reply), _resp(diff_reply))

        repaired, metric = DiagnosticRepairAgent(client).run(
            "Build double-entry journal.",
            mod,
            "- Export post_entry(account, cents)\n- Reject bool cents",
            prior_source,
            issues,
            {"accounts.py": "def validate_cents(c: int) -> int:\n    return c\n"},
        )
        self.assertIsNotNone(repaired)
        assert repaired is not None
        self.assertIn("def post_entry(account: str, cents: int)", repaired)
        self.assertEqual(metric.role, "diagnostic_repair")
        self.assertEqual(client.calls[0][1]["temperature"], 0.25)
        self.assertIs(client.calls[0][1]["think"], False)

        user_prompt = client.calls[0][0][1]["content"]
        self.assertTrue(user_prompt.startswith("Prior Candidate Source for `journal.py`"))
        prior_idx = user_prompt.index("````\nEXAMPLE = '''")
        checklist_idx = user_prompt.index("Module Contract & Edge-Case Checklist:")
        upstream_idx = user_prompt.index("READ-ONLY UPSTREAM MODULES")
        issues_idx = user_prompt.index("VERIFICATION DEFECTS TO FIX (Layers 1–5):")
        self.assertLess(prior_idx, checklist_idx)
        self.assertLess(checklist_idx, upstream_idx)
        self.assertLess(upstream_idx, issues_idx)
        self.assertTrue(
            user_prompt.rstrip().endswith("(NEVER output a unified diff or patch).")
        )

        # Second call returns a unified diff -> must be rejected as None.
        rejected_diff, _ = repair_module_source(
            client,
            "Build double-entry journal.",
            mod,
            "- Export post_entry",
            prior_source,
            issues,
            {},
        )
        self.assertIsNone(rejected_diff)


class TestV2ImportIsolation(unittest.TestCase):
    def test_real_ollama_and_openai_clients_wire_payloads_offline(self) -> None:
        ollama_payloads: list[dict] = []

        def fake_ollama_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
            ollama_payloads.append(payload)
            reply_json = {
                "actions": [
                    {"action": "fill", "selector": "#amount", "value": "42"},
                    {"action": "click", "selector": "#save-btn", "value": ""},
                ]
            }
            body = {
                "model": "qwen3.5:2b",
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 140,
                "eval_count": 35,
                "message": {"role": "assistant", "content": json.dumps(reply_json)},
            }
            return RawHttpResponse(200, json.dumps(body), {})

        ollama_client = create_client(ollama_worker("qwen3.5:2b"), transport=fake_ollama_transport)
        actions, metric = generate_ui_smoke_actions(
            ollama_client,
            "Build expense form.",
            "index.html: DOM IDs: #amount, #save-btn",
        )
        self.assertEqual(len(actions), 2)
        self.assertEqual(ollama_payloads[0]["think"], False)
        self.assertEqual(ollama_payloads[0]["format"]["type"], "object")
        self.assertEqual(metric.prompt_tokens, 140)
        self.assertEqual(metric.completion_tokens, 35)

        openai_payloads: list[dict] = []

        def fake_openai_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
            openai_payloads.append(payload)
            body = {
                "model": "local-vllm",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "```python\ndef ping() -> str:\n    return 'pong'\n```",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 95, "completion_tokens": 18, "total_tokens": 113},
            }
            return RawHttpResponse(200, json.dumps(body), {})

        openai_client = create_client(
            groq_orchestrator("qwen/qwen3.8-27b", think=True),
            api_key="test-dummy-key",
            transport=fake_openai_transport,
        )
        drafted, draft_metric = draft_module_source(
            openai_client,
            "Implement ping.",
            ModuleSpec(path="ping.py", responsibility="Return pong."),
            "- Export ping() -> str",
            {},
            [],
        )
        self.assertEqual(drafted, "def ping() -> str:\n    return 'pong'\n")
        self.assertNotIn("reasoning_effort", openai_payloads[0])
        self.assertEqual(draft_metric.prompt_tokens, 95)
        self.assertEqual(draft_metric.completion_tokens, 18)

    def test_subagents_imports_without_retired_v1_modules(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        code = (
            "import sys\n"
            "allowed = {'hivo.tools', 'hivo.providers', 'hivo.hybrid', 'hivo.benchmarks'}\n"
            "class Guard:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        root = '.'.join(fullname.split('.')[:2])\n"
            "        if fullname == 'mini' or (root.startswith('hivo.') and root not in allowed):\n"
            "            raise ModuleNotFoundError(fullname)\n"
            "sys.meta_path.insert(0, Guard())\n"
            "import hivo.hybrid.subagents as sa\n"
            "assert callable(sa.plan_project_topology)\n"
            "assert callable(sa.repair_module_source)\n"
        )
        res = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-c", code],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


class TestInterfaceArchitectAndIntegrationVerifier(unittest.TestCase):
    def test_compile_project_interface_contract_bounds_output_and_handles_empty(self) -> None:
        spec = SwarmProjectSpec(
            project_id="ledger-5file",
            prompt="Build a 5-file double-entry ledger with CLI JSON reporting.",
            modules=(
                ModuleSpec("accounts.py", "Account registry.", (), False),
                ModuleSpec("journal.py", "Posting engine.", ("accounts.py",), False),
                ModuleSpec("cli.py", "CLI entrypoint.", ("accounts.py", "journal.py"), True),
            ),
            browser_entry=None,
        )
        contract_with_schema = (
            "1) Module Exports:\n"
            "- accounts.py: def create_account(code: str, name: str) -> dict\n"
            "- journal.py: def post_entry(ledger: dict, entry: dict) -> dict\n\n"
            "2) Shared Data Shape:\n"
            "```json\n"
            '{"code": "1010", "balance_cents": 0}\n'
            "```\n\n"
            "3) CLI Exit Codes: exit 0 valid JSON stdout, exit 2 invalid input stderr."
        )
        oversized_contract = "\n".join(
            f"- Rule {i}: preserve exact plain dict keys and integer cents across modules."
            for i in range(60)
        )
        client = _ScriptedLocalClient(
            _resp(contract_with_schema, prompt_tokens=150, completion_tokens=90),
            _resp(oversized_contract),
            _resp("partial cut off", finish_reason="length"),
            _resp("   \n  "),
        )

        out1, metric1 = InterfaceContractArchitectAgent(client).run(spec)
        self.assertEqual(metric1.role, "interface_architect")
        self.assertEqual(metric1.target_file, "")
        self.assertEqual(client.calls[0][1]["temperature"], 0.0)
        self.assertEqual(client.calls[0][1]["max_tokens"], 768)
        self.assertIs(client.calls[0][1]["think"], False)
        self.assertIn("1) Module Exports:", out1)
        self.assertIn('"balance_cents": 0', out1)
        self.assertIn("3) CLI Exit Codes:", out1)
        sent_user = client.calls[0][0][1]["content"]
        self.assertIn("cli.py (is_cli=True, deps=['accounts.py', 'journal.py'])", sent_user)

        out2, _ = compile_project_interface_contract(client, spec)
        self.assertTrue(out2)
        self.assertLessEqual(len(out2), MAX_INTERFACE_CONTRACT_CHARS)

        out_trunc, _ = compile_project_interface_contract(client, spec)
        self.assertEqual(out_trunc, "")

        out_blank, _ = compile_project_interface_contract(client, spec)
        self.assertEqual(out_blank, "")

    def test_interface_contract_propagates_with_prompt_budget_discipline(self) -> None:
        from hivo.hybrid.subagents import _MAX_USER_PROMPT_CHARS

        mod = ModuleSpec(
            path="journal.py",
            responsibility="Post balanced entries.",
            deps=("accounts.py",),
        )
        contract = (
            "1) Exports: post_entry(ledger, entry) -> dict\n"
            "2) Shape: ```json\n{\"debit\": \"1010\", \"cents\": 500}\n```\n"
            "3) Reject bool for cents with TypeError."
        )
        long_spec = "Specification requirement line.\n" * 140
        heavy_upstream = {"accounts.py": "def validate_cents(x: int) -> int:\n    return x\n" * 110}

        client = _ScriptedLocalClient(
            _resp("- Export post_entry(ledger, entry)"),
            _resp("```python\ndef post_entry(ledger, entry):\n    return ledger\n```"),
            _resp("```python\nimport journal\nassert callable(journal.post_entry)\n```"),
            _resp("PASS: matches specification"),
            _resp("```python\ndef post_entry(ledger, entry):\n    return dict(ledger)\n```"),
        )

        compile_leaf_checklist(
            client,
            long_spec,
            mod,
            ["accounts.py: validate_cents(x)"],
            interface_contract=contract,
        )
        draft_module_source(
            client,
            long_spec,
            mod,
            "- Export post_entry",
            heavy_upstream,
            ["accounts.py: validate_cents(x)"],
            interface_contract=contract,
        )
        generate_falsification_probe(
            client,
            long_spec,
            mod,
            "- Export post_entry",
            "def post_entry(ledger, entry):\n    return ledger\n",
            ["accounts.py: validate_cents(x)"],
            interface_contract=contract,
        )
        SemanticSpecAuditorAgent(client).run(
            long_spec,
            mod,
            "- Export post_entry",
            "def post_entry(ledger, entry):\n    return ledger\n" * 120,
            ["accounts.py: validate_cents(x)"],
            interface_contract=contract,
        )
        repair_module_source(
            client,
            long_spec,
            mod,
            "- Export post_entry",
            "def post_entry(ledger, entry):\n    return ledger\n" * 140,
            ["Layer 4: bool accepted"],
            heavy_upstream,
            interface_contract=contract,
        )

        self.assertEqual(len(client.calls), 5)
        for idx, (messages, _) in enumerate(client.calls):
            user_text = messages[1]["content"]
            self.assertIn("Project Interface Contract:\n````\n", user_text, f"call {idx}")
            self.assertIn("Reject bool for cents with TypeError.", user_text, f"call {idx}")
            self.assertLessEqual(len(user_text), _MAX_USER_PROMPT_CHARS, f"call {idx}")

    def test_generate_integration_probe_covers_python_node_and_browser_pure_logic(self) -> None:
        # 1. Python project with CLI module
        py_spec = SwarmProjectSpec(
            project_id="py-ledger",
            prompt="Double-entry ledger and CLI.",
            modules=(
                ModuleSpec("accounts.py", "Accounts.", (), False),
                ModuleSpec("ledger_cli.py", "CLI.", ("accounts.py",), True),
            ),
        )
        # 2. Pure Node project with CLI module
        node_spec = SwarmProjectSpec(
            project_id="node-tasks",
            prompt="Task graph and CLI.",
            modules=(
                ModuleSpec("graph.js", "DAG topological sort.", (), False),
                ModuleSpec("cli.js", "Node CLI.", ("graph.js",), True),
            ),
            browser_entry=None,
        )
        # 3. Browser project with 2 pure logic JS modules + 1 DOM JS module
        browser_spec = SwarmProjectSpec(
            project_id="kanban-ui",
            prompt="Kanban board with engine and metrics.",
            modules=(
                ModuleSpec("index.html", "Markup.", (), False),
                ModuleSpec("styles.css", "Styles.", ("index.html",), False),
                ModuleSpec("engine.js", "Pure board state.", (), False),
                ModuleSpec("metrics.js", "Pure metrics.", ("engine.js",), False),
                ModuleSpec("app.js", "DOM controller.", ("index.html", "engine.js", "metrics.js"), False),
            ),
            browser_entry="index.html",
        )
        # 4. Browser project with ZERO pure logic JS modules (all JS depends on index.html)
        dom_only_spec = SwarmProjectSpec(
            project_id="dom-only",
            prompt="Simple counter.",
            modules=(
                ModuleSpec("index.html", "Markup.", (), False),
                ModuleSpec("app.js", "DOM wiring.", ("index.html",), False),
            ),
            browser_entry="index.html",
        )

        client = _ScriptedLocalClient(
            _resp("```python\nimport accounts, subprocess, sys\nassert hasattr(accounts, 'x') or True\n```"),
            _resp("```python\ndef broken(:\n```"),
            _resp("```javascript\nconst assert = require('node:assert/strict');\nassert.equal(1, 1);\n```"),
            _resp(
                "```javascript\n"
                "const assert = require('node:assert/strict');\n"
                "require('./engine.js');\nrequire('./metrics.js');\n"
                "assert.ok(globalThis.KanbanEngine);\n"
                "```"
            ),
        )

        py_probe, py_metric = IntegrationVerifierAgent(client).run(
            py_spec,
            ["accounts.py: exports=('create_account',)"],
            interface_contract="accounts.py exports create_account(id)",
        )
        self.assertIsNotNone(py_probe)
        self.assertEqual(py_metric.role, "integration_verifier")
        self.assertEqual(py_metric.target_file, "__integration__")
        self.assertIn("subprocess.run", client.calls[0][0][0]["content"])
        self.assertIn("ledger_cli.py", client.calls[0][0][0]["content"])
        self.assertIn("Project Interface Contract:", client.calls[0][0][1]["content"])

        bad_py_probe, _ = generate_integration_probe(client, py_spec, [])
        self.assertIsNone(bad_py_probe)

        node_probe, _ = generate_integration_probe(client, node_spec, [])
        self.assertIsNotNone(node_probe)
        self.assertIn("spawnSync", client.calls[2][0][0]["content"])
        self.assertIn("node:assert/strict", client.calls[2][0][0]["content"])

        browser_probe, _ = generate_integration_probe(client, browser_spec, [])
        self.assertIsNotNone(browser_probe)
        browser_sys = client.calls[3][0][0]["content"]
        browser_usr = client.calls[3][0][1]["content"]
        self.assertIn("./engine.js", browser_sys)
        self.assertIn("./metrics.js", browser_sys)
        self.assertNotIn("./app.js", browser_sys)
        self.assertNotIn("app.js (", browser_usr)
        self.assertIn("globalThis.<Namespace>", browser_sys)

        # Zero pure logic JS modules -> returns (None, zero_metric) WITHOUT making an LLM call!
        calls_before = len(client.calls)
        skipped_probe, skipped_metric = generate_integration_probe(client, dom_only_spec, [])
        self.assertIsNone(skipped_probe)
        self.assertEqual(len(client.calls), calls_before)
        self.assertEqual(skipped_metric.role, "integration_verifier")
        self.assertEqual(skipped_metric.target_file, "__integration__")
        self.assertEqual(skipped_metric.prompt_tokens, 0)
        self.assertEqual(skipped_metric.completion_tokens, 0)

    def test_ui_smoke_author_prompt_enforces_stateful_add_and_reload_without_reset(self) -> None:
        client = _ScriptedLocalClient(
            _resp(
                json.dumps(
                    {
                        "actions": [
                            {"action": "fill", "selector": "#title-input", "value": "Sample Item"},
                            {"action": "fill", "selector": "#amount-input", "value": "25.50"},
                            {"action": "click", "selector": "#add-btn", "value": ""},
                            {"action": "reload", "selector": "", "value": ""},
                        ]
                    }
                )
            )
        )
        actions, _ = generate_ui_smoke_actions(
            client,
            "Build persistent expense tracker.",
            "index.html: dom_ids=('title-input', 'amount-input', 'add-btn', 'reset-btn')",
        )
        self.assertEqual(actions[-1], UISmokeAction(action="reload", selector="", value=""))
        sys_prompt = client.calls[0][0][0]["content"]
        self.assertIn("25.50", sys_prompt)
        self.assertIn("WITHOUT clicking reset/clear/delete right before 'reload'", sys_prompt)

    def test_runtime_scoped_interface_contract_for_python_browser_and_node(self) -> None:
        py_spec = SwarmProjectSpec(
            project_id="agenda-slots",
            prompt="Build clock.py and cli.py in Python.",
            modules=(
                ModuleSpec("clock.py", "Slot parsing.", (), False),
                ModuleSpec("cli.py", "CLI entrypoint.", ("clock.py",), True),
            ),
            browser_entry=None,
        )
        browser_spec = SwarmProjectSpec(
            project_id="kanban-board",
            prompt="Build index.html, board_engine.js, and app.js.",
            modules=(
                ModuleSpec("index.html", "Board HTML.", (), False),
                ModuleSpec("board_engine.js", "Pure board state.", (), False),
                ModuleSpec("app.js", "DOM controller.", ("index.html", "board_engine.js"), False),
            ),
            browser_entry="index.html",
        )
        node_spec = SwarmProjectSpec(
            project_id="dep-graph",
            prompt="Build graph.js and cli.js in Node CommonJS.",
            modules=(
                ModuleSpec("graph.js", "DAG topological sort.", (), False),
                ModuleSpec("cli.js", "CLI runner.", ("graph.js",), True),
            ),
            browser_entry=None,
        )

        contaminated_py_reply = (
            "1) Module Exports:\n"
            "- clock.py: def parse_minutes(hhmm: str) -> int\n"
            "- CommonJS exports: exports = { parse_minutes }\n"
            "- Node fallback: module.exports = { parse_minutes }\n"
            "- Browser global: globalThis.Clock = { parse_minutes }\n"
            "- Consumer import: const { parse_minutes } = require('./clock')\n"
            "```python\n"
            "def parse_minutes(hhmm: str) -> int:\n"
            "    return 0\n"
            "```\n"
            "2) Validation: raise ValueError on invalid HH:MM; cli.py exits 2 on bad args."
        )
        browser_reply_with_code = (
            "1) Browser Globals:\n"
            "- board_engine.js: globalThis.BoardEngine = { createBoard, addCard }\n"
            "```javascript\n"
            "globalThis.BoardEngine = { broken: true };\n"
            "```\n"
            "2) DOM IDs & Storage: #card-title, #add-card, localStorage key 'kanban_v1'."
        )
        node_reply_with_code = (
            "1) CommonJS Exports:\n"
            "- graph.js: module.exports = { sortGraph }\n"
            "```js\n"
            "const { Map } = require('util');\n"
            "```\n"
            "2) Shared Data: plain {} adjacency objects and [] string arrays."
        )

        client = _ScriptedLocalClient(
            _resp(contaminated_py_reply),
            _resp(browser_reply_with_code),
            _resp(node_reply_with_code),
        )

        py_contract, _ = compile_project_interface_contract(client, py_spec)
        py_sys_prompt = client.calls[0][0][0]["content"]
        self.assertIn("def", py_sys_prompt)
        self.assertIn("ValueError", py_sys_prompt)
        self.assertIn("argparse", py_sys_prompt)
        for forbidden in ("module.exports", "CommonJS", "globalThis", "Map", "require("):
            self.assertNotIn(forbidden, py_sys_prompt)
            self.assertNotIn(forbidden, py_contract)
        self.assertNotIn("```", py_contract)
        self.assertNotIn("return 0", py_contract)
        self.assertIn("def parse_minutes(hhmm: str) -> int", py_contract)
        self.assertIn("raise ValueError on invalid HH:MM", py_contract)

        browser_contract, _ = compile_project_interface_contract(client, browser_spec)
        browser_sys_prompt = client.calls[1][0][0]["content"]
        self.assertIn("globalThis.<Namespace>", browser_sys_prompt)
        self.assertIn(".toFixed(2)", browser_sys_prompt)
        self.assertIn("localStorage", browser_sys_prompt)
        self.assertIn("NEVER use `require(...)` or `module.exports`", browser_sys_prompt)
        self.assertNotIn("```", browser_contract)
        self.assertNotIn("broken: true", browser_contract)
        self.assertIn("globalThis.BoardEngine", browser_contract)

        node_contract, _ = compile_project_interface_contract(client, node_spec)
        node_sys_prompt = client.calls[2][0][0]["content"]
        self.assertIn("module.exports = { ... }", node_sys_prompt)
        self.assertIn("require('./...')", node_sys_prompt)
        self.assertIn("NEVER destructure them from `require(...)`", node_sys_prompt)
        self.assertNotIn("globalThis", node_sys_prompt)
        self.assertNotIn("```", node_contract)
        self.assertNotIn("require('util')", node_contract)
        self.assertIn("module.exports = { sortGraph }", node_contract)

    def test_repair_module_source_omits_interface_contract_on_force_fresh_redraft(self) -> None:
        mod = ModuleSpec(
            path="journal.py",
            responsibility="Post balanced entries.",
            deps=("accounts.py",),
        )
        contract = "1) Unverified Contract Hint: post_entry(ledger, raw_tuple) -> dict"
        client = _ScriptedLocalClient(
            _resp("```python\ndef post_entry(ledger, entry):\n    return dict(ledger)\n```"),
            _resp("```python\ndef post_entry(ledger, entry):\n    return dict(ledger)\n```"),
        )

        repair_module_source(
            client,
            "Build journal.py.",
            mod,
            "- Export post_entry(ledger, entry)",
            "def post_entry(ledger, entry):\n    return None\n",
            ["Layer 4: returned None instead of dict"],
            {"accounts.py": "def check_acct(x):\n    return x\n"},
            interface_contract=contract,
            force_fresh_redraft=False,
        )
        normal_prompt = client.calls[0][0][1]["content"]
        self.assertIn("Project Interface Contract:", normal_prompt)
        self.assertIn("Unverified Contract Hint", normal_prompt)

        repair_module_source(
            client,
            "Build journal.py.",
            mod,
            "- Export post_entry(ledger, entry)",
            "def post_entry(ledger, entry):\n    return None\n",
            ["Layer 4: returned None instead of dict"],
            {"accounts.py": "def check_acct(x):\n    return x\n"},
            interface_contract=contract,
            force_fresh_redraft=True,
        )
        redraft_prompt = client.calls[1][0][1]["content"]
        self.assertNotIn("Project Interface Contract:", redraft_prompt)
        self.assertNotIn("Unverified Contract Hint", redraft_prompt)
        self.assertIn("Upstream file `accounts.py` (READ-ONLY):", redraft_prompt)
        self.assertIn("Layer 4: returned None instead of dict", redraft_prompt)

    def test_ui_smoke_actions_normalizes_type_and_input_synonyms_to_fill(self) -> None:
        html_cert = "index.html: dom_ids=('card-title', 'card-points', 'add-card')"
        raw_payload = {
            "actions": [
                {"action": "type", "selector": "#card-title", "value": "Task 1"},
                {"action": "INPUT", "selector": "#card-points", "value": 5},
                {"action": "type", "selector": "#unknown-id", "value": "Dropped"},
                {"action": "input", "selector": "card-title", "value": "Bare selector dropped"},
                {"action": "click", "selector": "#add-card", "value": ""},
                {"action": "reload", "selector": "", "value": ""},
            ]
        }
        client = _ScriptedLocalClient(_resp(json.dumps(raw_payload)))
        actions, _ = generate_ui_smoke_actions(client, "Build Kanban board.", html_cert)
        self.assertEqual(
            actions,
            (
                UISmokeAction(action="fill", selector="#card-title", value="Task 1"),
                UISmokeAction(action="fill", selector="#card-points", value="5"),
                UISmokeAction(action="click", selector="#add-card", value=""),
                UISmokeAction(action="reload", selector="", value=""),
            ),
        )


class TestFunctionFalsifierAndRootCauseDiagnostician(unittest.TestCase):
    def test_generate_function_falsifier_probe_python_commonjs_and_browser_namespace(self) -> None:
        py_mod = ModuleSpec(
            path="journal.py",
            responsibility="Post balanced journal entries over upstream accounts.",
            deps=("accounts.py",),
        )
        cjs_mod = ModuleSpec(
            path="planner.js",
            responsibility="Schedule topological execution waves from a validated task Map.",
            deps=("graph.js",),
        )
        ns_mod = ModuleSpec(
            path="store.js",
            responsibility="Export globalThis.Store.addItem(items, item) without mutating items.",
            deps=(),
        )

        client = _ScriptedLocalClient(
            _resp(
                "```python\n"
                "from accounts import create_account\n"
                "from journal import post_entry\n"
                "acct = create_account('1000', 'Cash')\n"
                "out = post_entry(acct, 250)\n"
                "assert out['balance_cents'] == 250 and acct['balance_cents'] == 0\n"
                "```"
            ),
            _resp(
                "```javascript\n"
                "const assert = require('node:assert/strict');\n"
                "const { buildTaskGraph } = require('./graph.js');\n"
                "const { planWaves } = require('./planner.js');\n"
                "const g = buildTaskGraph([{ id: '1000', deps: [] }]);\n"
                "assert.deepEqual(planWaves(g), [['1000']]);\n"
                "```"
            ),
            _resp(
                "```javascript\n"
                "const assert = require('node:assert/strict');\n"
                "require('./store.js');\n"
                "const addItem = globalThis.Store.addItem;\n"
                "const orig = [];\n"
                "const next = addItem(orig, { id: '1000', cents: 500 });\n"
                "assert.equal(next.length, 1);\n"
                "assert.equal(orig.length, 0);\n"
                "```"
            ),
            _resp("```python\ndef broken_syntax(:\n```"),
        )

        py_probe, py_metric = FunctionFalsifierAgent(client).run(
            "Build a double-entry ledger allowing alphanumeric and digit-only codes like '1000'.",
            py_mod,
            "post_entry",
            "(acct: dict, cents: int) -> dict",
            "- Export post_entry(acct, cents) -> dict\n- Reject bool cents",
            ["[accounts.py] (python) exports: create_account(code, name)"],
            interface_contract="accounts.create_account(code, name) -> dict",
        )
        self.assertIsNotNone(py_probe)
        self.assertEqual(py_metric.role, "function_falsifier")
        self.assertEqual(py_metric.target_file, "journal.py")
        self.assertIs(client.calls[0][1]["think"], False)
        py_sys = client.calls[0][0][0]["content"]
        py_usr = client.calls[0][0][1]["content"]
        self.assertIn("<= 25 lines", py_sys)
        self.assertIn("ZERO docstrings", py_sys)
        self.assertIn("'1000'", py_sys)
        self.assertIn("from journal import post_entry", py_sys)
        self.assertIn("Target Function Under Test: post_entry(acct: dict, cents: int) -> dict", py_usr)
        self.assertIn("Project Interface Contract:", py_usr)

        cjs_probe, cjs_metric = generate_function_falsifier_probe(
            client,
            "Build graph.js and planner.js.",
            cjs_mod,
            "planWaves",
            "(graph)",
            "- Export planWaves(graph)",
            ["[graph.js] (javascript) exports: buildTaskGraph(tasks)"],
        )
        self.assertIsNotNone(cjs_probe)
        self.assertEqual(cjs_metric.role, "function_falsifier")
        cjs_sys = client.calls[1][0][0]["content"]
        self.assertIn("const { planWaves } = require('./planner.js');", cjs_sys)
        self.assertIn("'./graph.js'", cjs_sys)
        self.assertIn("buildTaskGraph(tasks)", cjs_sys)

        ns_probe, _ = generate_function_falsifier_probe(
            client,
            "Build store.js.",
            ns_mod,
            "Store.addItem",
            "(items, item)",
            "- Export globalThis.Store.addItem",
            [],
        )
        self.assertIsNotNone(ns_probe)
        ns_sys = client.calls[2][0][0]["content"]
        self.assertIn("require('./store.js'); const addItem = globalThis.Store.addItem;", ns_sys)
        self.assertIn("globalThis.Store.addItem", ns_sys)

        bad_py, _ = generate_function_falsifier_probe(
            client,
            "Spec",
            py_mod,
            "post_entry",
            "(acct, cents)",
            "- Export post_entry",
            [],
        )
        self.assertIsNone(bad_py)

        # Skipping non-code files or empty export_name consumes 0 LLM calls.
        before_skip = len(client.calls)
        skip_html, skip_metric = generate_function_falsifier_probe(
            client,
            "Spec",
            ModuleSpec("index.html", "Shell"),
            "main",
            "()",
            "",
            [],
        )
        skip_empty, _ = generate_function_falsifier_probe(
            client,
            "Spec",
            py_mod,
            "   ",
            "()",
            "",
            [],
        )
        self.assertIsNone(skip_html)
        self.assertIsNone(skip_empty)
        self.assertEqual(skip_metric.prompt_tokens, 0)
        self.assertEqual(len(client.calls), before_skip)

    def test_diagnose_verification_failure_and_repair_patch_plan_wiring(self) -> None:
        mod = ModuleSpec(
            path="planner.js",
            responsibility="Accept an already-built task Map from graph.buildTaskGraph and return wave arrays.",
            deps=("graph.js",),
        )
        long_prior = "\n".join(
            [
                "const { buildTaskGraph } = require('./graph.js');",
                "function planWaves(taskMap) {",
                "  const rebuilt = buildTaskGraph(taskMap);",
                "  return Array.from(rebuilt.keys());",
                "}",
                *[f"// padding line {i} to exceed 4500 chars {'x' * 55}" for i in range(80)],
                "module.exports = { planWaves };",
            ]
        )
        self.assertGreater(len(long_prior), 4500)

        raw_diag_with_fences = (
            "```markdown\n"
            "- Line 3: `planWaves` re-calls `buildTaskGraph(taskMap)` on an already-validated `Map`, throwing `Error: Invalid input`.\n"
            "- Operate directly on `taskMap` (`taskMap instanceof Map`) to group zero-indegree wave arrays.\n"
            "```\n"
            "```javascript\n"
            "function planWaves(taskMap) { return []; }\n"
            "```\n"
            "- Preserve `module.exports = { planWaves }` export signature unchanged.\n"
            + ("- Extra verbose bullet " + ("y" * 620))
        )
        client = _ScriptedLocalClient(
            _resp(raw_diag_with_fences, prompt_tokens=200, completion_tokens=70),
            _resp("```javascript\nfunction planWaves(taskMap) { return []; }\nmodule.exports = { planWaves };\n```"),
            _resp("```javascript\nfunction planWaves(taskMap) { return []; }\nmodule.exports = { planWaves };\n```"),
            _resp("```javascript\nfunction planWaves(taskMap) { return []; }\nmodule.exports = { planWaves };\n```"),
        )

        plan, diag_metric = RootCauseDiagnosticianAgent(client).run(
            "Build graph.js and planner.js.",
            mod,
            long_prior,
            ["Error: Invalid input: tasks must be an array at buildTaskGraph (graph.js:4) at planWaves (planner.js:3)"],
            ["[graph.js] (javascript) exports: buildTaskGraph(tasks)"],
        )
        self.assertEqual(diag_metric.role, "root_cause_diagnostician")
        self.assertEqual(diag_metric.target_file, "planner.js")
        self.assertEqual(client.calls[0][1]["temperature"], 0.0)
        self.assertEqual(client.calls[0][1]["max_tokens"], 280)
        self.assertIs(client.calls[0][1]["think"], False)

        diag_user_prompt = client.calls[0][0][1]["content"]
        self.assertIn("  1 | const { buildTaskGraph } = require('./graph.js');", diag_user_prompt)
        self.assertIn("  3 |   const rebuilt = buildTaskGraph(taskMap);", diag_user_prompt)
        self.assertIn("... [truncated]", diag_user_prompt)
        numbered_block = diag_user_prompt.split("Numbered Prior Source for `planner.js` (DATA ONLY):\n```\n", 1)[1].split("\n```", 1)[0]
        self.assertLessEqual(len(numbered_block), 4500)

        self.assertLessEqual(len(plan), MAX_DIAGNOSIS_PLAN_CHARS)
        self.assertNotIn("```", plan)
        self.assertNotIn("function planWaves(taskMap) { return []; }", plan)
        self.assertIn("Line 3:", plan)
        self.assertIn("Preserve `module.exports = { planWaves }`", plan)

        # Verify concise token rules in draft_module_source & repair_module_source + ROOT-CAUSE PATCH PLAN injection.
        draft_module_source(client, "Build planner.js.", mod, "- Export planWaves", {}, [])
        draft_sys = client.calls[1][0][0]["content"]
        self.assertIn("put 100% of token budget into complete, accurate implementation logic", draft_sys)
        self.assertIn("Respect the exact parameter types specified in Module Responsibility", draft_sys)

        DiagnosticRepairAgent(client).run(
            "Build planner.js.",
            mod,
            "- Export planWaves(taskMap)",
            "function planWaves(taskMap) {}\n",
            ["Layer 4: failed wave ordering"],
            {},
            diagnosis_plan=plan,
            force_fresh_redraft=False,
        )
        repair_sys = client.calls[2][0][0]["content"]
        repair_usr = client.calls[2][0][1]["content"]
        self.assertIn("put 100% of token budget into complete, accurate implementation logic", repair_sys)
        self.assertIn(f"ROOT-CAUSE PATCH PLAN:\n{plan}\n\nFix EVERY defect listed above", repair_usr)

        repair_module_source(
            client,
            "Build planner.js.",
            mod,
            "- Export planWaves(taskMap)",
            "function planWaves(taskMap) {}\n",
            ["Layer 4: failed wave ordering"],
            {},
            diagnosis_plan=plan,
            force_fresh_redraft=True,
        )
        redraft_usr = client.calls[3][0][1]["content"]
        self.assertNotIn("ROOT-CAUSE PATCH PLAN:", redraft_usr)

    def test_runtime_exact_export_rules_asymmetric_falsifiers_and_filter_safe_smoke(self) -> None:
        from hivo.hybrid.subagents import _module_runtime_rule

        pure_js_mod = ModuleSpec(
            path="manifest_io.js",
            responsibility="Read and validate build manifest JSON files.",
            deps=(),
            is_cli=False,
        )
        cli_js_mod = ModuleSpec(
            path="build_cli.js",
            responsibility="CLI entrypoint running the build scheduler.",
            deps=("manifest_io.js",),
            is_cli=True,
        )
        cli_py_mod = ModuleSpec(
            path="ledger_cli.py",
            responsibility="CLI entrypoint running ledger reports.",
            deps=("accounts.py",),
            is_cli=True,
        )

        node_rule = _module_runtime_rule(pure_js_mod, is_browser_project=False)
        self.assertIn("Node.js CommonJS module: export ONLY via 'module.exports = { ... }'", node_rule)
        self.assertIn('const { ... } = require("./...")', node_rule)
        self.assertIn("NEVER attach exports to 'globalThis'", node_rule)

        browser_rule = _module_runtime_rule(pure_js_mod, is_browser_project=True)
        self.assertIn(
            "Browser logic script (loaded via <script defer>): attach namespace ONLY via 'globalThis.<Namespace> = { ... }'",
            browser_rule,
        )
        self.assertIn("NEVER use 'require(...)', 'module.exports', or ES 'import'/'export'", browser_rule)

        general_rule = _module_runtime_rule(pure_js_mod, is_browser_project=None)
        self.assertIn("globalThis.<Namespace> = { ... }", general_rule)
        self.assertIn("module.exports = { ... }", general_rule)

        cli_js_rule = _module_runtime_rule(cli_js_mod, is_browser_project=False)
        self.assertIn(
            "Invoke the CLI main logic at top level (`if __name__ == '__main__': main()` in Python, or `main();` in Node.js) so running the file executes the CLI immediately.",
            cli_js_rule,
        )
        cli_py_rule = _module_runtime_rule(cli_py_mod, is_browser_project=False)
        self.assertIn(
            "Invoke the CLI main logic at top level (`if __name__ == '__main__': main()` in Python, or `main();` in Node.js) so running the file executes the CLI immediately.",
            cli_py_rule,
        )

        # Verify compile_leaf_checklist, draft_module_source, and repair_module_source forward is_browser_project.
        client = _ScriptedLocalClient(
            _resp("- Export readJsonFile via module.exports"),
            _resp("```javascript\nmodule.exports = { readJsonFile() {} };\n```"),
            _resp("```javascript\nmodule.exports = { readJsonFile() {} };\n```"),
            _resp("- Attach globalThis.BoardEngine"),
            _resp("```javascript\nglobalThis.BoardEngine = { createBoard() {} };\n```"),
            _resp("```javascript\nglobalThis.BoardEngine = { createBoard() {} };\n```"),
            _resp("```python\nimport accounts\nassert True\n```"),
            _resp("```python\nfrom accounts import verify_chain\nassert True\n```"),
            _resp(
                json.dumps(
                    {
                        "actions": [
                            {"action": "fill", "selector": "#card-title", "value": "Sample Item"},
                            {"action": "click", "selector": "#add-card", "value": ""},
                            {"action": "select", "selector": "#column-filter", "value": "todo"},
                            {"action": "select", "selector": "#column-filter", "value": "all"},
                            {"action": "reload", "selector": "", "value": ""},
                        ]
                    }
                )
            ),
        )

        compile_leaf_checklist(client, "Build Node scheduler.", pure_js_mod, [], is_browser_project=False)
        draft_module_source(client, "Build Node scheduler.", pure_js_mod, "- Export", {}, [], is_browser_project=False)
        repair_module_source(
            client,
            "Build Node scheduler.",
            pure_js_mod,
            "- Export",
            "globalThis.manifest_io = {};\n",
            ["left module.exports empty"],
            {},
            is_browser_project=False,
        )
        for call_idx in (0, 1, 2):
            self.assertIn(
                "Node.js CommonJS module: export ONLY via 'module.exports = { ... }'",
                client.calls[call_idx][0][0]["content"],
            )

        compile_leaf_checklist(client, "Build Kanban UI.", pure_js_mod, [], is_browser_project=True)
        draft_module_source(client, "Build Kanban UI.", pure_js_mod, "- Export", {}, [], is_browser_project=True)
        repair_module_source(
            client,
            "Build Kanban UI.",
            pure_js_mod,
            "- Export",
            "module.exports = {};\n",
            ["missing global"],
            {},
            is_browser_project=True,
        )
        for call_idx in (3, 4, 5):
            self.assertIn(
                "Browser logic script (loaded via <script defer>): attach namespace ONLY via 'globalThis.<Namespace> = { ... }'",
                client.calls[call_idx][0][0]["content"],
            )

        # Verify asymmetric falsifier & chain mutation rules on both falsifier roles.
        py_mod = ModuleSpec("accounts.py", "Ledger accounts and chain verification.")
        generate_falsification_probe(
            client,
            "Build ledger.",
            py_mod,
            "- Export verify_chain",
            "def verify_chain(records):\n    return True\n",
            [],
        )
        generate_function_falsifier_probe(
            client,
            "Build ledger.",
            py_mod,
            "verify_chain",
            "(records: list[dict]) -> bool",
            "- Export verify_chain",
            [],
        )
        for falsifier_call_idx in (6, 7):
            f_sys = client.calls[falsifier_call_idx][0][0]["content"]
            self.assertIn("Use ASYMMETRIC counts and distinct non-zero amounts", f_sys)
            self.assertIn("ASSET + LIABILITY + REVENUE + EXPENSE", f_sys)
            self.assertIn("('1000', 'A1', 'OPS_01')", f_sys)
            self.assertIn("mutate a record field in a valid chain copy and assert verification returns False", f_sys)
            self.assertIn(
                "Use ONLY Python/Node built-in assertions (`try: ... except ValueError:` in Python, `assert.throws(...)` in Node; NEVER use `pytest` or external test frameworks).",
                f_sys,
            )
            self.assertIn(
                "CRITICAL IMMUTABILITY RULE: When a function returns a new dict/list/array 'without mutating' an input argument `x`",
                f_sys,
            )
            self.assertIn(
                "Keep expected calculations simple (1 to 3 items with round numbers like `1000`, `2500`) so your expected assertions are 100% arithmetically exact.",
                f_sys,
            )

        # Verify filter-safe UI smoke system prompt.
        smoke_actions, _ = generate_ui_smoke_actions(
            client,
            "Build Sprint Kanban board.",
            "index.html: dom_ids=('card-title', 'add-card', 'column-filter')",
        )
        self.assertEqual(len(smoke_actions), 5)
        smoke_sys = client.calls[8][0][0]["content"]
        self.assertIn("#column-filter", smoke_sys)
        self.assertIn("#category-filter", smoke_sys)
        self.assertIn('"all"', smoke_sys)
        self.assertIn("does NOT overwrite the underlying stored items array", smoke_sys)

        arb_client = _ScriptedLocalClient(
            _resp("INVALID_TEST: Probe wrongly asserted immutable input registry was mutated in-place.")
        )
        (arb_is_bug, arb_reason), _ = arbitrate_probe_failure(
            arb_client,
            "create_account(registry, code, kind) returns a new dict without mutating registry.",
            py_mod,
            "def create_account(registry, code, kind): return {**registry, code: kind}\n",
            "reg = {}\ncreate_account(reg, '1000', 'ASSET')\nassert reg == {'1000': 'ASSET'}\n",
            "AssertionError",
        )
        self.assertFalse(arb_is_bug)
        self.assertIn("mutated", arb_reason)
        arb_sys = arb_client.calls[0][0][0]["content"]
        self.assertIn(
            "- Carefully check whether probe_code itself made an arithmetic mistake or wrongly asserted that an immutable input argument was mutated in-place; if so, reply `INVALID_TEST: <reason>`.",
            arb_sys,
        )


if __name__ == "__main__":
    unittest.main()
