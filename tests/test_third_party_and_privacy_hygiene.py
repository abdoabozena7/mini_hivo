"""Repository hygiene: third-party notices, no external CDN/font trackers,
no retired v1 imports in hivo/desktop, and the Hard Rule Lock."""

from __future__ import annotations

import ast
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULE_LOCK_BASE = "b0200d0aa3e4d8647c25535546b3cc7c2dcf10ac"
RULE_LOCK_PATHS = ("AGENTS.md", "CLAUDE.md", "dev_rules")
TRACKER_HOSTS = (
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "unpkg.com",
    "cdn.jsdelivr.net",
)
RETIRED_V1_NAMES = {"mini", "SingleModelPolicy"}


def _studio_sources() -> list[Path]:
    studio = ROOT / "apps" / "studio"
    files = [studio / "index.html"]
    files += sorted((studio / "src").rglob("*.css"))
    files += sorted((studio / "src").rglob("*.tsx"))
    return files


class ThirdPartyNoticesTests(unittest.TestCase):
    def test_mit_notice_for_coding_agent_is_present(self) -> None:
        notices = ROOT / "THIRD_PARTY_NOTICES.md"
        self.assertTrue(notices.is_file(), "THIRD_PARTY_NOTICES.md is missing")
        text = notices.read_text(encoding="utf-8")
        self.assertTrue(text.strip(), "THIRD_PARTY_NOTICES.md is empty")
        self.assertIn("coding_agent", text)
        self.assertIn("MIT License", text)
        self.assertIn("Copyright", text)
        self.assertIn("Permission is hereby granted, free of charge", text)


class StudioNoExternalTrackersTests(unittest.TestCase):
    def test_studio_sources_exist(self) -> None:
        sources = _studio_sources()
        self.assertTrue(sources[0].is_file(), "apps/studio/index.html is missing")
        self.assertTrue(
            any(p.suffix == ".tsx" for p in sources), "no Studio .tsx sources found"
        )
        self.assertTrue(
            any(p.suffix == ".css" for p in sources), "no Studio .css sources found"
        )

    def test_no_external_font_or_cdn_references(self) -> None:
        offenders = []
        for path in _studio_sources():
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for host in TRACKER_HOSTS:
                if host in text:
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}: {host}")
        self.assertEqual(offenders, [], f"external tracker references: {offenders}")


class NoV1ImportsTests(unittest.TestCase):
    def test_desktop_python_files_do_not_import_v1(self) -> None:
        desktop = ROOT / "hivo" / "desktop"
        files = sorted(desktop.rglob("*.py"))
        self.assertTrue(files, "no Python files found in hivo/desktop")
        offenders = []
        for path in files:
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        names.append(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        names.append(node.module)
                        names.extend(f"{node.module}.{a.name}" for a in node.names)
                        names.extend(a.name for a in node.names)
                    elif node.level == 0:
                        names.extend(a.name for a in node.names)
                for name in names:
                    parts = name.split(".")
                    if parts[0] == "mini" or any(
                        part in RETIRED_V1_NAMES for part in parts
                    ):
                        offenders.append(f"{rel}:{node.lineno}: {name}")
        self.assertEqual(offenders, [], f"retired v1 imports: {offenders}")


class HardRuleLockTests(unittest.TestCase):
    def test_rule_files_unchanged_since_lock_commit(self) -> None:
        base = subprocess.run(
            ["git", "cat-file", "-e", f"{RULE_LOCK_BASE}^{{commit}}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(base.returncode, 0, f"lock commit unavailable: {base.stderr}")
        result = subprocess.run(
            ["git", "diff", RULE_LOCK_BASE, "--", *RULE_LOCK_PATHS],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "", "unauthorized rule edits detected")


if __name__ == "__main__":
    unittest.main()
