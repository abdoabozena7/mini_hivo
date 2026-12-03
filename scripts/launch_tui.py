"""CLI launcher for Mini Hivo's interactive v2 TUI.

Usage:
    python scripts/launch_tui.py [args...]
    python -m hivo.tui [args...]
"""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


if __name__ == "__main__":
    from hivo.tui.cli import main

    raise SystemExit(main())
