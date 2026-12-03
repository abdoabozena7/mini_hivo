"""Offline workspace diff tests using real files and independent byte hashes."""

from __future__ import annotations

import hashlib
import os
import shutil
import unittest
from pathlib import Path
from uuid import uuid4

from hivo.desktop.workspace_diff import (
    RunDiffTracker,
    WorkspaceSnapshotter,
    capture_workspace_manifest,
    detect_external_changes,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class WorkspaceDiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).parent / f".workspace-diff-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)

    def write(self, path: str, data: bytes) -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        return file

    def test_snapshot_captures_dirty_and_ignored_user_bytes_not_git_metadata(self) -> None:
        self.write("tracked.py", b"original\n")
        edited = b"already edited before the run\r\n"
        self.write("tracked.py", edited)
        note = "My caf\u00e9 notes\n".encode("utf-8")
        self.write("private/notes.txt", note)
        self.write(".gitignore", b"private/\n")
        self.write(".git", b"gitdir: worktree metadata\n")
        for name in (".git", "node_modules", ".venv", "__pycache__", "target", "dist"):
            self.write(f"nested/{name}/excluded.txt", b"not workspace source")

        snapshot = WorkspaceSnapshotter.capture_workspace_manifest(self.root)

        self.assertEqual(list(snapshot), [".gitignore", "private/notes.txt", "tracked.py"])
        for path, data in [("tracked.py", edited), ("private/notes.txt", note)]:
            with self.subTest(path=path):
                entry = snapshot[path]
                self.assertEqual((entry.size, entry.sha256), (len(data), _sha256(data)))
                self.assertEqual(entry.text_preview, data.decode("utf-8"))

    def test_preview_limit_is_measured_in_bytes_without_truncating_digest(self) -> None:
        limit = "\u00e9" * (128 * 1024)
        exact = limit.encode("utf-8")
        larger = exact + b"!" * (2 * 1024 * 1024)
        self.write("exact.txt", exact)
        self.write("one-byte-over.txt", exact + b"!")
        self.write("large.txt", larger)

        snapshot = capture_workspace_manifest(self.root)

        self.assertEqual(snapshot["exact.txt"].text_preview, limit)
        for path, data in [("one-byte-over.txt", exact + b"!"), ("large.txt", larger)]:
            with self.subTest(path=path):
                self.assertIsNone(snapshot[path].text_preview)
                self.assertEqual(snapshot[path].size, len(data))
                self.assertEqual(snapshot[path].sha256, _sha256(data))

    def test_verified_write_becomes_user_modified_on_same_size_edit(self) -> None:
        before, written, external = b"original\r\n", b"agent", b"Agent"
        path = self.write("main.txt", before)
        expected = _sha256(written)
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))

        tracker.mark_proposed("main.txt")
        self.assertEqual(tracker.get_file_state("main.txt"), "proposed")
        self.assertFalse(tracker.mark_verified("main.txt", expected))
        self.assertEqual(tracker.compute_file_diffs(self.root), [])

        path.write_bytes(written)
        tracker.mark_written("main.txt", expected)
        self.assertFalse(tracker.mark_verified("main.txt", _sha256(before)))
        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.state, record.verified), ("written", False))

        self.assertTrue(tracker.mark_verified("main.txt", expected))
        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.state, record.verified), ("verified", True))
        self.assertEqual((record.pre_sha256, record.post_sha256), (_sha256(before), expected))

        path.write_bytes(external)
        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.state, record.verified), ("user_modified", False))
        self.assertEqual((record.change_type, record.post_sha256), ("modified", _sha256(external)))
        self.assertEqual(record.unified_diff, (
            "--- a/main.txt\n+++ b/main.txt\n@@ -1 +1 @@\n"
            "-original\r\n+Agent\n\\ No newline at end of file\n"
        ))
        self.assertFalse(tracker.mark_verified("main.txt", expected))

        path.write_bytes(written)
        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.state, record.verified), ("user_modified", False))
        tracker.mark_written("main.txt", expected)
        self.assertTrue(tracker.mark_verified("main.txt", expected))

    def test_revert_to_baseline_invalidates_verification_without_final_diff(self) -> None:
        path = self.write("main.txt", b"before\n")
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))
        path.write_bytes(b"after\n")
        tracker.mark_written("main.txt", _sha256(b"after\n"))
        self.assertTrue(tracker.mark_verified("main.txt", _sha256(b"after\n")))

        path.write_bytes(b"before\n")
        self.assertEqual(tracker.compute_file_diffs(self.root), [])
        self.assertEqual(tracker.get_file_state("main.txt"), "user_modified")
        self.assertFalse(tracker.mark_verified("main.txt", _sha256(b"after\n")))

    def test_added_hello_html_and_deleted_text_have_deterministic_diffs(self) -> None:
        old_file = self.write("old.txt", b"old content\n")
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))
        old_file.unlink()
        tracker.mark_written("old.txt", None)
        self.assertFalse(tracker.mark_verified("old.txt", _sha256(b"")))
        self.assertTrue(tracker.mark_verified("old.txt", None))
        hello = b"<!doctype html>\n<h1>Hello</h1>\n"
        self.write("hello.html", hello)
        tracker.mark_written("hello.html", _sha256(hello))

        results = tracker.compute_file_diffs(self.root)

        self.assertEqual(results, tracker.compute_file_diffs(self.root))
        self.assertEqual([record.path for record in results], ["hello.html", "old.txt"])
        added, deleted = results
        self.assertEqual((added.change_type, added.pre_sha256, added.post_sha256), (
            "added", None, _sha256(hello),
        ))
        self.assertEqual(added.unified_diff, (
            "--- /dev/null\n+++ b/hello.html\n@@ -0,0 +1,2 @@\n"
            "+<!doctype html>\n+<h1>Hello</h1>\n"
        ))
        self.assertEqual((deleted.change_type, deleted.state, deleted.verified), ("deleted", "verified", True))
        self.assertEqual((deleted.pre_sha256, deleted.post_sha256), (_sha256(b"old content\n"), None))
        self.assertEqual(deleted.unified_diff, "--- a/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old content\n")

        old_file.write_bytes(b"recreated externally\n")
        _, recreated = tracker.compute_file_diffs(self.root)
        self.assertEqual((recreated.change_type, recreated.state, recreated.verified), (
            "modified", "user_modified", False,
        ))

    def test_journal_conflict_has_priority_and_external_proposal_is_not_owned(self) -> None:
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))
        content = b"planned content\n"
        tracker.mark_proposed("conflicted.txt")
        self.write("conflicted.txt", content)
        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.change_type, record.state, record.verified), ("added", "user_modified", False))

        tracker.mark_conflict("conflicted.txt")
        self.assertFalse(tracker.mark_verified("conflicted.txt", _sha256(content)))
        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.state, record.verified), ("conflict", False))
        self.assertEqual(record.post_sha256, _sha256(content))

    def test_binary_diff_keeps_exact_hashes_and_omits_text_patch(self) -> None:
        path = self.write("binary.bin", b"prefix\0suffix")
        self.write("invalid-utf8.dat", b"\xff\xfe")
        baseline = capture_workspace_manifest(self.root)
        self.assertIsNone(baseline["binary.bin"].text_preview)
        self.assertIsNone(baseline["invalid-utf8.dat"].text_preview)
        tracker = RunDiffTracker(baseline)
        new = b"looks textual now\n"
        path.write_bytes(new)
        tracker.mark_written("binary.bin", _sha256(new))

        (record,) = tracker.compute_file_diffs(self.root)
        self.assertEqual((record.change_type, record.state), ("modified", "written"))
        self.assertEqual((record.pre_sha256, record.post_sha256), (_sha256(b"prefix\0suffix"), _sha256(new)))
        self.assertIsNone(record.unified_diff)

    def test_preservation_fails_for_single_untracked_byte_with_same_size_and_mtime(self) -> None:
        note = self.write("private/notes.txt", b"my notes\n")
        self.write("dirty.txt", b"already edited before run\r\n")
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))
        self.write("hello.html", b"<h1>Hello</h1>\n")
        self.assertTrue(tracker.verify_unowned_files_preserved(self.root, ["hello.html"]).passed)

        timestamps = note.stat()
        note.write_bytes(b"my Notes\n")
        os.utime(note, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))
        self.assertEqual(note.stat().st_mtime_ns, timestamps.st_mtime_ns)
        verdict = tracker.verify_unowned_files_preserved(self.root, iter(["hello.html"]))

        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.modified_paths, ("private/notes.txt",))
        self.assertEqual(verdict.deleted_paths, ())
        self.assertEqual(verdict.unexpected_added_paths, ())
        self.assertEqual(note.read_bytes(), b"my Notes\n")

    def test_preservation_scope_is_exact_and_unexpected_creations_fail(self) -> None:
        owned = self.write("docs/main.txt", b"prior\n")
        missing = self.write("notes.txt", b"user file\n")
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))
        owned.write_bytes(b"allowed edit\n")
        missing.unlink()
        self.write("docs/extra.txt", b"unexpected edit\n")
        self.write("result.txt", b"allowed new file\n")

        verdict = tracker.verify_unowned_files_preserved(
            self.root, [str(Path("docs") / "main.txt"), "docs", "result.txt", "note.txt"],
        )

        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.modified_paths, ())
        self.assertEqual(verdict.deleted_paths, ("notes.txt",))
        self.assertEqual(verdict.unexpected_added_paths, ("docs/extra.txt",))
        with self.assertRaises(ValueError):
            tracker.verify_unowned_files_preserved(self.root, ["docs/../notes.txt"])

    def test_external_changes_report_added_modified_and_deleted_sorted(self) -> None:
        unchanged = self.write("unchanged.txt", b"same bytes\n")
        removed = self.write("z.txt", b"old\n")
        self.write("mid/file.txt", b"old\n")
        baseline = capture_workspace_manifest(self.root)

        removed.unlink()
        self.write("mid/file.txt", b"new\n")
        self.write("a.txt", b"created externally\n")
        self.write("nested/dist/new.txt", b"ignored build artifact\n")
        os.utime(unchanged, (1000, 1000))

        self.assertEqual(detect_external_changes(baseline, self.root), ["a.txt", "mid/file.txt", "z.txt"])
        self.assertEqual(detect_external_changes(capture_workspace_manifest(self.root), self.root), [])

    def test_missing_workspace_is_not_a_passing_preservation_verdict(self) -> None:
        tracker = RunDiffTracker({})
        with self.assertRaises(FileNotFoundError):
            tracker.verify_unowned_files_preserved(self.root / "missing", [])

    def test_link_does_not_read_target_contents_and_is_not_silently_excluded(self) -> None:
        target = self.write("dist/private.txt", b"contents excluded from workspace")
        tracker = RunDiffTracker(capture_workspace_manifest(self.root))
        link = self.root / "link.txt"
        try:
            link.symlink_to(target)
        except NotImplementedError:
            self.skipTest("Symlinks are not supported")
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            self.skipTest("Windows symlink creation privilege is unavailable")

        verdict = tracker.verify_unowned_files_preserved(self.root, [])
        self.assertEqual(verdict.unexpected_added_paths, ("link.txt",))
        preview = capture_workspace_manifest(self.root)["link.txt"]
        self.assertIsNone(preview.text_preview)
        self.assertNotEqual(preview.sha256, _sha256(target.read_bytes()))


if __name__ == "__main__":
    unittest.main()
