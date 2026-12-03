"""Versioned JSON DTOs shared with Mini Hivo Studio."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from functools import cache
from types import UnionType
from typing import Literal, Self, TypeAlias, get_args, get_origin, get_type_hints

PROTOCOL_VERSION = "1.0.0"
ProtocolVersion = Literal["1.0.0"]

RUN_STATUSES = (
    "idle", "running", "pausing", "paused", "waiting_clarification", "waiting_approval",
    "completed", "verified", "already_verified", "cancelled", "failed", "failed_provider",
)
RunStatus = Literal[
    "idle", "running", "pausing", "paused", "waiting_clarification", "waiting_approval",
    "completed", "verified", "already_verified", "cancelled", "failed", "failed_provider",
]

ROUTING_MODES = ("auto", "chat", "inspect", "single_file", "hybrid", "swarm", "plan_first")
RoutingMode = Literal["auto", "chat", "inspect", "single_file", "hybrid", "swarm", "plan_first"]

APPROVAL_POLICIES = ("auto_safe", "plan_approval", "autopilot")
ApprovalPolicy = Literal["auto_safe", "plan_approval", "autopilot"]

DIFF_FILE_STATES = ("proposed", "written", "verified", "user_modified", "conflict")
DiffFileState = Literal["proposed", "written", "verified", "user_modified", "conflict"]

VERIFICATION_STATUSES = (
    "not_run", "running", "verified_passed", "already_verified", "verified_failed",
    "verification_unavailable",
)
VerificationStatus = Literal[
    "not_run", "running", "verified_passed", "already_verified", "verified_failed",
    "verification_unavailable",
]

AGENT_ACTIVITY_STATES = ("active", "waiting", "completed", "failed", "cancelled")
AgentActivityState = Literal["active", "waiting", "completed", "failed", "cancelled"]

APPROVAL_TARGET_TYPES = ("plan", "install", "delete", "scope_expansion", "overwrite")
ApprovalTargetType = Literal["plan", "install", "delete", "scope_expansion", "overwrite"]

EVENT_TYPES = (
    "session.snapshot", "message.created", "message.delta", "message.completed", "step.rationale",
    "plan.updated", "agent.status", "tool.started", "tool.completed", "approval.requested",
    "approval.resolved", "clarification.requested", "clarification.resolved", "file.diff.updated",
    "checkpoint.created", "checkpoint.restored", "verification.updated", "memory.updated",
    "run.status",
)
EventType = Literal[
    "session.snapshot", "message.created", "message.delta", "message.completed", "step.rationale",
    "plan.updated", "agent.status", "tool.started", "tool.completed", "approval.requested",
    "approval.resolved", "clarification.requested", "clarification.resolved", "file.diff.updated",
    "checkpoint.created", "checkpoint.restored", "verification.updated", "memory.updated",
    "run.status",
]

MessageRole = Literal["user", "assistant", "system", "tool"]
JsonValue: TypeAlias = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]

_MAX_SAFE_INTEGER = (1 << 53) - 1


def _json_value(value: object, ancestors: set[int] | None = None) -> JsonValue:
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is str:
        value.encode("utf-8")  # JSON sent over the wire must not contain lone surrogates.
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        raise TypeError("Expected a JSON-compatible value")

    if ancestors is None:
        ancestors = set()
    identity = id(value)
    if identity in ancestors:
        raise ValueError("Circular JSON data")
    ancestors.add(identity)
    try:
        if isinstance(value, Mapping):
            result: JsonObject = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("JSON object keys must be strings")
                key.encode("utf-8")
                result[key] = _json_value(item, ancestors)
            return result
        return [_json_value(item, ancestors) for item in value]
    finally:
        ancestors.remove(identity)


def canonical_json(obj: object) -> str:
    """Return compact, key-sorted UTF-8 JSON text without type coercion."""
    if isinstance(obj, _WireRecord):
        obj = obj.to_dict()
    return json.dumps(
        _json_value(obj), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


def sha256_hex(data: bytes | str) -> str:
    """Return the SHA-256 digest of raw bytes or UTF-8 text."""
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


@cache
def _record_fields(record: type[_WireRecord]) -> dict[str, object]:
    hints = get_type_hints(record)
    return {item.name: hints[item.name] for item in fields(record)}


def _decode_field(value: object, annotation: object, name: str) -> object:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is UnionType:
        if value is None and type(None) in args:
            return None
        for member in args:
            if member is type(None):
                continue
            try:
                return _decode_field(value, member, name)
            except (TypeError, ValueError):
                continue
        raise ValueError(f"{name} does not match its wire type")
    if origin is Literal:
        if type(value) is not str or value not in args:
            raise ValueError(f"{name} must be one of {args}")
        return value
    if origin is tuple:
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{name} must be an array")
        return tuple(_decode_field(item, args[0], f"{name}[{index}]") for index, item in enumerate(value))
    if origin is dict:
        if not isinstance(value, Mapping):
            raise ValueError(f"{name} must be a JSON object")
        return _json_value(value)
    if isinstance(annotation, type) and issubclass(annotation, _WireRecord):
        return value if isinstance(value, annotation) else annotation.from_dict(value)
    if type(value) is not annotation:
        raise ValueError(f"{name} must be {annotation.__name__}")
    return _json_value(value)


def _encode_field(value: object) -> JsonValue:
    if isinstance(value, _WireRecord):
        return value.to_dict()
    if isinstance(value, tuple):
        return [_encode_field(item) for item in value]
    return _json_value(value)


class _WireRecord:
    def __post_init__(self) -> None:
        for name, annotation in _record_fields(type(self)).items():
            value = _decode_field(getattr(self, name), annotation, name)
            object.__setattr__(self, name, value)

    def to_dict(self) -> JsonObject:
        """Return a detached JSON-ready object; nullable fields are emitted as null."""
        return {name: _encode_field(getattr(self, name)) for name in _record_fields(type(self))}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        """Decode the exact field set of this protocol version."""
        if not isinstance(data, Mapping):
            raise ValueError(f"{cls.__name__} must be a JSON object")
        expected = _record_fields(cls).keys()
        missing = expected - data.keys()
        if missing:
            raise ValueError(f"{cls.__name__} missing fields: {', '.join(sorted(missing))}")
        if expected != data.keys():
            raise ValueError(f"{cls.__name__} has unexpected fields")
        return cls(**data)


@dataclass(frozen=True)
class SlashCommandSpec(_WireRecord):
    command: str
    label_en: str
    label_ar: str
    category: str
    requires_active_workspace: bool
    requires_active_run: bool
    requires_checkpoint: bool
    description: str


SLASH_COMMANDS = (
    SlashCommandSpec("/plan", "Plan", "الخطة", "planning", True, False, False,
                     "Open the current plan."),
    SlashCommandSpec("/todo", "Tasks", "المهام", "planning", True, False, False,
                     "Show the plan tasks and their verification status."),
    SlashCommandSpec("/diff", "Changes", "التغييرات", "workspace", True, False, False,
                     "Review file changes and conflicts."),
    SlashCommandSpec("/live", "Live activity", "النشاط المباشر", "run", True, True, False,
                     "Show activity for the active run."),
    SlashCommandSpec("/trace", "Run trace", "تتبّع التشغيل", "run", True, False, False,
                     "Inspect recorded decisions and tool activity."),
    SlashCommandSpec("/pause", "Pause", "إيقاف مؤقت", "run", True, True, False,
                     "Request a pause at the next safe point."),
    SlashCommandSpec("/resume", "Resume", "استئناف", "run", True, True, False,
                     "Resume a paused run after revalidation."),
    SlashCommandSpec("/cancel", "Cancel run", "إلغاء التشغيل", "run", True, True, False,
                     "Request cancellation of the active run."),
    SlashCommandSpec("/rollback", "Restore checkpoint", "استعادة نقطة تحقق", "workspace", True, False, True,
                     "Review a checkpoint before restoring it."),
    SlashCommandSpec("/memory", "Project memory", "ذاكرة المشروع", "workspace", True, False, False,
                     "Inspect verified project memory."),
    SlashCommandSpec("/models", "Models", "النماذج", "settings", False, False, False,
                     "Open model and provider settings."),
    SlashCommandSpec("/doctor", "Diagnostics", "التشخيص", "settings", False, False, False,
                     "Open local health diagnostics."),
    SlashCommandSpec("/mode", "Routing mode", "وضع التوجيه", "settings", False, False, False,
                     "Choose the routing mode for the next turn."),
    SlashCommandSpec("/access", "Workspace access", "صلاحيات مساحة العمل", "settings", True, False, False,
                     "Review workspace access and approval policy."),
    SlashCommandSpec("/new", "New chat", "محادثة جديدة", "session", True, False, False,
                     "Start a chat in the selected workspace."),
    SlashCommandSpec("/clear-memory", "Clear project memory", "مسح ذاكرة المشروع", "workspace", True, False, False,
                     "Review and confirm removal of workspace memory."),
)


@dataclass(frozen=True)
class HandshakeInfo(_WireRecord):
    protocol_version: ProtocolVersion
    port: int
    pid: int
    started_at: str
    auth_token: str = field(repr=False)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        if isinstance(data, Mapping) and data.get("protocol_version") != PROTOCOL_VERSION:
            raise ValueError(f"Unsupported protocol_version; expected {PROTOCOL_VERSION}")
        return super().from_dict(data)

    def __post_init__(self) -> None:
        super().__post_init__()
        if not 1 <= self.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if not 1 <= self.pid <= _MAX_SAFE_INTEGER:
            raise ValueError("pid must be a positive safe integer")
        if not self.auth_token.strip():
            raise ValueError("auth_token must not be blank")


@dataclass(frozen=True)
class WorkspaceRecord(_WireRecord):
    workspace_id: str
    name: str
    path: str
    created_at: str
    last_opened_at: str | None
    available: bool


@dataclass(frozen=True)
class ChatMessage(_WireRecord):
    message_id: str
    workspace_id: str
    session_id: str
    run_id: str | None
    role: MessageRole
    content: str
    client_message_id: str | None
    token_usage: JsonObject | None
    created_at: str


@dataclass(frozen=True)
class PlanTaskItem(_WireRecord):
    task_id: str
    title: str
    description: str
    target_files: tuple[str, ...]
    depends_on: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    status: str
    verification_status: VerificationStatus
    verification_detail: str | None


@dataclass(frozen=True)
class PlanSnapshot(_WireRecord):
    plan_id: str
    goal: str
    tasks: tuple[PlanTaskItem, ...]
    plan_hash: str
    workspace_state_hash: str
    revision: int
    approved: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        if not 0 <= self.revision <= _MAX_SAFE_INTEGER:
            raise ValueError("revision must be a non-negative safe integer")


@dataclass(frozen=True)
class ApprovalRequestRecord(_WireRecord):
    approval_id: str
    workspace_id: str
    session_id: str
    run_id: str
    target_type: ApprovalTargetType
    summary: str
    target_files: tuple[str, ...]
    command: str | None
    plan_hash: str | None
    workspace_state_hash: str | None
    status: str
    decided_by: str | None
    created_at: str
    decided_at: str | None


@dataclass(frozen=True)
class FileDiffRecord(_WireRecord):
    path: str
    state: DiffFileState
    change_type: str
    unified_diff: str | None
    pre_sha256: str | None
    post_sha256: str | None
    verified: bool


@dataclass(frozen=True)
class VerificationCheckRecord(_WireRecord):
    check_id: str
    kind: str
    name: str
    status: VerificationStatus
    summary: str
    details: str | JsonObject | None
    artifacts: tuple[str, ...]


@dataclass(frozen=True)
class ProjectMemoryEntry(_WireRecord):
    memory_id: str
    workspace_id: str
    kind: str
    title: str
    content: str
    source_type: str
    source_path: str | None
    source_sha256: str | None
    verified: bool
    stale: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ServerEventEnvelope(_WireRecord):
    event_id: str
    workspace_id: str
    session_id: str
    run_id: str | None
    seq: int
    type: EventType
    ephemeral: bool
    created_at: str
    payload: JsonObject

    def __post_init__(self) -> None:
        super().__post_init__()
        if not 0 <= self.seq <= _MAX_SAFE_INTEGER:
            raise ValueError("seq must be a non-negative safe integer")


@dataclass(frozen=True)
class SubmitTurnRequest(_WireRecord):
    client_message_id: str
    message: str
    mode: RoutingMode
    approval_policy: ApprovalPolicy


_AUTHORIZATION_HEADER = re.compile(r"(\bauthorization[ \t]*:[ \t]*)[^ \t\r\n][^\r\n]*", re.IGNORECASE)
_QUOTED_AUTHORIZATION = re.compile(
    r"""(?P<label>(?P<key>["'])authorization(?P=key)[ \t]*:[ \t]*)(?P<quote>["'])"""
    r"""(?:\\[^\r\n]|(?!(?P=quote))[^\\\r\n])*(?P=quote)""",
    re.IGNORECASE,
)
_BEARER_TOKEN = re.compile(r"(\bbearer[ \t]+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_API_KEY = re.compile(r"\b(?:sk-|gsk_|nvapi-|AIza)[A-Za-z0-9_-]+")


def redact_sensitive_text(text: str) -> str:
    """Mask credential values for display without changing CR or LF boundaries."""
    text = _QUOTED_AUTHORIZATION.sub(r"\g<label>\g<quote>[REDACTED]\g<quote>", text)
    text = _AUTHORIZATION_HEADER.sub(r"\g<1>[REDACTED]", text)
    text = _BEARER_TOKEN.sub(r"\g<1>[REDACTED]", text)
    return _API_KEY.sub("[REDACTED]", text)
