"""Offline tests for contract-completeness scoring and decomposition guardrails."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest

from hivo.hybrid import contract_completeness as cc
from hivo.hybrid.contract_completeness import (
    ContractCompletenessError,
    ContractIndicators,
    predict_compositional_pass_probability,
    score_leaf_contract,
    summarize_plan_completeness,
    validate_no_code_leakage,
    validate_single_syntax_leaf,
)
from hivo.hybrid.dispatch_policy import InterfaceContract, LeafContract
from hivo.hybrid.swarm_types import ModuleSpec

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence" / "asymmetric-decomposition-scaling"


def complete_leaf(leaf_id: str = "stack", path: str = "src/stack.py") -> LeafContract:
    return LeafContract(
        leaf_id=leaf_id,
        target_files=(path,),
        interfaces=(
            InterfaceContract(
                path=path,
                signature="def push(stack: list[int], item: int) -> list[int]",
                input_schema="stack: list[int], item: int",
                output_schema="new list[int]",
            ),
        ),
        invariants=("pushing onto an empty stack returns one item",),
        check_ids=("unittest:tests/test_stack.py",),
    )


def bare_leaf() -> LeafContract:
    return LeafContract(
        leaf_id="vague",
        target_files=("src",),
        interfaces=(),
        invariants=(),
        check_ids=(),
    )


COMPLETE_MAPPING = {
    "goal": "Expose parse(text: str) -> dict and reject empty input with ValueError.",
    "owned_mutation_paths": ["src/parser.py"],
    "done_when": ["unittest tests/test_parser.py returns a dict for valid text"],
    "interface_contract": {"parse": {"input": "str", "output": "dict"}},
}


class ContractIndicatorsTests(unittest.TestCase):
    def test_kappa_scales_by_fifths(self) -> None:
        self.assertEqual(ContractIndicators().kappa, 0.0)
        self.assertEqual(ContractIndicators(has_explicit_file_owner=True).kappa, 0.2)
        self.assertEqual(
            ContractIndicators(True, True, True, True, False).kappa,
            0.8,
        )
        self.assertEqual(ContractIndicators(True, True, True, True, True).kappa, 1.0)


class ScoreLeafContractTests(unittest.TestCase):
    def test_complete_leaf_contract_scores_one(self) -> None:
        self.assertEqual(score_leaf_contract(complete_leaf()), 1.0)

    def test_bare_leaf_contract_scores_zero(self) -> None:
        self.assertEqual(score_leaf_contract(bare_leaf()), 0.0)

    def test_each_missing_dimension_drops_below_floor(self) -> None:
        full = complete_leaf()
        variants = {
            "owner": LeafContract(full.leaf_id, ("src",), full.interfaces, full.invariants, full.check_ids),
            "signature": LeafContract(
                full.leaf_id,
                full.target_files,
                (InterfaceContract("src/stack.py", "pushes items", "stack: list", "list"),),
                full.invariants,
                full.check_ids,
            ),
            "schema": LeafContract(
                full.leaf_id,
                full.target_files,
                (InterfaceContract("src/stack.py", full.interfaces[0].signature, "", ""),),
                full.invariants,
                full.check_ids,
            ),
            "invariant": LeafContract(full.leaf_id, full.target_files, full.interfaces, (" ",), full.check_ids),
            "oracle": LeafContract(full.leaf_id, full.target_files, full.interfaces, full.invariants, ()),
        }
        for name, leaf in variants.items():
            with self.subTest(missing=name):
                self.assertEqual(score_leaf_contract(leaf), 0.8)
                self.assertLess(score_leaf_contract(leaf), cc.KAPPA_TARGET_FLOOR)

    def test_unsafe_or_non_file_owners_do_not_count(self) -> None:
        for path in ("../escape.py", "/abs/path.py", "C:/abs/path.py", "src/", ".hidden", "README"):
            with self.subTest(path=path):
                leaf = LeafContract("x", (path,), (), (), ())
                self.assertFalse(cc.indicators_for_leaf(leaf).has_explicit_file_owner)

    def test_complete_mapping_scores_one(self) -> None:
        self.assertEqual(score_leaf_contract(COMPLETE_MAPPING), 1.0)

    def test_mapping_accepts_v2_contract_field_names(self) -> None:
        mapping = {
            "target_files": ["src/stack.py"],
            "interfaces": [
                {
                    "signature": "push(stack, item)",
                    "input_schema": "list[int], int",
                    "output_schema": "list[int]",
                }
            ],
            "invariants": ["empty stack stays valid"],
            "check_ids": ["unittest:tests/test_stack.py"],
        }
        self.assertEqual(score_leaf_contract(mapping), 1.0)

    def test_incomplete_mapping_is_below_floor(self) -> None:
        vague = {"goal": "Build the parser module nicely", "owned_mutation_paths": ["src/parser.py"]}
        self.assertEqual(score_leaf_contract(vague), 0.2)
        self.assertLess(score_leaf_contract({}), cc.KAPPA_TARGET_FLOOR)

    def test_module_spec_with_vague_responsibility_is_incomplete(self) -> None:
        module = ModuleSpec(path="src/game.py", responsibility="Handles the game")
        self.assertEqual(score_leaf_contract(module), 0.2)

    def test_module_spec_with_sealed_responsibility_can_reach_one(self) -> None:
        module = ModuleSpec(
            path="src/game.py",
            responsibility=(
                "step(state: dict) -> dict returns the next state; raises ValueError "
                "when paused; asserts via unittest"
            ),
        )
        self.assertEqual(score_leaf_contract(module), 1.0)

    def test_unsupported_leaf_type_is_rejected(self) -> None:
        for bad in (None, "src/a.py", 5, ["src/a.py"]):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                score_leaf_contract(bad)  # type: ignore[arg-type]


class SummarizePlanCompletenessTests(unittest.TestCase):
    def test_complete_plan_meets_floor(self) -> None:
        summary = summarize_plan_completeness(
            [complete_leaf("a", "src/a.py"), complete_leaf("b", "src/b.py"), COMPLETE_MAPPING]
        )
        self.assertEqual(
            set(summary),
            {"mean_kappa", "min_kappa", "leaf_kappas", "boundary_count", "meets_target_floor"},
        )
        self.assertEqual(summary["leaf_kappas"], [1.0, 1.0, 1.0])
        self.assertEqual(summary["mean_kappa"], 1.0)
        self.assertEqual(summary["min_kappa"], 1.0)
        self.assertEqual(summary["boundary_count"], 2)
        self.assertTrue(summary["meets_target_floor"])

    def test_one_weak_leaf_fails_floor_even_when_mean_is_high(self) -> None:
        leaves = [complete_leaf(f"l{i}", f"src/m{i}.py") for i in range(9)] + [bare_leaf()]
        summary = summarize_plan_completeness(leaves)
        self.assertGreaterEqual(summary["mean_kappa"], cc.KAPPA_TARGET_FLOOR)
        self.assertEqual(summary["min_kappa"], 0.0)
        self.assertFalse(summary["meets_target_floor"])
        self.assertEqual(summary["boundary_count"], 9)

    def test_empty_and_single_leaf_plans(self) -> None:
        empty = summarize_plan_completeness([])
        self.assertEqual(empty["boundary_count"], 0)
        self.assertFalse(empty["meets_target_floor"])
        self.assertEqual(empty["leaf_kappas"], [])
        single = summarize_plan_completeness([complete_leaf()])
        self.assertEqual(single["boundary_count"], 0)
        self.assertTrue(single["meets_target_floor"])

    def test_accepts_dispatch_plan(self) -> None:
        from hivo.hybrid.dispatch_policy import DispatchPlan

        summary = summarize_plan_completeness(DispatchPlan(leaves=(complete_leaf(),)))
        self.assertEqual(summary["leaf_kappas"], [1.0])

    def test_bare_string_or_mapping_is_rejected(self) -> None:
        for bad in ("src/a.py", {"goal": "x"}):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                summarize_plan_completeness(bad)  # type: ignore[arg-type]


PY_BODY = (
    "Implement it like this:\n"
    "def push(stack, item):\n"
    "    result = list(stack)\n"
    "    result.append(item)\n"
    "    return result\n"
)
JS_BODY = (
    "function step(state) {\n"
    "  const next = { ...state };\n"
    "  next.tick = state.tick + 1;\n"
    "  return next;\n"
    "}\n"
)


class NoCodeLeakageTests(unittest.TestCase):
    def test_contract_language_is_allowed(self) -> None:
        validate_no_code_leakage(
            {
                "goal": "Provide push(stack: list[int], item: int) -> list[int] with --verbose flag.",
                "done_when": [
                    "- returns a new list",
                    "- raises ValueError on invalid input",
                    "def a(x) -> int:",
                    "def b(y) -> int:",
                    "def c(z) -> int:",
                    "def d(w) -> int:",
                ],
                "interfaces": [{"signature": "export function step(state)", "input_schema": "{tick: number}"}],
            }
        )
        validate_no_code_leakage(complete_leaf())
        validate_no_code_leakage("def push(stack, item) -> list:\n\ndef pop(stack) -> int:\n")

    def test_single_line_snippets_are_allowed(self) -> None:
        validate_no_code_leakage("Call `result = push(stack, 1)` and then assert on the output.")

    def test_python_body_is_rejected(self) -> None:
        with self.assertRaises(ContractCompletenessError) as ctx:
            validate_no_code_leakage({"children": [{"goal": PY_BODY}]})
        self.assertIn("children[0].goal", str(ctx.exception))
        self.assertTrue(ctx.exception.violations)

    def test_javascript_body_is_rejected(self) -> None:
        with self.assertRaises(ContractCompletenessError):
            validate_no_code_leakage(JS_BODY)

    def test_fenced_code_block_is_rejected_even_when_short_statements(self) -> None:
        fenced = "Use this:\n```python\nx = 1\ny = 2\nz = 3\nprint(x + y + z)\n```\n"
        with self.assertRaises(ContractCompletenessError):
            validate_no_code_leakage(fenced)

    def test_leak_inside_dataclass_and_nested_packet_is_rejected(self) -> None:
        leaf = LeafContract(
            "leaky",
            ("src/a.py",),
            (InterfaceContract("src/a.py", PY_BODY, "list", "list"),),
            (),
            (),
        )
        with self.assertRaises(ContractCompletenessError):
            validate_no_code_leakage(leaf)
        with self.assertRaises(ContractCompletenessError):
            validate_no_code_leakage({"packet": {"steps": [("ok", JS_BODY)]}})

    def test_code_split_across_list_items_is_rejected(self) -> None:
        with self.assertRaises(ContractCompletenessError):
            validate_no_code_leakage({"done_when": PY_BODY.splitlines()[1:]})

    def test_three_lines_is_below_threshold(self) -> None:
        validate_no_code_leakage("x = 1\ny = 2\nz = 3\n")

    def test_pure_json_example_is_not_code(self) -> None:
        validate_no_code_leakage('{\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "d": 4\n}')

    def test_non_string_scalars_and_none_are_ignored(self) -> None:
        validate_no_code_leakage({"n": 3, "flag": True, "none": None, "raw": b"x = 1\n" * 8})


HTML_CLEAN = (
    '<!doctype html>\n<html><head><link rel="stylesheet" href="style.css"></head>\n'
    '<body><div id="app"></div>\n<script src="app.js"></script>\n'
    '<script type="module" src="main.js"></script>\n'
    '<script type="application/json" id="cfg">\n{\n  "a": 1\n}\n</script>\n</body></html>\n'
)
HTML_INLINE = (
    "<!doctype html>\n<html><body>\n<script>\nconst a = 1;\nfunction go() { return a; }\n</script>\n"
    "</body></html>\n"
)


class SingleSyntaxLeafTests(unittest.TestCase):
    def test_external_scripts_and_data_scripts_are_allowed(self) -> None:
        validate_single_syntax_leaf("index.html", HTML_CLEAN)

    def test_inline_multiline_script_is_rejected(self) -> None:
        with self.assertRaises(ContractCompletenessError) as ctx:
            validate_single_syntax_leaf("web/index.html", HTML_INLINE)
        self.assertIn("web/index.html", str(ctx.exception))

    def test_inline_script_rejected_for_bytes_htm_and_uppercase_tag(self) -> None:
        with self.assertRaises(ContractCompletenessError):
            validate_single_syntax_leaf("a.htm", HTML_INLINE.encode("utf-8"))
        with self.assertRaises(ContractCompletenessError):
            validate_single_syntax_leaf("a.HTML", HTML_INLINE.replace("script", "SCRIPT"))

    def test_semicolon_packed_single_line_script_is_rejected(self) -> None:
        packed = "<script>let a=1;let b=2;let c=3;run(a,b,c);</script>"
        with self.assertRaises(ContractCompletenessError):
            validate_single_syntax_leaf("index.html", packed)

    def test_tiny_one_statement_script_is_tolerated(self) -> None:
        validate_single_syntax_leaf("index.html", "<script>init()</script>")

    def test_non_html_leaf_and_disabled_enforcement_are_not_checked(self) -> None:
        validate_single_syntax_leaf("app.js", HTML_INLINE)
        validate_single_syntax_leaf("index.html", HTML_INLINE, enforce=False)


class PredictCompositionalPassProbabilityTests(unittest.TestCase):
    def test_single_leaf_equals_leaf_pass_rate(self) -> None:
        self.assertEqual(predict_compositional_pass_probability(0.9, 1, 0.5), 0.9)

    def test_known_value(self) -> None:
        self.assertAlmostEqual(
            predict_compositional_pass_probability(0.9, 3, 0.1),
            round(0.9**3 * 0.9**2, 6),
            places=6,
        )

    def test_perfect_leaves_and_boundaries_pass(self) -> None:
        self.assertEqual(predict_compositional_pass_probability(1.0, 50, 0.0), 1.0)

    def test_total_failure_bounds(self) -> None:
        self.assertEqual(predict_compositional_pass_probability(0.0, 3, 0.0), 0.0)
        self.assertEqual(predict_compositional_pass_probability(1.0, 3, 1.0), 0.0)

    def test_retry_recovery_helps_leaves_but_not_boundaries(self) -> None:
        base = predict_compositional_pass_probability(0.8, 4, 0.1)
        retried = predict_compositional_pass_probability(0.8, 4, 0.1, 0.5)
        full_retry = predict_compositional_pass_probability(0.8, 4, 0.1, 1.0)
        self.assertGreater(retried, base)
        self.assertEqual(full_retry, round(0.9**3, 6))

    def test_more_leaves_or_defects_never_raise_probability(self) -> None:
        values = [predict_compositional_pass_probability(0.95, n, 0.05) for n in range(1, 12)]
        self.assertEqual(values, sorted(values, reverse=True))
        self.assertLess(
            predict_compositional_pass_probability(0.95, 5, 0.2),
            predict_compositional_pass_probability(0.95, 5, 0.1),
        )

    def test_output_stays_within_unit_interval(self) -> None:
        for rate in (0.0, 0.01, 0.5, 0.99, 1.0):
            for leaves in (1, 2, 100):
                with self.subTest(rate=rate, leaves=leaves):
                    value = predict_compositional_pass_probability(rate, leaves, rate, rate)
                    self.assertGreaterEqual(value, 0.0)
                    self.assertLessEqual(value, 1.0)

    def test_invalid_inputs_are_rejected(self) -> None:
        bad_calls = [
            (-0.1, 2, 0.0, 0.0),
            (1.1, 2, 0.0, 0.0),
            (0.9, 2, -0.01, 0.0),
            (0.9, 2, 1.01, 0.0),
            (0.9, 2, 0.0, 2.0),
            (float("nan"), 2, 0.0, 0.0),
            (float("inf"), 2, 0.0, 0.0),
            (True, 2, 0.0, 0.0),
            ("0.9", 2, 0.0, 0.0),
            (0.9, 0, 0.0, 0.0),
            (0.9, -1, 0.0, 0.0),
            (0.9, 2.0, 0.0, 0.0),
            (0.9, True, 0.0, 0.0),
        ]
        for args in bad_calls:
            with self.subTest(args=args), self.assertRaises(ValueError):
                predict_compositional_pass_probability(*args)  # type: ignore[arg-type]


class ModuleHygieneTests(unittest.TestCase):
    def test_module_has_no_retired_v1_imports(self) -> None:
        source = (ROOT / "hivo" / "hybrid" / "contract_completeness.py").read_text(encoding="utf-8")
        for forbidden in ("mini", "asymmetric_swarm"):
            for line in source.splitlines():
                stripped = line.strip()
                if stripped.startswith(("import ", "from ")):
                    tokens = stripped.replace(",", " ").split()
                    self.assertNotIn(forbidden, tokens[1].split("."), stripped)


class EvidenceManifestIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = json.loads((EVIDENCE / "MANIFEST.json").read_text(encoding="utf-8"))

    def test_every_listed_artifact_matches_exact_bytes_and_digest(self) -> None:
        artifacts = self.manifest["artifacts"]
        self.assertEqual(self.manifest["artifact_count"], len(artifacts))
        self.assertTrue(artifacts)
        for artifact in artifacts:
            with self.subTest(path=artifact["path"]):
                data = (EVIDENCE / artifact["path"]).read_bytes()
                self.assertEqual(artifact["bytes"], len(data))
                self.assertEqual(artifact["sha256"], hashlib.sha256(data).hexdigest())

    def test_text_artifacts_are_lf_only(self) -> None:
        for artifact in self.manifest["artifacts"]:
            if artifact["path"].endswith((".md", ".json", ".js", ".html")):
                with self.subTest(path=artifact["path"]):
                    self.assertNotIn(b"\r", (EVIDENCE / artifact["path"]).read_bytes())

    def test_manifest_covers_every_file_except_itself(self) -> None:
        listed = {a["path"] for a in self.manifest["artifacts"]}
        on_disk = {
            p.relative_to(EVIDENCE).as_posix()
            for p in EVIDENCE.rglob("*")
            if p.is_file() and p.name != "MANIFEST.json"
        }
        self.assertEqual(listed, on_disk)

    def test_gitattributes_enforces_lf_and_binary_rules(self) -> None:
        rules = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
        prefix = "evidence/asymmetric-decomposition-scaling/**/"
        for ext in ("md", "json", "js", "html"):
            self.assertIn(f"{prefix}*.{ext} text eol=lf", rules)
        self.assertIn(f"{prefix}*.png binary", rules)

    def test_notes_point_to_native_v2_implementation(self) -> None:
        for path in (
            EVIDENCE / "README.md",
            ROOT / "docs" / "DECOMPOSITION_CAPABILITY_PAPER.md",
        ):
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertIn("> [!NOTE]", text)
                self.assertIn("hivo/hybrid/contract_completeness.py", text)
                self.assertIn("python scripts/check.py --orchestration", text)


if __name__ == "__main__":
    unittest.main()
