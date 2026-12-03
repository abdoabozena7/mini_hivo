"""Offline tests for the prompt-derived Python behavioral verifier."""

from __future__ import annotations

import json
import os
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace

from hivo.desktop.protocol import VerificationCheckRecord
from hivo.desktop.python_verifier import (
    CliCase,
    PythonBehavioralVerifier,
    PythonBehaviorSpec,
    derive_python_spec_from_prompt,
    summarize_python_verification,
)

GREENFIELD_CLI = textwrap.dedent('''\
    import argparse
    import csv
    import sys


    def main(argv=None):
        parser = argparse.ArgumentParser(prog="summarize")
        parser.add_argument("path")
        args = parser.parse_args(argv)
        try:
            with open(args.path, newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle, strict=True))
            total = sum(int(row["value"]) for row in rows)
        except (OSError, ValueError, KeyError, csv.Error) as exc:
            print(f"error: cannot summarize {args.path}: {exc}", file=sys.stderr)
            return 2
        print(f"rows={len(rows)} total={total}")
        return 0


    if __name__ == "__main__":
        sys.exit(main())
''')

CSV_VALID = "name,value\nalpha,1\nbeta,2\n"
CSV_CORRUPT = "name,value\nalpha,not-a-number\n"

BROWNFIELD_LEGACY = textwrap.dedent('''\
    import argparse
    import sys


    def main(argv=None):
        parser = argparse.ArgumentParser()
        parser.add_argument("name")
        args = parser.parse_args(argv)
        print(f"Hello, {args.name}!")
        return 0


    if __name__ == "__main__":
        sys.exit(main())
''')

BROWNFIELD_JSON = textwrap.dedent('''\
    import argparse
    import json
    import sys


    def main(argv=None):
        parser = argparse.ArgumentParser()
        parser.add_argument("name")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(argv)
        if args.json:
            print(json.dumps({"greeting": f"Hello, {args.name}!", "name": args.name}))
        else:
            print(f"Hello, {args.name}!")
        return 0


    if __name__ == "__main__":
        sys.exit(main())
''')


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
    }


def _by_id(checks: list[VerificationCheckRecord]) -> dict[str, VerificationCheckRecord]:
    return {check.check_id: check for check in checks}


def _csv_spec(**overrides) -> PythonBehaviorSpec:
    values = dict(
        target_files=("summarize.py",),
        entrypoint="summarize.py",
        valid_cases=(CliCase(
            label="valid csv", args=("data.csv",), files={"data.csv": CSV_VALID},
            stdout_contains=("rows=2", "total=3"),
        ),),
        corrupt_cases=(
            CliCase(label="non-numeric cell", args=("bad.csv",), files={"bad.csv": CSV_CORRUPT}),
            CliCase(label="missing file", args=("nope.csv",)),
            CliCase(label="unknown flag", args=("data.csv", "--bogus"), files={"data.csv": CSV_VALID}),
        ),
    )
    values.update(overrides)
    return PythonBehaviorSpec(**values)


def _json_spec(**overrides) -> PythonBehaviorSpec:
    values = dict(
        target_files=("greet.py",),
        entrypoint="greet.py",
        valid_cases=(CliCase(label="greet", args=("World",), stdout_contains=("Hello, World!",)),),
        json_requested=True,
        json_cases=(CliCase(
            label="greet --json", args=("World", "--json"),
            expected_json={"greeting": "Hello, World!"}, expected_json_keys=("name",),
        ),),
        legacy_cases=(CliCase(label="legacy", args=("World",), stdout_contains=("Hello, World!",)),),
    )
    values.update(overrides)
    return PythonBehaviorSpec(**values)


class _TempWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="hivo_pyverifier_test_")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name) / "workspace"
        self.root.mkdir()
        self.verifier = PythonBehavioralVerifier()


