"""Credential masking and public text filtering for both application surfaces."""

from __future__ import annotations

from codecs import IncrementalDecoder, getincrementaldecoder
from collections.abc import Callable, Mapping, Sequence
import math
import re
from typing import Any

_MASK = "[REDACTED]"
_FIELDS = ("authorization", "api_key", "x-api-key")
_VENDOR_PREFIXES = ("sk-", "gsk_", "nvapi-", "AIza")
_LEFT = r"(?<![A-Za-z0-9])"
_TOKEN_CHAR = r"[A-Za-z0-9._~+/=-]"
_FLAGS = re.IGNORECASE | re.ASCII


def _partial(word: str, suffix: str = "") -> str:
    pattern = re.escape(word[-1]) + suffix
    for char in reversed(word[:-1]):
        pattern = re.escape(char) + "(?:" + pattern + ")?"
    return pattern


_FIELD = "|".join(_FIELDS)
_VENDOR = "|".join(map(re.escape, _VENDOR_PREFIXES))
_START = re.compile(
    rf"""(?P<quoted>(?P<key>["'])(?:{_FIELD})(?P=key))|"""
    rf"{_LEFT}(?:(?P<header>{_FIELD})(?=[ \t:])|(?P<bearer>bearer)(?=[ \t])"
    rf"|(?P<vendor>{_VENDOR})(?={_TOKEN_CHAR}))",
    _FLAGS,
)
_FIELD_PARTIAL = "|".join(_partial(name) for name in _FIELDS)
_TOKEN_PARTIAL = "|".join(_partial(name) for name in ("bearer", *_VENDOR_PREFIXES))
_START_TAIL = re.compile(rf"(?:[\"'](?:{_FIELD_PARTIAL})?|{_LEFT}(?:{_FIELD_PARTIAL}|{_TOKEN_PARTIAL}))\Z", _FLAGS)
_MAX_TAIL = 64
_SPACES = re.compile(r"[ \t]+")
_TOKEN = re.compile(_TOKEN_CHAR + "+")
_LINE = re.compile(r"[^\r\n]+")
_QUOTED_BODY = {quote: re.compile(rf"(?:\\[^\r\n]|[^{quote}\\\r\n])+") for quote in "\"'"}


class _CredentialScanner:
    """Classify raw spans without retaining the body of an open credential."""

    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._pending = self._edge = self._quote = ""
        self._mode = "text"
        self._escaped = False

    def feed(self, text: str, *, final: bool) -> list[tuple[str, bool]]:
        probe = self._edge + self._pending + text
        pos, end = len(self._edge), len(probe)
        parts = []
        while pos < end:
            mode = self._mode
            if mode == "text":
                match = _START.search(probe, pos)
                if match is None:
                    tail = None if final or probe[-1].isspace() else _START_TAIL.search(probe, max(pos, end - _MAX_TAIL))
                    stop = tail.start() if tail else end
                    parts.append((probe[pos:stop], False))
                    pos = stop
                    break
                parts.append((probe[pos:match.start()], False))
                vendor = match.lastgroup == "vendor"
                parts.append((match[0], vendor))
                self._mode = "token" if vendor else match.lastgroup
                pos = match.end()
            elif mode in {"header", "quoted", "field", "line_value", "bearer"}:
                if spaces := _SPACES.match(probe, pos):
                    parts.append((spaces[0], False))
                    pos = spaces.end()
                if pos == end:
                    break
                char = probe[pos]
                if mode in {"header", "quoted"}:
                    self._mode = "text"
                    if char == ":":
                        parts.append((char, False))
                        pos += 1
                        self._mode = "field" if mode == "quoted" else "line_value"
                elif mode == "field" and char in "\"'":
                    parts.append((char, False))
                    pos += 1
                    self._mode, self._quote = "quoted_body", char
                else:
                    self._mode = "token" if mode == "bearer" else "line"
            elif mode == "quoted_body":
                if self._escaped:
                    self._escaped = False
                    if probe[pos] not in "\r\n":
                        parts.append((probe[pos], True))
                        pos += 1
                if body := _QUOTED_BODY[self._quote].match(probe, pos):
                    parts.append((body[0], True))
                    pos = body.end()
                if pos == end:
                    break
                char = probe[pos]
                if char == "\\":
                    parts.append((char, True))
                    pos += 1
                    self._escaped = True
                else:
                    self._mode = "text"
                    if char == self._quote:
                        parts.append((char, False))
                        pos += 1
            else:
                if value := (_TOKEN if mode == "token" else _LINE).match(probe, pos):
                    parts.append((value[0], True))
                    pos = value.end()
                if pos < end:
                    self._mode = "text"

        if final:
            self._reset()
        else:
            self._pending = probe[pos:]
            self._edge = probe[pos - 1:pos] if pos else ""
        return parts


