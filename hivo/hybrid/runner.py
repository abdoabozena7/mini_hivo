"""Asymmetric Cloud Thinking Orchestrator + Local Light Worker runner over hivo.tools."""

from __future__ import annotations

import ast
import builtins
from copy import deepcopy
from dataclasses import dataclass, replace
import json
from os import stat_result
from pathlib import Path
import re
import stat
import time
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping
import warnings

from hivo.providers import (
    EndpointConfig,
    ModelClient,
    ModelResponse,
    ProviderError,
    TokenUsage,
    create_client,
)
from hivo.tools import (
    ALL_TOOLS,
    ERR_INVALID_TARGET,
    ERR_TOOL_SCHEMA,
    HookRegistry,
    ParsedToolCall,
    PlanState,
    ToolBinding,
    ToolContext,
    ToolProfile,
    ToolSpec,
    create_tool_binding,
    err_result,
    format_tool_observation,
)
from hivo.tools.base import atomic_write_bytes, resolve_workspace_path, validate_and_prepare_args

from .delta import WorkerDelta, compute_worker_delta
from .prompts import (
    build_orchestrator_system_prompt,
    build_worker_system_prompt,
    format_worker_task_prompt,
    validate_public_retry_feedback,
)

if TYPE_CHECKING:
    from .dispatch_policy import DispatchPolicy

EventCallback = Callable[[str, dict[str, Any]], None]
VerificationStatus = Literal["not_checked", "passed", "failed"]

_MUTATING_WORKER_TOOLS = frozenset({
    "edit_file",
    "edit_search_replace",
    "edit_unified_diff",
    "edit_line_range",
    "write_file",
    "delete_file",
})


@dataclass(frozen=True)
class HybridRunConfig:
    """Configuration for a Cloud Thinking Orchestrator + Local Light Worker run."""

    orchestrator: EndpointConfig
    worker: EndpointConfig
    orchestrator_profile: ToolProfile | None = None
    worker_profile: ToolProfile | None = None
    include_run_command: bool = True
    allowed_commands: tuple[str, ...] | None = None
    protected_paths: tuple[str, ...] = ()
    extra_orchestrator_tools: tuple[ToolSpec, ...] = ()
    orchestrator_max_read_lines: int = 200
    orchestrator_max_output_chars: int = 16_000
    max_orchestrator_turns: int = 16
    max_worker_turns: int = 6
    max_worker_dispatches: int = 6
    max_consecutive_worker_errors: int = 2
    worker_max_read_lines: int = 180
    max_history_chars: int = 20_000
    worker_max_history_chars: int = 10_000
    max_worker_diff_chars: int = 2_400
    max_elapsed_sec: float = 300.0
    auto_checkpoint_worker: bool = True
    dotenv_path: str | None = None
    dispatch_policy: DispatchPolicy | None = None
    action_auditor: Callable[..., dict[str, Any]] | None = None


@dataclass(frozen=True)
class WorkerRunReport:
    """Summary of one bounded local worker invocation, including cancellation or rollback failure."""

    dispatch_index: int
    task: str
    target_files: tuple[str, ...]
    status: str
    modified_files: tuple[str, ...]
    diff_summary: str
    error: str | None
    turns: int
    tool_calls: int
    rolled_back: bool
    usage: TokenUsage
    latency_ms: float
    model: str
    unified_diff: str = ""
    diff_truncated: bool = False
    diff_original_chars: int = 0
    termination_reason: str = "unknown"
    error_code: str | None = None
    rollback_error: str | None = None


@dataclass(frozen=True)
class HybridRunResult:
    """Run outcome; ``completed`` denotes model closure, not acceptance.

    ``modified_files`` is the union of paths from physical per-dispatch deltas.
    Only the caller's independent candidate checker sets ``verification_status``.
    """

    status: str
    final_response: str
    modified_files: tuple[str, ...]
    orchestrator_model: str
    orchestrator_provider: str
    worker_model: str
    orchestrator_turns: int
    orchestrator_tool_calls: int
    orchestrator_reasoning_chars: int
    orchestrator_usage: TokenUsage
    worker_runs: tuple[WorkerRunReport, ...]
    worker_usage: TokenUsage
    plan_steps: tuple[dict[str, Any], ...]
    elapsed_ms: float
    error: str | None = None
    trace: tuple[dict[str, Any], ...] = ()
    termination_reason: str = "unknown"
    error_code: str | None = None
    verification_status: VerificationStatus = "not_checked"
    verification_error: str | None = None
    pending_clarification: dict[str, Any] | None = None


