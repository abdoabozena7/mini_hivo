"""Literal terminal rendering plus the shared credential redaction for diagnostic surfaces."""

from __future__ import annotations

from typing import Any

from hivo.app_core.redaction import StreamVisibleFilter, redact_data, redact_sensitive_text

__all__ = ["StreamRedactor", "compact_line", "escape_terminal_text", "redact_data", "redact_secrets"]


def escape_terminal_text(value: Any) -> str:
    """Keep newlines and tabs, but never render untrusted terminal controls."""
    result = []
    for char in str(value):
        code = ord(char)
        if char not in "\n\t" and (
            code < 32 or 127 <= code <= 159 or 0xD800 <= code <= 0xDFFF
            or 0x2028 <= code <= 0x2069 or code in (0x061C, 0x200E, 0x200F)
        ):
            char = f"\\x{code:02x}" if code <= 255 else f"\\u{code:04x}"
        result.append(char)
    return "".join(result)


def redact_secrets(value: Any) -> str:
    return redact_sensitive_text(str(value))


def compact_line(value: Any, limit: int = 180) -> str:
    text = " ".join(escape_terminal_text(redact_secrets(value)).split())
    if len(text) <= limit:
        return text
    return text[:limit - 3] + "..." if limit > 3 else "." * max(0, limit)


class StreamRedactor:
    """Return settled public text per delta; secrets and hidden reasoning split across deltas never leak."""

    def __init__(self) -> None:
        self._ready: list[str] = []
        self._filter = StreamVisibleFilter(self._ready.append)

    def feed(self, delta: str) -> str:
        self._filter.feed(delta)
        return self._take()

    def finish(self) -> str:
        self._filter.flush()
        return self._take()

    def _take(self) -> str:
        text = "".join(self._ready)
        self._ready.clear()
        return text
