"""Offline round-trip checks for the benchmark workspace artifact."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hivo.benchmarks.patches import capture_workspace_patch


def _git(repo: Path, *args: str, data: bytes = b"") -> bytes:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=repo,
        input=data,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode:
        raise AssertionError(f"git {args} failed: {proc.stderr!r}")
    return proc.stdout


class BenchmarkPatchBytesTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory(prefix="patch-fixture-", dir=Path(__file__).resolve().parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "--local", "core.autocrlf", "false")
        _git(self.repo, "config", "--local", "core.filemode", "false")

    def _baseline(self, files: dict[str, bytes]) -> str:
        for path, data in files.items():
            (self.repo / path).write_bytes(data)
        _git(self.repo, "add", "-f", "-A")
        _git(
            self.repo, "-c", "user.name=Patch Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "--no-gpg-sign", "-m", "baseline",
        )
        return _git(self.repo, "rev-parse", "HEAD").strip().decode("ascii")

    def test_patch_replays_final_paths_bytes_and_modes_without_changing_source(self) -> None:
        original = {
            ".gitattributes": b"*.raw -text\n*.bin binary\nmanaged.txt text eol=crlf\n",
            ".gitignore": b"*.skip\n",
            "both.txt": b"baseline\n",
            "delete.txt": b"remove this file\n",
            "former name.txt": b"same content after rename\n",
            "managed.txt": b"old CRLF\r\n",
            "mixed.raw": b"old\r\nsame line\n",
            "payload.bin": b"\x00old\xff",
            "script.sh": b"#!/bin/sh\n",
            "staged.txt": b"baseline\n",
            "tracked.skip": b"tracked at baseline even though ignored\n",
        }
        sha = self._baseline(original)
        replay = self.root / "replay"
        _git(
            self.repo, "clone", "-q", "--no-hardlinks",
            "-c", "core.autocrlf=false", "-c", "core.filemode=false", ".", str(replay),
        )
        _git(self.repo, "config", "--local", "diff.renames", "false")
        _git(self.repo, "config", "--local", "diff.noprefix", "true")
        _git(self.repo, "update-index", "--chmod=+x", "script.sh")
        _git(self.repo, "update-index", "--assume-unchanged", "mixed.raw")
        _git(self.repo, "rm", "--cached", "-q", "tracked.skip")
        (self.repo / "both.txt").write_bytes(b"intermediate staged data\n")
        (self.repo / "forced.skip").write_bytes(b"force-added original\n")
        (self.repo / "staged.txt").write_bytes(b"staged only\n")
        _git(self.repo, "add", "-f", "both.txt", "forced.skip", "staged.txt")
        (self.repo / "delete.txt").unlink()
        (self.repo / "former name.txt").rename(self.repo / "moved name.txt")
        (self.repo / "ignored.skip").write_bytes(b"untracked and ignored\n")

        updates = {
            "both.txt": b"unstaged final data\n",
            "forced.skip": b"force-added final\n",
            "managed.txt": b"new CRLF\r\n",
            "mixed.raw": b"new byte \xff\r\nsame line\n",
            "moved name.txt": original["former name.txt"],
            "new file.txt": b"new and never staged\n",
            "payload.bin": b"\x00changed\xfe\r\n",
            "staged.txt": b"staged only\n",
            "tracked.skip": b"still present and modified in the workspace\n",
        }
        for path, data in updates.items():
            (self.repo / path).write_bytes(data)
        index = self.repo / ".git" / "index"
        config = self.repo / ".git" / "config"
        index_before, config_before = index.read_bytes(), config.read_bytes()
        git_files_before = set((self.repo / ".git").rglob("*"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            captured, repeated = list(pool.map(lambda _: capture_workspace_patch(self.repo, sha), range(2)))
        self.assertEqual(captured, repeated)
        self.assertEqual(index.read_bytes(), index_before)
        self.assertEqual(config.read_bytes(), config_before)
        self.assertEqual(set((self.repo / ".git").rglob("*")), git_files_before)
        self.assertIn(b"GIT binary patch\n", captured)
        self.assertIn(b"rename from former name.txt\nrename to moved name.txt\n", captured)
        self.assertIn(b"+new byte \xff\r\n", captured)
        self.assertNotIn(b"intermediate staged data", captured)

        artifact = self.root / "candidate.diff"
        artifact.write_bytes(captured)
        _git(replay, "apply", "--check", "--whitespace=nowarn", "-", data=artifact.read_bytes())
        _git(replay, "apply", "--index", "--whitespace=nowarn", "-", data=artifact.read_bytes())
        expected = original | updates
        del expected["former name.txt"], expected["delete.txt"]
        actual = {p.name: p.read_bytes() for p in replay.iterdir() if p.name != ".git"}
        self.assertEqual(actual, expected)
        self.assertIn(b"100755 ", _git(replay, "ls-files", "--stage", "script.sh"))

    def test_staged_case_rename_does_not_restore_baseline_spelling(self) -> None:
        sha = self._baseline({"draft.txt": b"same content\n"})
        replay = self.root / "replay"
        _git(self.repo, "clone", "-q", "--no-hardlinks", "--no-checkout", ".", str(replay))
        _git(replay, "read-tree", sha)
        _git(self.repo, "mv", "draft.txt", "middle.txt")
        _git(self.repo, "mv", "middle.txt", "Draft.txt")

        captured = capture_workspace_patch(self.repo, sha)
        # A case-insensitive worktree cannot apply a case-only rename in place.
        _git(replay, "apply", "--cached", "--check", "-", data=captured)
        _git(replay, "apply", "--cached", "-", data=captured)
        self.assertEqual(_git(replay, "ls-files", "-z"), b"Draft.txt\0")
        self.assertEqual(_git(replay, "show", ":Draft.txt"), b"same content\n")

    def test_empty_patch_is_distinct_from_capture_failure(self) -> None:
        sha = self._baseline({".gitignore": b"*.skip\n", "keep.txt": b"unchanged\n"})
        (self.repo / "noise.skip").write_bytes(b"ignore this\n")
        foreign_index = self.root / "foreign.index"
        foreign_index.write_bytes(b"not an index")
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(foreign_index)}):
            self.assertEqual(capture_workspace_patch(self.repo, sha), b"")
            with self.assertRaisesRegex(RuntimeError, "rev-parse"):
                capture_workspace_patch(self.repo, "not-a-commit")
        self.assertEqual(foreign_index.read_bytes(), b"not an index")
