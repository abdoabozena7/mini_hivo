"""Offline behavioral checks for contiguous block certificates."""

from codecs import BOM_UTF8
from dataclasses import replace
import hashlib
import unittest

from hivo.hybrid.block_edit import capture_block, replace_block, verify_block_delta


class BlockEditTests(unittest.TestCase):
    def test_capture_counts_only_physical_lines_and_pins_bom(self):
        prefix = BOM_UTF8 + b"before\r\n"
        segment = "first\u2028still-line\nlast\r".encode("utf-8")
        suffix = b"next\r\nend"
        before = prefix + segment + suffix

        anchor = capture_block(before, 2, 3)
        self.assertEqual((anchor.prefix, anchor.segment, anchor.suffix), (prefix, segment, suffix))
        self.assertEqual(anchor.snapshot_sha256, hashlib.sha256(before).hexdigest())
        self.assertEqual(len(anchor.hashlines), 2)
        for line, label in enumerate(anchor.hashlines, 2):
            self.assertRegex(label, rf"^{line}:[0-9a-f]{{2}}$")
        self.assertNotIn("still-line", repr(anchor))
        self.assertEqual(capture_block(before, 1, 1).prefix, BOM_UTF8)
        with self.assertRaises(ValueError):
            capture_block(before, 6, 6)

    def test_replacement_retains_surrounding_bytes_and_terminal_style(self):
        before = BOM_UTF8 + "one\r\ntwo\nthree\rآخر".encode("utf-8")
        anchor = capture_block(before, 1, 2)
        after = replace_block(anchor, before, "alpha\rbeta\r\nγ\n")
        self.assertEqual(after, BOM_UTF8 + "alpha\rbeta\r\nγ\n\nthree\rآخر".encode("utf-8"))
        self.assertTrue(verify_block_delta(anchor, before, after))

        eof = capture_block(before, 4, 4)
        after = replace_block(eof, before, "終")
        self.assertEqual(after, BOM_UTF8 + "one\r\ntwo\nthree\r終".encode("utf-8"))
        self.assertTrue(verify_block_delta(eof, before, after))
        with self.assertRaises(ValueError):
            replace_block(eof, before, "終\n")
        self.assertFalse(verify_block_delta(eof, before, after + b"\n"))

    def test_rejects_invalid_ranges_and_non_text_snapshots(self):
        cases = (
            (b"a\n", 0, 1),
            (b"a\n", 2, 1),
            (b"a\n", 1, 2),
            (b"a\n", True, 1),
            (b"a\n", 1, 1.0),
            (b"", 1, 1),
            (BOM_UTF8, 1, 1),
            (b"\xff\n", 1, 1),
            (b"\0\n", 1, 1),
        )
        for before, start, end in cases:
            with self.subTest(before=before, start=start, end=end), self.assertRaises(ValueError):
                capture_block(before, start, end)

    def test_replay_rejects_stale_bytes_and_inconsistent_anchor(self):
        before = b"prefix\r\nold\nsuffix"
        anchor = capture_block(before, 2, 2)
        # The visible target line is identical; the full snapshot is not.
        stale = b"prefix\r\nold\nchanged"
        forged = replace(anchor, end_line=3)
        for invalid, current in ((anchor, stale), (forged, before)):
            with self.subTest(anchor=invalid, current=current):
                with self.assertRaises(ValueError):
                    replace_block(invalid, current, "new")
                self.assertFalse(verify_block_delta(invalid, current, b"prefix\r\nnew\nsuffix"))

    def test_delta_detects_each_changed_side_and_overlapping_context(self):
        before = b"repeat\nold\r\nrepeat\n"
        anchor = capture_block(before, 2, 2)
        self.assertEqual(replace_block(anchor, before, ""), b"repeat\nrepeat\n")
        self.assertTrue(verify_block_delta(anchor, before, b"repeat\nrepeat\n"))
        self.assertTrue(verify_block_delta(anchor, before, before))
        for invalid in (
            b"changed\nnew\r\nrepeat\n",
            b"repeat\nnew\r\nchanged\n",
            b"repeat\n",
            b"repeat\nnewrepeat\n",
            b"repeat\n\xff\r\nrepeat\n",
        ):
            with self.subTest(after=invalid):
                self.assertFalse(verify_block_delta(anchor, before, invalid))

    def test_rejects_changes_to_bom_or_retained_cr_boundary(self):
        before = b"left\rtarget\n\nright"
        anchor = capture_block(before, 2, 2)
        for replacement in ("", "\nnew", "\0", "\ud800"):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                replace_block(anchor, before, replacement)
        self.assertFalse(verify_block_delta(anchor, before, b"left\r\nright"))

        first = capture_block(before, 1, 1)
        with self.assertRaises(ValueError):
            replace_block(first, before, "\ufeffchanged")
        self.assertFalse(verify_block_delta(first, before, BOM_UTF8 + before))


if __name__ == "__main__":
    unittest.main()