class GreenfieldCliTests(_TempWorkspace):
    def test_valid_and_corrupt_inputs_pass(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        checks = self.verifier.verify_python_project(self.root, _csv_spec())
        by_id = _by_id(checks)
        for cid in ("python_syntax_gate", "python_cli_valid", "python_cli_corrupt"):
            self.assertEqual(by_id[cid].status, "verified_passed", by_id[cid].details)
        self.assertEqual(by_id["python_existing_tests"].status, "not_run")
        self.assertEqual(summarize_python_verification(checks), "verified_passed")
        for check in checks:
            self.assertEqual(VerificationCheckRecord.from_dict(check.to_dict()), check)

    def test_corrupt_input_unhandled_traceback_fails(self) -> None:
        crashing = GREENFIELD_CLI.replace(
            "except (OSError, ValueError, KeyError, csv.Error) as exc:",
            "except OSError as exc:",
        )
        _write(self.root, "summarize.py", crashing)
        checks = self.verifier.verify_python_project(self.root, _csv_spec())
        by_id = _by_id(checks)
        self.assertEqual(by_id["python_cli_valid"].status, "verified_passed")
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_failed")
        self.assertIn("traceback", json.dumps(by_id["python_cli_corrupt"].details))
        self.assertEqual(summarize_python_verification(checks), "verified_failed")

    def test_corrupt_input_accepted_with_exit_zero_fails(self) -> None:
        swallowing = GREENFIELD_CLI.replace("return 2", "return 0")
        _write(self.root, "summarize.py", swallowing)
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec()))
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_failed")
        self.assertIn("exit 0", json.dumps(by_id["python_cli_corrupt"].details))

    def test_traceback_hidden_behind_exit_code_still_fails(self) -> None:
        printing = GREENFIELD_CLI.replace(
            'print(f"error: cannot summarize {args.path}: {exc}", file=sys.stderr)',
            "import traceback; traceback.print_exc()",
        )
        _write(self.root, "summarize.py", printing)
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec()))
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_failed")

    def test_traceback_tolerated_only_when_clean_errors_not_required(self) -> None:
        crashing = GREENFIELD_CLI.replace(
            "except (OSError, ValueError, KeyError, csv.Error) as exc:", "except OSError as exc:")
        _write(self.root, "summarize.py", crashing)
        spec = _csv_spec(require_clean_errors=False)
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_passed")

    def test_valid_input_crash_fails(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI.replace('row["value"]', 'row["missing"]'))
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec()))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_failed")

    def test_missing_entrypoint_fails_instead_of_passing(self) -> None:
        _write(self.root, "other.py", "x = 1\n")
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec(target_files=("other.py",))))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_failed")

    def test_timeout_is_a_failure(self) -> None:
        _write(self.root, "summarize.py", "import sys\nif __name__ == '__main__':\n    while True:\n        pass\n")
        spec = _csv_spec(corrupt_cases=(), case_timeout=1.0)
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_failed")
        self.assertIn("timed out", json.dumps(by_id["python_cli_valid"].details))

    def test_stdin_is_closed_not_inherited(self) -> None:
        _write(self.root, "summarize.py", "import sys\nif __name__ == '__main__':\n    print(repr(sys.stdin.read()))\n")
        spec = _csv_spec(corrupt_cases=(), case_timeout=5.0,
                         valid_cases=(CliCase(args=(), stdout_contains=("''",)),))
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_passed")

    def test_environment_secrets_do_not_reach_candidate(self) -> None:
        _write(self.root, "summarize.py",
               "import os\nif __name__ == '__main__':\n    print('secret=' + str(os.environ.get('HIVO_VERIFIER_SECRET')))\n")
        os.environ["HIVO_VERIFIER_SECRET"] = "leaked"
        self.addCleanup(os.environ.pop, "HIVO_VERIFIER_SECRET", None)
        spec = _csv_spec(corrupt_cases=(), valid_cases=(CliCase(stdout_contains=("secret=None",)),))
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_passed", by_id["python_cli_valid"].details)

    def test_fixture_path_escape_is_rejected(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        evil = CliCase(args=("x",), files={"../escape.txt": "x"})
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec(valid_cases=(evil,))))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_failed")
        self.assertFalse((self.root.parent / "escape.txt").exists())


