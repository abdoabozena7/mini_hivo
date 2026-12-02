"""Incremental framing, reasoning isolation, and atomic tool calls for provider streams."""

from __future__ import annotations

import codecs
from dataclasses import dataclass, field
import json
import re
from typing import Any, Callable, Mapping

from .types import ProviderError, ProviderType, _GeminiReplayToolCall


class ProviderStreamInterruptedError(ProviderError):
    """An incomplete stream with visible text for diagnostics, but no executable calls."""

    def __init__(
        self,
        message: str,
        *,
        partial_text: str = "",
        status_code: int | None = None,
        provider_type: str = "",
        deadline_exceeded: bool = False,
    ) -> None:
        super().__init__(
            message, status_code=status_code, provider_type=provider_type, deadline_exceeded=deadline_exceeded,
        )
        self.partial_text = partial_text


class Utf8ChunkDecoder:
    """Decode raw byte chunks without replacing split UTF-8 code points."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")

    def decode(self, chunk: bytes, *, final: bool = False) -> str:
        return self._decoder.decode(chunk, final=final)


_THINK_OPEN, _THINK_CLOSE = "<think>", "</think>"
_THINK_TAG = re.compile(r"</?think>", re.IGNORECASE | re.ASCII)
_TAG_PREFIXES = frozenset(tag[:i] for tag in (_THINK_OPEN, _THINK_CLOSE) for i in range(1, len(tag)))


class ThinkTagStreamFilter:
    """Return only visible text; resolve ambiguous tag suffixes on clean completion."""

    def __init__(self, on_text_delta: Callable[[str], None] | None = None) -> None:
        self._on_text_delta = on_text_delta
        self._pending_tag = ""
        self._depth = 0
        self.had_inline_think = False
        self.reasoning_chars = 0

    def feed(self, text: str) -> str:
        text = self._pending_tag + text
        self._pending_tag = ""
        possible_tag = text.rfind("<", max(0, len(text) - len(_THINK_CLOSE) + 1))
        if possible_tag >= 0 and text[possible_tag:].lower() in _TAG_PREFIXES:
            self._pending_tag = text[possible_tag:]
            text = text[:possible_tag]

        visible: list[str] = []
        start = 0
        for tag in _THINK_TAG.finditer(text):
            if self._depth:
                self.reasoning_chars += tag.start() - start
            else:
                visible.append(text[start:tag.start()])
            if tag[0].lower() == _THINK_OPEN:
                self.had_inline_think = True
                self._depth += 1
            else:
                self._depth = max(0, self._depth - 1)
            start = tag.end()
        if self._depth:
            self.reasoning_chars += len(text) - start
        else:
            visible.append(text[start:])
        return self._emit_visible("".join(visible))

    def finish(self) -> str:
        """Flush a literal tag prefix only when outside a reasoning block."""
        pending, self._pending_tag = self._pending_tag, ""
        if self._depth:
            self.reasoning_chars += len(pending)
            return ""
        return self._emit_visible(pending)

    def _emit_visible(self, chunk: str) -> str:
        if chunk and self._on_text_delta is not None:
            self._on_text_delta(chunk)
        return chunk


_LINE_END = re.compile(r"\r\n|\r|\n")


class _StreamFrames:
    """Frame OpenAI server-sent events or Ollama newline-delimited JSON."""

    def __init__(self, *, sse: bool) -> None:
        self._sse = sse
        self._decoder = Utf8ChunkDecoder()
        self._line_parts: list[str] = []
        self._data_lines: list[str] = []
        self._event_type = ""
        self._after_cr = False
        self._first_line = True

    def feed(self, chunk: bytes, *, final: bool = False) -> list[str]:
        text = self._decoder.decode(chunk, final=final)
        records: list[str] = []
        if not text and not final:
            return records
        if self._after_cr:
            text = text.removeprefix("\n")
        self._after_cr = text.endswith("\r")
        start = 0
        for end in _LINE_END.finditer(text):
            self._line_parts.append(text[start:end.start()])
            self._consume_line("".join(self._line_parts), records)
            self._line_parts.clear()
            start = end.end()
        if start < len(text):
            self._line_parts.append(text[start:])
        if final:
            # SSE requires a blank line to dispatch; NDJSON accepts a final bare record.
            if not self._sse and self._line_parts:
                self._consume_line("".join(self._line_parts), records)
            self._line_parts.clear()
            self._data_lines.clear()
            self._event_type = ""
        return records

    def _consume_line(self, line: str, records: list[str]) -> None:
        if self._first_line:
            line = line.removeprefix("\ufeff")
            self._first_line = False
        if not self._sse:
            if line.strip():
                records.append(line)
            return
        if not line:
            if self._event_type == "error":
                records.append('{"error":true}')
            elif self._data_lines:
                records.append("\n".join(self._data_lines))
            self._data_lines.clear()
            self._event_type = ""
            return
        field, _, value = line.partition(":")
        if field == "data":
            self._data_lines.append(value.removeprefix(" "))
        elif field == "event":
            self._event_type = value.removeprefix(" ")
        elif line.lstrip().startswith("{"):
            # Some compatible endpoints report failures as a bare JSON line.
            records.append(line)


def _reject_json_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant.")


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _load_stream_json(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_json_constant, object_pairs_hook=_unique_json_object)


@dataclass
class _ToolFragments:
    ids: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)
    native_arguments: dict[str, Any] | None = None
    signature: str | None = None


class ToolCallStreamAssembler:
    """Buffer OpenAI deltas by index and Ollama's native calls in arrival order."""

    def __init__(self, provider_type: ProviderType = "openai_compat") -> None:
        self._provider_type = provider_type
        self._calls: dict[int, _ToolFragments] = {}
        self._invalid = False

    def add(self, raw_calls: Any) -> None:
        if raw_calls is None:
            return
        if not isinstance(raw_calls, list):
            self._invalid = True
            return
        for raw in raw_calls:
            if not isinstance(raw, Mapping) or raw.get("type") not in (None, "function"):
                self._invalid = True
                continue
            index = raw.get("index") if self._provider_type == "openai_compat" else len(self._calls)
            if type(index) is not int or index < 0:
                self._invalid = True
                continue
            parts = self._calls.setdefault(index, _ToolFragments())
            self._add_text(parts.ids, raw.get("id"))
            fun = raw.get("function")
            if isinstance(fun, Mapping):
                self._add_text(parts.names, fun.get("name"))
                args = fun.get("arguments")
                if self._provider_type == "ollama" and isinstance(args, Mapping):
                    parts.native_arguments = dict(args)
                else:
                    self._add_text(parts.arguments, args)
            elif fun is not None:
                self._invalid = True
            extra = raw.get("extra_content")
            google = extra.get("google") if isinstance(extra, Mapping) else None
            signature = google.get("thought_signature") if isinstance(google, Mapping) else None
            if isinstance(signature, str) and signature.strip():
                if parts.signature is not None and parts.signature != signature:
                    self._invalid = True
                parts.signature = signature

    def _add_text(self, parts: list[str], fragment: Any) -> None:
        if isinstance(fragment, str):
            parts.append(fragment)
        elif fragment is not None:
            self._invalid = True

    def finalize(
        self, *, finish_reason: str = "", partial_text: str = "", replay_owner: object | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Validate the entire batch after the caller has observed the wire terminator."""

        def fail(
            message: str = "Provider stream ended with invalid or incomplete tool calls.",
        ) -> ProviderStreamInterruptedError:
            return ProviderStreamInterruptedError(
                message, partial_text=partial_text, status_code=200, provider_type=self._provider_type,
            )

        reason = finish_reason.strip().lower()
        if self._provider_type == "openai_compat" and reason == "length":
            raise fail("Provider stream was truncated at its token limit.")
        tool_reasons = {"tool_calls", "function_call"}
        if self._invalid or (
            self._calls and reason not in {"", "stop", *tool_reasons}
        ) or (not self._calls and reason in tool_reasons):
            raise fail()
        calls: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for expected, index in enumerate(sorted(self._calls)):
            parts = self._calls[index]
            name = "".join(parts.names).strip()
            call_id = "".join(parts.ids)
            if not call_id and self._provider_type == "ollama":
                call_id = f"call_{expected + 1}"
            if index != expected or not name or not call_id.strip() or call_id in seen_ids:
                raise fail()
            seen_ids.add(call_id)
            args = parts.native_arguments
            if args is None:
                try:
                    args = _load_stream_json("".join(parts.arguments))
                except (ValueError, RecursionError):
                    raise fail() from None
            if not isinstance(args, dict):
                raise fail()
            call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}
            if replay_owner is not None and parts.signature is not None:
                call = _GeminiReplayToolCall(call, replay_owner, parts.signature)
            calls.append(call)
        return tuple(calls)
