"""Opt-in direct local execution for a caller-authorized, single-file task."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path, PureWindowsPath
import time
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

from hivo.providers import DEFAULT_OLLAMA_BASE_URL, MAX_LOCAL_WORKER_CTX, create_client, ollama_worker
from hivo.tools import ToolContext, ToolProfile, create_tool_binding
from hivo.tools.base import resolve_workspace_path

from .runner import HybridAgentRunner, HybridRunConfig, WorkerRunReport, _RunTrace

LocalProtocol = Literal["auto", "source_draft", "native", "grammar_json", "xml_tags"]
CandidateCheck = Callable[[bytes], str | None]
_SOURCE_SUFFIXES = frozenset({".py", ".js", ".mjs", ".cjs", ".ts", ".html", ".css"})


@dataclass(frozen=True)
class LocalTaskResult:
    status: Literal["verified", "unverified", "verification_failed", "failed"]
    target_file: str
    artifact_sha256: str | None
    worker: WorkerRunReport
    elapsed_ms: float
    trace: tuple[dict[str, Any], ...]
    error: str | None = None


def _validate_local_url(base_url: str) -> str:
    if not isinstance(base_url, str) or any(char.isspace() or char == "\\" for char in base_url):
        raise ValueError("The local route requires a literal loopback Ollama URL.")
    url = urlsplit(base_url)
    if (
        url.scheme != "http"
        or url.hostname not in {"127.0.0.1", "::1"}
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("The local route requires a literal loopback Ollama URL.")
    if url.port is None or url.port <= 0:
        raise ValueError("Specify the local Ollama port explicitly.")
    return base_url.rstrip("/")


def _validate_local_model_tag(model: str) -> None:
    if (
        not isinstance(model, str) or not model or any(char.isspace() for char in model)
        or model.casefold().endswith((":cloud", "-cloud"))
    ):
        raise ValueError("Pass an explicit installed, non-cloud Ollama model tag.")


def run_local_task(
    workspace_root: str | Path,
    task: str,
    *,
    target_file: str,
    model: str,
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    protocol: LocalProtocol = "auto",
    num_ctx: int = 4096,
    max_tokens: int = 2048,
    max_turns: int = 6,
    max_elapsed_sec: float = 120.0,
    check: CandidateCheck | None = None,
    public_retry_feedback: Callable[[bytes], str | None] | None = None,
    event_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> LocalTaskResult:
    """Run the v2 worker with no model planner; only `check` can verify an artifact.

    For a new source draft, the trusted feedback callback receives exact bytes
    only after syntax passes and `check` rejects them. Return one printable line
    of at most 320 characters restating a public obligation, or None for generic
    feedback. Invalid feedback stops the run. Never return private checker details.

    `event_callback(event, payload)` observes every runner trace event as it is
    emitted, so callers see `worker_started`, `worker_turn` and the rest while the
    worker is still running. Each payload carries the 1-based `seq` and the
    run-relative `elapsed_ms`. An exception raised by the callback never changes
    the run; it is recorded as an `event_callback_error` trace entry.
    """
    if not task.strip():
        raise ValueError("Task must contain a coding request.")
    _validate_local_model_tag(model)
    if not 512 <= num_ctx <= MAX_LOCAL_WORKER_CTX or not 1 <= max_tokens < num_ctx:
        raise ValueError("Use a supported context size and an output limit below it.")
    if max_turns < 1 or not math.isfinite(max_elapsed_sec) or max_elapsed_sec <= 0:
        raise ValueError("Worker turns and elapsed budget must be positive and finite.")
    if event_callback is not None and not callable(event_callback):
        raise ValueError("The event callback must be callable.")
    endpoint = _validate_local_url(base_url)
    root = Path(workspace_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Workspace must be an existing directory.")
    if Path(target_file).anchor or PureWindowsPath(target_file).anchor:
        raise ValueError("Target must be one workspace-relative file.")
    context = ToolContext(workspace_root=root, allowed_commands=())
    target, relative, error = resolve_workspace_path(target_file, context, for_mutation=True)
    if target is None or relative is None or error is not None:
        raise ValueError(str(error["error"]) if error else "Invalid worker target.")
    if target.exists() and not target.is_file():
        raise ValueError("Target must be a regular file or a path for a new file.")

    before = target.read_bytes() if target.is_file() else None
    source_draft = protocol == "source_draft" or (
        protocol == "auto" and before is None and target.suffix.casefold() in _SOURCE_SUFFIXES
    )
    if source_draft and before is not None:
        raise ValueError("Source drafts are only allowed for a new file.")
    if public_retry_feedback is not None and (
        not source_draft or not callable(check) or not callable(public_retry_feedback)
    ):
        raise ValueError("Public retry feedback requires a callable and an independent checker for a new source draft.")
    endpoint_config = ollama_worker(
        model=model, base_url=endpoint, num_ctx=num_ctx, max_tokens=max_tokens, think=False,
    )
    profile = ToolProfile(
        tool_protocol="grammar_json" if protocol in ("auto", "source_draft") else protocol,
        max_active_tools=3,
        model_id=endpoint_config.model,
    )
    config = HybridRunConfig(
        orchestrator=endpoint_config,
        worker=endpoint_config,
        worker_profile=profile,
        include_run_command=False,
        max_worker_turns=max_turns,
        max_worker_dispatches=1,
        max_elapsed_sec=max_elapsed_sec,
    )
    client = create_client(endpoint_config)
    runner = HybridAgentRunner(
        root, config, orchestrator_client=client, worker_client=client, event_callback=event_callback,
    )
    binding = create_tool_binding("orchestrator", context=context)
    trace: list[dict[str, Any]] = _RunTrace()
    checked: dict[str, str | None] = {}

    def assess(candidate: bytes) -> str | None:
        fingerprint = hashlib.sha256(candidate).hexdigest()
        if fingerprint not in checked:
            if check is None:
                raise ValueError("No independent checker is configured.")
            try:
                verdict = check(candidate)
            except (OSError, TimeoutError, ValueError) as exc:
                if public_retry_feedback is not None:
                    raise
                verdict = f"Independent checker could not complete: {exc}"
            if public_retry_feedback is not None and verdict is not None:
                if not isinstance(verdict, str):
                    raise ValueError("The independent checker returned an invalid verdict.")
                verdict = "The independent checker rejected the draft."
            checked[fingerprint] = verdict
        return checked[fingerprint]

    start = time.monotonic()
    worker = runner._run_worker(
        dispatch_index=1,
        orch_binding=binding,
        packet={"task": task, "target_files": [relative]},
        worker_profile=profile,
        deadline=start + max_elapsed_sec,
        trace=trace,
        accept_candidate=(lambda candidate: assess(candidate) is None) if check is not None else None,
        source_draft=source_draft,
        public_retry_feedback=public_retry_feedback,
    )

    status: Literal["verified", "unverified", "verification_failed", "failed"] = "failed"
    failure = worker.error
    artifact_sha256 = None
    after = target.read_bytes() if target.is_file() else None
    if worker.status != "done":
        failure = failure or f"Worker stopped with status {worker.status}."
    elif after is None or after == before:
        failure = "The worker did not produce a changed artifact."
    else:
        artifact_sha256 = hashlib.sha256(after).hexdigest()
        if check is None:
            status = "unverified"
        else:
            failure = (
                assess(after) if public_retry_feedback is None
                else checked.get(artifact_sha256, "The artifact changed during verification.")
            )
            if target.is_file() and target.read_bytes() == after and failure is None:
                status = "verified"
            else:
                status = "verification_failed"
                failure = failure or "The artifact changed during verification."

    return LocalTaskResult(
        status=status,
        target_file=relative,
        artifact_sha256=artifact_sha256,
        worker=worker,
        elapsed_ms=(time.monotonic() - start) * 1000.0,
        trace=tuple(trace),
        error=failure,
    )