class _MaskedOutput:
    def __init__(self, extra_secrets: Sequence[str]) -> None:
        self._literals = sorted({secret for secret in extra_secrets if secret}, key=len, reverse=True)
        self._matches = re.compile("(?=(" + "|".join(map(re.escape, self._literals)) + "))") if self._literals else None
        self._pending = ""
        self._flags = bytearray()
        self._in_mask = False

    def _render(self, text: str, masked: bool) -> str:
        if not text:
            return ""
        prefix = _MASK if masked and not self._in_mask else ""
        self._in_mask = masked
        return prefix + _LINE.sub("", text) if masked else text

    def _settled(self, text: str) -> int:
        end = len(text)
        for literal in self._literals:
            start = max(0, len(text) - len(literal) + 1)
            while (start := text.find(literal[0], start, end)) != -1:
                if literal.startswith(text[start:]):
                    end = start
                    break
                start += 1
        return end

    def render(self, parts: list[tuple[str, bool]], *, final: bool) -> str:
        if self._matches is None:
            result = "".join(self._render(text, masked) for text, masked in parts)
        else:
            # Match custom literals against the original text so overlapping masks cannot expose a suffix.
            text = self._pending + "".join(part for part, _ in parts)
            flags = self._flags
            for part, masked in parts:
                flags.extend((b"\1" if masked else b"\0") * len(part))
            for match in self._matches.finditer(text):
                start, stop = match.span(1)
                flags[start:stop] = b"\1" * (stop - start)

            end = len(text) if final else self._settled(text)
            pos, output = 0, []
            while pos < end:
                masked = bool(flags[pos])
                boundary = flags.find(b"\0" if masked else b"\1", pos, end)
                stop = end if boundary == -1 else boundary
                output.append(self._render(text[pos:stop], masked))
                pos = stop
            self._pending, self._flags = text[end:], flags[end:]
            result = "".join(output)
        if final:
            self._in_mask = False
        return result


def redact_sensitive_text(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Mask credential values for display without changing CR or LF boundaries."""
    spans = _CredentialScanner().feed(text, final=True)
    return _MaskedOutput(extra_secrets).render(spans, final=True)


def redact_data(value: Any, extra_secrets: Sequence[str] = ()) -> Any:
    """Redact keys and values recursively into JSON-safe primitives."""
    if isinstance(value, Mapping):
        redacted = {}
        for key, item in value.items():
            name = str(key)
            if name.casefold() in _FIELDS and item is not None and item != "":
                item = _MASK + (_LINE.sub("", item) if isinstance(item, str) else "")
            else:
                item = redact_data(item, extra_secrets)
            redacted[redact_sensitive_text(name, extra_secrets)] = item
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_data(item, extra_secrets) for item in value]
    if value is None or isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
        return value
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="backslashreplace")
    return redact_sensitive_text(str(value), extra_secrets)


_THINK_SPACE = r"(?u:\s)"
_CLOSE_THINK_PARTIAL = _partial("/think", _THINK_SPACE + "*")
_THINK_START = re.compile(
    rf"<(?:(?P<opening>think)(?={_THINK_SPACE}|[/>])|(?P<closing>/think{_THINK_SPACE}*>)"
    rf"|(?P<partial>(?:{_partial('think')}|{_CLOSE_THINK_PARTIAL})?)\Z)", _FLAGS,
)
_ATTR_BOUNDARY = re.compile(r"[>\"']")


class _ThinkStripper:
    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._depth = 0
        self._opening = False
        self._pending = self._quote = ""

    def feed(self, text: str, *, final: bool) -> str:
        text, self._pending = self._pending + text, ""
        visible, pos = [], 0
        while pos < len(text):
            if self._opening:
                if self._quote:
                    quote_end = text.find(self._quote, pos)
                    if quote_end == -1:
                        break
                    self._quote, pos = "", quote_end + 1
                else:
                    attr = _ATTR_BOUNDARY.search(text, pos)
                    if attr is None:
                        break
                    pos = attr.end()
                    if attr[0] == ">":
                        self._opening = False
                        if text[pos - 2:pos] != "/>":
                            self._depth += 1
                    else:
                        self._quote = attr[0]
                continue

            tag = _THINK_START.search(text, pos)
            if tag is None:
                if not self._depth:
                    visible.append(text[pos:])
                break
            if not self._depth:
                visible.append(text[pos:tag.start()])
            pos = tag.end()
            if tag.lastgroup == "opening":
                self._opening = True
            elif tag.lastgroup == "closing":
                self._depth = max(0, self._depth - 1)
            elif not final:
                self._pending = tag[0]
            elif not self._depth and not tag[0].lower().startswith("<think"):
                visible.append(tag[0])
        if final:
            self._reset()
        return "".join(visible)


def strip_think_blocks(text: str) -> str:
    """Strip ``<think>...</think>`` blocks (including nested, quoted-attribute, and self-closing forms)."""
    return _ThinkStripper().feed(text, final=True)


def _strip_think(text: str) -> str:
    return strip_think_blocks(text)


def _public_text(text: str) -> str:
    return redact_sensitive_text(_strip_think(text))


class StreamVisibleFilter:
    """Emit settled public text, even when provider deltas split tags or secrets."""

    def __init__(self, on_emit: Callable[[str], None], extra_secrets: Sequence[str] = ()) -> None:
        self._on_emit = on_emit
        self._think = _ThinkStripper()
        self._scanner = _CredentialScanner()
        self._output = _MaskedOutput(extra_secrets)
        self._decoder: IncrementalDecoder | None = None

    def feed(self, text: str | bytes, *, final: bool = False) -> None:
        if isinstance(text, bytes):
            if self._decoder is None:
                self._decoder = getincrementaldecoder("utf-8")(errors="replace")
            text = self._decoder.decode(text, final=final)
            if final:
                self._decoder = None
        elif self._decoder is not None:
            text = self._decoder.decode(b"", final=True) + text
            self._decoder = None
        visible = self._think.feed(text, final=final)
        spans = self._scanner.feed(visible, final=final)
        if settled := self._output.render(spans, final=final):
            self._on_emit(settled)

    def flush(self) -> None:
        """Emit any remaining safe text and discard incomplete private blocks."""
        self.feed("", final=True)
