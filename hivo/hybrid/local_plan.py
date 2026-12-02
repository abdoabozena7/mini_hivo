"""Execute a host-authored, single-model local DAG; only host checks grant acceptance."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from graphlib import TopologicalSorter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
import time
from types import MappingProxyType
from typing import Literal

from hivo.providers import DEFAULT_OLLAMA_BASE_URL, MAX_LOCAL_WORKER_CTX
from hivo.tools.base import atomic_write_bytes

from .dispatch_policy import (
    DispatchApproval,
    DispatchPlan,
    DispatchPolicy,
    DispatchPolicyError,
    DispatchRequest,
    LeafContract,
    VerificationInput,
    VerifiedLeafReceipt,
)
from .local import LocalTaskResult, _SOURCE_SUFFIXES, _validate_local_model_tag, _validate_local_url, run_local_task
from .prompts import validate_public_retry_feedback


class LocalPlanStop(StrEnum):
    COMPLETED = "completed"
    INVALID_CONFIGURATION = "invalid_configuration"
    INVALID_PLAN = "invalid_plan"
    INVALID_FILE_STATE = "invalid_file_state"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_STALE = "approval_stale"
    DEPENDENCY_UNVERIFIED = "dependency_unverified"
    DEPENDENCY_STALE = "dependency_stale"
    REVISION_UNAVAILABLE = "revision_unavailable"
    REVISION_CHANGED = "revision_changed"
    VERIFICATION_STALE = "verification_stale"
    LEAF_CHECK_FAILED = "leaf_check_failed"
    POLICY_BLOCKED = "policy_blocked"
    WORKER_FAILED = "worker_failed"
    MAX_TURNS = "max_turns"
    HISTORY_BUDGET_EXCEEDED = "history_budget_exceeded"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    OUTPUT_CONFLICT = "output_conflict"
    INTEGRATION_FAILED = "integration_failed"


@dataclass(frozen=True)
class LocalPlanResult:
    status: Literal["verified", "failed"]
    stop_reason: LocalPlanStop
    leaf_results: tuple[tuple[str, LocalTaskResult], ...]
    receipts: tuple[VerifiedLeafReceipt, ...]
    rolled_back: tuple[str, ...]
    rollback_conflicts: tuple[str, ...]
    elapsed_ms: float
    error: str | None = None
    failed_leaf: str | None = None


@dataclass(frozen=True)
class _FileSnapshot:
    data: bytes | None
    stamp: tuple[int, ...] = ()


@dataclass(frozen=True)
class _Output:
    path: str
    before: _FileSnapshot
    owned: _FileSnapshot


def _file_id(info: os.stat_result) -> tuple[int, int]:
    if not info.st_ino or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("Cannot establish an unaliased file identity.")
    return info.st_dev, info.st_ino


def _directory_id(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("An output parent must be an unaliased directory.")
    return _file_id(info)


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("An output must be an unaliased regular file.")
    return (*_file_id(info), info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class _Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._identity = _directory_id(root)
        self.created_parents: dict[Path, tuple[int, int]] = {}

    def _target(self, relative: str) -> Path:
        target = self.root / relative
        if (
            self.root.resolve() != self.root
            or _directory_id(self.root) != self._identity
            or target.resolve().relative_to(self.root).as_posix() != relative
        ):
            raise OSError("The exact workspace path changed identity.")
        return target

    def snapshot(self, relative: str) -> _FileSnapshot:
        target = self._target(relative)
        parent = self.root
        try:
            for part in target.relative_to(self.root).parts[:-1]:
                parent = parent / part
                _directory_id(parent)
            expected_id = _stamp(target.lstat())[:2]
        except FileNotFoundError:
            return _FileSnapshot(None)
        with target.open("rb") as stream:
            stamp = _stamp(os.fstat(stream.fileno()))
            if stamp[:2] != expected_id:
                raise OSError("The target changed before reading.")
            data = stream.read()
            if _stamp(os.fstat(stream.fileno())) != stamp:
                raise OSError("The target changed while being read.")
        if _stamp(target.lstat())[:2] != expected_id:
            raise OSError("The target changed while being read.")
        return _FileSnapshot(data, stamp)

    def make_parents(self, relative: str) -> None:
        parts = self._target(relative).relative_to(self.root).parts[:-1]
        parent = self.root
        for part in parts:
            parent = parent / part
            created = False
            try:
                parent.mkdir()
                created = True
            except FileExistsError:
                pass
            identity = _directory_id(parent)
            if created:
                self.created_parents[parent] = identity

    def remove_empty_created_parents(self) -> None:
        for path, identity in reversed(tuple(self.created_parents.items())):
            try:
                self._target(path.relative_to(self.root).as_posix())
                if _directory_id(path) == identity:
                    path.rmdir()
            except (OSError, RuntimeError, ValueError):
                # Another writer may own the replacement or its contents.
                continue


_MAX_PREREQ_FILE_CHARS = 2400
_MAX_PREREQ_SECTION_CHARS = 6000
_PREREQ_SOURCES_HEADER = (
    "\n\nVerified prerequisite files in workspace (READ-ONLY DATA — already loaded/available; "
    "import or call their exact exports/globals/DOM IDs directly and NEVER redefine, shadow, "
    "or copy them into your file):\n"
)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DispatchPolicyError("deadline_exceeded", "The local plan deadline expired.")
    return remaining


def _combine_public_hints(mapped: list[str]) -> str | None:
    if not mapped:
        return None
    if len(mapped) == 1:
        return mapped[0]
    joined = " | ".join(mapped)
    if len(joined) <= 320:
        return joined
    limit = 317
    acc = mapped[0][:limit].rstrip()
    if len(mapped[0]) > limit:
        return f"{acc}..."
    for hint in mapped[1:]:
        remaining = limit - len(acc)
        if remaining < 4:
            break
        snippet = hint[: remaining - 3].rstrip()
        acc = f"{acc} | {snippet}"
        if len(snippet) < len(hint):
            break
    return f"{acc}..."


def _scoped_task(
    task: str,
    leaf: LeafContract,
    leaves: Mapping[str, LeafContract],
    verified_files: Mapping[str, bytes] | None = None,
) -> str:
    def declarations(contract: LeafContract) -> dict:
        return {
            "interfaces": [asdict(interface) for interface in contract.interfaces],
            "invariants": contract.invariants,
        }

    own = json.dumps(declarations(leaf), ensure_ascii=False)
    prompt = f"{task}\n\nDeclared contract for your target:\n{own}"
    if leaf.prerequisites:
        required = json.dumps([declarations(leaves[key]) for key in leaf.prerequisites], ensure_ascii=False)
        prompt += f"\n\nVerified prerequisite interfaces (reference only; do not read or modify):\n{required}"
        if verified_files is not None:
            blocks: list[str] = []
            used_chars = len(_PREREQ_SOURCES_HEADER)
            for dep_id in leaf.prerequisites:
                dep_file = leaves[dep_id].target_files[0]
                source = verified_files[dep_file].decode("utf-8", errors="replace")
                if len(source) > _MAX_PREREQ_FILE_CHARS:
                    continue
                longest_backtick_run = max(
                    (match.end() - match.start() for match in re.finditer(r"`+", source)),
                    default=0,
                )
                fence = "`" * max(3, longest_backtick_run + 1)
                closing = "" if source.endswith("\n") else "\n"
                block = f"File: {dep_file}\n{fence}\n{source}{closing}{fence}"
                added = len(block) + (2 if blocks else 0)
                if used_chars + added > _MAX_PREREQ_SECTION_CHARS:
                    continue
                blocks.append(block)
                used_chars += added
            if blocks:
                prompt += _PREREQ_SOURCES_HEADER + "\n\n".join(blocks)
    return prompt


def _restore(
    workspace: _Workspace, outputs: list[_Output], conflicts: set[str],
) -> tuple[str, ...]:
    restored: list[str] = []
    for output in reversed(outputs):
        try:
            live = workspace.snapshot(output.path)
            if live.data == output.before.data:
                continue
            if live != output.owned:
                conflicts.add(output.path)
                continue
            target = workspace.root / output.path
            if output.before.data is None:
                target.unlink()
            else:
                atomic_write_bytes(target, output.before.data)
            if workspace.snapshot(output.path).data != output.before.data:
                raise OSError("Could not confirm the exact restored bytes.")
            restored.append(output.path)
        except (OSError, RuntimeError, ValueError):
            conflicts.add(output.path)
    workspace.remove_empty_created_parents()
    return tuple(restored)


def _outputs_for_root(workspace: _Workspace, outputs: list[_Output], deadline: float) -> Mapping[str, bytes]:
    files: dict[str, bytes] = {}
    for output in outputs:
        _remaining(deadline)
        current = workspace.snapshot(output.path)
        if current != output.owned or current.data is None:
            raise DispatchPolicyError("output_conflict", f"'{output.path}' no longer matches the plan's output.")
        files[output.path] = current.data
    return MappingProxyType(files)


def _worker_stop(result: LocalTaskResult) -> str:
    if result.worker.status == "budget_exceeded":
        if result.worker.termination_reason == "history_budget_exceeded":
            return "history_budget_exceeded"
        return "deadline_exceeded"
    return "max_turns" if result.worker.status == "max_turns" else "worker_failed"


def run_local_plan(
    workspace_root: str | Path,
    *,
    plan: DispatchPlan,
    tasks: Mapping[str, str],
    checks: Mapping[str, Callable[[VerificationInput], bool]],
    integration_check: Callable[[Mapping[str, bytes]], bool],
    revision: Callable[[], str],
    model: str,
    mode: Literal["auto", "review"] = "auto",
    approval_provider: Callable[[DispatchRequest], DispatchApproval | None] | None = None,
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    num_ctx: int = 4096,
    max_tokens: int = 2048,
    max_turns_per_leaf: int = 4,
    max_elapsed_sec: float = 120,
    retry_rejected_drafts: bool = False,
    public_check_hints: Mapping[str, str] | None = None,
    include_prerequisite_sources: bool = False,
) -> LocalPlanResult:
    """Run one exactly fenced file per leaf, in verified dependency order.

    The host supplies declarations (not code bodies), read-only checks and a
    trusted loopback Ollama daemon with the pinned installed model. This route
    never selects another model or certifies the daemon's installed weights.
    Callbacks run synchronously and must return within the shared deadline.
    Worker candidates are built in an isolated workspace; only their exact
    bytes are installed. Failed runs invalidate all receipts and roll back
    only still-attributable outputs. Opt-in draft retries check new-file bytes
    in staging rather than publishing a rejected draft. With those retries,
    `public_check_hints` opts into focused source-draft recovery and maps
    declared check IDs to public requirements, never private oracle details.
    `include_prerequisite_sources` opts into bounded read-only source handoff
    from verified direct prerequisites.
    A workspace must not have simultaneous writers during replacement/unlink.
    """
    start = time.monotonic()
    workspace = None
    outputs: list[_Output] = []
    conflicts: set[str] = set()
    leaf_results: list[tuple[str, LocalTaskResult]] = []
    receipts: tuple[VerifiedLeafReceipt, ...] = ()
    restored: tuple[str, ...] = ()
    failed_leaf = None
    reason = LocalPlanStop.POLICY_BLOCKED
    error = None
    try:
        try:
            _validate_local_model_tag(model)
            deadline = start + max_elapsed_sec
            if (
                type(num_ctx) is not int or not 512 <= num_ctx <= MAX_LOCAL_WORKER_CTX
                or type(max_tokens) is not int or not 1 <= max_tokens < num_ctx
                or type(max_turns_per_leaf) is not int or max_turns_per_leaf < 1
                or type(max_elapsed_sec) not in (int, float) or not math.isfinite(deadline) or max_elapsed_sec <= 0
                or type(retry_rejected_drafts) is not bool
                or type(include_prerequisite_sources) is not bool
                or not callable(integration_check)
            ):
                raise ValueError
            endpoint = _validate_local_url(base_url)
        except (OverflowError, TypeError, ValueError):
            raise DispatchPolicyError(
                "invalid_configuration", "Supply a local model and loopback endpoint, valid budgets and a root check.",
            ) from None

        policy = DispatchPolicy(
            workspace_root, plan, mode=mode, revision=revision, checks=checks, approval_provider=approval_provider,
        )
        leaves = {leaf.leaf_id: leaf for leaf in plan.leaves}
        task_map = dict(tasks) if isinstance(tasks, Mapping) else {}
        if (
            task_map.keys() != leaves.keys()
            or any(type(text) is not str or not text.strip() for text in task_map.values())
            or any(len(leaf.target_files) != 1 or leaf.allow_delete for leaf in leaves.values())
        ):
            raise DispatchPolicyError("invalid_plan", "Supply one exact task and one writable, non-deletable file per leaf.")
        hints: dict[str, str] = {}
        if public_check_hints is not None:
            declared_checks = {key for leaf in leaves.values() for key in leaf.check_ids}
            if not retry_rejected_drafts or not isinstance(public_check_hints, Mapping):
                raise DispatchPolicyError("invalid_configuration", "Public check hints require staged draft retries.")
            if set(public_check_hints) - declared_checks:
                raise DispatchPolicyError("invalid_configuration", "Public hints must refer to declared leaf checks.")
            try:
                hints = {key: validate_public_retry_feedback(text) for key, text in public_check_hints.items()}
            except ValueError as exc:
                raise DispatchPolicyError("invalid_configuration", str(exc)) from None
        _remaining(deadline)
        workspace = _Workspace(policy.workspace_root)
        order = TopologicalSorter({key: leaf.prerequisites for key, leaf in leaves.items()}).static_order()
        ancestors: dict[str, set[str]] = {}
        pinned_revision = None
        for failed_leaf in order:
            _remaining(deadline)
            leaf = leaves[failed_leaf]
            ancestors[failed_leaf] = set(leaf.prerequisites)
            for dependency in leaf.prerequisites:
                ancestors[failed_leaf].update(ancestors[dependency])
            relative = leaf.target_files[0]
            before = workspace.snapshot(relative)
            verified_files = (
                _outputs_for_root(workspace, outputs, deadline)
                if include_prerequisite_sources and leaf.prerequisites
                else None
            )
            task = _scoped_task(task_map[failed_leaf], leaf, leaves, verified_files)
            packet = {"leaf_id": failed_leaf, "task": task, "target_files": leaf.target_files}
            ticket = policy.check_dispatch(packet, deadline=deadline)
            if pinned_revision is None:
                pinned_revision = ticket.request.revision
            if pinned_revision != ticket.request.revision:
                raise DispatchPolicyError("revision_changed", "The plan revision changed before dispatch.")
            if workspace.snapshot(relative) != before:
                raise DispatchPolicyError("output_conflict", "The leaf target changed before dispatch.")

            with TemporaryDirectory(prefix=".hivo-local-leaf-", dir=workspace.root) as scratch:
                staging = _Workspace(Path(scratch))
                source = staging.root / relative
                if before.data is not None:
                    atomic_write_bytes(source, before.data)
                use_draft_check = retry_rejected_drafts and before.data is None
                rejected_draft = False
                public_rejection: tuple[bytes, str | None] | None = None

                def check_staged(data: bytes) -> str | None:
                    nonlocal rejected_draft, public_rejection
                    if policy.prepare_dispatch(packet, deadline=deadline) != ticket.request:
                        raise DispatchPolicyError("verification_stale", "The leaf preconditions changed during drafting.")
                    files = _outputs_for_root(workspace, outputs, deadline)
                    declared = {leaves[key].target_files[0] for key in ancestors[leaf.leaf_id]}
                    provisional = VerificationInput(
                        leaf, MappingProxyType({**{name: files[name] for name in declared}, relative: data}),
                        (relative,), ticket.request.revision,
                    )
                    failed_ids: list[str] = []
                    for check_id in leaf.check_ids:
                        _remaining(deadline)
                        if checks[check_id](provisional) is not True:
                            failed_ids.append(check_id)
                    _remaining(deadline)
                    if failed_ids:
                        rejected_draft = True
                        mapped = list(dict.fromkeys(hints[cid] for cid in failed_ids if cid in hints and hints[cid]))
                        public_rejection = (data, _combine_public_hints(mapped))
                        return "The leaf's independent check rejected the draft."
                    return None

                def staged_hint(data: bytes) -> str | None:
                    return public_rejection[1] if public_rejection is not None and public_rejection[0] == data else None

                use_focused_recovery = (
                    use_draft_check and public_check_hints is not None and source.suffix.casefold() in _SOURCE_SUFFIXES
                )
                try:
                    result = run_local_task(
                        staging.root, task, target_file=relative, model=model, base_url=endpoint,
                        num_ctx=num_ctx, max_tokens=max_tokens, max_turns=max_turns_per_leaf,
                        max_elapsed_sec=_remaining(deadline),
                        check=check_staged if use_draft_check else None,
                        **({"public_retry_feedback": staged_hint} if use_focused_recovery else {}),
                    )
                except DispatchPolicyError:
                    raise
                except Exception:
                    _remaining(deadline)
                    raise DispatchPolicyError("worker_failed", "The local worker could not finish.") from None
                leaf_results.append((failed_leaf, result))
                _remaining(deadline)
                if use_draft_check and result.status != "verified" and rejected_draft:
                    raise DispatchPolicyError("leaf_check_failed", "No staged draft passed independent leaf acceptance.")
                if result.status != ("verified" if use_draft_check else "unverified"):
                    raise DispatchPolicyError(_worker_stop(result), "The local worker did not produce a candidate.")
                candidate = staging.snapshot(relative)
                if (
                    candidate.data is None or candidate.data == before.data
                    or result.target_file != relative or result.worker.modified_files != (relative,)
                    or hashlib.sha256(candidate.data).hexdigest() != result.artifact_sha256
                ):
                    raise DispatchPolicyError("worker_failed", "The local worker's exact candidate did not match its report.")

                if policy.prepare_dispatch(packet, deadline=deadline) != ticket.request:
                    raise DispatchPolicyError("verification_stale", "The leaf's authorized state changed during generation.")
                workspace.make_parents(relative)
                if workspace.snapshot(relative) != before:
                    raise DispatchPolicyError("output_conflict", "The leaf target changed before installation.")
                _remaining(deadline)
                target = workspace.root / relative
                try:
                    if before.data is None:
                        # Atomically refuse to replace a newly created, external file.
                        try:
                            os.link(source, target)
                        except FileExistsError:
                            raise DispatchPolicyError("output_conflict", "The new leaf target already exists.") from None
                        source.unlink()
                    else:
                        source.replace(target)
                    owned = workspace.snapshot(relative)
                    if owned.data != candidate.data or owned.stamp[:2] != candidate.stamp[:2]:
                        raise DispatchPolicyError("output_conflict", "The installed output could not be attributed.")
                except (DispatchPolicyError, OSError, RuntimeError, ValueError):
                    conflicts.add(relative)
                    raise
                outputs.append(_Output(relative, before, owned))

            receipt = policy.verify_leaf(ticket, (relative,), deadline=deadline)
            if workspace.snapshot(relative) != owned:
                raise DispatchPolicyError("output_conflict", "The leaf output changed during its host check.")
            policy.record_verified(receipt, deadline=deadline)

        failed_leaf = None
        policy.check_completion(deadline=deadline)
        files = _outputs_for_root(workspace, outputs, deadline)
        _remaining(deadline)
        try:
            passed = integration_check(files)
        except Exception:
            _remaining(deadline)
            raise DispatchPolicyError("integration_failed", "The independent root check raised an exception.") from None
        _remaining(deadline)
        if passed is not True:
            raise DispatchPolicyError("integration_failed", "The independent root check did not pass.")
        receipts = policy.check_completion(deadline=deadline)
        _outputs_for_root(workspace, outputs, deadline)
        _remaining(deadline)
        reason = LocalPlanStop.COMPLETED
    except DispatchPolicyError as exc:
        try:
            reason = LocalPlanStop(exc.code)
        except ValueError:
            reason = LocalPlanStop.POLICY_BLOCKED
        error = str(exc)
    except (OSError, RuntimeError, ValueError):
        reason = LocalPlanStop.INVALID_FILE_STATE
        error = "Could not safely read, stage, or install a declared output."
    finally:
        if reason is not LocalPlanStop.COMPLETED and workspace is not None:
            restored = _restore(workspace, outputs, conflicts)

    return LocalPlanResult(
        status="verified" if reason is LocalPlanStop.COMPLETED else "failed",
        stop_reason=reason,
        leaf_results=tuple(leaf_results),
        receipts=receipts if reason is LocalPlanStop.COMPLETED else (),
        rolled_back=restored,
        rollback_conflicts=tuple(sorted(conflicts)),
        elapsed_ms=(time.monotonic() - start) * 1000.0,
        error=error,
        failed_leaf=failed_leaf,
    )
