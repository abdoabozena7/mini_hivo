"""Offline rollback checks against real, disposable workspace files."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hivo.tools import ERR_INFRA, ToolContext, execute_tool
from hivo.tools.checkpoint_tool import _hash_file_streaming


class TestCheckpointScope(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory(dir=".", prefix=".checkpoint-scope-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.workspace = root / "workspace"
        self.scratch = root / "scratch"
        self.workspace.mkdir()
        self.ctx = ToolContext(workspace_root=self.workspace, scratch_dir=self.scratch)
        self.manifest_path = self.scratch / "checkpoints" / "manifests" / "baseline.json"

    def _write(self, rel: str, content: bytes) -> Path:
        path = self.workspace / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _checkpoint(self, action: str) -> dict:
        args = {"action": action}
        if action != "list":
            args["checkpoint_id"] = "baseline"
        return execute_tool("checkpoint", args, self.ctx)

    def test_ignore_drift_preserves_uncaptured_bytes_and_removes_new_in_scope_files(self) -> None:
        old_ignore = b"/hidden-dir/\r\n*.local\r\n"
        original = b"value = 'before'\r\n"
        hidden_bytes = b"\x00synthetic fixture\xff\r\n"
        gitignore = self._write(".gitignore", old_ignore)
        tracked = self._write("tracked.py", original)
        ignored_file = self._write("old.local", hidden_bytes)
        ignored_child = self._write("hidden-dir/old.bin", hidden_bytes)
        ignored_cache = self._write("__pycache__/tracked.fixture.pyc", hidden_bytes)
        (self.workspace / "old-empty").mkdir()
        baseline = self._checkpoint("create")
        self.assertTrue(baseline["ok"], baseline)
        self.assertEqual(baseline["data"]["file_count"], 2)
        hidden_sha = hashlib.sha256(hidden_bytes).hexdigest()
        self.assertFalse((self.scratch / "checkpoints" / "blobs" / hidden_sha).exists())

        gitignore.write_bytes(b"# Both fixtures are now visible.\n")
        tracked.write_bytes(b"value = 'edited'\n")
        new_file = self._write("new-dir/new.txt", b"new in scope")
        child_of_old_dir = self._write("old-empty/new.txt", b"new in a pre-existing directory")
        unknown_child = self._write("hidden-dir/unknown.bin", b"not proven absent")

        result = self._checkpoint("rollback")
        self.assertEqual(ignored_file.read_bytes(), hidden_bytes)
        self.assertEqual(ignored_child.read_bytes(), hidden_bytes)
        self.assertEqual(ignored_cache.read_bytes(), hidden_bytes)
        self.assertEqual(unknown_child.read_bytes(), b"not proven absent")
        self.assertEqual(gitignore.read_bytes(), old_ignore)
        self.assertEqual(tracked.read_bytes(), original)
        self.assertFalse(new_file.exists())
        self.assertFalse(new_file.parent.exists())
        self.assertFalse(child_of_old_dir.exists())
        self.assertTrue(child_of_old_dir.parent.is_dir())
        self.assertTrue(result["ok"], result)
        receipt = result["data"]
        self.assertEqual(receipt["restored_files"], [".gitignore", "tracked.py"])
        self.assertEqual(receipt["deleted_files"], ["new-dir/new.txt", "old-empty/new.txt"])
        self.assertEqual(receipt["skipped_deletions"], ["hidden-dir", "old.local"])
        self.assertTrue(receipt["exact_match"])
        self.assertEqual(receipt["tree_hash"], baseline["data"]["tree_hash"])

    def test_new_ignore_rule_does_not_authorize_delete_or_an_exact_receipt(self) -> None:
        original_ignore = b"# Original ignore rules.\n"
        gitignore = self._write(".gitignore", original_ignore)
        baseline = self._checkpoint("create")
        self.assertTrue(baseline["ok"], baseline)
        gitignore.write_bytes(b"/newly-ignored.txt\n")
        newly_ignored = self._write("newly-ignored.txt", b"still excluded during rollback")

        result = self._checkpoint("rollback")
        self.assertTrue(result["ok"], result)
        self.assertEqual(gitignore.read_bytes(), original_ignore)
        self.assertEqual(newly_ignored.read_bytes(), b"still excluded during rollback")
        self.assertEqual(result["data"]["deleted_files"], [])
        self.assertEqual(result["data"]["skipped_deletions"], ["newly-ignored.txt"])
        self.assertFalse(result["data"]["exact_match"])
        self.assertNotEqual(result["data"]["tree_hash"], baseline["data"]["tree_hash"])

    def test_unsuccessful_baseline_file_read_is_not_evidence_of_absence(self) -> None:
        uncaptured = self._write("unreadable.txt", b"pre-existing fixture")
        tracked = self._write("tracked.txt", b"before")

        def fail_one_read(path: Path) -> tuple[str, int]:
            if path == uncaptured.resolve():
                raise PermissionError("synthetic read failure at checkpoint creation")
            return _hash_file_streaming(path)

        with patch("hivo.tools.checkpoint_tool._hash_file_streaming", side_effect=fail_one_read):
            baseline = self._checkpoint("create")
        self.assertTrue(baseline["ok"], baseline)
        self.assertEqual(baseline["data"]["file_count"], 1)
        tracked.write_bytes(b"after")
        new_file = self._write("new.txt", b"new in scope")

        result = self._checkpoint("rollback")
        self.assertEqual(uncaptured.read_bytes(), b"pre-existing fixture")
        self.assertEqual(tracked.read_bytes(), b"before")
        self.assertFalse(new_file.exists())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["skipped_deletions"], ["unreadable.txt"])
        self.assertEqual(result["data"]["deleted_files"], ["new.txt"])
        self.assertTrue(result["data"]["exact_match"])

    def test_legacy_checkpoint_restores_known_files_without_deleting_unknown_paths(self) -> None:
        tracked = self._write("tracked.txt", b"before")
        baseline = self._checkpoint("create")
        self.assertTrue(baseline["ok"], baseline)
        manifest = json.loads(self.manifest_path.read_bytes())
        legacy = {
            key: manifest[key]
            for key in ("checkpoint_id", "created_at", "git_head", "tree_hash", "files")
        }
        self.manifest_path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(self._checkpoint("list")["data"]["count"], 1)
        tracked.write_bytes(b"after")
        unknown = self._write("unknown.txt", b"origin unknown")

        result = self._checkpoint("rollback")
        self.assertEqual(unknown.read_bytes(), b"origin unknown")
        self.assertEqual(tracked.read_bytes(), b"before")
        self.assertTrue(result["ok"], result)
        receipt = result["data"]
        self.assertEqual(receipt["restored_files"], ["tracked.txt"])
        self.assertEqual(receipt["deleted_files"], [])
        self.assertEqual(receipt["deletion_scope"], "restore_only")
        self.assertEqual(receipt["skipped_deletions"], ["unknown.txt"])
        self.assertFalse(receipt["exact_match"])

    def test_missing_coverage_and_unknown_versions_fail_before_mutation(self) -> None:
        tracked = self._write("tracked.txt", b"before")
        baseline = self._checkpoint("create")
        self.assertTrue(baseline["ok"], baseline)
        manifest = json.loads(self.manifest_path.read_bytes())
        tracked.write_bytes(b"after")
        new_file = self._write("new.txt", b"do not delete on invalid evidence")

        for overrides in ({"coverage": None}, {"format_version": 100}):
            with self.subTest(overrides=overrides):
                self.manifest_path.write_text(json.dumps({**manifest, **overrides}), encoding="utf-8")
                result = self._checkpoint("rollback")
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error_code"], ERR_INFRA)
                self.assertEqual(tracked.read_bytes(), b"after")
                self.assertEqual(new_file.read_bytes(), b"do not delete on invalid evidence")


if __name__ == "__main__":
    unittest.main()
