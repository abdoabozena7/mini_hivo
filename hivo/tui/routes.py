"""Translate v2 provider and engine outcomes into terminal route results."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import difflib
import inspect
import os
from pathlib import Path
from threading import Event
from typing import Any, Literal
from uuid import uuid4

from hivo.app_core.sessions import ChatTurnPair, build_readonly_chat_messages
from hivo.hybrid import HybridAgentRunner, HybridRunConfig, run_local_swarm
from hivo.hybrid.local import CandidateCheck, run_local_task
from hivo.providers import (
    EndpointConfig, ModelClient, ProviderError, ProviderStreamInterruptedError, create_client, ollama_worker,
)

from .config import (
    TuiConfig, cloud_endpoint, cloud_key_present, normalize_target_file, resolve_target_path, state_path,
)
from .safety import redact_data

RouteStatus = Literal["completed", "failed", "cancelled", "blocked"]
EventCallback = Callable[[str, dict[str, Any]], None]
TextCallback = Callable[[str], None]
UserPrompter = Callable[[str, Sequence[str]], str | None]
_MISSING_TARGET = "Set a target file first: /mode single_file <relative/path.py> or pass --target-file."
_TARGET_QUESTION = "Which workspace-relative file should single_file mode create or edit?"
_HYBRID_SETUP = "Choose --cloud-provider and set its API key, or pass --local-orchestrator."
_HYBRID_NEEDS_INPUT = "Hybrid run needs additional input or setup."
_SNAPSHOT_SKIP_DIRS = {
    ".git", ".env", ".ssh", ".aws", "node_modules", ".venv", "venv",
    "__pycache__", "target", "dist", "output", ".mypy_cache", ".pytest_cache",
}
_SNAPSHOT_MAX_FILE_BYTES = 256 * 1024
_SNAPSHOT_MAX_FILES = 250


@dataclass
class RouteResult:
    status: RouteStatus
    summary: str
    response_text: str = ""
    changed_files: list[str] = field(default_factory=list)
    unified_diff: str = ""
    streamed_chunks: int = 0
    progress_events: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


_TERMINAL_TRACE_EVENTS = frozenset({"worker_finished", "run_finished"})


@dataclass
class _Run:
    turn_id: str
    cancel: Event
    event_callback: EventCallback | None
    on_text_delta: TextCallback | None
    prior_messages: Sequence[dict[str, str]] = ()
    user_prompter: UserPrompter | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    deltas: list[str] = field(default_factory=list)
    _interrupt_delivered: bool = field(default=False, init=False)

    def emit(self, event: str | Mapping[str, Any], data: Mapping[str, Any] | None = None) -> None:
        entry = redact_data(dict(event) if isinstance(event, Mapping) else {**(data or {}), "event": event})
        name = str(entry.pop("event", "progress"))
        self.events.append({"event": name, **entry})
        try:
            if self.event_callback is not None:
                self.event_callback(name, entry)
        finally:
            # Interrupt once before terminal notifications; never discard an already-completed run.
            if self.cancel.is_set() and not self._interrupt_delivered and name not in _TERMINAL_TRACE_EVENTS:
                self._interrupt_delivered = True
                raise KeyboardInterrupt

    def collect_trace(self, result: Any) -> None:
        if not self.events:
            for event in getattr(result, "trace", ()):
                self.emit(event)

    def text(self, delta: str) -> None:
        if not delta or self.cancel.is_set():
            return
        self.deltas.append(delta)
        if self.on_text_delta is not None:
            self.on_text_delta(delta)


class Route:
    def __init__(self, config: TuiConfig) -> None:
        self.config = config

    def run(
        self, prompt: str, *, turn_id: str | None = None, cancel_event: Event | None = None,
        event_callback: EventCallback | None = None, on_text_delta: TextCallback | None = None,
        prior_messages: Sequence[dict[str, str]] = (), user_prompter: UserPrompter | None = None,
    ) -> RouteResult:
        run = _Run(
            turn_id or uuid4().hex, cancel_event if cancel_event is not None else Event(),
            event_callback, on_text_delta, prior_messages if self.config.mode == "chat" else (),
            user_prompter=user_prompter,
        )
        try:
            if run.cancel.is_set():
                result = RouteResult("cancelled", "Cancelled.")
            elif not prompt.strip():
                result = RouteResult("blocked", "Enter a non-empty prompt.")
            elif self.config.workspace_root.resolve() != self.config.workspace_root:
                result = RouteResult("blocked", "Workspace no longer resolves to its configured path.")
            elif not self.config.workspace_root.is_dir():
                result = RouteResult("blocked", "Workspace must be an existing directory.")
            else:
                result = self._execute(prompt, run)
        except KeyboardInterrupt:
            run.cancel.set()
            result = RouteResult("cancelled", "Cancelled.", "".join(run.deltas))
        except ProviderStreamInterruptedError as exc:
            partial = exc.partial_text or "".join(run.deltas)
            if run.cancel.is_set():
                result = RouteResult("cancelled", "Cancelled.", partial)
            else:
                result = RouteResult("failed", "Model stream did not complete.", partial, error=str(exc))
        except ValueError as exc:
            result = RouteResult("blocked", str(exc), error=str(exc))
        except (OSError, ProviderError) as exc:
            result = RouteResult("failed", "Route could not complete.", "".join(run.deltas), error=str(exc))
        result.streamed_chunks = len(run.deltas)
        result.progress_events = run.events
        return result

    def _execute(self, prompt: str, run: _Run) -> RouteResult:
        raise NotImplementedError


def _supported_kwargs(func: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    variadic = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values())
    return {
        name: value for name, value in kwargs.items() if variadic or (
            name in parameters and parameters[name].kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
            )
        )
    }


def _file_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _diff(path: str, before: bytes | None, after: bytes | None) -> str:
    if before == after:
        return ""
    encoded = path.encode("utf-8", errors="backslashreplace")
    left = b"/dev/null" if before is None else b"a/" + encoded
    right = b"/dev/null" if after is None else b"b/" + encoded
    lines = difflib.diff_bytes(
        difflib.unified_diff, (before or b"").splitlines(keepends=True), (after or b"").splitlines(keepends=True),
        fromfile=left, tofile=right,
    )
    formatted = b"".join(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n" for line in lines)
    return (formatted or b"--- " + left + b"\n+++ " + right + b"\n").decode("utf-8", errors="backslashreplace")


def _completed_pairs(messages: Sequence[Mapping[str, Any]]) -> list[ChatTurnPair]:
    """Pair each user message with the assistant reply that directly follows it; every other role is dropped."""
    turns = [
        (message["role"], message["content"]) for message in messages
        if message.get("role") in {"user", "assistant"} and isinstance(message.get("content"), str)
    ]
    return [
        ChatTurnPair(prompt, response) for (role, prompt), (reply_role, response) in zip(turns, turns[1:])
        if role == "user" and reply_role == "assistant"
    ]


class ChatRoute(Route):
    def __init__(
        self, config: TuiConfig, *, client_factory: Callable[[EndpointConfig], ModelClient] | None = None,
    ) -> None:
        super().__init__(config)
        self.client_factory = client_factory

    def _execute(self, prompt: str, run: _Run) -> RouteResult:
        endpoint = ollama_worker(model=self.config.model, base_url=self.config.base_url, think=False)
        client = (self.client_factory or create_client)(endpoint)
        messages = build_readonly_chat_messages(_completed_pairs(run.prior_messages), prompt)
        response = client.chat_stream(messages, on_text_delta=run.text, cancel_event=run.cancel)
        if run.cancel.is_set():
            return RouteResult("cancelled", "Cancelled.", "".join(run.deltas))
        return RouteResult("completed", "Response received.", response.content)


class SingleFileRoute(Route):
    def __init__(self, config: TuiConfig, *, check: CandidateCheck | None = None) -> None:
        super().__init__(config)
        self.check = check

    def _execute(self, prompt: str, run: _Run) -> RouteResult:
        root = self.config.workspace_root
        name = self.config.target_file
        if name is None and run.user_prompter is not None:
            answer = run.user_prompter(_TARGET_QUESTION, ())
            answer = answer.strip() if isinstance(answer, str) else ""
            name = normalize_target_file(root, answer) if answer else None
        if name is None:
            return RouteResult("blocked", _MISSING_TARGET)
        before = _file_bytes(resolve_target_path(root, name))
        result = run_local_task(
            root, prompt, target_file=name, model=self.config.model, base_url=self.config.base_url,
            check=self.check, **_supported_kwargs(run_local_task, event_callback=run.emit, cancel_event=run.cancel),
        )
        run.collect_trace(result)
        after = _file_bytes(resolve_target_path(root, name))
        diff = _diff(name, before, after)
        changes = [name] if before != after else []
        if result.status == "cancelled" or getattr(getattr(result, "worker", None), "termination_reason", "") == "cancelled":
            return RouteResult("cancelled", "Cancelled.", changed_files=changes, unified_diff=diff)
        if result.status in {"verified", "unverified"} and result.artifact_sha256:
            summary = "Verified" if result.status == "verified" else "Candidate written (syntax-checked; unverified)"
            return RouteResult("completed", summary, changed_files=changes, unified_diff=diff)
        return RouteResult(
            "failed", "Single-file task did not produce an accepted candidate.",
            changed_files=changes, unified_diff=diff, error=result.error,
        )


def _needs_input_summary(pending: Any) -> str:
    """Quote the unanswered clarification exactly, so a headless caller knows what the agent asked."""
    question = pending.get("question") if isinstance(pending, Mapping) else None
    if not isinstance(question, str) or not question.strip():
        return _HYBRID_NEEDS_INPUT
    options = pending.get("options")
    labels = [option for option in options if isinstance(option, str)] if isinstance(options, (list, tuple)) else []
    return f"Hybrid run needs your answer: {question.strip()}" + (f" Options: {' | '.join(labels)}" if labels else "")


class HybridRoute(Route):
    def _execute(self, prompt: str, run: _Run) -> RouteResult:
        config = self.config
        worker = ollama_worker(model=config.model, base_url=config.base_url, think=False)
        if config.local_orchestrator:
            orchestrator = worker
        elif config.cloud_provider is not None:
            orchestrator = cloud_endpoint(config.cloud_provider)
            if not cloud_key_present(orchestrator):
                return RouteResult("blocked", f"Missing {orchestrator.api_key_env}. {_HYBRID_SETUP}")
        else:
            return RouteResult("blocked", _HYBRID_SETUP)

        # Without a prompter the engine omits ask_user, so a headless run never waits for an answer.
        prompter = {"user_prompter": run.user_prompter} if run.user_prompter is not None else {}
        runner = HybridAgentRunner(
            config.workspace_root,
            HybridRunConfig(orchestrator=orchestrator, worker=worker, include_run_command=False),
            event_callback=run.emit, scratch_dir=state_path(config.state_dir, "scratch", run.turn_id), **prompter,
        )
        result = runner.run(prompt, **_supported_kwargs(runner.run, cancel_event=run.cancel))
        run.collect_trace(result)
        verification = getattr(result, "verification_status", "not_checked")
        status: RouteStatus
        if result.status == "completed" and verification != "failed":
            status = "completed"
            summary = "Verified" if verification == "passed" else "Hybrid run finished (not independently verified)."
        elif result.status == "cancelled":
            status, summary = "cancelled", "Cancelled."
        elif result.status in {"blocked", "clarification_required"}:
            status, summary = "blocked", _needs_input_summary(getattr(result, "pending_clarification", None))
        else:
            status, summary = "failed", "Hybrid run did not complete successfully."
        diffs = [worker_report.unified_diff for worker_report in result.worker_runs if worker_report.unified_diff]
        return RouteResult(
            status, summary, result.final_response, list(result.modified_files), "\n".join(diffs),
            error=getattr(result, "verification_error", None) or result.error,
        )


def _snapshot_workspace(root: Path, cancel: Event) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for directory, dirs, files in os.walk(root):
        parent = Path(directory)
        dirs[:] = [
            name for name in dirs if name.casefold() not in _SNAPSHOT_SKIP_DIRS
            and (parent / name).resolve() == parent / name and not (parent / name).is_symlink()
        ]
        for name in files:
            if cancel.is_set():
                raise KeyboardInterrupt
            if len(snapshot) >= _SNAPSHOT_MAX_FILES:
                return snapshot
            item = parent / name
            try:
                if item.is_symlink() or not item.is_file() or item.stat().st_size > _SNAPSHOT_MAX_FILE_BYTES:
                    continue
                relative = item.relative_to(root).as_posix()
                target = resolve_target_path(root, relative)
                if target == item:
                    content = _file_bytes(target)
                    if content is not None:
                        snapshot[relative] = content
            except (OSError, ValueError):
                continue  # Skip unreadable files, secrets, or paths outside the workspace.
    return snapshot


class SwarmRoute(Route):
    def _execute(self, prompt: str, run: _Run) -> RouteResult:
        config = self.config
        before = _snapshot_workspace(config.workspace_root, run.cancel)
        result = run_local_swarm(
            config.workspace_root, prompt, model=config.model, base_url=config.base_url,
            **_supported_kwargs(run_local_swarm, event_callback=run.emit, cancel_event=run.cancel),
        )
        run.collect_trace(result)
        installed = getattr(result, "installed_files", None)
        if installed is None:
            installed = getattr(result, "artifact_sha256", {})
        changes, diffs = [], []
        for raw in dict.fromkeys(installed):
            path = resolve_target_path(config.workspace_root, raw)
            name = path.relative_to(config.workspace_root).as_posix()
            after = _file_bytes(path)
            if before.get(name) != after:
                changes.append(name)
                diffs.append(_diff(name, before.get(name), after))
        if result.status == "verified":
            return RouteResult("completed", "Swarm verified.", changed_files=changes, unified_diff="".join(diffs))
        if result.status == "cancelled" or getattr(result, "stop_reason", "") == "cancelled":
            return RouteResult("cancelled", "Cancelled.", changed_files=changes, unified_diff="".join(diffs))
        return RouteResult(
            "failed", "Swarm did not verify an installation.", changed_files=changes, unified_diff="".join(diffs),
            error=result.error,
        )


def build_route(config: TuiConfig) -> Route:
    route = {
        "chat": ChatRoute, "single_file": SingleFileRoute, "hybrid": HybridRoute, "swarm": SwarmRoute,
    }[config.mode]
    return route(config)
