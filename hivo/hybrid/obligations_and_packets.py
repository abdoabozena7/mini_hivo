"""Deterministic v2 planning checks; no execution or filesystem authority."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import re
from typing import Literal


@dataclass(frozen=True)
class BehavioralObligation:
    """A checkable requirement with a half-open character span in its prompt."""

    obligation_id: str
    kind: Literal["file", "interaction", "persistence"]
    source_span: tuple[int, int]
    target_files: tuple[str, ...]
    requires_reload: bool
    requires_state_change: bool


_CLAUSE = re.compile(r"[^\r\n]+?(?:[.!?;](?=\s|$)|(?=[\r\n]|$))")
_REFERENCE = re.compile(
    r"""[A-Za-z][A-Za-z0-9+.-]*://[^\s`'"<>]+"""
    r"""|(?P<quote>[`'"])(?P<quoted>[^`'"\r\n]+)(?P=quote)"""
    r"|[\w./\\:@~+-]+"
)
_FILENAME = re.compile(r"[\w. -]*\.[A-Za-z][A-Za-z0-9]*|Dockerfile|Makefile")
_RELOAD = re.compile(
    r"\b(?:persist(?:s|ed|ent|ence|ing)?|(?:local|session)\s*storage|reload(?:s|ed|ing)?"
    r"|(?:after|across|through|surviv(?:e|es|ed|ing))\s+(?:(?:a|the|page|browser)\s+)*refresh(?:es|ed|ing)?"
    r"|page\s+refresh|refresh(?:ing)?\s+the\s+page)\b",
    re.IGNORECASE,
)
_INTERACTION = re.compile(
    r"\b(?:click(?:s|ed|ing)?|press(?:es|ed|ing)?|toggl(?:e|es|ed|ing)|select(?:s|ed|ing)?"
    r"|submit(?:s|ted|ting)?|increment(?:s|ed|ing)?|decrement(?:s|ed|ing)?|interactive"
    r"|drag(?:s|ged|ging)?|typ(?:e|es|ed|ing)\s+into)\b",
    re.IGNORECASE,
)
_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789\u00b9\u00b2\u00b3"
}
_ACTIONS = {"click", "fill", "select", "check", "uncheck", "press"}
_ASSERTIONS = {
    "assert_text": str,
    "assert_value": str,
    "assert_count": int,
    "assert_checked": bool,
    "assert_visible": bool,
}


def extract_prompt_obligations(prompt: str) -> list[BehavioralObligation]:
    """Recognize explicit English interaction/reload cues and literal filenames.

    Each recognized clause gets one ID in source order. Compound clauses retain
    both behavioral flags and every filename; this is not a general spec parser.
    """
    obligations = []
    for match in _CLAUSE.finditer(prompt):
        raw = match.group()
        text = raw.strip()
        files: dict[str, None] = {}

        def mask_file(reference: re.Match[str]) -> str:
            name = reference.group("quoted") or reference.group().rstrip(".:")
            if "://" in name:
                return " "
            name = name.replace("\\", "/").removeprefix("./")
            if _FILENAME.fullmatch(name.rsplit("/", 1)[-1]):
                files[name] = None
                return " "
            return reference.group()

        behavior = _REFERENCE.sub(mask_file, text)
        reload_required = bool(_RELOAD.search(behavior))
        state_change = bool(_INTERACTION.search(behavior))
        if reload_required or state_change or files:
            start = match.start() + len(raw) - len(raw.lstrip())
            obligations.append(BehavioralObligation(
                f"OBL-{len(obligations) + 1:03d}",
                "persistence" if reload_required else "interaction" if state_change else "file",
                (start, start + len(text)),
                tuple(files),
                reload_required,
                state_change,
            ))
    return obligations


def _sequence(value: object, field: str) -> Sequence[object]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ValueError(f"{field} must be a sequence")
    return value


