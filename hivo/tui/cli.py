"""Command-line entry point for the v2 terminal shell."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from hivo.providers import DEFAULT_OLLAMA_BASE_URL
from hivo.tools.base import atomic_write_bytes

from .config import CLOUD_PROVIDERS, DEFAULT_MODEL, MODES, TuiConfig, resolve_state_dir
from .controller import TuiController, display_doctor
from .doctor import run_doctor
from .safety import compact_line, redact_data
from .session_store import DATABASE_NAME, SqliteSessionStore
from .view import PlainTuiView, RichTuiView

_EXIT_CODES = {"completed": 0, "failed": 1, "blocked": 2, "cancelled": 130}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m hivo.tui", description="Hivo v2 terminal shell.", allow_abbrev=False)
    parser.add_argument("--workspace", default=".", help="Existing workspace directory (default: current directory).")
    parser.add_argument("--state-dir", help="Session data directory; must be disjoint from the workspace.")
    parser.add_argument("--mode", choices=MODES, default="chat")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Installed local Ollama model tag.")
    parser.add_argument("--target-file", help="Workspace-relative target for single_file mode.")
    parser.add_argument("--base-url", default=DEFAULT_OLLAMA_BASE_URL, help="Literal loopback Ollama URL.")
    parser.add_argument("--cloud-provider", help=f"Cloud orchestrator preset: {', '.join(CLOUD_PROVIDERS)}.")
    parser.add_argument("--local-orchestrator", action="store_true", help="Use Ollama for hybrid orchestration.")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--session", help="Select a session by ID, unique prefix, or name.")
    selection.add_argument("--session-name", help="Name a new session.")
    selection.add_argument("--resume-latest", action="store_true", help="Select the latest session for this workspace.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--prompt", help="Run one prompt without interactive input.")
    action.add_argument("--doctor", action="store_true", help="Check the workspace, state, and endpoint setup.")
    action.add_argument("--sessions", action="store_true", help="List local sessions without running a model.")
    parser.add_argument("--json-report", help="Write headless output as JSON to an external path or '-' for stdout.")
    parser.add_argument("--verbose", action="store_true", help="Show progress details.")
    return parser


def _report_path(argument: str | None, config: TuiConfig) -> Path | None:
    if argument is None or argument == "-":
        return None
    path = Path(argument).expanduser().resolve()
    if path.is_relative_to(config.workspace_root):
        raise ValueError("--json-report must resolve outside the workspace (or use '-').")
    if path.is_relative_to(config.state_dir):
        parts = path.relative_to(config.state_dir).parts
        if parts and parts[0].casefold() in {
            "logs", "locks", "scratch", DATABASE_NAME, DATABASE_NAME + "-wal", DATABASE_NAME + "-shm", DATABASE_NAME + "-journal",
        }:
            raise ValueError("--json-report cannot replace managed TUI state.")
    if path.is_dir():
        raise ValueError("--json-report requires a file path, not a directory.")
    return path


def _write_report(argument: str | None, config: TuiConfig, report: dict[str, Any]) -> None:
    if argument is None:
        return
    payload = json.dumps(redact_data(report), ensure_ascii=True, indent=2, allow_nan=False) + "\n"
    if argument == "-":
        sys.stdout.write(payload)
        sys.stdout.flush()
    else:
        path = _report_path(argument, config)
        assert path is not None
        atomic_write_bytes(path, payload.encode("utf-8"))


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)

    stderr = PlainTuiView(sys.stderr)
    try:
        workspace = Path(args.workspace)
        config = TuiConfig(
            workspace, resolve_state_dir(args.state_dir, workspace), mode=args.mode, model=args.model,
            base_url=args.base_url, target_file=args.target_file, cloud_provider=args.cloud_provider,
            local_orchestrator=args.local_orchestrator, verbose=args.verbose,
        )
        _report_path(args.json_report, config)
        interactive = args.prompt is None and not (args.doctor or args.sessions)
        if args.prompt is not None and not args.prompt.strip():
            raise ValueError("--prompt must contain a non-empty request.")
        if interactive and args.json_report is not None:
            raise ValueError("--json-report requires --prompt, --doctor, or --sessions.")
        if interactive and not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ValueError("Interactive mode requires a terminal. Use --prompt for headless execution.")
        if not args.doctor and not config.workspace_root.is_dir():
            raise ValueError("--workspace must be an existing directory.")

        view = RichTuiView(verbose=args.verbose) if interactive else PlainTuiView(
            sys.stderr if args.json_report == "-" else sys.stdout, verbose=args.verbose,
        )
        if args.doctor:
            health = run_doctor(config)
            display_doctor(view, health)
            code, report = (0 if health.ok else 2), {"ok": health.ok, **asdict(health)}
        else:
            with SqliteSessionStore(config.state_dir, reconcile_running=not args.sessions) as store:
                controller = TuiController(config, store, view)
                if args.sessions:
                    records = controller.show_sessions()
                    code, report = 0, {"sessions": [asdict(row) for row in records]}
                else:
                    session = controller.initialize_session(ref=args.session, name=args.session_name, resume_latest=args.resume_latest)
                    if interactive:
                        controller.run_interactive()
                        return 0
                    result = controller.execute_prompt(args.prompt)
                    turn = controller.last_turn
                    code = _EXIT_CODES[result.status]
                    report = {
                        **asdict(result), "session_id": session.session_id,
                        "turn_id": turn.turn_id if turn else None, "mode": config.mode, "model": config.model,
                        "trace_log_path": turn.trace_log_path if turn else None,
                        "elapsed_ms": turn.elapsed_ms if turn else None,
                    }
    except KeyboardInterrupt:
        stderr.line("Cancelled.")
        return 130
    except (ValueError, OSError, sqlite3.Error, RuntimeError, ImportError) as exc:
        stderr.line(compact_line(exc, 260))
        return 2

    try:
        _write_report(args.json_report, config, report)
    except KeyboardInterrupt:
        stderr.line("Cancelled.")
        return 130
    except (ValueError, RuntimeError) as exc:
        stderr.line(compact_line(exc, 260))
        return 2
    except OSError as exc:
        stderr.line(f"Could not save JSON report: {compact_line(exc, 240)}")
        return 1
    return code