class SyntaxAndAntiProseTests(_TempWorkspace):
    def test_broken_script_is_failed_regardless_of_claimed_completion(self) -> None:
        _write(self.root, "summarize.py", "def main(:\n    print('done')\n")
        checks = self.verifier.verify_python_project(self.root, _csv_spec())
        by_id = _by_id(checks)
        self.assertEqual(by_id["python_syntax_gate"].status, "verified_failed")
        self.assertIn("SyntaxError", json.dumps(by_id["python_syntax_gate"].details))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_failed")
        self.assertEqual(summarize_python_verification(checks), "verified_failed")

    def test_import_error_fails_gate(self) -> None:
        _write(self.root, "summarize.py", "import hivo_no_such_dependency_xyz\n")
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec()))
        self.assertEqual(by_id["python_syntax_gate"].status, "verified_failed")

    def test_missing_target_file_fails_gate(self) -> None:
        by_id = _by_id(self.verifier.verify_python_project(self.root, _csv_spec()))
        self.assertEqual(by_id["python_syntax_gate"].status, "verified_failed")

    def test_unavailable_never_summarizes_as_passed(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        spec = _csv_spec(entrypoint=None, valid_cases=(), corrupt_cases=())
        checks = self.verifier.verify_python_project(self.root, spec)
        self.assertEqual(_by_id(checks)["python_cli_valid"].status, "verification_unavailable")
        self.assertEqual(summarize_python_verification(checks), "verification_unavailable")


class ExistingTestsTests(_TempWorkspace):
    def _project(self, expected: str) -> None:
        _write(self.root, "greet.py", BROWNFIELD_LEGACY)
        _write(self.root, "tests/test_greet.py", textwrap.dedent(f'''\
            import unittest
            import greet

            class GreetTests(unittest.TestCase):
                def test_legacy(self):
                    self.assertEqual("Hello, Ada!", "{expected}")
                    self.assertEqual(greet.main(["Ada"]), 0)
        '''))

    def test_passing_suite_is_verified(self) -> None:
        self._project("Hello, Ada!")
        checks = self.verifier.verify_python_project(self.root, _json_spec(json_requested=False))
        self.assertEqual(_by_id(checks)["python_existing_tests"].status, "verified_passed",
                         _by_id(checks)["python_existing_tests"].details)

    def test_regressing_suite_fails(self) -> None:
        self._project("Goodbye")
        checks = self.verifier.verify_python_project(self.root, _json_spec(json_requested=False))
        self.assertEqual(_by_id(checks)["python_existing_tests"].status, "verified_failed")
        self.assertEqual(summarize_python_verification(checks), "verified_failed")


class BrownfieldJsonTests(_TempWorkspace):
    def test_json_added_and_legacy_preserved_passes(self) -> None:
        _write(self.root, "greet.py", BROWNFIELD_JSON)
        checks = self.verifier.verify_python_project(self.root, _json_spec())
        check = _by_id(checks)["python_json_brownfield"]
        self.assertEqual(check.status, "verified_passed", check.details)
        legs = {case["leg"] for case in check.details["cases"]}
        self.assertEqual(legs, {"json", "legacy"})
        self.assertEqual(summarize_python_verification(checks), "verified_passed")

    def test_legacy_default_switched_to_json_fails(self) -> None:
        broken = BROWNFIELD_JSON.replace("if args.json:", "if True:")
        _write(self.root, "greet.py", broken)
        check = _by_id(self.verifier.verify_python_project(self.root, _json_spec()))["python_json_brownfield"]
        self.assertEqual(check.status, "verified_failed")
        self.assertIn("legacy", json.dumps(check.details))

    def test_legacy_text_changed_fails(self) -> None:
        _write(self.root, "greet.py", BROWNFIELD_JSON.replace('print(f"Hello, {args.name}!")', 'print("hi")'))
        check = _by_id(self.verifier.verify_python_project(self.root, _json_spec()))["python_json_brownfield"]
        self.assertEqual(check.status, "verified_failed")

    def test_json_flag_not_implemented_fails(self) -> None:
        _write(self.root, "greet.py", BROWNFIELD_LEGACY)
        check = _by_id(self.verifier.verify_python_project(self.root, _json_spec()))["python_json_brownfield"]
        self.assertEqual(check.status, "verified_failed")

    def test_json_mixed_with_prose_fails(self) -> None:
        mixed = BROWNFIELD_JSON.replace(
            "if args.json:\n", "if args.json:\n        print('Processing...')\n")
        _write(self.root, "greet.py", mixed)
        check = _by_id(self.verifier.verify_python_project(self.root, _json_spec()))["python_json_brownfield"]
        self.assertEqual(check.status, "verified_failed")
        self.assertIn("not valid JSON", json.dumps(check.details))

    def test_json_wrong_content_fails(self) -> None:
        _write(self.root, "greet.py", BROWNFIELD_JSON.replace('f"Hello, {args.name}!", "name"', '"nope", "name"'))
        check = _by_id(self.verifier.verify_python_project(self.root, _json_spec()))["python_json_brownfield"]
        self.assertEqual(check.status, "verified_failed")

    def test_baseline_workspace_detects_subtle_legacy_drift(self) -> None:
        baseline = self.root.parent / "baseline"
        baseline.mkdir()
        _write(baseline, "greet.py", BROWNFIELD_LEGACY)
        drifted = BROWNFIELD_JSON.replace('else:\n        print(f"Hello, {args.name}!")',
                                          'else:\n        print(f"Hello, {args.name}!!")')
        _write(self.root, "greet.py", drifted)
        spec = _json_spec(legacy_cases=(CliCase(label="legacy", args=("World",)),))
        with_baseline = self.verifier.verify_python_project(self.root, spec, baseline_root=baseline)
        check = _by_id(with_baseline)["python_json_brownfield"]
        self.assertEqual(check.status, "verified_failed")
        self.assertIn("baseline", json.dumps(check.details))
        _write(self.root, "greet.py", BROWNFIELD_JSON)
        passing = self.verifier.verify_python_project(self.root, spec, baseline_root=baseline)
        self.assertEqual(_by_id(passing)["python_json_brownfield"].status, "verified_passed")


class WorkspaceIsolationTests(_TempWorkspace):
    def test_no_pycache_or_temp_files_leak_into_workspace(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        _write(self.root, "helper/__init__.py", "")
        _write(self.root, "helper/util.py", "VALUE = 1\n")
        _write(self.root, "tests/test_summarize.py", textwrap.dedent('''\
            import unittest
            from helper import util

            class T(unittest.TestCase):
                def test_value(self):
                    self.assertEqual(util.VALUE, 1)
        '''))
        before = _snapshot(self.root)
        checks = self.verifier.verify_python_project(self.root, _csv_spec(target_files=("summarize.py", "helper/util.py")))
        self.assertEqual(_by_id(checks)["python_existing_tests"].status, "verified_passed",
                         _by_id(checks)["python_existing_tests"].details)
        self.assertEqual(_snapshot(self.root), before)
        leaked = [p for p in self.root.rglob("*") if p.name == "__pycache__" or p.suffix in (".pyc", ".pyo")]
        self.assertEqual(leaked, [])
        self.assertFalse(list(self.root.rglob("hivo_*")))
        self.assertFalse(list(self.root.rglob("data.csv")))
        self.assertFalse(list(self.root.parent.glob("hivo_pyverify_*")))

    def test_candidate_writes_stay_in_stage(self) -> None:
        writer = "import sys\nif __name__ == '__main__':\n    open('side_effect.txt', 'w').write('x'); print('ok')\n"
        _write(self.root, "summarize.py", writer)
        before = _snapshot(self.root)
        spec = _csv_spec(corrupt_cases=(), valid_cases=(CliCase(stdout_contains=("ok",)),))
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_passed")
        self.assertEqual(_snapshot(self.root), before)

    def test_stage_cleaned_up_after_run(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        leftovers_before = set(Path(tempfile.gettempdir()).glob("hivo_pyverify_*"))
        self.verifier.verify_python_project(self.root, _csv_spec())
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("hivo_pyverify_*")), leftovers_before)


class InjectedExecutorTests(_TempWorkspace):
    class FakeSandbox:
        def __init__(self, results):
            self.results = list(results)
            self.calls = []

        def run(self, command, *, cwd, timeout, env, stdin):
            self.calls.append(SimpleNamespace(command=list(command), cwd=cwd, timeout=timeout, env=dict(env), stdin=stdin))
            return self.results.pop(0) if self.results else SimpleNamespace(exit_code=0, stdout="ok", stderr="")

    def test_container_executor_runs_in_staged_copy_only(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        sandbox = self.FakeSandbox([
            SimpleNamespace(exit_code=0, stdout="", stderr=""),
            SimpleNamespace(exit_code=0, stdout="rows=2 total=3\n", stderr=""),
            SimpleNamespace(exit_code=2, stdout="", stderr="error: bad input\n"),
        ])
        verifier = PythonBehavioralVerifier(executor=sandbox, container_python="python3")
        spec = _csv_spec(corrupt_cases=(CliCase(args=("bad.csv",)),))
        before = _snapshot(self.root)
        by_id = _by_id(verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_syntax_gate"].status, "verified_passed")
        self.assertEqual(by_id["python_cli_valid"].status, "verified_passed")
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_passed")
        self.assertEqual(len(sandbox.calls), 3)
        for call in sandbox.calls:
            self.assertEqual(call.command[:3], ["python3", "-I", "-B"])
            self.assertNotEqual(Path(call.cwd).resolve(), self.root.resolve())
            self.assertNotIn(str(self.root), call.cwd)
            self.assertNotIn("HIVO_VERIFIER_SECRET", call.env)
        self.assertEqual(_snapshot(self.root), before)

    def test_container_timeout_and_failure_reported(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)
        sandbox = self.FakeSandbox([
            SimpleNamespace(exit_code=0, stdout="", stderr=""),
            {"returncode": None, "stdout": "", "stderr": "", "timed_out": True},
        ])
        verifier = PythonBehavioralVerifier(executor=sandbox)
        by_id = _by_id(verifier.verify_python_project(self.root, _csv_spec(corrupt_cases=())))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_failed")

    def test_executor_exception_is_unavailable_never_pass(self) -> None:
        _write(self.root, "summarize.py", GREENFIELD_CLI)

        class Down:
            def run(self, *args, **kwargs):
                raise RuntimeError("docker daemon unreachable")

        checks = PythonBehavioralVerifier(executor=Down()).verify_python_project(self.root, _csv_spec())
        by_id = _by_id(checks)
        self.assertEqual(by_id["python_cli_valid"].status, "verification_unavailable")
        self.assertNotEqual(summarize_python_verification(checks), "verified_passed")


class PromptDerivationTests(_TempWorkspace):
    def test_derives_greenfield_csv_spec_and_verifies_it(self) -> None:
        _write(self.root, "main.py", GREENFIELD_CLI)
        prompt = ("Create main.py, a CLI that reads a CSV file and prints the total. "
                  "It must handle invalid or missing input with a clean error and non-zero exit.")
        spec = derive_python_spec_from_prompt(prompt, ["main.py"], self.root)
        self.assertEqual(spec.entrypoint, "main.py")
        self.assertFalse(spec.json_requested)
        self.assertTrue(spec.corrupt_required)
        labels = {case.label for case in spec.corrupt_cases}
        self.assertTrue({"missing input file", "malformed input file", "unknown flag"} <= labels)
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_valid"].status, "verified_passed", by_id["python_cli_valid"].details)
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_passed", by_id["python_cli_corrupt"].details)

    def test_derived_spec_catches_crashing_cli(self) -> None:
        crashing = textwrap.dedent('''\
            import sys
            rows = open(sys.argv[1]).read().splitlines()
            print(len(rows), int(rows[1].split(",")[1]))
        ''')
        _write(self.root, "main.py", crashing)
        spec = derive_python_spec_from_prompt("CLI that reads a CSV file, handle invalid input.", ["main.py"], self.root)
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_cli_corrupt"].status, "verified_failed")

    def test_json_request_detected_and_brownfield_verified(self) -> None:
        _write(self.root, "greet.py", BROWNFIELD_JSON)
        spec = derive_python_spec_from_prompt(
            "Add a --json flag to the existing greet CLI; keep the default output unchanged.",
            ["greet.py"], self.root)
        self.assertTrue(spec.json_requested)
        self.assertEqual(spec.entrypoint, "greet.py")
        checks = self.verifier.verify_python_project(self.root, spec)
        self.assertEqual(_by_id(checks)["python_json_brownfield"].status, "verified_passed",
                         _by_id(checks)["python_json_brownfield"].details)

    def test_unsafe_targets_ignored_and_no_entrypoint_is_unavailable(self) -> None:
        _write(self.root, "lib.py", "X = 1\n")
        spec = derive_python_spec_from_prompt("Add a helper", ["../evil.py", "lib.py"], self.root)
        self.assertEqual(spec.target_files, ("lib.py",))
        self.assertIsNone(spec.entrypoint)
        by_id = _by_id(self.verifier.verify_python_project(self.root, spec))
        self.assertEqual(by_id["python_syntax_gate"].status, "verified_passed")
        self.assertEqual(by_id["python_cli_valid"].status, "verification_unavailable")

    def test_method_delegates_to_module_function(self) -> None:
        _write(self.root, "main.py", GREENFIELD_CLI)
        self.assertEqual(
            self.verifier.derive_python_spec_from_prompt("CSV tool", ["main.py"], self.root),
            derive_python_spec_from_prompt("CSV tool", ["main.py"], self.root),
        )


if __name__ == "__main__":
    unittest.main()