def _files(value: object, field: str) -> set[str]:
    paths = set()
    for raw in _sequence(value, field):
        if not isinstance(raw, str):
            raise ValueError(f"{field} must contain workspace-relative file paths")
        path = raw.replace("\\", "/")
        if any(
            part in {"", ".", ".."} or part != part.strip() or part.endswith(".")
            or part.split(".", 1)[0].rstrip().upper() in _DEVICE_NAMES
            or any(c in ':*?"<>|' or ord(c) < 32 for c in part)
            for part in path.split("/")
        ):
            raise ValueError(f"{field} must contain workspace-relative file paths without aliases")
        paths.add(path)
    return paths


def _enforce_fence(targets: set[str], allowed: set[str]) -> None:
    if outside := targets - allowed:
        raise ValueError(f"file path outside allowed file fence: {', '.join(sorted(outside))}")


def _scenario_features(steps: object, *, retain_changed_state: bool) -> tuple[bool, bool]:
    observed: dict[tuple[str, str], tuple[object, int, bool]] = {}
    before_reload: dict[tuple[str, str], object] = {}
    actions = 0
    state_change = reload_verified = False
    for step in _sequence(steps, "check steps"):
        if not isinstance(step, Mapping) or not isinstance(action := step.get("action"), str):
            raise ValueError("a check step must name an action")
        if action == "reload":
            before_reload = {
                key: value for key, (value, turn, changed) in observed.items()
                if turn == actions and (changed or not retain_changed_state)
            }
            observed.clear()
            continue
        selector = step.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("a check step must name an observation or action selector")
        if action in _ACTIONS:
            if action in {"fill", "select", "press"} and not isinstance(step.get("value"), str):
                raise ValueError(f"{action} requires a text value")
            actions += 1
            before_reload.clear()
        elif action in _ASSERTIONS:
            value = step.get("expected")
            if type(value) is not _ASSERTIONS[action] or (action == "assert_count" and value < 0):
                raise ValueError(f"invalid expected value for {action}")
            key = (action, selector)
            changed = False
            if key in observed:
                previous, turn, previously_changed = observed[key]
                changed = previously_changed if previous == value else turn < actions
                state_change |= changed
            reload_verified |= key in before_reload and before_reload[key] == value
            observed[key] = (value, actions, changed)
        else:
            raise ValueError(f"unsupported check step: {action}")
    return state_change, reload_verified


def validate_obligation_coverage(
    obligations: Sequence[BehavioralObligation], checks: Sequence[Mapping[str, object]],
) -> None:
    """Raise ValueError unless checks cover the named targets and behaviors.

    A check names an ``obligation_id``, optional ``target_files``, and optional
    ``steps``. A behavioral check plans an observation before and after an
    action: same selector/assertion, different expected value for a state change,
    same expected value across a reload for persistence. When both apply, the
    changed value itself must survive reload. This validates plans, not execution
    results. File-only checks need no steps.
    """
    planned: dict[str, list[Mapping[str, object]]] = {}
    for obligation in obligations:
        if obligation.obligation_id in planned:
            raise ValueError(f"duplicate obligation ID: {obligation.obligation_id}")
        planned[obligation.obligation_id] = []
    for check in checks:
        key = check.get("obligation_id") if isinstance(check, Mapping) else None
        if not isinstance(key, str) or key not in planned:
            raise ValueError("check must reference a known obligation ID")
        planned[key].append(check)
    for obligation in obligations:
        key = obligation.obligation_id
        candidates = planned[key]
        if not candidates:
            raise ValueError(f"uncovered obligation: {key}")
        targets = _files(obligation.target_files, "obligation target_files")
        needs_reload = obligation.requires_reload or obligation.kind == "persistence"
        needs_change = obligation.requires_state_change or obligation.kind == "interaction"
        covered: set[str] = set()
        changes = reloads = False
        for check in candidates:
            files = _files(check.get("target_files", ()), "check target_files")
            has_change, has_reload = _scenario_features(check.get("steps", ()), retain_changed_state=needs_change)
            covered.update(files)
            if not targets or files & targets:
                changes |= has_change
                reloads |= has_reload
        if missing := targets - covered:
            raise ValueError(f"{key} lacks file-target coverage for: {', '.join(sorted(missing))}")
        if needs_reload and not reloads:
            raise ValueError(f"{key} requires reload verification")
        if needs_change and not changes:
            raise ValueError(f"{key} requires a state-change check")


