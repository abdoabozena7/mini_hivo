"""Per-turn append-only diagnostics, separate from workspace files."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any

from .config import state_path
from .safety import redact_data, redact_secrets

_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*\Z")


def trace_path(state_dir: Path, session_id: str, turn_id: str) -> Path:
    if not _ID.fullmatch(session_id) or not _ID.fullmatch(turn_id):
        raise ValueError("Session and turn IDs must be plain file-name components.")
    return state_path(state_dir, "logs", session_id, f"{turn_id}.jsonl")


class JsonlTraceSink:
    def __init__(self, state_dir: Path, session_id: str, turn_id: str) -> None:
        self.path = trace_path(state_dir, session_id, turn_id)
        Path(state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._output = self.path.open("x", encoding="utf-8", newline="\n")
        self._start = time.monotonic()
        self._seq = 0

    def emit(self, event: str, data: Mapping[str, Any] | None = None) -> None:
        self._seq += 1
        row = {
            "seq": self._seq,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "elapsed_ms": (time.monotonic() - self._start) * 1000.0,
            "event": redact_secrets(event),
            "data": redact_data(data if data is not None else {}),
        }
        self._output.write(json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n")
        self._output.flush()

    def __enter__(self) -> JsonlTraceSink:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._output.close()
