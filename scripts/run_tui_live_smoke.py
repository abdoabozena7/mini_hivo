"""Host-verified live Ollama E2E smoke runner for Mini Hivo's v2 TUI CLI.

Exercises the real CLI subprocess (``python -m hivo.tui ...``) against an
installed local Ollama model across four end-to-end cases:

- T1 (``tui_doctor_and_sessions``): ``--doctor`` and ``--sessions`` readiness
  plus empty-workspace invariant.
- T2 (``tui_live_chat_streaming_bilingual``): live streaming chat turn,
  ``<think>`` leak guard, SQLite ``sessions.sqlite3`` + ``.jsonl`` trace
  persistence, and zero workspace pollution.
- T3 (``tui_single_file_synthesis``): ``--mode single_file`` synthesis of
  ``math_tool.py`` verified by an independent host Python subprocess oracle,
  ``changed_files`` / ``unified_diff`` assertions, and workspace isolation.
- T4 (``tui_swarm_5layer_build_and_session_resume``): ``--mode swarm`` build of
  ``core_ops.py`` + ``app_cli.py``, live ``progress_events`` verification,
  independent CLI subprocess oracle (valid + invalid args), and ``--sessions`` /
  ``--session "Swarm Build"`` persistence verification in ``sessions.sqlite3``.

Use ``--dry-run`` to verify imports, script syntax, CLI availability, and
non-overwrite report handling with zero LLM calls.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
import unicodedata
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hivo.hybrid.local import _validate_local_model_tag, _validate_local_url
from hivo.providers import DEFAULT_OLLAMA_BASE_URL

DEFAULT_MODEL = "qwen2.5-coder:3b"
DEFAULT_TIMEOUT_SEC = 300.0
_PASS_MARKER = "host_oracle_passed"
_THINK_TAG = re.compile(r"</?\s*think\b[^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class _RunContext:
    output_dir: Path
    state_dir: Path
    ws1: Path
    ws2: Path
    ws3: Path
    reports_dir: Path
    model: str
    base_url: str
    timeout_sec: float


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _git(*args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "--no-pager", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _run_tui_cli(args: list[str], *, timeout_sec: float) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    cmd = [sys.executable, "-m", "hivo.tui", *args]
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )


def _read_json_report(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"Missing expected JSON report: {path.name}"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Failed to parse JSON report {path.name}: {exc}"
    if not isinstance(payload, dict):
        return None, f"JSON report {path.name} must be a JSON object."
    return payload, None


def _list_dir_names(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir())


def _doctor_report_ok(report: Mapping[str, Any]) -> tuple[bool, str | None]:
    if report.get("error"):
        return False, f"Doctor reported error: {report['error']}"
    target: Mapping[str, Any] = report
    if isinstance(report.get("doctor"), Mapping):
        target = report["doctor"]
    if target.get("error"):
        return False, f"Doctor reported error: {target['error']}"

    for bool_key in ("ollama_ok", "model_installed", "model_ready"):
        if bool_key in target and target[bool_key] is not True:
            return False, f"Doctor check failed for {bool_key}={target[bool_key]!r}."

    if "ok" in target:
        if target["ok"] is True:
            return True, None
        return False, f"Doctor reported ok={target['ok']!r}."
    if "status" in target:
        if str(target["status"]).lower() in {"ok", "ready", "verified"}:
            return True, None
        return False, f"Doctor reported status={target['status']!r}."
    return False, "Doctor JSON report did not include an 'ok' or 'status' field."


def _inspect_sqlite_session(state_dir: Path, session_name: str) -> dict[str, Any]:
    db_path = state_dir / "sessions.sqlite3"
    if not db_path.is_file():
        return {"exists": False, "session_found": False, "turn_count": 0, "completed_turns": 0, "error": "sessions.sqlite3 not found"}
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return {"exists": True, "session_found": False, "turn_count": 0, "completed_turns": 0, "error": str(exc)}

    try:
        cur = conn.cursor()
        tables = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "sessions" not in tables:
            return {"exists": True, "session_found": False, "turn_count": 0, "completed_turns": 0, "error": "Missing 'sessions' table"}

        session_cols = {row[1] for row in cur.execute("PRAGMA table_info(sessions)").fetchall()}
        id_col = "session_id" if "session_id" in session_cols else "id"
        name_col = "name" if "name" in session_cols else ("title" if "title" in session_cols else None)
        if id_col not in session_cols or name_col is None:
            return {"exists": True, "session_found": False, "turn_count": 0, "completed_turns": 0, "error": f"Unexpected sessions columns: {sorted(session_cols)}"}

        rows = cur.execute(
            f"SELECT {id_col} FROM sessions WHERE {name_col} = ?",
            (session_name,),
        ).fetchall()
        session_ids = [str(r[0]) for r in rows]
        if not session_ids:
            return {"exists": True, "session_found": False, "session_ids": [], "turn_count": 0, "completed_turns": 0, "error": f"Session {session_name!r} not found in sessions.sqlite3"}

        turn_count = 0
        completed_turns = 0
        if "turns" in tables:
            turn_cols = {row[1] for row in cur.execute("PRAGMA table_info(turns)").fetchall()}
            placeholders = ",".join("?" for _ in session_ids)
            if "status" in turn_cols:
                t_rows = cur.execute(
                    f"SELECT status FROM turns WHERE session_id IN ({placeholders})",
                    session_ids,
                ).fetchall()
                turn_count = len(t_rows)
                completed_turns = sum(
                    1
                    for (st,) in t_rows
                    if str(st or "").lower() in {"completed", "verified", "ok", "done", "succeeded"}
                )
            else:
                turn_count = int(
                    cur.execute(
                        f"SELECT COUNT(*) FROM turns WHERE session_id IN ({placeholders})",
                        session_ids,
                    ).fetchone()[0]
                )
                completed_turns = turn_count
        return {
            "exists": True,
            "session_found": True,
            "session_ids": session_ids,
            "turn_count": turn_count,
            "completed_turns": completed_turns,
            "error": None,
        }
    finally:
        conn.close()


def _find_jsonl_traces(state_dir: Path) -> list[Path]:
    if not state_dir.is_dir():
        return []
    return sorted(p for p in state_dir.rglob("*.jsonl") if p.is_file() and p.stat().st_size > 0)


def _extract_event_kinds(events: Any) -> list[str]:
    if not isinstance(events, list):
        return []
    kinds: list[str] = []
    for item in events:
        if isinstance(item, Mapping):
            for key in ("event", "kind", "type", "status"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    kinds.append(value)
                    break
        elif isinstance(item, str) and item:
            kinds.append(item)
    return kinds


def _model_preflight(base_url: str, model: str) -> dict[str, Any]:
    url = urlsplit(base_url)
    try:
        with closing(HTTPConnection(url.hostname, url.port, timeout=8)) as connection:
            connection.request("GET", "/api/tags")
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f"Ollama /api/tags returned HTTP {response.status}.")
                tags = json.loads(response.read(2_000_000))
        if not isinstance(tags, dict) or not isinstance(tags.get("models"), list):
            raise ValueError("Ollama /api/tags did not return a model list.")
    except (OSError, HTTPException, ValueError) as exc:
        return {"ready": False, "error": f"Ollama preflight failed: {exc}"}

    installed: dict[str, dict[str, Any]] = {}
    for item in tags["models"]:
        if isinstance(item, dict):
            name = item.get("model") or item.get("name")
            if isinstance(name, str):
                installed[name] = item
    if model not in installed:
        return {"ready": False, "error": f"Local Ollama model is not installed: {model}."}
    return {"ready": True, "digest": installed[model].get("digest")}


def _dry_run_preflight() -> dict[str, Any]:
    """Verify local script syntax, core v2 imports, and TUI CLI surface without LLM calls."""
    syntax_checks: dict[str, str] = {}
    for rel in ("scripts/launch_tui.py", "scripts/run_tui_live_smoke.py"):
        path = REPO_ROOT / rel
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path))
        syntax_checks[rel] = "ok"

    tui_cli_status = "not_found"
    tui_help_ok: bool | None = None
    tui_error: str | None = None
    if importlib.util.find_spec("hivo.tui") is not None and importlib.util.find_spec("hivo.tui.cli") is not None:
        try:
            importlib.import_module("hivo.tui.cli")
            tui_cli_status = "ok"
            proc = _run_tui_cli(["--help"], timeout_sec=15.0)
            tui_help_ok = proc.returncode == 0
            if not tui_help_ok:
                tui_error = f"python -m hivo.tui --help exited {proc.returncode}: {proc.stderr.strip()}"
        except Exception as exc:
            tui_cli_status = "error"
            tui_error = f"{type(exc).__name__}: {exc}"

    return {
        "syntax_checks": syntax_checks,
        "core_v2_imports": "ok",
        "tui_cli_import": tui_cli_status,
        "tui_help_ok": tui_help_ok,
        "error": tui_error,
    }


def _case_t1(ctx: _RunContext) -> dict[str, Any]:
    r1 = ctx.reports_dir / "r1_doctor.json"
    doc_proc = _run_tui_cli(
        [
            "--workspace", str(ctx.ws1),
            "--state-dir", str(ctx.state_dir),
            "--model", ctx.model,
            "--base-url", ctx.base_url,
            "--doctor",
            "--json-report", str(r1),
        ],
        timeout_sec=ctx.timeout_sec,
    )
    sess_proc = _run_tui_cli(
        [
            "--workspace", str(ctx.ws1),
            "--state-dir", str(ctx.state_dir),
            "--sessions",
        ],
        timeout_sec=ctx.timeout_sec,
    )
    ws1_files = _list_dir_names(ctx.ws1)
    report, parse_err = _read_json_report(r1)

    error: str | None = None
    if doc_proc.returncode != 0:
        error = f"--doctor exited {doc_proc.returncode}: {doc_proc.stderr.strip() or doc_proc.stdout.strip()}"
    elif parse_err is not None or report is None:
        error = parse_err or "Missing doctor JSON report."
    else:
        ok, doc_err = _doctor_report_ok(report)
        if not ok:
            error = doc_err
    if error is None and sess_proc.returncode != 0:
        error = f"--sessions exited {sess_proc.returncode}: {sess_proc.stderr.strip() or sess_proc.stdout.strip()}"
    if error is None and ws1_files:
        error = f"Workspace ws1 was polluted during doctor/sessions: {ws1_files}"

    return {
        "status": "verified" if error is None else "failed",
        "error": error,
        "doctor_returncode": doc_proc.returncode,
        "sessions_returncode": sess_proc.returncode,
        "ws1_files": ws1_files,
        "doctor_report": report,
        "oracle": "CLI exit 0 for --doctor and --sessions, doctor ok=True, and zero files in ws1",
    }


def _case_t2(ctx: _RunContext) -> dict[str, Any]:
    r2 = ctx.reports_dir / "r2_chat.json"
    prompt = "Reply in one short English sentence and one short Arabic sentence explaining what 2 + 2 equals."
    proc = _run_tui_cli(
        [
            "--workspace", str(ctx.ws1),
            "--state-dir", str(ctx.state_dir),
            "--session-name", "Bilingual Chat",
            "--mode", "chat",
            "--model", ctx.model,
            "--base-url", ctx.base_url,
            "--prompt", prompt,
            "--json-report", str(r2),
        ],
        timeout_sec=ctx.timeout_sec,
    )
    report, parse_err = _read_json_report(r2)
    ws1_files = _list_dir_names(ctx.ws1)
    db_info = _inspect_sqlite_session(ctx.state_dir, "Bilingual Chat")
    traces = _find_jsonl_traces(ctx.state_dir)

    streamed_chunks = 0
    response_text = ""
    if report is not None:
        raw_chunks = report.get("streamed_chunks", 0)
        if isinstance(raw_chunks, int):
            streamed_chunks = raw_chunks
        raw_text = report.get("response_text", "")
        if isinstance(raw_text, str):
            response_text = raw_text

    has_english = len(re.findall(r"\b[A-Za-z]{2,}\b", response_text)) >= 2
    has_arabic = any(unicodedata.name(ch, "").startswith("ARABIC LETTER ") for ch in response_text)
    think_leak = bool(_THINK_TAG.search(response_text))

    error: str | None = None
    if proc.returncode != 0:
        error = f"chat CLI exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
    elif parse_err is not None or report is None:
        error = parse_err or "Missing chat JSON report."
    elif streamed_chunks < 2:
        error = f"Expected streamed_chunks >= 2, got {streamed_chunks}."
    elif not response_text.strip():
        error = "Expected non-empty response_text."
    elif think_leak:
        error = "response_text leaked <think> tags."
    elif not db_info.get("session_found") or db_info.get("completed_turns", 0) < 1:
        error = f"SQLite session/turn verification failed: {db_info}"
    elif not traces:
        error = "No non-empty .jsonl trace file found under state_dir."
    elif ws1_files:
        error = f"Workspace ws1 was not empty after chat turn: {ws1_files}"

    return {
        "status": "verified" if error is None else "failed",
        "error": error,
        "returncode": proc.returncode,
        "streamed_chunks": streamed_chunks,
        "response_chars": len(response_text),
        "has_english": has_english,
        "has_arabic": has_arabic,
        "think_tag_leak": think_leak,
        "sqlite_check": db_info,
        "jsonl_trace_count": len(traces),
        "ws1_files": ws1_files,
        "oracle": "CLI exit 0, streamed_chunks >= 2, clean response_text without <think>, SQLite + JSONL persistence, and empty ws1",
    }


def _case_t3(ctx: _RunContext) -> dict[str, Any]:
    r3 = ctx.reports_dir / "r3_single_file.json"
    prompt = "Create math_tool.py defining def cube(n: int) -> int: that returns n ** 3."
    proc = _run_tui_cli(
        [
            "--workspace", str(ctx.ws2),
            "--state-dir", str(ctx.state_dir),
            "--session-name", "Single File CLI",
            "--mode", "single_file",
            "--target-file", "math_tool.py",
            "--model", ctx.model,
            "--base-url", ctx.base_url,
            "--prompt", prompt,
            "--json-report", str(r3),
        ],
        timeout_sec=ctx.timeout_sec,
    )
    report, parse_err = _read_json_report(r3)
    ws2_files = _list_dir_names(ctx.ws2)
    changed_files = report.get("changed_files") if isinstance(report, dict) else None
    unified_diff = report.get("unified_diff") if isinstance(report, dict) else None

    oracle_passed = False
    oracle_detail: str | None = None
    error: str | None = None
    if proc.returncode != 0:
        error = f"single_file CLI exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
    elif parse_err is not None or report is None:
        error = parse_err or "Missing single_file JSON report."
    elif changed_files != ["math_tool.py"]:
        error = f"Expected changed_files == ['math_tool.py'], got {changed_files!r}."
    elif not isinstance(unified_diff, str) or not unified_diff.strip():
        error = "Expected non-empty unified_diff in JSON report."
    elif ws2_files != ["math_tool.py"]:
        error = f"Expected ONLY math_tool.py in ws2, found {ws2_files}."
    else:
        oracle_script = (
            "import math_tool\n"
            "assert math_tool.cube(3) == 27, math_tool.cube(3)\n"
            "assert math_tool.cube(-2) == -8, math_tool.cube(-2)\n"
            "assert math_tool.cube(0) == 0, math_tool.cube(0)\n"
            f"print({_PASS_MARKER!r})\n"
        )
        oracle_proc = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "-c", oracle_script],
            cwd=str(ctx.ws2),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        if (
            oracle_proc.returncode == 0
            and oracle_proc.stdout.strip() == _PASS_MARKER
            and not oracle_proc.stderr.strip()
        ):
            oracle_passed = True
        else:
            oracle_detail = (
                f"rc={oracle_proc.returncode} stdout={oracle_proc.stdout!r} stderr={oracle_proc.stderr!r}"
            )
            error = f"Independent Python oracle failed for math_tool.py: {oracle_detail}"

    return {
        "status": "verified" if error is None else "failed",
        "error": error,
        "returncode": proc.returncode,
        "changed_files": changed_files,
        "has_unified_diff": bool(isinstance(unified_diff, str) and unified_diff.strip()),
        "ws2_files": ws2_files,
        "host_oracle_passed": oracle_passed,
        "host_oracle_detail": oracle_detail,
        "oracle": "Independent host Python subprocess verifying cube(3)==27, cube(-2)==-8, cube(0)==0 plus workspace isolation",
    }


def _case_t4(ctx: _RunContext) -> dict[str, Any]:
    r4 = ctx.reports_dir / "r4_swarm.json"
    prompt = (
        "Create two Python files: core_ops.py defining "
        "def add_scaled(a: int, b: int, scale: int = 1) -> int: returning (a + b) * scale, "
        "and app_cli.py with a CLI taking two integer arguments a and b and printing add_scaled(a, b, 2)."
    )
    proc = _run_tui_cli(
        [
            "--workspace", str(ctx.ws3),
            "--state-dir", str(ctx.state_dir),
            "--session-name", "Swarm Build",
            "--mode", "swarm",
            "--model", ctx.model,
            "--base-url", ctx.base_url,
            "--prompt", prompt,
            "--json-report", str(r4),
        ],
        timeout_sec=max(ctx.timeout_sec, 600.0),
    )
    report, parse_err = _read_json_report(r4)
    ws3_files = _list_dir_names(ctx.ws3)
    progress_events = report.get("progress_events") if isinstance(report, dict) else None
    event_kinds = _extract_event_kinds(progress_events)

    cli_valid_ok = False
    cli_invalid_ok = False
    sessions_list_ok = False
    resume_ok = False
    db_info: dict[str, Any] = {}
    error: str | None = None

    if proc.returncode != 0:
        error = f"swarm CLI exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
    elif parse_err is not None or report is None:
        error = parse_err or "Missing swarm JSON report."
    elif "stage_started" not in event_kinds or "stage_completed" not in event_kinds:
        error = f"Expected stage_started and stage_completed in progress_events, got {sorted(set(event_kinds))}."
    elif not (ctx.ws3 / "core_ops.py").is_file() or not (ctx.ws3 / "app_cli.py").is_file():
        error = f"Missing core_ops.py or app_cli.py in ws3: {ws3_files}"
    else:
        valid_proc = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "app_cli.py", "3", "4"],
            cwd=str(ctx.ws3),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        cli_valid_ok = valid_proc.returncode == 0 and valid_proc.stdout.strip() == "14"

        invalid_proc = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "app_cli.py", "3", "not_an_int"],
            cwd=str(ctx.ws3),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        cli_invalid_ok = invalid_proc.returncode != 0

        if not cli_valid_ok:
            error = (
                f"app_cli.py 3 4 failed: rc={valid_proc.returncode} "
                f"stdout={valid_proc.stdout!r} stderr={valid_proc.stderr!r}"
            )
        elif not cli_invalid_ok:
            error = "app_cli.py accepted invalid integer argument with exit code 0."

    if error is None:
        list_proc = _run_tui_cli(
            [
                "--workspace", str(ctx.ws3),
                "--state-dir", str(ctx.state_dir),
                "--sessions",
            ],
            timeout_sec=ctx.timeout_sec,
        )
        sessions_list_ok = list_proc.returncode == 0 and "Swarm Build" in list_proc.stdout

        r4_resume = ctx.reports_dir / "r4_resume.json"
        resume_proc = _run_tui_cli(
            [
                "--workspace", str(ctx.ws3),
                "--state-dir", str(ctx.state_dir),
                "--session", "Swarm Build",
                "--mode", "chat",
                "--model", ctx.model,
                "--base-url", ctx.base_url,
                "--prompt", "Reply with OK.",
                "--json-report", str(r4_resume),
            ],
            timeout_sec=ctx.timeout_sec,
        )
        db_info = _inspect_sqlite_session(ctx.state_dir, "Swarm Build")
        resume_ok = (
            resume_proc.returncode == 0
            and bool(db_info.get("session_found"))
            and len(db_info.get("session_ids", [])) == 1
            and db_info.get("turn_count", 0) >= 2
        )
        if not sessions_list_ok:
            error = f"--sessions did not list 'Swarm Build' (rc={list_proc.returncode})."
        elif not resume_ok:
            error = (
                f"Session resume check failed: rc={resume_proc.returncode}, sqlite={db_info}"
            )

    return {
        "status": "verified" if error is None else "failed",
        "error": error,
        "returncode": proc.returncode,
        "ws3_files": ws3_files,
        "progress_event_count": len(event_kinds),
        "progress_event_kinds": sorted(set(event_kinds)),
        "cli_valid_ok": cli_valid_ok,
        "cli_invalid_ok": cli_invalid_ok,
        "sessions_list_ok": sessions_list_ok,
        "session_resume_ok": resume_ok,
        "sqlite_check": db_info,
        "oracle": "Live swarm progress_events, independent app_cli.py valid/invalid CLI subprocess checks, and --sessions/--session resume in sessions.sqlite3",
    }


@dataclass(frozen=True)
class _CaseSpec:
    name: str
    run: Callable[[_RunContext], dict[str, Any]]


_CASES: dict[str, _CaseSpec] = {
    "T1": _CaseSpec("tui_doctor_and_sessions", _case_t1),
    "T2": _CaseSpec("tui_live_chat_streaming_bilingual", _case_t2),
    "T3": _CaseSpec("tui_single_file_synthesis", _case_t3),
    "T4": _CaseSpec("tui_swarm_5layer_build_and_session_resume", _case_t4),
}


def _execute_suite(args: argparse.Namespace, output_dir: Path) -> dict[str, Any]:
    started_at = datetime.now(timezone.utc).isoformat()
    selections = tuple(dict.fromkeys(args.case or _CASES))
    revision = _git("rev-parse", "HEAD")

    dry_preflight = _dry_run_preflight()
    model_check = None if args.dry_run else _model_preflight(args.base_url, args.model)

    cases: list[dict[str, Any]] = []
    if args.dry_run:
        for case_id in selections:
            spec = _CASES[case_id]
            if dry_preflight.get("error"):
                details: dict[str, Any] = {"status": "failed", "error": dry_preflight["error"]}
            else:
                details = {"status": "skipped", "reason": "dry_run"}
            cases.append({"case_id": case_id, "name": spec.name, "model": args.model, **details})
    else:
        scratch_root = output_dir / ".tui_smoke_scratch"
        state_dir = scratch_root / "state"
        ws1 = scratch_root / "ws1"
        ws2 = scratch_root / "ws2"
        ws3 = scratch_root / "ws3"
        reports_dir = scratch_root / "reports"
        for directory in (state_dir, ws1, ws2, ws3, reports_dir):
            directory.mkdir(parents=True, exist_ok=True)

        ctx = _RunContext(
            output_dir=output_dir,
            state_dir=state_dir,
            ws1=ws1,
            ws2=ws2,
            ws3=ws3,
            reports_dir=reports_dir,
            model=args.model,
            base_url=args.base_url,
            timeout_sec=args.timeout_sec,
        )

        blockers: list[str] = []
        if dry_preflight.get("tui_cli_import") != "ok":
            blockers.append(
                dry_preflight.get("error") or "hivo.tui.cli is not importable in this checkout."
            )
        if model_check is not None and not model_check.get("ready"):
            blockers.append(str(model_check.get("error") or "Ollama model preflight failed."))

        interrupted = False
        for case_id in selections:
            spec = _CASES[case_id]
            if interrupted:
                details = {"status": "skipped", "error": "An earlier case was interrupted."}
            elif blockers:
                details = {"status": "blocked", "error": "; ".join(blockers)}
            else:
                print(f"Running {case_id} ({spec.name}) with {args.model}", file=sys.stderr, flush=True)
                start_ns = time.perf_counter_ns()
                try:
                    details = spec.run(ctx)
                except KeyboardInterrupt:
                    interrupted = True
                    details = {"status": "interrupted", "error": "Live TUI case interrupted."}
                except Exception as exc:
                    details = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                details["wall_elapsed_ms"] = (time.perf_counter_ns() - start_ns) / 1e6
            cases.append({"case_id": case_id, "name": spec.name, "model": args.model, **details})

    summary = {
        "total": len(cases),
        **{
            status: sum(case["status"] == status for case in cases)
            for status in ("verified", "failed", "blocked", "skipped", "interrupted")
        },
    }
    return {
        "meta": {
            "mode": "dry_run" if args.dry_run else "live",
            "started_at_utc": started_at,
            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
            "git_head": revision,
            "runner_sha256": _sha256(Path(__file__).read_bytes()),
            "model": args.model,
            "base_url": args.base_url,
            "selected_cases": list(selections),
            "preflight": {
                **dry_preflight,
                "ollama_model": model_check,
            },
        },
        "summary": summary,
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Installed local Ollama model tag (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_OLLAMA_BASE_URL,
        help="Literal loopback Ollama base URL.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Fresh directory for results.json (must not overwrite an existing results.json).",
    )
    parser.add_argument(
        "--case",
        action="append",
        choices=tuple(_CASES),
        help="Case ID to run; repeat to select multiple (default: T1 T2 T3 T4).",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"Per-subprocess timeout in seconds (default: {DEFAULT_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check imports and CLI syntax with zero LLM calls.",
    )
    args = parser.parse_args(argv)

    try:
        args.base_url = _validate_local_url(args.base_url)
        _validate_local_model_tag(args.model)
    except ValueError as exc:
        parser.error(str(exc))

    output_dir = args.output_dir.resolve()
    results_path = output_dir / "results.json"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        with results_path.open("x", encoding="utf-8", newline="\n") as report_file:
            report = _execute_suite(args, output_dir)
            json.dump(report, report_file, ensure_ascii=False, allow_nan=False, indent=2)
            report_file.write("\n")
    except FileExistsError:
        print(
            f"Refusing to overwrite existing results file: {results_path}",
            file=sys.stderr,
        )
        return 2
    except (OSError, ValueError) as exc:
        print(f"TUI live smoke setup/report failed: {exc}", file=sys.stderr)
        return 2

    summary = report["summary"]
    print(f"Wrote {results_path}: {json.dumps(summary)}", file=sys.stderr)
    if summary["interrupted"]:
        return 130
    if summary["failed"]:
        return 1
    return 2 if summary["blocked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
