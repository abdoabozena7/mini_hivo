"""Session title and read-only chat-history policies shared across surfaces."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from unicodedata import category

from .redaction import _public_text, _strip_think, redact_sensitive_text

DEFAULT_SESSION_TITLES = frozenset({"new chat", "محادثة جديدة"})
_DEFAULT_TITLE = "New chat"
_GENERATED_TITLE = re.compile(r"Session [0-9a-f]{6,12}")
_FENCE = re.compile(r"(?:`{3,}|~{3,})")
_HEADING = re.compile(r"^#{1,6}(?:\s+|$)")
_SLASH_COMMAND = re.compile(r"^(?:/[\w-]+(?:\s+|$))+")


def is_auto_title_eligible(title: str | None) -> bool:
    """Do not replace a title chosen by the user."""
    text = (title or "").strip()
    return not text or text.casefold() in DEFAULT_SESSION_TITLES or _GENERATED_TITLE.fullmatch(text) is not None


def derive_session_title(prompt: str, *, max_words: int = 6, max_chars: int = 60) -> str:
    """Summarize the first meaningful, public line without flattening later lines."""
    if max_words < 1 or max_chars < 1:
        return _DEFAULT_TITLE
    cleaned = "".join(char for char in prompt if char in "\t\r\n" or category(char) not in {"Cc", "Cf", "Cs"})
    for raw_line in _strip_think(cleaned).splitlines():
        line = _SLASH_COMMAND.sub("", raw_line.strip())
        if _FENCE.match(line):
            continue
        if heading := _HEADING.match(line):
            line = re.sub(r"\s+#+$", "", line[heading.end():])
        line = _SLASH_COMMAND.sub("", line)
        title = " ".join(redact_sensitive_text(line).split()[:max_words])
        if not title:
            continue
        if len(title) > max_chars:
            prefix = title[:max_chars - 1]
            if " " in prefix and not prefix.endswith(" ") and title[max_chars - 1] != " ":
                prefix = prefix.rsplit(" ", 1)[0]
            return prefix.rstrip() + "…"
        return title
    return _DEFAULT_TITLE


@dataclass(frozen=True)
class ChatTurnPair:
    prompt: str
    response: str


def build_readonly_chat_messages(
    completed_pairs: Sequence[ChatTurnPair],
    current_prompt: str,
    *,
    max_pairs: int = 6,
    max_chars_per_msg: int = 1500,
    max_total_chars: int = 6000,
) -> list[dict[str, str]]:
    """Keep a bounded suffix of public exchanges; always append the current prompt verbatim."""
    pairs = []
    remaining = max_total_chars
    if max_pairs > 0 and max_chars_per_msg > 0:
        for pair in reversed(completed_pairs):
            if not pair.prompt.strip() or not pair.response.strip():
                continue
            prompt = _public_text(pair.prompt)[:max_chars_per_msg]
            response = _public_text(pair.response)[:max_chars_per_msg]
            if not prompt.strip() or not response.strip():
                continue
            size = len(prompt) + len(response)
            if size > remaining:
                break
            pairs.append(ChatTurnPair(prompt, response))
            remaining -= size
            if len(pairs) == max_pairs:
                break
    return [
        *(message for pair in reversed(pairs) for message in (
            {"role": "user", "content": pair.prompt},
            {"role": "assistant", "content": pair.response},
        )),
        {"role": "user", "content": current_prompt},
    ]