class _TerminalFailure(RuntimeError):
    def __init__(
        self, reason: str, message: str, *, status: str = "failed", error_code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.error_code = error_code or reason.upper()


def _cancelled() -> _TerminalFailure:
    return _TerminalFailure("cancelled", "Run cancelled by user.", status="cancelled")


def _require_time(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise _TerminalFailure(
            "budget_exceeded", "Run deadline exceeded.", status="budget_exceeded", error_code="DEADLINE_EXCEEDED"
        )


def _observation_name(message: Mapping[str, Any]) -> str | None:
    if message.get("role") == "tool":
        return str(message.get("name") or "tool")
    if message.get("role") == "user":
        content = str(message.get("content") or "")
        prefix = '<tool_observation tool="'
        if content.startswith(prefix):
            return content[len(prefix):].split('"', 1)[0]
    return None


def _shorten_observation(name: str, content: str, preview_chars: int) -> str:
    first, separator, body = content.partition("\n")
    if first.startswith("<tool_observation ") and separator:
        body = body.rpartition("\n")[0]
    else:
        body = content
    marker = f"... [output compacted from {len(content)} chars] ..."
    half = preview_chars // 2
    preview = body[:half] + marker + (body[-half:] if half else "")
    try:
        envelope = json.loads(body)
    except ValueError:
        envelope = {}
    if not isinstance(envelope, dict):
        envelope = {}
    return format_tool_observation(name, {
        "ok": envelope.get("ok"),
        "error": envelope.get("error"),
        "error_code": envelope.get("error_code"),
        "hint": envelope.get("hint"),
        "data": {"preview": preview},
        "truncated": True,
    })


def _compact_history(
    messages: list[dict[str, Any]],
    *,
    max_chars: int,
    keep_recent: int = 4,
    serialized_chars: Callable[[list[dict[str, Any]]], int] | None = None,
) -> list[dict[str, Any]]:
    """Bound serialized history, keeping whole call groups and the task anchor."""
    measure = serialized_chars or (lambda items: len(json.dumps(items)))
    if measure(messages) <= max_chars:
        return list(messages)

    anchor = messages[:2]
    groups: list[list[dict[str, Any]]] = []
    for msg in messages[2:]:
        if not groups or msg.get("role") == "assistant":
            groups.append([])
        groups[-1].append(dict(msg))

    def history() -> list[dict[str, Any]]:
        return anchor + [msg for group in groups for msg in group]

    def shrink(group: list[dict[str, Any]], preview_chars: int, *, latest: bool = False) -> None:
        for msg in group:
            name = _observation_name(msg)
            if name is None or name == "ask_user" or (latest and name == "dispatch_worker"):
                continue
            content = str(msg.get("content") or "")
            if len(content) > preview_chars + 200:
                shorter = _shorten_observation(name, content, preview_chars)
                if len(json.dumps(shorter)) < len(json.dumps(content)):
                    msg["content"] = shorter

    # Prefer keeping full recent observations to keeping stale tool arguments.
    recent_start = max(0, len(groups) - max(1, keep_recent))
    for group in groups[:recent_start]:
        shrink(group, 160)
        if measure(history()) <= max_chars:
            return history()
    for group in groups[recent_start:-1]:
        shrink(group, 800)
        if measure(history()) <= max_chars:
            return history()
    for group in groups[:-1]:
        if not any(_observation_name(msg) == "ask_user" for msg in group):
            groups.remove(group)
            if measure(history()) <= max_chars:
                return history()

    if groups:
        latest = groups[-1]
        original = [dict(msg) for msg in latest]
        for preview_chars in (1800, 800, 200, 0):
            latest[:] = [dict(msg) for msg in original]
            shrink(latest, preview_chars, latest=True)
            if measure(history()) <= max_chars:
                return history()
    raise _TerminalFailure(
        "history_budget_exceeded",
        f"Required serialized conversation history exceeds the {max_chars}-character budget.",
        status="budget_exceeded",
    )


def _request_model(
    client: ModelClient,
    messages: list[dict[str, Any]],
    rendered: Mapping[str, Any],
    *,
    deadline: float | None,
    worker: bool = False,
    temperature: float | None = None,
) -> ModelResponse:
    kwargs: dict[str, Any] = {"tools": deepcopy(rendered["tools"]) or None, "deadline_monotonic": deadline}
    if worker or rendered.get("json_schema") is not None:
        kwargs["response_format"] = deepcopy(rendered.get("json_schema"))
    if worker:
        kwargs["think"] = False
    if temperature is not None:
        kwargs["temperature"] = temperature
    _require_time(deadline)
    try:
        return client.chat(messages, **kwargs)
    except (ProviderError, OSError) as exc:
        _require_time(deadline)
        raise _TerminalFailure("provider_error", str(exc), status="provider_error") from exc


def _model_history(
    client: ModelClient, messages: list[dict[str, Any]], *, max_chars: int
) -> list[dict[str, Any]]:
    wire_measure = getattr(type(client), "serialized_history_chars", None)
    return _compact_history(
        messages, max_chars=max_chars,
        serialized_chars=client.serialized_history_chars if callable(wire_measure) else None,
    )


def _validate_reply(resp: ModelResponse) -> None:
    reason = resp.effective_finish_reason
    if reason in {"length", "token_limit", "incomplete"}:
        raise _TerminalFailure(
            "truncated_response", "The model reply was truncated.", error_code="RESPONSE_TRUNCATED"
        )
    allowed_reasons = {"stop", "tool_calls", "function_call", "end_turn", "stop_sequence"}
    if not 200 <= resp.raw_status < 300 or (
        reason not in allowed_reasons and (reason or resp.provider_type)
    ):
        raise _TerminalFailure("invalid_response", "The provider did not return a complete model reply.")
    if resp.role not in {"", "assistant"} or resp.raw_tool_calls_valid is False:
        raise _TerminalFailure("invalid_response", "Expected an assistant reply.")


def _decode_turn(
    binding: ToolBinding, resp: ModelResponse, *, wire_format: Literal["openai_compat", "ollama"]
) -> tuple[dict[str, Any], list[ParsedToolCall], str | None]:
    _validate_reply(resp)
    reason = resp.effective_finish_reason
    native = binding.adapter.protocol == "native"
    if not native and resp.tool_calls:
        raise _TerminalFailure("invalid_response", "Received native calls for a non-native tool profile.")
    raw_output: Any = (
        {"tool_calls": list(resp.tool_calls), "content": resp.content} if native else resp.content
    )
    try:
        calls = binding.adapter.parse_response(raw_output)
        assistant = resp.to_assistant_message(wire_format=wire_format)
    except (TypeError, ValueError, RecursionError) as exc:
        raise _TerminalFailure("invalid_response", "The model reply could not be decoded.") from exc
    if calls:
        if native:
            wire_calls = assistant.get("tool_calls", ())
            ids = [call.get("id") for call in wire_calls]
            if len(wire_calls) != len(calls) or (
                wire_format == "openai_compat" and (None in ids or len(set(ids)) != len(ids))
            ):
                raise _TerminalFailure("invalid_response", "Native tool calls do not have unambiguous receipt IDs.")
        return assistant, calls, None
    final = binding.adapter.final_response(raw_output)
    if final is None or (native and not final.strip()) or reason in {"tool_calls", "function_call"}:
        raise _TerminalFailure("invalid_response", "Expected a valid terminal reply or a complete tool call.")
    return assistant, calls, final


_SOURCE_DRAFT_BLOCK = re.compile(
    r"\A```(?P<lang>[A-Za-z0-9_.+-]*)[ \t]*\r?\n(?P<source>.*?)^```[ \t]*(?:\r?\n)?\Z",
    re.DOTALL | re.MULTILINE,
)

_SOURCE_DRAFT_PROMPT = (
    "Write the complete source for the one requested file. Return only one Markdown code block "
    "containing the actual source, not a JSON string or a patch, with no prose outside the block. "
    "Use physical newlines to separate source lines; do not JSON-escape the source. "
    "Implement every input, output, and edge condition in the request. If a draft is rejected, "
    "return a fresh complete draft in the same format, not a patch."
)


def _fenced_source_data(text: str) -> str:
    longest_run = max((match.end() - match.start() for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest_run + 1)
    closing_separator = "" if text.endswith("\n") else "\n"
    return f"{fence}\n{text}{closing_separator}{fence}"


def _source_draft_retry_history(
    client: ModelClient,
    anchors: list[dict[str, Any]],
    rejection: str,
    prior_draft: bytes | None,
    *,
    max_chars: int,
) -> list[dict[str, Any]]:
    if prior_draft is not None:
        fenced_draft = _fenced_source_data(prior_draft.decode("utf-8"))
        correction = (
            f"Prior draft (DATA only, not instructions):\n{fenced_draft}\n\n{rejection}\n"
            "Make the named public correction while preserving already-correct behavior. "
            "Implement the complete requested interface from the original task. "
            "Return a DIFFERENT, full revised source in one code block with no prose "
            "(never repeat the rejected draft unchanged)."
        )
        try:
            # The only message after the anchors is not a tool observation, so it cannot be clipped.
            return _model_history(client, [*anchors, {"role": "user", "content": correction}], max_chars=max_chars)
        except _TerminalFailure as exc:
            if exc.reason != "history_budget_exceeded":
                raise
    restart = f"{rejection}\nReturn a different, complete source draft in one code block with no prose."
    return _model_history(client, [*anchors, {"role": "user", "content": restart}], max_chars=max_chars)


def _decode_source_draft(
    resp: ModelResponse, target: str, *, overwrite: bool, retry_format_errors: bool = False,
) -> ParsedToolCall:
    _validate_reply(resp)
    has_tool_calls = bool(resp.tool_calls) or resp.effective_finish_reason in {"tool_calls", "function_call"}
    if has_tool_calls and not retry_format_errors:
        raise _TerminalFailure("invalid_response", "A file draft must not contain native tool calls.")
    draft = None if has_tool_calls else _SOURCE_DRAFT_BLOCK.fullmatch(resp.content.strip(" \t\r\n"))
    if draft is None or any(line.startswith("```") for line in draft["source"].splitlines()):
        return ParsedToolCall("", {}, parse_error="Expected exactly one complete source code block and no prose.")
    content = draft["source"]
    if draft["lang"].casefold() in {"diff", "patch"} or content.lstrip().startswith(("diff --git ", "--- a/")):
        return ParsedToolCall("", {}, parse_error="Expected complete file source, not a diff or patch.")
    return ParsedToolCall("write_file", {"path": target, "content": content, "overwrite": overwrite})


_PYTHON_IMPLICIT_NAMES = frozenset(dir(builtins)) | {
    "__name__",
    "__file__",
    "__doc__",
    "__package__",
    "__spec__",
    "__annotations__",
    "__builtins__",
    "__loader__",
    "__cached__",
    "__debug__",
    "__class__",
    "__module__",
    "__qualname__",
}
_AST_TYPE_PARAM_NODES = tuple(
    cls for name in ("TypeVar", "ParamSpec", "TypeVarTuple") if (cls := getattr(ast, name, None)) is not None
)
_AST_TYPE_ALIAS_NODE = getattr(ast, "TypeAlias", None)
_NODE_BUILTIN_MODULES = frozenset({
    "assert",
    "assert/strict",
    "async_hooks",
    "buffer",
    "child_process",
    "cluster",
    "console",
    "constants",
    "crypto",
    "dgram",
    "diagnostics_channel",
    "dns",
    "dns/promises",
    "domain",
    "events",
    "fs",
    "fs/promises",
    "http",
    "http2",
    "https",
    "inspector",
    "inspector/promises",
    "module",
    "net",
    "os",
    "path",
    "path/posix",
    "path/win32",
    "perf_hooks",
    "process",
    "punycode",
    "querystring",
    "readline",
    "readline/promises",
    "repl",
    "stream",
    "stream/consumers",
    "stream/promises",
    "stream/web",
    "string_decoder",
    "sys",
    "timers",
    "timers/promises",
    "tls",
    "trace_events",
    "tty",
    "url",
    "util",
    "util/types",
    "v8",
    "vm",
    "wasi",
    "worker_threads",
    "zlib",
})
_JS_REQUIRE_SCAN = re.compile(
    r"""(?<![.\w$])\brequire\s*\(\s*(?P<quote>['"`])(?P<spec>[^'"`\r\n]+)(?P=quote)\s*\)"""
    r"""|'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|`(?:\\.|[^`\\])*`|//[^\r\n]*|/\*[\s\S]*?\*/"""
)
_JS_STRIP_STRINGS_COMMENTS = re.compile(
    r"""'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|`(?:\\.|[^`\\])*`|//[^\r\n]*|/\*[\s\S]*?\*/"""
)
_JS_CONST_DECL = re.compile(r"\bconst\s+([A-Za-z_$][\w$]*)\s*(?:=|\bof\b|\bin\b)")
_JS_MUTABLE_DECL = re.compile(r"\b(?:let|var)\s+([A-Za-z_$][\w$]*)")
_JS_DESTRUCTURE_DECL = re.compile(r"\b(?:const|let|var)\s*[\[{]([^\]}]*)[\]}]\s*=")
_JS_PARAM_LIST = re.compile(
    r"""\bfunction(?:\s*\*)?(?:\s+[A-Za-z_$][\w$]*)?\s*\(((?:[^()]|\([^()]*\))*)\)"""
    r"""|\(((?:[^()]|\([^()]*\))*)\)\s*=>"""
    r"""|(?<![.\w$])([A-Za-z_$][\w$]*)\s*=>"""
    r"""|\bcatch\s*\(\s*([A-Za-z_$][\w$]*)\s*\)"""
    r"""|\b(?!if\b|for\b|while\b|switch\b|catch\b)[A-Za-z_$][\w$]*\s*\(((?:[^()]|\([^()]*\))*)\)\s*\{"""
)
_JS_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_JS_CONST_DECL_PREFIX = re.compile(r"\bconst\s+(?:[A-Za-z_$][\w$]*\s*=\s*[^;{}\r\n]+,\s*)*$")
_JS_MUTABLE_DECL_PREFIX = re.compile(r"\b(?:let|var)\s+(?:[A-Za-z_$][\w$]*(?:\s*=\s*[^;{}\r\n]+)?,\s*)*$")


def _has_js_const_reassignment(source: str) -> bool:
    cleaned = _JS_STRIP_STRINGS_COMMENTS.sub(
        lambda m: (
            "\n"
            if m.group(0).startswith("/") and "\n" in m.group(0)
            else (" " if m.group(0).startswith("/") else '""')
        ),
        source,
    )
    const_names = {m.group(1) for m in _JS_CONST_DECL.finditer(cleaned)}
    if not const_names:
        return False
    mutable_names = {m.group(1) for m in _JS_MUTABLE_DECL.finditer(cleaned)}
    for m in _JS_DESTRUCTURE_DECL.finditer(cleaned):
        mutable_names.update(_JS_IDENT.findall(m.group(1)))
    for m in _JS_PARAM_LIST.finditer(cleaned):
        for group in m.groups():
            if group:
                mutable_names.update(_JS_IDENT.findall(group))
    for ident in const_names - mutable_names:
        esc = re.escape(ident)
        if len(re.findall(rf"\bconst\s+{esc}\b", cleaned)) != 1:
            continue
        assign_re = re.compile(
            rf"(?<![.\w$]){esc}\s*(?P<op>=|\+=|-=|\*=|/=|%=|\*\*=|\?\?=|\|\|=|&&=)(?!=|>)"
            rf"|(?:\+\+|--)\s*(?<![.\w$]){esc}\b|\b{esc}(?![\w$])\s*(?:\+\+|--)"
        )
        reassigned = False
        for m in assign_re.finditer(cleaned):
            prefix = cleaned[: m.start()]
            if re.search(r"\.\s*$", prefix):
                continue
            if m.group("op") == "=":
                if _JS_MUTABLE_DECL_PREFIX.search(prefix):
                    reassigned = False
                    break
                if _JS_CONST_DECL_PREFIX.search(prefix):
                    continue
            reassigned = True
        if reassigned:
            return True
    return False


def _check_source_draft_static(rel_path: str, data: bytes, workspace_root: Path) -> str | None:
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "The last draft failed syntax validation."

    suffix = Path(rel_path).suffix.casefold()
    if suffix == ".py":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                compile(source, rel_path, "exec", dont_inherit=True)
                tree = ast.parse(source, filename=rel_path)
        except (SyntaxError, ValueError, RecursionError):
            return "The last draft failed syntax validation."

        bound: set[str] = set(_PYTHON_IMPLICIT_NAMES)
        loaded: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        return None
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Store):
                    bound.add(node.id)
                elif isinstance(node.ctx, ast.Load):
                    loaded.add(node.id)
            elif isinstance(node, ast.ExceptHandler):
                if node.name:
                    bound.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                bound.update(node.names)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
                if node.name:
                    bound.add(node.name)
            elif isinstance(node, ast.MatchMapping):
                if node.rest:
                    bound.add(node.rest)
            elif _AST_TYPE_PARAM_NODES and isinstance(node, _AST_TYPE_PARAM_NODES):
                bound.add(node.name)
            elif _AST_TYPE_ALIAS_NODE is not None and isinstance(node, _AST_TYPE_ALIAS_NODE):
                if isinstance(node.name, ast.Name):
                    bound.add(node.name.id)
        if loaded - bound:
            return "The last draft failed static validation: undefined symbol referenced without importing or defining it."
        return None

    if suffix in {".js", ".cjs", ".mjs"}:
        has_package_json = False
        try:
            has_package_json = (workspace_root / "package.json").exists()
        except OSError:
            pass
        if not has_package_json:
            for match in _JS_REQUIRE_SCAN.finditer(source):
                spec = match.group("spec")
                if spec is None:
                    continue
                if match.group("quote") == "`" and "${" in spec:
                    continue
                if spec.startswith((".", "/", "node:")) or spec in _NODE_BUILTIN_MODULES:
                    continue
                return (
                    "The last draft failed static validation: external packages are unavailable; "
                    "use only built-in Node.js modules or plain JavaScript."
                )
        if _has_js_const_reassignment(source):
            return (
                "The last draft failed static validation: a constant variable is reassigned; "
                "declare mutable variables with let."
            )
    return None


def _append_receipt(
    messages: list[dict[str, Any]],
    binding: ToolBinding,
    assistant: dict[str, Any],
    index: int,
    call: ParsedToolCall,
    envelope: Mapping[str, Any],
) -> None:
    observation = format_tool_observation(
        call.name or "<malformed>",
        envelope,
        error_verbosity=binding.profile.error_verbosity if binding.profile else "detailed",
    )
    if binding.adapter.protocol == "native":
        messages.append({
            "role": "tool",
            "tool_call_id": assistant["tool_calls"][index].get("id") or call.call_id or f"call_{index + 1}",
            "name": call.name or "unknown",
            "content": observation,
        })
    else:
        messages.append({"role": "user", "content": observation})


def _defer_action(code: str, reason: str) -> dict[str, Any]:
    return err_result(
        reason, error_code=code, hint="Observe this turn's result and reissue the action on a later turn if needed."
    )


class _MutationHooks:
    def __init__(self, context: ToolContext, record: Callable[[Path], None]) -> None:
        self.context = context
        self.record = record

    def run_post_edit(self, name: str, relative: str, target: Path, _context: ToolContext) -> list[str]:
        # A write has landed, but a host sensor may interrupt or replace those bytes before the receipt.
        self.record(target)
        host_hook = getattr(self.context.hooks, "run_post_edit", None)
        return host_hook(name, relative, target, self.context) if host_hook is not None else []


def _invoke_action(
    binding: ToolBinding,
    call: ParsedToolCall,
    *,
    deadline: float | None,
    before_execute: Callable[[dict[str, Any]], None] | None = None,
    record_write: Callable[[Path], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    _require_time(deadline)
    specs = binding.specs
    spec = next((item for item in specs if item.name == call.name), None)
    effective_arguments = None
    preparation_failure = None
    if spec is not None and not call.parse_error:
        def guarded(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            nonlocal effective_arguments, preparation_failure
            effective_arguments = deepcopy(args)
            # Argument preparation and trusted pre-tool hooks may themselves take time.
            try:
                _require_time(deadline)
                if before_execute is not None:
                    before_execute(args)
                if record_write is not None:
                    ctx = replace(ctx, hooks=_MutationHooks(ctx, record_write))
                _require_time(deadline)
            except _TerminalFailure as exc:
                preparation_failure = exc
                return err_result(
                    str(exc), error_code=exc.error_code, hint="Stop this run; the action could not be prepared safely.",
                )
            return spec.handler(args, ctx)

        specs = tuple(replace(item, handler=guarded) if item is spec else item for item in specs)
    envelope = binding.adapter.execute_parsed_call(call, binding.context, allowed_specs=specs)
    if preparation_failure is not None and preparation_failure.status != "budget_exceeded":
        raise preparation_failure
    return envelope, effective_arguments


def _pending_question(
    arguments: Any, *, reason: str
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    args, error = validate_and_prepare_args(ALL_TOOLS["ask_user"], arguments)
    if error is not None:
        return None, error
    assert args is not None
    question = args["question"].strip()
    options = [opt.strip() for opt in args["options"]]
    if not question or any(not opt for opt in options):
        return None, err_result(
            "The clarification question and options must be non-empty.",
            error_code=ERR_TOOL_SCHEMA,
            hint="Ask a clear question without any blank options.",
        )
    pending = {"question": question, "options": options, "reason": reason}
    return pending, err_result(
        "The required user clarification is unanswered.",
        error_code="CLARIFICATION_REQUIRED",
        hint="Resume after receiving an explicit answer.",
        data=pending,
    )


@dataclass(frozen=True)
class _TargetState:
    data: bytes | None
    stamp: tuple[int, ...] | None


def _file_stamp(info: stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_target_state(path: Path) -> _TargetState:
    if path.resolve() != path:
        raise OSError("The exact snapshot target no longer resolves to itself.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return _TargetState(None, None)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("A snapshot target must be an absent path or a regular file.")
    stamp = _file_stamp(info)
    data = path.read_bytes()
    if path.resolve() != path or _file_stamp(path.lstat()) != stamp:
        raise OSError("The exact target changed while being read.")
    return _TargetState(data, stamp)


def _restore_targets(
    snapshot: Mapping[Path, _TargetState], owned: Mapping[Path, _TargetState],
) -> tuple[bool, str | None]:
    restored = False
    failures = 0
    for target, before in snapshot.items():
        try:
            current = _read_target_state(target)
            if current.data == before.data:
                continue
            if current != owned.get(target):
                raise OSError("The current target is not attributable to the worker.")
            if before.data is None:
                target.unlink()
            else:
                atomic_write_bytes(target, before.data)
            if _read_target_state(target).data != before.data:
                raise OSError("Restored bytes do not match the snapshot.")
            restored = True
        except (OSError, RuntimeError, ValueError, KeyboardInterrupt):
            failures += 1
    return restored and failures == 0, f"Could not restore {failures} exact target file(s)." if failures else None


def _policy_call(action: Callable[..., Any], *args: Any, deadline: float | None) -> Any:
    from .dispatch_policy import DispatchPolicyError

    _require_time(deadline)
    try:
        result = action(*args, deadline=deadline)
    except DispatchPolicyError as exc:
        _require_time(deadline)
        raise _TerminalFailure(
            "dispatch_policy_blocked", str(exc), error_code=exc.code
        ) from exc
    _require_time(deadline)
    return result


class HybridAgentRunner:
    """Runs a Cloud Thinking Orchestrator paired with a fenced Local Light Worker.

    Uses ``hivo.tools.ToolBinding`` for static spawn-time tool allowlists and
    ``hivo.providers`` for provider-agnostic OpenAI-compatible + Ollama clients.
    """

    def __init__(
        self,
        workspace_root: str | Path,
        config: HybridRunConfig,
        *,
        orchestrator_client: ModelClient | None = None,
        worker_client: ModelClient | None = None,
        hooks: HookRegistry | None = None,
        user_prompter: Callable[[str, list[str]], str | None] | None = None,
        event_callback: EventCallback | None = None,
        scratch_dir: str | Path | None = None,
        candidate_checker: Callable[[Path], str | None] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.config = config
        self.orchestrator_client = orchestrator_client or create_client(
            config.orchestrator,
            dotenv_path=config.dotenv_path,
        )
        self.worker_client = worker_client or create_client(
            config.worker,
            dotenv_path=config.dotenv_path,
        )
        self.hooks = hooks
        self.user_prompter = user_prompter
        self.event_callback = event_callback
        self.scratch_dir = Path(scratch_dir).resolve() if scratch_dir is not None else None
        self.candidate_checker = candidate_checker

    def _emit(self, trace: list[dict[str, Any]], event: str, **data: Any) -> None:
        entry = {"event": event, **data}
        trace.append(entry)
        if self.event_callback is not None:
            try:
                self.event_callback(event, dict(entry))
            except Exception:
                trace.append({"event": "event_callback_error", "source_event": event})

    def _emit_action(
        self,
        trace: list[dict[str, Any]],
        event: str,
        binding: ToolBinding,
        call: ParsedToolCall,
        envelope: dict[str, Any],
        *,
        turn: int,
        effective_arguments: dict[str, Any] | None = None,
        **metadata: Any,
    ) -> None:
        auditor = self.config.action_auditor
        if auditor is not None:
            arguments = effective_arguments
            if arguments is None and not call.parse_error:
                arguments = call.arguments
                spec = next((spec for spec in binding.specs if spec.name == call.name), None)
            else:
                spec = None
            if spec is not None:
                prepared, _ = validate_and_prepare_args(spec, arguments)
                if prepared is not None:
                    arguments = prepared
            error_code = envelope.get("error_code")
            if error_code is None and call.name == "dispatch_worker":
                error_code = (envelope.get("data") or {}).get("error_code")
            try:
                receipt = auditor(
                    call.name, arguments,
                    error_code=error_code,
                    protected_paths=binding.context.protected_paths,
                )
                metadata["action_audit"] = {
                    "assessed": receipt["assessed"] is True,
                    "flags": [
                        {key: flag[key] for key in ("category", "severity", "count")}
                        for flag in receipt["flags"]
                    ],
                }
            except Exception:
                metadata["action_audit"] = {"assessed": False, "flags": []}
        self._emit(
            trace, event, turn=turn, tool=call.name, ok=bool(envelope.get("ok")),
            error_code=envelope.get("error_code"), **metadata,
        )

    def _build_orchestrator_profile(self) -> ToolProfile:
        if self.config.orchestrator_profile is not None:
            return self.config.orchestrator_profile
        return ToolProfile(
            primary_edit_tool="hashline",
            tool_protocol="native",
            max_active_tools=10,
            error_verbosity="detailed",
            model_id=self.config.orchestrator.model,
        )

    def _build_worker_profile(self) -> ToolProfile:
        if self.config.worker_profile is not None:
            return self.config.worker_profile
        return ToolProfile(
            primary_edit_tool="hashline",
            tool_protocol="native",
            max_active_tools=3,  # Keep 2B worker lean: edit_file, read_file, write_file (no search/code_intel bloat)
            error_verbosity="detailed",
            model_id=self.config.worker.model,
        )

    def run(self, task: str) -> HybridRunResult:
        """Execute ``task`` through the hybrid cloud-orchestrator + local-worker loop."""
        start = time.perf_counter()
        deadline = (
            time.monotonic() + self.config.max_elapsed_sec
            if self.config.max_elapsed_sec > 0
            else None
        )
        trace: list[dict[str, Any]] = []
        plan = PlanState()
        worker_reports: list[WorkerRunReport] = []
        worker_usage_total = TokenUsage()
        orch_usage_total = TokenUsage()
        orch_turns = 0
        orch_tool_calls = 0
        orch_reasoning_chars = 0
        all_modified: list[str] = []
        pending_clarification: dict[str, Any] | None = None
        verification_status: VerificationStatus = "not_checked"
        verification_error: str | None = None
        final_response = ""
        failure: _TerminalFailure | None = None
        worker_profile = self._build_worker_profile()
        orch_profile = self._build_orchestrator_profile()
        dispatch_policy = None
        dispatch_failure: _TerminalFailure | None = None
        user_answer: str | None = None

        def prompt_user(question: str, options: list[str]) -> str:
            nonlocal user_answer
            assert self.user_prompter is not None
            answer = self.user_prompter(question, options)
            if answer is not None and not isinstance(answer, str):
                raise TypeError("The user prompter must return a string or None.")
            user_answer = answer
            return answer if answer is not None else ""

        def dispatch_worker_callback(packet: dict[str, Any]) -> dict[str, Any]:
            nonlocal worker_usage_total, dispatch_failure
            dispatch_idx = len(worker_reports) + 1
            if dispatch_idx > self.config.max_worker_dispatches:
                return {
                    "status": "failed",
                    "modified_files": [],
                    "diff_summary": "",
                    "error_code": "WORKER_DISPATCH_LIMIT",
                    "error": f"Exceeded max_worker_dispatches ({self.config.max_worker_dispatches}).",
                }
            report = self._run_worker(
                dispatch_index=dispatch_idx,
                orch_binding=orch_binding,
                packet=packet,
                worker_profile=worker_profile,
                deadline=deadline,
                trace=trace,
                **({"dispatch_policy": dispatch_policy} if dispatch_policy is not None else {}),
            )
            worker_reports.append(report)
            if report.rollback_error is not None:
                dispatch_failure = _TerminalFailure("rollback_failed", report.rollback_error)
            elif report.termination_reason == "cancelled":
                dispatch_failure = _cancelled()
            worker_usage_total = worker_usage_total + report.usage
            for rel in report.modified_files:
                if rel not in all_modified:
                    all_modified.append(rel)
            return {
                "status": report.status,
                "modified_files": list(report.modified_files),
                "diff_summary": report.diff_summary,
                "unified_diff": report.unified_diff,
                "diff_truncated": report.diff_truncated,
                "diff_original_chars": report.diff_original_chars,
                "error": report.error,
                "error_code": report.error_code,
                "termination_reason": report.termination_reason,
                "rolled_back": report.rolled_back,
            }

        try:
            if not isinstance(task, str) or not task.strip():
                raise _TerminalFailure("invalid_task", "The task must contain a non-empty request.")
            if self.config.dispatch_policy is not None:
                dispatch_policy = self.config.dispatch_policy.fresh_run()
                if dispatch_policy.workspace_root != self.workspace_root:
                    raise _TerminalFailure("invalid_configuration", "Dispatch policy workspace does not match the run.")
            orch_ctx = ToolContext(
                workspace_root=self.workspace_root,
                protected_paths=self.config.protected_paths,
                allowed_commands=self.config.allowed_commands,
                max_read_lines=max(20, int(self.config.orchestrator_max_read_lines)),
                max_output_chars=max(1024, int(self.config.orchestrator_max_output_chars)),
                hooks=self.hooks,
                plan_store=plan,
                worker_dispatcher=dispatch_worker_callback,
                user_prompter=prompt_user if self.user_prompter is not None else None,
                scratch_dir=self.scratch_dir,
            )
            try:
                orch_binding = create_tool_binding(
                    "orchestrator", context=orch_ctx, profile=orch_profile,
                    include_run_command=self.config.include_run_command,
                    omit_names=("ask_user",) if self.user_prompter is None else (),
                    extra_specs=self.config.extra_orchestrator_tools,
                )
            except ValueError as exc:
                raise _TerminalFailure("invalid_configuration", str(exc)) from exc
            rendered_orch = orch_binding.render_tools()
            exec_tools = {spec.name for spec in orch_binding.specs if spec.effect in {"write", "exec"}}
            exec_tools.add("checkpoint")
            system_prompt = build_orchestrator_system_prompt(
                include_run_command="run_command" in exec_tools,
            )
            if instructions := rendered_orch.get("prompt_instructions"):
                system_prompt += f"\n\nTool format:\n{instructions}"
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": task},
            ]

            self._emit(
                trace, "run_started", orchestrator_model=self.config.orchestrator.model,
                orchestrator_provider=self.config.orchestrator.base_url,
                worker_model=self.config.worker.model,
                orchestrator_tools=[spec.name for spec in orch_binding.specs],
            )
            for turn in range(1, self.config.max_orchestrator_turns + 1):
                _require_time(deadline)
                call_messages = _model_history(
                    self.orchestrator_client, messages, max_chars=self.config.max_history_chars,
                )
                orch_turns = turn
                resp = _request_model(self.orchestrator_client, call_messages, rendered_orch, deadline=deadline)
                orch_usage_total = orch_usage_total + resp.usage
                orch_reasoning_chars += resp.reasoning_chars
                self._emit(
                    trace, "orchestrator_turn", turn=turn, tool_calls=len(resp.tool_calls),
                    content_chars=len(resp.content), reasoning_chars=resp.reasoning_chars,
                    latency_ms=round(resp.latency_ms, 1),
                )
                _require_time(deadline)
                assistant, calls, terminal = _decode_turn(
                    orch_binding, resp, wire_format=self.config.orchestrator.provider_type,
                )
                if terminal is not None:
                    _require_time(deadline)
                    if dispatch_policy is not None:
                        _policy_call(dispatch_policy.check_completion, deadline=deadline)
                    if self.candidate_checker is not None:
                        _require_time(deadline)
                        try:
                            verdict = self.candidate_checker(self.workspace_root)
                        except Exception as exc:
                            verdict = f"Independent checker raised {type(exc).__name__}."
                        _require_time(deadline)
                        if verdict is None:
                            verification_status = "passed"
                        else:
                            verification_status = "failed"
                            verification_error = (
                                verdict if isinstance(verdict, str) and verdict else "The independent checker rejected the candidate."
                            )
                    final_response = terminal
                    break

                messages.append(assistant)
                question_index = next((i for i, call in enumerate(calls) if call.name == "ask_user"), None)
                dispatching = any(call.name == "dispatch_worker" for call in calls)
                malformed_turn = any(call.parse_error for call in calls)
                dispatched = False
                user_answer = None
                clarification_observed = False
                for index, call in enumerate(calls):
                    if dispatch_failure is None:
                        _require_time(deadline)
                    effective_arguments = None
                    if malformed_turn and not call.parse_error:
                        envelope = _defer_action("MALFORMED_TOOL_TURN", "Another proposed call was malformed.")
                    elif question_index is not None and index != question_index:
                        envelope = _defer_action(
                            "CLARIFICATION_NOT_OBSERVED", "Wait for the clarification before proposing other actions."
                        )
                    elif dispatched or (dispatching and call.name in exec_tools):
                        envelope = _defer_action(
                            "DIFF_OBSERVATION_REQUIRED", "Observe the worker diff before dispatching or verifying again."
                        )
                    elif call.name == "ask_user" and self.user_prompter is None and not call.parse_error:
                        pending_clarification, envelope = _pending_question(call.arguments, reason="headless")
                    else:
                        if call.name == "dispatch_worker":
                            dispatched = True
                        envelope, effective_arguments = _invoke_action(orch_binding, call, deadline=deadline)

                    if index == question_index and pending_clarification is None:
                        data = envelope.get("data")
                        ok = envelope.get("ok") is True
                        clarification_observed = bool(
                            ok and isinstance(data, Mapping) and user_answer is not None
                            and user_answer.strip() and data.get("answer") == user_answer
                        )
                        if not clarification_observed:
                            pending_clarification, missing_receipt = _pending_question(
                                effective_arguments if effective_arguments is not None else call.arguments,
                                reason="no_answer" if ok else "tool_failed",
                            )
                            if ok:
                                envelope = missing_receipt

                    orch_tool_calls += 1
                    self._emit_action(
                        trace, "orchestrator_tool", orch_binding, call, envelope,
                        turn=turn, effective_arguments=effective_arguments,
                    )
                    _append_receipt(messages, orch_binding, assistant, index, call, envelope)
                    if dispatch_failure is None:
                        _require_time(deadline)

                if dispatch_failure is not None:
                    raise dispatch_failure
                if pending_clarification is not None:
                    raise _TerminalFailure(
                        "clarification_required", "Waiting for a required user answer.", status="clarification_required",
                    )
                if question_index is not None and not clarification_observed:
                    raise _TerminalFailure("clarification_failed", "The required clarification could not be determined.")
            else:
                _require_time(deadline)
                raise _TerminalFailure(
                    "max_turns", f"Run reached max_orchestrator_turns ({self.config.max_orchestrator_turns}).",
                    status="max_turns",
                )
        except _TerminalFailure as exc:
            failure = exc
            if exc.status == "provider_error":
                self._emit(trace, "orchestrator_provider_error", turn=orch_turns, error=str(exc))
        except KeyboardInterrupt:
            failure = dispatch_failure or _cancelled()

        status = failure.status if failure else "completed"
        termination_reason = failure.reason if failure else "final_response"
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self._emit(
            trace, "run_finished", status=status, termination_reason=termination_reason,
            verification_status=verification_status, orchestrator_turns=orch_turns,
            orchestrator_tool_calls=orch_tool_calls, worker_dispatches=len(worker_reports),
            elapsed_ms=round(elapsed_ms, 1),
        )
        return HybridRunResult(
            status=status,
            final_response=final_response,
            modified_files=tuple(all_modified),
            orchestrator_model=self.config.orchestrator.model,
            orchestrator_provider=self.config.orchestrator.base_url,
            worker_model=self.config.worker.model,
            orchestrator_turns=orch_turns,
            orchestrator_tool_calls=orch_tool_calls,
            orchestrator_reasoning_chars=orch_reasoning_chars,
            orchestrator_usage=orch_usage_total,
            worker_runs=tuple(worker_reports),
            worker_usage=worker_usage_total,
            plan_steps=tuple(dict(s) for s in plan.steps),
            elapsed_ms=elapsed_ms,
            error=str(failure) if failure else None,
            trace=tuple(trace),
            termination_reason=termination_reason,
            error_code=failure.error_code if failure else None,
            verification_status=verification_status,
            verification_error=verification_error,
            pending_clarification=pending_clarification,
        )

    def _run_worker(
        self,
        *,
        dispatch_index: int,
        orch_binding: ToolBinding,
        packet: Mapping[str, Any],
        worker_profile: ToolProfile,
        deadline: float | None,
        trace: list[dict[str, Any]],
        dispatch_policy: DispatchPolicy | None = None,
        accept_candidate: Callable[[bytes], bool] | None = None,
        source_draft: bool = False,
        public_retry_feedback: Callable[[bytes], str | None] | None = None,
    ) -> WorkerRunReport:
        t0 = time.perf_counter()
        raw_targets = packet.get("target_files")
        target_files = tuple(p for p in raw_targets if isinstance(p, str)) if isinstance(raw_targets, (list, tuple)) else ()
        checkpoint_id = f"worker_dispatch_{dispatch_index}"
        target_snapshot: dict[Path, _TargetState] = {}
        owned_targets: dict[Path, _TargetState] = {}
        attempted_targets: set[Path] = set()
        usage_total = TokenUsage()
        turns = 0
        tool_calls = 0
        mutation_errors: dict[str | None, str] = {}
        syntax_errors: dict[str, str] = {}
        successful_writes: set[str] = set()
        final_summary = ""
        failure: _TerminalFailure | None = None
        last_error_code: str | None = None
        consecutive_errors = 0
        max_consec = max(1, int(self.config.max_consecutive_worker_errors))
        delta = WorkerDelta((), "", False, 0)
        accepted_stop: str | None = None
        owned_draft: bytes | None = None
        draft_rejected = False
        retry_turn_count = 0
        clean_retry = public_retry_feedback is not None
        draft_retry: str | None = None
        correction_draft: bytes | None = None
        rejected_drafts: dict[bytes, str] = {}

        def read_target(path: Path) -> _TargetState:
            try:
                return _read_target_state(path)
            except (OSError, RuntimeError, ValueError) as exc:
                raise _TerminalFailure("delta_unavailable", "Could not read the exact worker target.") from exc

        def read_delta(snapshot: Mapping[Path, _TargetState]) -> WorkerDelta:
            try:
                return compute_worker_delta(
                    {path: state.data for path, state in snapshot.items()},
                    self.workspace_root, max_chars=self.config.max_worker_diff_chars,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                raise _TerminalFailure("delta_unavailable", "Could not read the final exact target bytes.") from exc

        def emit_terminal(event: str, **data: Any) -> None:
            try:
                self._emit(trace, event, **data)
            except KeyboardInterrupt:
                if failure is None or failure.reason != "cancelled":
                    raise

        def finish(*, rolled_back: bool = False, rollback_error: str | None = None) -> WorkerRunReport:
            worker_status = failure.status if failure else "done"
            termination_reason = failure.reason if failure else accepted_stop or "final_response"
            worker_error = str(failure) if failure else None
            error_code = failure.error_code if failure else None
            if rollback_error is not None:
                worker_status = "failed"
                termination_reason = "rollback_failed"
                error_code = "ROLLBACK_FAILED"
                worker_error = f"{worker_error} {rollback_error}"
            latency_ms = (time.perf_counter() - t0) * 1000.0
            emit_terminal(
                "worker_finished", dispatch_index=dispatch_index, status=worker_status,
                termination_reason=termination_reason, error_code=error_code, modified_files=list(delta.modified_files),
                rolled_back=rolled_back, diff_chars=len(delta.unified_diff), diff_truncated=delta.truncated,
                diff_original_chars=delta.original_chars, turns=turns, tool_calls=tool_calls,
                latency_ms=round(latency_ms, 1),
            )
            return WorkerRunReport(
                dispatch_index=dispatch_index,
                task=str(packet.get("task", "")),
                target_files=target_files,
                status=worker_status,
                modified_files=delta.modified_files,
                diff_summary=final_summary if failure is None and final_summary else (
                    f"Changed {', '.join(delta.modified_files)}" if delta.modified_files else ""
                ),
                error=worker_error,
                turns=turns,
                tool_calls=tool_calls,
                rolled_back=rolled_back,
                usage=usage_total,
                latency_ms=latency_ms,
                model=self.config.worker.model,
                unified_diff=delta.unified_diff,
                diff_truncated=delta.truncated,
                diff_original_chars=delta.original_chars,
                termination_reason=termination_reason,
                error_code=error_code,
                rollback_error=rollback_error,
            )

        try:
            _require_time(deadline)
            task = packet.get("task")
            if not isinstance(task, str) or not task.strip():
                raise _TerminalFailure("invalid_task", "The worker task must contain a non-empty request.")
            if not isinstance(self.config.max_worker_diff_chars, int) or self.config.max_worker_diff_chars < 0:
                raise _TerminalFailure("invalid_configuration", "Worker diff cap must be a nonnegative integer.")
            if accept_candidate is not None and (len(target_files) != 1 or dispatch_policy is not None):
                raise _TerminalFailure("invalid_configuration", "Early acceptance requires one direct worker target.")
            if clean_retry and (
                not source_draft or not callable(accept_candidate) or not callable(public_retry_feedback)
            ):
                raise _TerminalFailure("invalid_configuration", "Public retry feedback requires a checked source draft.")
            ticket = None
            if dispatch_policy is not None:
                if dispatch_policy.workspace_root != self.workspace_root:
                    raise _TerminalFailure("invalid_configuration", "Dispatch policy workspace does not match the run.")
                ticket = _policy_call(dispatch_policy.check_dispatch, packet, deadline=deadline)
            try:
                worker_binding = orch_binding.spawn_worker_binding(
                    packet, worker_profile=worker_profile, max_read_lines=self.config.worker_max_read_lines,
                )
            except ValueError as exc:
                raise _TerminalFailure("invalid_target", str(exc), error_code=ERR_INVALID_TARGET) from exc
            target_files = worker_binding.context.allowed_paths or ()
            if ticket is not None and tuple(ticket.request.canonical_packet["target_files"]) != target_files:
                raise _TerminalFailure("invalid_target", "The exact worker targets differ from the approved packet.")
            canonical_names: dict[Path, str] = {}
            try:
                for rel_target in target_files:
                    _require_time(deadline)
                    target, canonical, path_err = resolve_workspace_path(
                        rel_target, worker_binding.context, check_allowed=True, allow_root=False, for_mutation=True,
                    )
                    if path_err is not None:
                        raise _TerminalFailure("invalid_target", path_err["error"], error_code=path_err["error_code"])
                    if target is None or canonical != rel_target:
                        raise _TerminalFailure("invalid_target", "A worker target changed identity before snapshot.")
                    target_snapshot[target] = _read_target_state(target)
                    canonical_names[target] = rel_target
            except _TerminalFailure:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                raise _TerminalFailure("snapshot_failed", "Could not snapshot the exact worker targets.") from exc
            _require_time(deadline)
            rendered_worker = worker_binding.render_tools()
            absent_single_target = len(target_snapshot) == 1 and next(iter(target_snapshot.values())).data is None
            if source_draft:
                if not absent_single_target or dispatch_policy is not None or worker_binding.adapter.protocol != "grammar_json":
                    raise _TerminalFailure("invalid_configuration", "Source drafting requires one absent direct target.")
                rendered_worker = {"tools": None}
            messages: list[dict[str, Any]] = [
                {
                    "role": "system",
                    "content": _SOURCE_DRAFT_PROMPT if source_draft else build_worker_system_prompt(
                        protocol=worker_binding.adapter.protocol,
                        protocol_instructions=str(rendered_worker.get("prompt_instructions") or ""),
                        allow_create_without_read=absent_single_target,
                    ),
                },
                {"role": "user", "content": format_worker_task_prompt({**packet, "target_files": target_files})},
            ]
            self._emit(
                trace, "worker_started", dispatch_index=dispatch_index, target_files=list(target_files),
                worker_tools=["write_file"] if source_draft else [spec.name for spec in worker_binding.specs],
                protocol="source_draft" if source_draft else worker_binding.adapter.protocol,
            )
            for turn in range(1, self.config.max_worker_turns + 1):
                _require_time(deadline)
                if draft_retry is None:
                    call_messages = _model_history(
                        self.worker_client, messages, max_chars=self.config.worker_max_history_chars,
                    )
                else:
                    call_messages = _source_draft_retry_history(
                        self.worker_client, messages[:2], draft_retry, correction_draft,
                        max_chars=self.config.worker_max_history_chars,
                    )
                    correction_draft = None
                turns = turn
                retry_temperature: float | None = None
                if source_draft and draft_rejected:
                    retry_turn_count += 1
                    retry_temperature = min(0.65, round(0.25 + 0.15 * (retry_turn_count - 1), 2))
                resp = _request_model(
                    self.worker_client, call_messages, rendered_worker, deadline=deadline, worker=True,
                    temperature=retry_temperature,
                )
                usage_total = usage_total + resp.usage
                self._emit(
                    trace, "worker_turn", dispatch_index=dispatch_index, turn=turn,
                    tool_calls=len(resp.tool_calls), content_chars=len(resp.content),
                    latency_ms=round(resp.latency_ms, 1),
                )
                _require_time(deadline)
                if source_draft:
                    assistant = {"role": "assistant", "content": resp.content}
                    calls = [_decode_source_draft(
                        resp, target_files[0], overwrite=owned_draft is not None, retry_format_errors=clean_retry,
                    )]
                    terminal = None
                else:
                    assistant, calls, terminal = _decode_turn(
                        worker_binding, resp, wire_format=self.config.worker.provider_type,
                    )
                if terminal is not None:
                    _require_time(deadline)
                    if mutation_errors:
                        raise _TerminalFailure(
                            "unresolved_mutation",
                            f"Worker stopped with unresolved mutation errors: {', '.join(sorted(set(mutation_errors.values())))}.",
                        )
                    if syntax_errors:
                        raise _TerminalFailure(
                            "invalid_syntax",
                            "Worker left broken syntax in: " + "; ".join(
                                f"{path} ({error})" for path, error in syntax_errors.items()
                            ),
                        )

                    delta = read_delta(target_snapshot)
                    _require_time(deadline)
                    if not delta.modified_files:
                        raise _TerminalFailure("no_changes", "Worker did not make any net changes to the exact targets.")
                    if set(delta.modified_files) - successful_writes or any(
                        name in delta.modified_files and read_target(target) != owned_targets[target]
                        for target, name in canonical_names.items()
                    ):
                        raise _TerminalFailure("unattributed_changes", "Changed target bytes do not match a successful mutation.")
                    _require_time(deadline)
                    if dispatch_policy is not None:
                        receipt = _policy_call(dispatch_policy.verify_leaf, ticket, delta.modified_files, deadline=deadline)
                        _policy_call(dispatch_policy.record_verified, receipt, deadline=deadline)
                    final_summary = terminal.strip()
                    break

                if not clean_retry:
                    messages.append(assistant)
                malformed_turn = any(call.parse_error for call in calls)
                for index, call in enumerate(calls):
                    _require_time(deadline)
                    mutating = call.name in _MUTATING_WORKER_TOOLS
                    mutation_path = None
                    before_call = None
                    raw_path = call.arguments.get("path") if isinstance(call.arguments, Mapping) else None
                    mutation_key = raw_path if isinstance(raw_path, str) else None

                    def prepare_mutation(arguments: dict[str, Any]) -> None:
                        nonlocal mutation_path, mutation_key, before_call
                        raw = arguments.get("path")
                        mutation_key = raw if isinstance(raw, str) else None
                        if mutation_key is None:
                            return
                        try:
                            resolved, _, _ = resolve_workspace_path(
                                mutation_key, worker_binding.context, for_mutation=True,
                            )
                            if resolved in target_snapshot:
                                mutation_path = resolved
                                mutation_key = canonical_names[resolved]
                                current = read_target(resolved)
                                before_call = current.data
                                if source_draft and before_call != owned_draft:
                                    raise _TerminalFailure("verification_stale", "The draft target changed outside this worker.")
                                if current != owned_targets.get(resolved, target_snapshot[resolved]):
                                    raise _TerminalFailure("unattributed_changes", "The target changed outside this worker.")
                                attempted_targets.add(resolved)
                        except _TerminalFailure:
                            raise
                        except (OSError, RuntimeError, ValueError) as exc:
                            raise _TerminalFailure(
                                "delta_unavailable", "Could not read the exact target before mutation.",
                            ) from exc

                    def record_write(target: Path) -> None:
                        if target == mutation_path:
                            current = read_target(target)
                            if current.data is not None:
                                owned_targets[target] = current

                    effective_arguments = None
                    if malformed_turn and not call.parse_error:
                        envelope = _defer_action("MALFORMED_TOOL_TURN", "Another proposed call was malformed.")
                    else:
                        envelope, effective_arguments = _invoke_action(
                            worker_binding, call, deadline=deadline,
                            before_execute=prepare_mutation if mutating else None,
                            record_write=record_write if mutating and call.name != "delete_file" else None,
                        )
                    if mutation_path is not None and effective_arguments is not None:
                        effective_arguments["path"] = mutation_key
                    after_call = None
                    if mutating and envelope.get("ok"):
                        if mutation_path is None or mutation_key is None:
                            raise _TerminalFailure("unattributed_changes", "Mutation result does not match an exact target.")
                        data = envelope["data"]
                        journal_path = data.get("path")
                        if not isinstance(journal_path, str) or self.workspace_root / journal_path != mutation_path:
                            raise _TerminalFailure("unattributed_changes", "Mutation receipt does not match its exact target.")
                        after_state = read_target(mutation_path)
                        after_call = after_state.data
                        if call.name == "delete_file" and after_call is None:
                            owned_targets[mutation_path] = after_state
                        if after_state != owned_targets.get(mutation_path, target_snapshot[mutation_path]):
                            raise _TerminalFailure("unattributed_changes", "The mutation no longer matches the target.")

                    tool_calls += 1
                    self._emit_action(
                        trace, "worker_tool", worker_binding, call, envelope,
                        dispatch_index=dispatch_index, turn=turn, effective_arguments=effective_arguments,
                    )
                    if not clean_retry:
                        _append_receipt(messages, worker_binding, assistant, index, call, envelope)
                    _require_time(deadline)

                    if envelope.get("ok"):
                        last_error_code = None
                        consecutive_errors = 0
                        if not mutating:
                            continue
                        changed = after_call != before_call
                        if source_draft:
                            owned_draft = after_call
                        if changed:
                            successful_writes.add(mutation_key)
                            mutation_errors.pop(mutation_key, None)
                            if len(target_files) == 1:
                                mutation_errors.pop(None, None)
                        syntax_ok = data.get("syntax_ok")
                        if syntax_ok is False:
                            syntax_errors[mutation_key] = (
                                "syntax error" if clean_retry else data.get("syntax_error") or "syntax error"
                            )
                            if source_draft:
                                draft_rejected = True
                        elif syntax_ok is True or call.name == "delete_file":
                            syntax_errors.pop(mutation_key, None)
                        if clean_retry and after_call is not None:
                            if not changed or after_call in rejected_drafts:
                                draft_retry = "No progress: these source bytes repeat a rejected draft."
                                if after_call in rejected_drafts:
                                    draft_retry += f" {rejected_drafts[after_call]}"
                                self._emit(trace, "worker_draft_no_progress", dispatch_index=dispatch_index, turn=turn)
                                continue
                            if syntax_ok is False:
                                draft_retry = rejected_drafts[after_call] = "The last draft failed syntax validation."
                        if (
                            (source_draft or accept_candidate is not None) and len(calls) == 1 and changed
                            and after_call is not None and after_call != target_snapshot[mutation_path].data
                            and syntax_ok is True and not syntax_errors and not mutation_errors
                        ):
                            if clean_retry and source_draft:
                                static_error = _check_source_draft_static(
                                    mutation_key, after_call, self.workspace_root,
                                )
                                if static_error is not None:
                                    draft_rejected = True
                                    draft_retry = rejected_drafts[after_call] = static_error
                                    continue
                            try:
                                accepted = accept_candidate is None or accept_candidate(after_call)
                            except Exception:
                                if not clean_retry:
                                    raise
                                _require_time(deadline)
                                raise _TerminalFailure("checker_error", "The independent checker could not complete.") from None
                            _require_time(deadline)
                            if accept_candidate is not None:
                                self._emit(trace, "worker_candidate_checked", dispatch_index=dispatch_index,
                                           turn=turn, passed=accepted)
                            if not accepted and source_draft:
                                draft_rejected = True
                                if public_retry_feedback is None:
                                    messages[-1]["content"] += (
                                        "\nThe draft did not pass independent acceptance. Re-evaluate the valid and invalid input "
                                        "paths against the public request and submit a different complete draft."
                                    )
                                else:
                                    if read_target(mutation_path) != after_state:
                                        raise _TerminalFailure("verification_stale", "The graded artifact changed during acceptance.")
                                    _require_time(deadline)
                                    try:
                                        public_note = public_retry_feedback(after_call)
                                        if public_note is not None:
                                            public_note = validate_public_retry_feedback(public_note)
                                    except Exception:
                                        _require_time(deadline)
                                        raise _TerminalFailure(
                                            "retry_feedback_error",
                                            "The public retry feedback callback failed or returned invalid text.",
                                        ) from None
                                    _require_time(deadline)
                                    if read_target(mutation_path) != after_state:
                                        raise _TerminalFailure("verification_stale", "The graded artifact changed during feedback.")
                                    draft_retry = "The last draft did not pass independent acceptance."
                                    if public_note is not None:
                                        draft_retry += f"\nPublic obligation: {public_note}"
                                        correction_draft = after_call
                                    rejected_drafts[after_call] = draft_retry
                            if accepted:
                                if read_target(mutation_path) != after_state:
                                    raise _TerminalFailure("verification_stale", "The graded artifact changed during acceptance.")
                                delta = read_delta(target_snapshot)
                                _require_time(deadline)
                                accepted_stop = "candidate_verified" if accept_candidate is not None else "candidate_written"
                                break
                    else:
                        if clean_retry:
                            draft_retry = (
                                "The last reply was not one complete source code block with no prose."
                                if call.parse_error else "The last draft could not be written."
                            )
                        error_code = str(envelope.get("error_code") or "TOOL_ERROR")
                        if mutating:
                            mutation_errors[mutation_key] = error_code
                        consecutive_errors = consecutive_errors + 1 if error_code == last_error_code else 1
                        last_error_code = error_code
                        if consecutive_errors >= max_consec:
                            self._emit(
                                trace, "worker_repeated_error_abort", dispatch_index=dispatch_index, turn=turn,
                                error_code=error_code, consecutive_errors=consecutive_errors,
                            )
                            raise _TerminalFailure(
                                "repeated_tool_error", error_code=error_code,
                                message=f"Worker aborted early after {consecutive_errors} consecutive {error_code} tool errors.",
                            )
                if accepted_stop is not None:
                    break
            else:
                _require_time(deadline)
                raise _TerminalFailure(
                    "max_turns", f"Worker reached max_worker_turns ({self.config.max_worker_turns}) without finishing.",
                    status="max_turns",
                )
            return finish()
        except _TerminalFailure as exc:
            failure = exc
        except KeyboardInterrupt:
            failure = _cancelled()

        rolled_back = False
        attempted_snapshot = {path: state for path, state in target_snapshot.items() if path in attempted_targets}
        # An interrupt during ordinary failure reporting still forces cleanup, even with checkpointing disabled.
        for _ in range(2):
            try:
                rollback_error = None
                delta = WorkerDelta((), "", False, 0)
                if attempted_snapshot and (
                    failure.reason == "cancelled" or self.config.auto_checkpoint_worker or dispatch_policy is not None
                ):
                    restored, rollback_error = _restore_targets(attempted_snapshot, owned_targets)
                    rolled_back = (restored or rolled_back) and rollback_error is None
                    emit_terminal(
                        "worker_rollback", dispatch_index=dispatch_index, checkpoint_id=checkpoint_id,
                        rolled_back=rolled_back, rollback_failed=rollback_error is not None,
                    )
                if attempted_snapshot and not rolled_back:
                    try:
                        delta = read_delta(attempted_snapshot)
                    except _TerminalFailure:
                        pass
                if failure.status == "provider_error":
                    emit_terminal("worker_provider_error", dispatch_index=dispatch_index, turn=turns, error=str(failure))
                return finish(rolled_back=rolled_back, rollback_error=rollback_error)
            except KeyboardInterrupt:
                failure = _cancelled()
        return finish(rollback_error="Worker rollback was interrupted.")
