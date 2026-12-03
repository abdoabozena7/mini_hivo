"""Literal terminal rendering and redaction for diagnostic surfaces."""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Any

_PREFIXES = ("sk-", "gsk_", "nvapi-", "aiza", "bearer")
_PREFIX_STARTS = frozenset(prefix[:i] for prefix in _PREFIXES for i in range(1, len(prefix) + 1))
_TOKEN = r"[A-Za-z0-9._~+/=\-]+"
_SECRET = re.compile(rf"(?<![a-z0-9])(?:sk-|gsk_|nvapi-|aiza|bearer[ \t]+){_TOKEN}", re.I | re.ASCII)
_BEARER_START = re.compile(r"(?<![a-z0-9])bearer[ \t]+\Z", re.I | re.ASCII)
_TOKEN_RE = re.compile(_TOKEN)
_MASK = "[REDACTED]"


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
    return _SECRET.sub(_MASK, str(value))


def compact_line(value: Any, limit: int = 180) -> str:
    text = " ".join(escape_terminal_text(redact_secrets(value)).split())
    if len(text) <= limit:
        return text
    return text[:limit - 3] + "..." if limit > 3 else "." * max(0, limit)


def redact_data(value: Any) -> Any:
    """Redact structured values (including keys) into JSON-safe primitives."""
    if isinstance(value, Mapping):
        return {redact_secrets(key): redact_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="backslashreplace")
    return redact_secrets(value)


class StreamRedactor:
    """Release ordinary text immediately without leaking keys split across deltas."""

    def __init__(self) -> None:
        self._pending = ""
        self._previous = ""
        self._in_secret = False

    def feed(self, delta: str) -> str:
        if self._in_secret:
            continuation = _TOKEN_RE.match(delta)
            if continuation:
                delta = delta[continuation.end():]
            if not delta:
                return ""
            self._in_secret = False

        text = self._previous + self._pending + delta
        start = len(self._previous)
        pieces = []
        for match in _SECRET.finditer(text, start):
            pieces.extend((text[start:match.start()], _MASK))
            start = match.end()
            self._in_secret = start == len(text)

        end = len(text)
        bearer = _BEARER_START.search(text, start)
        if bearer:
            end = bearer.start()
        else:
            for i in range(max(start, end - 6), end):
                prev = text[i - 1:i]
                if prev.isascii() and prev.isalnum():
                    continue
                if text[i:].lower() in _PREFIX_STARTS:
                    end = i
                    break
        self._pending = text[end:]
        self._previous = text[end - 1:end]
        pieces.append(text[start:end])
        return "".join(pieces)

    def finish(self) -> str:
        tail = self._pending
        self._pending = self._previous = ""
        self._in_secret = False
        return tail
