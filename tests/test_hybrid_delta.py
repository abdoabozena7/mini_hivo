"""Controlled filesystem checks for the worker delta handoff."""

from pathlib import Path
import tempfile
import unittest

from hivo.hybrid.delta import WorkerDelta, compute_worker_delta


class WorkerDeltaTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory(prefix=".worker-delta-", dir=".")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()

    def test_scoped_byte_identical_write_and_empty_file_transitions(self) -> None:
        nested = self.root / "nested"
        nested.mkdir()
        created = nested / "created.txt"
        removed = self.root / "removed.txt"
        stable = self.root / "stable.txt"
        absent = self.root / "missing-dir" / "absent.txt"
        removed.write_bytes(b"")
        stable.write_bytes(b"same\r\n")
        snapshot = {stable: stable.read_bytes(), removed: removed.read_bytes(), created: None, absent: None}

        stable.write_bytes(b"same\r\n")
        created.write_bytes(b"")
        removed.unlink()
        (self.root / "untracked.txt").write_bytes(b"not in the snapshot\n")

        delta = compute_worker_delta(snapshot, self.root, max_chars=500)
        self.assertEqual(delta.modified_files, ("nested/created.txt", "removed.txt"))
        self.assertIn("--- /dev/null\n+++ b/nested/created.txt\n", delta.unified_diff)
        self.assertIn("--- a/removed.txt\n+++ /dev/null\n", delta.unified_diff)
        self.assertNotIn("@@", delta.unified_diff)
        self.assertFalse(delta.truncated)
        self.assertEqual(delta.original_chars, len(delta.unified_diff))
        self.assertEqual(
            compute_worker_delta({stable: snapshot[stable], absent: None}, self.root, max_chars=0),
            WorkerDelta((), "", False, 0),
        )

    def test_preserves_line_endings_and_marks_each_unterminated_side(self) -> None:
        path = self.root / "text.txt"
        cases = (
            (b"tail", b"tail\n", "-tail\n\\ No newline at end of file\n+tail\n"),
            (b"tail \t\n", b"tail \t", "-tail \t\n+tail \t\n\\ No newline at end of file\n"),
            (
                b"old",
                b"new",
                "-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n",
            ),
            (b"tail\r\n", b"tail\n", "-tail\r\n+tail\n"),
        )
        for before, after, hunk in cases:
            with self.subTest(before=before, after=after):
                path.write_bytes(before)
                snapshot = {path: path.read_bytes()}
                path.write_bytes(after)

                delta = compute_worker_delta(snapshot, self.root, max_chars=500)
                self.assertEqual(delta.modified_files, ("text.txt",))
                self.assertEqual(delta.unified_diff, "--- a/text.txt\n+++ b/text.txt\n@@ -1 +1 @@\n" + hunk)

    def test_same_size_nontext_changes_are_not_lost_to_utf8_replacement(self) -> None:
        malformed = self.root / "opaque.bin"
        nul = self.root / "nul.bin"
        malformed.write_bytes(b"\xff")
        nul.write_bytes(b"a\x00")
        snapshot = {malformed: malformed.read_bytes(), nul: nul.read_bytes()}
        malformed.write_bytes(b"\xfe")
        nul.write_bytes(b"b\x00")

        delta = compute_worker_delta(snapshot, self.root, max_chars=500)
        self.assertEqual(delta.modified_files, ("nul.bin", "opaque.bin"))
        self.assertIn("Binary files a/nul.bin and b/nul.bin differ\n", delta.unified_diff)
        self.assertIn("Binary files a/opaque.bin and b/opaque.bin differ\n", delta.unified_diff)
        self.assertNotIn("\ufffd", delta.unified_diff)
        self.assertNotIn("\x00", delta.unified_diff)

    def test_cap_counts_marker_and_keeps_complete_metadata(self) -> None:
        first = self.root / "a.txt"
        last = self.root / "z.txt"
        first.write_bytes(("\u00e9" * 400 + "\n").encode("utf-8"))
        last.write_bytes(b"last\n")
        snapshot = {last.relative_to(self.root): None, first: None}
        full = compute_worker_delta(snapshot, self.root, max_chars=2_000)
        size = len(full.unified_diff)
        self.assertGreater(size, 300)
        self.assertLess(size, len(full.unified_diff.encode("utf-8")))
        for cap in (0, 1, 16, 300, size - 1, size, size + 1):
            with self.subTest(cap=cap):
                delta = compute_worker_delta(snapshot, self.root, max_chars=cap)
                self.assertEqual(delta.modified_files, ("a.txt", "z.txt"))
                self.assertEqual(delta.original_chars, size)
                self.assertEqual(delta.truncated, cap < size)
                self.assertLessEqual(len(delta.unified_diff), cap)
                if cap >= size:
                    self.assertEqual(delta.unified_diff, full.unified_diff)
                elif cap == 300:
                    self.assertTrue(delta.unified_diff.endswith(f"[unified_diff truncated from {size} chars]"))
                elif cap == 1:
                    self.assertEqual(delta.unified_diff, "\u2026")

    def test_rejects_invalid_limit_and_targets_instead_of_inventing_noop(self) -> None:
        with self.assertRaisesRegex(ValueError, "max_chars"):
            compute_worker_delta({}, self.root, max_chars=-1)
        with self.assertRaises(ValueError):
            compute_worker_delta({self.root.parent / "outside.txt": None}, self.root, max_chars=500)

        path = self.root / "changed_type"
        path.write_bytes(b"was a file")
        snapshot = {path: path.read_bytes()}
        path.unlink()
        path.mkdir()
        with self.assertRaises(OSError):
            compute_worker_delta(snapshot, self.root, max_chars=500)
