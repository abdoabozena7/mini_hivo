"""Offline unit tests for scripts/check.py discovery and PR diff gates."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "check.py"
_SPEC = importlib.util.spec_from_file_location("check_runner", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MOD
_SPEC.loader.exec_module(_MOD)


class CheckRunnerTests(unittest.TestCase):
    def test_locked_rule_path_detection_positive_and_negative(self) -> None:
        self.assertTrue(_MOD.is_locked_rule_path("AGENTS.md"))
        self.assertTrue(_MOD.is_locked_rule_path("CLAUDE.md"))
        self.assertTrue(_MOD.is_locked_rule_path("hivo/tools/AGENTS.md"))
        self.assertTrue(_MOD.is_locked_rule_path(r"dev_rules\tool_rules.md"))
        self.assertTrue(_MOD.is_locked_rule_path("./dev_rules/how_to_make_rules.md"))

        self.assertFalse(_MOD.is_locked_rule_path("docs/TOOLS_ARCHITECTURE.md"))
        self.assertFalse(_MOD.is_locked_rule_path("docs/worklogs/kareem/2026-11-26_x/REPORT.md"))
        self.assertFalse(_MOD.is_locked_rule_path("hivo/tools/fs_read.py"))

    def test_pr_diff_gate_blocks_unauthorized_rule_edits(self) -> None:
        errors = _MOD.evaluate_pr_diff_gates(["hivo/tools/fs_read.py", "tests/test_tools_fs_read.py", "dev_rules/tool_rules.md"])
        self.assertEqual(len(errors), 1)
        self.assertIn("Hard Rule Lock violation", errors[0])
        self.assertIn("dev_rules/tool_rules.md", errors[0])

        self.assertEqual(
            _MOD.evaluate_pr_diff_gates(
                ["dev_rules/tool_rules.md", "hivo/tools/AGENTS.md"],
                allow_rule_edits=True,
            ),
            [],
        )

    def test_pr_diff_gate_blocks_code_without_tests_and_allows_override(self) -> None:
        errors = _MOD.evaluate_pr_diff_gates(["hivo/hybrid/runner.py"])
        self.assertEqual(len(errors), 1)
        self.assertIn("Missing tests for code change", errors[0])
        self.assertIn("hivo/hybrid/runner.py", errors[0])

        # Updating a test satisfies the gate
        self.assertEqual(
            _MOD.evaluate_pr_diff_gates(["hivo/hybrid/runner.py", "tests/test_hybrid_runner.py"]),
            [],
        )
        # Explicit maintainer override satisfies the gate
        self.assertEqual(
            _MOD.evaluate_pr_diff_gates(["scripts/check.py"], allow_no_tests=True),
            [],
        )
        # Docs-only PRs do not require test edits
        self.assertEqual(
            _MOD.evaluate_pr_diff_gates(["docs/TOOLS_ARCHITECTURE.md", "docs/worklogs/INDEX.md"]),
            [],
        )

    def test_discover_v2_test_modules_excludes_live_legacy_tests(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        all_mods = _MOD.discover_v2_test_modules(repo_root)
        self.assertIn("tests.test_tools_fs_read", all_mods)
        self.assertIn("tests.test_providers", all_mods)
        self.assertIn("tests.test_hybrid_runner", all_mods)
        self.assertIn("tests.test_benchmark_stage0", all_mods)
        self.assertIn("tests.test_worklog_index", all_mods)
        self.assertIn("tests.test_check_runner", all_mods)
        self.assertNotIn("tests.test_requirement_clarification", all_mods)
        self.assertFalse(any(m.startswith("tests.test_v25_") for m in all_mods))

        tools_only = _MOD.discover_v2_test_modules(repo_root, tools=True)
        self.assertTrue(all(m.startswith("tests.test_tools_") for m in tools_only))
        self.assertGreaterEqual(len(tools_only), 8)

        bench_only = _MOD.discover_v2_test_modules(repo_root, benchmarks=True)
        self.assertIn("tests.test_benchmark_stage0", bench_only)
        self.assertIn("tests.test_benchmark_runner_boundaries", bench_only)
        self.assertTrue(all(module.startswith("tests.test_benchmark_") for module in bench_only))

    def test_discover_v2_test_modules_tui_scope_and_legacy_exclusion(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            for filename in (
                "test_tools_fs_read.py",
                "test_providers.py",
                "test_hybrid_runner.py",
                "test_tui_cli.py",
                "test_tui_store.py",
                "test_v25_1_approval_bound_execution_lifecycle.py",
                "test_requirement_clarification.py",
            ):
                (tests_dir / filename).write_text("", encoding="utf-8")

            all_mods = _MOD.discover_v2_test_modules(root)
            self.assertIn("tests.test_tui_cli", all_mods)
            self.assertIn("tests.test_tui_store", all_mods)
            self.assertNotIn("tests.test_v25_1_approval_bound_execution_lifecycle", all_mods)
            self.assertNotIn("tests.test_requirement_clarification", all_mods)

            orch_mods = _MOD.discover_v2_test_modules(root, orchestration=True)
            self.assertEqual(
                orch_mods,
                [
                    "tests.test_providers",
                    "tests.test_hybrid_runner",
                    "tests.test_tui_cli",
                    "tests.test_tui_store",
                ],
            )

            tui_only = _MOD.discover_v2_test_modules(root, tui=True)
            self.assertEqual(tui_only, ["tests.test_tui_cli", "tests.test_tui_store"])

            # Negative boundary: no test_tui_*.py present returns empty list even with legacy v1 tests.
            (tests_dir / "test_tui_cli.py").unlink()
            (tests_dir / "test_tui_store.py").unlink()
            self.assertEqual(_MOD.discover_v2_test_modules(root, tui=True), [])

    def test_offline_suite_isolates_git_config_overrides(self) -> None:
        env = os.environ.copy()
        env.update({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_PARAMETERS": "'offline.inherited=legacy'",
            "GIT_CONFIG_VALUE_1": "unused-fixture-value",
            "HIVO_OFFLINE_CHECK_FIXTURE": "preserved",
        })
        env.pop("GIT_CONFIG_VALUE_0", None)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "__init__.py").touch()
            (tests_dir / "test_tools_git_fixture.py").write_text(dedent("""\
                import os
                from pathlib import Path
                import subprocess
                import unittest

                class GitFixtureTest(unittest.TestCase):
                    def test_git_can_initialize_fixture(self):
                        repo = Path("fixture")
                        repo.mkdir()
                        result = subprocess.run(
                            ["git", "init", "-q"], cwd=repo, capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertTrue((repo / ".git").is_dir())
                        self.assertNotIn("GIT_CONFIG_COUNT", os.environ)
                        self.assertNotIn("GIT_CONFIG_KEY_0", os.environ)
                        self.assertNotIn("GIT_CONFIG_PARAMETERS", os.environ)
                        self.assertNotIn("GIT_CONFIG_VALUE_1", os.environ)
                        self.assertEqual(os.environ["HIVO_OFFLINE_CHECK_FIXTURE"], "preserved")
                """), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(_SCRIPT_PATH), "--repo-root", str(root), "--tools"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Ran 1 test", result.stderr)


if __name__ == "__main__":
    unittest.main()
