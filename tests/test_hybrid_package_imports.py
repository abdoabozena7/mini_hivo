"""Verify the active v2 import boundary in fresh, offline interpreters."""

from pathlib import Path
import subprocess
import sys
from textwrap import dedent
import unittest


_REPO_ROOT = Path(__file__).resolve().parents[1]
_BLOCK_RETIRED_IMPORTS = """\
import sys

allowed = {
    "hivo.tools", "hivo.providers", "hivo.hybrid", "hivo.benchmarks",
}
retired_imports = []


class BlockRetiredImports:
    def find_spec(self, fullname, path=None, target=None):
        root = ".".join(fullname.split(".")[:2])
        if fullname == "mini" or (root.startswith("hivo.") and root not in allowed):
            retired_imports.append(fullname)
            raise ModuleNotFoundError(f"Retired module is unavailable: {fullname}", name=fullname)


sys.meta_path.insert(0, BlockRetiredImports())
"""


class TestHybridPackageImports(unittest.TestCase):
    def _run_python(self, source: str, *, block_retired: bool = False) -> str:
        code = dedent(source)
        if block_retired:
            code = _BLOCK_RETIRED_IMPORTS + code + "\nassert not retired_imports, retired_imports\n"
        result = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-c", code],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_active_packages_import_without_retired_modules(self) -> None:
        self._run_python(
            """
            import hivo.tools
            import hivo.providers
            import hivo.hybrid
            import hivo.benchmarks
            """,
            block_retired=True,
        )

    def test_preflight_help_runs_without_retired_modules(self) -> None:
        stdout = self._run_python(
            """
            import runpy

            def reject_probes(event, args):
                if event in {"subprocess.Popen", "socket.connect", "socket.getaddrinfo"}:
                    raise AssertionError(f"Help must not start a host probe: {event}")

            sys.addaudithook(reject_probes)
            sys.argv = ["preflight", "--help"]
            try:
                runpy.run_module("hivo.benchmarks.preflight", run_name="__main__", alter_sys=True)
            except SystemExit as exc:
                assert exc.code == 0, exc.code
            else:
                raise AssertionError("Preflight did not exit after --help")
            """,
            block_retired=True,
        )
        self.assertIn("usage:", stdout)
        self.assertIn("--skip-local-worker", stdout)

    def test_legacy_reexports_are_lazy_and_compatible(self) -> None:
        self._run_python(
            """
            import sys
            import hivo

            assert "SingleModelPolicy" in dir(hivo)
            assert not hasattr(hivo, "not_a_legacy_export")
            assert "hivo.model_policy" not in sys.modules

            from hivo import CORE5_READ_ONLY_SUPPORT, SingleModelPolicy
            from hivo.model_policy import SingleModelPolicy as implementation
            from hivo.repair_problem import READ_ONLY_SUPPORT

            assert SingleModelPolicy is hivo.SingleModelPolicy is implementation
            assert CORE5_READ_ONLY_SUPPORT is READ_ONLY_SUPPORT
            exports = {}
            exec("from hivo import *", exports)
            assert exports.keys() - {"__builtins__"} == set(hivo.__all__)
            assert exports["SingleModelPolicy"] is implementation
            """
        )