def _requirement_ids(value: object) -> set[str]:
    ids = set()
    for key in _sequence(value, "requirement_ids"):
        if not isinstance(key, str) or not key or key != key.strip():
            raise ValueError("requirement_ids must contain nonempty IDs")
        ids.add(key)
    return ids


def validate_requirement_ownership(
    requirement_ids: Sequence[str],
    leaf_assignments: Sequence[Mapping[str, object]],
    allowed_workspace_files: Sequence[str],
) -> None:
    """Raise ValueError unless all source IDs have fenced implementation owners.

    Each assignment has ``requirement_ids`` and ``implementation_paths``.
    ``role: 'parent'`` or ``verification_only: true`` never counts as ownership,
    nor does an empty implementation scope. Verification and write authority
    are separate; the allowlist is a set of exact workspace-relative files.
    """
    source = _requirement_ids(requirement_ids)
    allowed = _files(allowed_workspace_files, "allowed_workspace_files")
    owned = set()
    for leaf in leaf_assignments:
        if not isinstance(leaf, Mapping):
            raise ValueError("leaf assignments must be mappings")
        ids = _requirement_ids(leaf.get("requirement_ids"))
        if unknown := ids - source:
            raise ValueError(f"unknown requirement IDs: {', '.join(sorted(unknown))}")
        paths = _files(leaf.get("implementation_paths", ()), "implementation_paths")
        _enforce_fence(paths, allowed)
        role = leaf.get("role", "leaf")
        verification_only = leaf.get("verification_only", False)
        if role not in ("leaf", "parent") or type(verification_only) is not bool:
            raise ValueError("invalid leaf assignment role or verification_only flag")
        if paths and role == "leaf" and not verification_only:
            owned.update(ids)
    if unowned := source - owned:
        raise ValueError(f"unowned requirement IDs: {', '.join(sorted(unowned))}")


def _json_size(value: object) -> int:
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return len(text.encode("utf-8"))


def bound_worker_packet(
    packet: Mapping, *, max_utf8_bytes: int = 12_000, allowed_paths: Sequence[str] | None = None,
) -> dict:
    """Return a packet within its compact canonical JSON UTF-8 byte ceiling.

    The exact lexical fence applies to ``target_files``; runtime tools must still
    enforce workspace authority. Only the optional text ``context`` can shrink
    or be omitted. Raise ValueError if the rest cannot fit or the input is invalid.
    """
    if type(max_utf8_bytes) is not int or max_utf8_bytes <= 0:
        raise ValueError("max_utf8_bytes must be a positive integer")
    if not isinstance(packet, Mapping) or not all(isinstance(key, str) for key in packet):
        raise ValueError("worker packet must be a mapping with text keys")
    bounded = dict(packet)
    task = bounded.get("task")
    context = bounded.get("context", "")
    if (not isinstance(task, str) or not task.strip() or not isinstance(context, str)
            or not isinstance(bounded.get("verification_hint", ""), str)):
        raise ValueError("worker packet needs a nonempty task and text context/verification_hint")
    targets = _files(bounded.get("target_files"), "worker target_files")
    if not targets:
        raise ValueError("worker packet needs explicit target_files")
    if allowed_paths is not None:
        _enforce_fence(targets, _files(allowed_paths, "allowed_paths"))
    try:
        if _json_size(bounded) <= max_utf8_bytes:
            return bounded
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("worker packet must be valid UTF-8 JSON") from exc

    bounded.pop("context", None)
    if _json_size(bounded) > max_utf8_bytes:
        raise ValueError("worker packet without context exceeds the UTF-8 byte budget")
    marker = "\u2026"
    bounded["context"] = marker
    remaining = max_utf8_bytes - _json_size(bounded)
    if remaining < 0:
        del bounded["context"]
        return bounded

    # The canonical size is monotone in the number of retained characters,
    # including JSON escaping, so a character prefix never splits UTF-8 bytes.
    low, high = 0, min(len(context), remaining)
    while low < high:
        mid = (low + high + 1) // 2
        if _json_size(context[:mid]) - 2 <= remaining:
            low = mid
        else:
            high = mid - 1
    bounded["context"] = context[:low] + marker
    return bounded
