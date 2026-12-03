"""Persist public chat context and compact fully serialized desktop payloads.

Compact task-packet ideas adapted from ``coding_agent/agent/durable_memory.py``
and ``coding_agent/agent/context.py`` (MIT, Copyright 2026 Abdelrahman Abozena;
see THIRD_PARTY_NOTICES.md).
"""

from __future__ import annotations

import json
import re
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, Self

_THINK_TAG = re.compile(r"<(/?)think(?:\s+[^<>]*)?>", re.IGNORECASE)
_TRUNCATED = "\n[tool output truncated]"
_CONTEXT_END = "\n[/CHAT CONTEXT]"


def _public_text(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("Context text must be a string")
    visible = []
    depth = start = 0
    for tag in _THINK_TAG.finditer(value):
        if depth == 0:
            visible.append(value[start:tag.start()])
        depth = max(0, depth - 1) if tag.group(1) else depth + 1
        start = tag.end()
    if depth == 0:
        visible.append(value[start:])
    return "".join(visible)


def _serialize(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class ShortTermContextState:
    """The caller's confirmed, public chat state, serializable for desktop storage."""

    session_id: str
    workspace_id: str
    goal: str = ""
    constraints: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    next_step: str = ""
    compacted_summary: str = ""

    def __post_init__(self) -> None:
        for name in ("session_id", "workspace_id"):
            value = getattr(self, name)
            if _public_text(value) != value:
                raise ValueError(f"{name} cannot contain private reasoning tags")
        for name in ("goal", "next_step", "compacted_summary"):
            object.__setattr__(self, name, _public_text(getattr(self, name)))
        for name in ("constraints", "decisions"):
            value = getattr(self, name)
            if not isinstance(value, (tuple, list)):
                raise TypeError(f"{name} must be an array of strings")
            object.__setattr__(self, name, tuple(_public_text(item) for item in value))

    def to_dict(self) -> dict[str, str | list[str]]:
        """Return a detached JSON-ready record; tuple fields are JSON arrays."""
        return {
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "goal": self.goal,
            "constraints": list(self.constraints),
            "decisions": list(self.decisions),
            "next_step": self.next_step,
            "compacted_summary": self.compacted_summary,
        }

    @classmethod
    def from_dict(cls, state: Mapping[str, object]) -> Self:
        """Read only public state fields, never provider metadata such as reasoning_content."""
        if not isinstance(state, Mapping):
            raise TypeError("Short-term state must be a JSON object")
        return cls(**{field.name: state[field.name] for field in fields(cls) if field.name in state})

    def to_json(self) -> str:
        return _serialize(self.to_dict())

    @classmethod
    def from_json(cls, state: str) -> Self:
        return cls.from_dict(json.loads(state))


def estimate_serialized_payload_chars(
    system_prompt: str, messages: Sequence[dict], tools: Sequence[dict] | None = None,
) -> int:
    """Count the separate system text plus the complete JSON message and tool arrays.

    System records present in ``messages`` count like any other message. This
    measures characters, not UTF-8 bytes, model tokens, or the HTTP envelope.
    """
    return len(system_prompt) + len(_serialize(list(messages))) + (
        0 if tools is None else len(_serialize(tools))
    )


def _public_json(value: Any) -> Any:
    if isinstance(value, str):
        return _public_text(value)
    if isinstance(value, Mapping):
        return {key: _public_json(item) for key, item in value.items() if key != "reasoning_content"}
    if isinstance(value, (list, tuple)):
        return [_public_json(item) for item in value]
    return value


def _intact_history_groups(history_messages: Sequence[dict]) -> list[list[dict]]:
    history = [_public_json(message) for message in history_messages]
    groups = []
    index = 0
    while index < len(history):
        message = history[index]
        index += 1
        role = message.get("role")
        if role == "tool":
            continue
        calls = message.get("tool_calls") if role == "assistant" else None
        if role == "assistant":
            message.pop("reasoning", None)
            message.pop("thinking", None)
        if not calls:
            groups.append([message])
            continue

        expected = {
            call["id"] for call in calls
            if isinstance(call, dict) and isinstance(call.get("id"), str) and call["id"]
        } if isinstance(calls, list) else set()
        results = []
        while index < len(history) and history[index].get("role") == "tool":
            result = history[index]
            index += 1
            call_id = result.get("tool_call_id")
            if isinstance(call_id, str) and call_id in expected:
                results.append(result)
        # An interrupted or malformed exchange cannot safely be replayed as a partial batch.
        if expected and len(expected) == len(calls) == len(results) and expected == {
            result["tool_call_id"] for result in results
        }:
            groups.append([message, *results])
    return groups


def _fit_text_prefix(text: str, escaped_budget: int) -> str:
    """Find the longest prefix fitting a JSON string's interior (without quotes)."""
    lo, hi = 0, min(len(text), escaped_budget)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_serialize(text[:mid])) - 2 <= escaped_budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


def _fit_tool_group(group: list[dict], size: int, budget: int) -> tuple[list[dict], int] | None:
    if len(group) < 2:
        return None
    marker_size = len(_serialize(_TRUNCATED))
    observations = []
    for index, result in enumerate(group[1:], 1):
        value = result.get("content")
        original_size = len(_serialize(value))
        if original_size > marker_size:
            observations.append((index, value, original_size))
            size -= original_size - marker_size
    if size > budget:
        return None  # The call arguments, IDs, and minimal tool results alone do not fit.

    fitted = list(group)
    for index, value, original_size in reversed(observations):
        allowance = budget - size + marker_size
        if original_size <= allowance:
            size += original_size - marker_size
        else:
            text = value if isinstance(value, str) else _serialize(value)
            preview = _fit_text_prefix(text, allowance - marker_size) + _TRUNCATED
            fitted[index] = {**group[index], "content": preview}
            size += len(_serialize(preview)) - marker_size
    return fitted, size


def _structural_summary(omitted: Sequence[list[dict]], shortened: int) -> str:
    roles = Counter()
    previews = deque(maxlen=3)
    for group in omitted:
        for message in group:
            role = message.get("role")
            role = role if role in ("user", "assistant", "tool", "system") else "other"
            roles[role] += 1
            content = message.get("content")
            if isinstance(content, str) and (preview := " ".join(content[:96].split())):
                previews.append(f"{role}: {preview}")

    status = []
    if roles:
        status.append("Compacted " + ", ".join(f"{count} {role}" for role, count in sorted(roles.items())))
    if shortened:
        status.append(f"shortened tool output in {shortened} exchange(s)")
    return "\n".join(["; ".join(status) + ".", *previews])


def _context_extras(
    state: ShortTermContextState, omitted: Sequence[list[dict]], shortened: int, budget: int,
) -> str:
    if not budget:
        return ""
    sections = []
    if omitted or shortened:
        sections.append(("\n[STRUCTURAL SUMMARY] ", _structural_summary(omitted, shortened)))
    if state.decisions:
        sections.append(("\nConfirmed decisions:\n- ", "\n- ".join(state.decisions)))
    if state.compacted_summary:
        sections.append(("\nPrior summary: ", state.compacted_summary))

    extras = []
    for title, text in sections:
        allowance = budget - (len(_serialize(title)) - 2)
        if allowance <= 0:
            continue
        preview = _fit_text_prefix(text, allowance)
        if preview != text:
            preview = _fit_text_prefix(text, allowance - 1) + "\u2026"
        extras.append(title + preview)
        budget -= len(_serialize(extras[-1])) - 2
    return "".join(extras)


def build_budgeted_messages(
    system_prompt: str,
    short_term_state: ShortTermContextState,
    history_messages: Sequence[dict],
    current_user_prompt: str,
    *,
    max_payload_chars: int = 18_000,
    tools: Sequence[dict] | None = None,
) -> list[dict]:
    """Keep a recent suffix of complete exchanges within the serialized budget.

    Older history is summarized; if a recent exchange does not fit, only its
    tool observations may be shortened before the whole exchange is omitted.
    Raise ValueError if the system, pinned context, current prompt and tools
    cannot fit without changing them.
    """
    if type(max_payload_chars) is not int or max_payload_chars < 0:
        raise ValueError("max_payload_chars must be a non-negative integer budget")
    context = (
        "[CHAT CONTEXT]\nBackground only; follow the current user request if it differs.\n"
        f"Goal: {short_term_state.goal}\nConstraints:"
        + "".join(f"\n- {item}" for item in short_term_state.constraints)
        + f"\nNext step: {short_term_state.next_step}"
    )
    system = {"role": "system", "content": system_prompt}
    anchor = {"role": "user", "content": context + _CONTEXT_END}
    current = {"role": "user", "content": current_user_prompt}
    fixed_size = estimate_serialized_payload_chars(system_prompt, [system, anchor, current], tools)
    if fixed_size > max_payload_chars:
        raise ValueError(f"Pinned payload needs {fixed_size} characters; budget is {max_payload_chars}")

    remaining = max_payload_chars - fixed_size
    groups = _intact_history_groups(history_messages)
    # A group's JSON brackets cost the same as the extra ', ' between groups in the final array.
    sizes = [len(_serialize(group)) for group in groups]
    available = remaining
    if sum(sizes) > available:
        available -= min(240, available // 8)  # Leave a bounded share for the structural summary.
    last_user = next(
        (i for i in reversed(range(len(groups))) if groups[i][0].get("role") == "user"), len(groups),
    )
    recent_start = min(last_user, max(0, len(groups) - 2))

    kept = []
    shortened = 0
    for index in reversed(range(len(groups))):
        group, size = groups[index], sizes[index]
        if size > available:
            fitted = _fit_tool_group(group, size, available) if index >= recent_start else None
            if fitted is None:
                break  # Only the newest suffix is retained; the older prefix is summarized.
            group, size = fitted
            shortened += 1
        available -= size
        remaining -= size
        kept.append(group)

    omitted = groups[:len(groups) - len(kept)]
    anchor["content"] = context + _context_extras(short_term_state, omitted, shortened, remaining) + _CONTEXT_END
    return [system, anchor, *(message for group in reversed(kept) for message in group), current]


class ShortTermMemoryManager:
    """Stateless per-turn builder; the caller owns the persisted context state."""

    estimate_serialized_payload_chars = staticmethod(estimate_serialized_payload_chars)
    build_budgeted_messages = staticmethod(build_budgeted_messages)
