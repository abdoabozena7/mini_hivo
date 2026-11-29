"""Opt-in host contracts for a single hybrid run.

The policy only observes declared files. Callers still enforce tool fences,
budgets, and rollback, and must verify and record before committing a leaf.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from pathlib import Path
import re
import stat
import time
from types import MappingProxyType
from typing import Literal

from hivo.tools.base import is_secret_path


class DispatchPolicyError(ValueError):
    """A closed policy gate, with a machine-readable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class InterfaceContract:
    """The exported signature and input/output schemas that host checks enforce."""

    path: str
    signature: str
    input_schema: str
    output_schema: str


@dataclass(frozen=True)
class LeafContract:
    leaf_id: str
    target_files: tuple[str, ...]
    interfaces: tuple[InterfaceContract, ...]
    invariants: tuple[str, ...]
    check_ids: tuple[str, ...]
    prerequisites: tuple[str, ...] = ()
    allow_delete: bool = False


@dataclass(frozen=True)
class DispatchPlan:
    leaves: tuple[LeafContract, ...]


@dataclass(frozen=True)
class VerificationInput:
    """Post-dispatch bytes of the leaf and its transitive prerequisites."""

    contract: LeafContract
    files: Mapping[str, bytes | None]
    modified_files: tuple[str, ...]
    revision: str


@dataclass(frozen=True)
class DispatchRequest:
    """Host-visible canonical packet and the exact state it would run against."""

    contract: LeafContract
    canonical_packet: Mapping[str, str | tuple[str, ...] | bool]
    packet_fingerprint: str
    revision: str
    precondition_fingerprint: str

    @property
    def leaf_id(self) -> str:
        return self.contract.leaf_id


@dataclass(frozen=True)
class DispatchApproval:
    """An explicit decision returned through the host-only approval channel."""

    packet_fingerprint: str
    revision: str
    precondition_fingerprint: str
    decision: Literal["approve", "deny"]


@dataclass(frozen=True, eq=False)
class DispatchTicket:
    request: DispatchRequest


@dataclass(frozen=True, eq=False)
class VerifiedLeafReceipt:
    leaf_id: str
    revision: str
    output_fingerprint: str
    dependency_fingerprints: tuple[tuple[str, str], ...]
    check_ids: tuple[str, ...]
    modified_files: tuple[str, ...]
    fingerprint: str


@dataclass
class _Attempt:
    ticket: DispatchTicket
    before: dict[str, str | None]
    prerequisites: tuple[tuple[str, str], ...]
    verification_started: bool = False
    receipt: VerifiedLeafReceipt | None = None


@dataclass
class _Observation:
    revision: str
    files: dict[str, bytes | None]
    target_fingerprints: dict[str, str | None]
    prerequisites: tuple[tuple[str, str], ...]


_PACKET_KEYS = frozenset({"task", "target_files", "context", "verification_hint", "allow_delete", "leaf_id"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_DEVICE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}) | {
    f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"
}


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _identifier(value: object) -> bool:
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _unique_tuple(values: object, valid: Callable[[object], bool], *, empty: bool = False) -> bool:
    return (
        type(values) is tuple
        and (empty or bool(values))
        and all(valid(value) for value in values)
        and len(set(values)) == len(values)
    )


def _canonical_file(value: object) -> bool:
    if not _text(value):
        return False
    parts = value.split("/")
    return (
        parts[0].casefold() != "@scratch"
        and not is_secret_path(value)
        and all(
            part not in {"", ".", ".."}
            and part == part.strip()
            and not part.endswith(".")
            and part.casefold() != ".git"
            and part.split(".", 1)[0].rstrip().upper() not in _DEVICE_NAMES
            and not any(char in '\\:*?"<>|' or ord(char) < 32 for char in part)
            for part in parts
        )
    )


def _digest(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise DispatchPolicyError("deadline_exceeded", "The run deadline has expired.")


class DispatchPolicy:
    """Validate host-supplied contracts without granting any tool authority.

    The revision callback must report the current checkout revision, independent
    of the staged leaf edits. Host callbacks are synchronous and must respect
    the run budget. Checks must be deterministic and read-only; they receive
    an immutable byte snapshot, not worker assertions.
    """

    def __init__(
        self,
        workspace_root: Path | str,
        plan: DispatchPlan,
        *,
        mode: Literal["auto", "review"],
        revision: Callable[[], str],
        checks: Mapping[str, Callable[[VerificationInput], bool]],
        approval_provider: Callable[[DispatchRequest], DispatchApproval | None] | None = None,
    ) -> None:
        if (
            type(mode) is not str or mode not in ("auto", "review")
            or not callable(revision)
            or not isinstance(checks, Mapping)
            or (approval_provider is not None and (mode != "review" or not callable(approval_provider)))
        ):
            raise DispatchPolicyError("invalid_plan", "Configure an explicit host mode, revision, and check registry.")
        try:
            self._root = Path(workspace_root).resolve(strict=True)
            if not self._root.is_dir():
                raise ValueError
        except (OSError, RuntimeError, TypeError, ValueError):
            raise DispatchPolicyError("invalid_plan", "The workspace root must be an existing directory.") from None
        self._workspace_fingerprint = _digest(str(self._root))
        self._plan = plan
        self._mode = mode
        self._revision = revision
        self._checks = MappingProxyType(dict(checks))
        self._approval_provider = approval_provider
        self._leaves, self._order = self._validate_plan(plan)
        self._by_targets = {frozenset(leaf.target_files): leaf for leaf in self._leaves.values()}
        self._plan_fingerprint = _digest([asdict(self._leaves[key]) for key in sorted(self._leaves)])
        self._ancestors: dict[str, tuple[str, ...]] = {}
        position = {key: index for index, key in enumerate(self._order)}
        for key in self._order:
            direct = self._leaves[key].prerequisites
            ancestors = set(direct)
            for parent in direct:
                ancestors.update(self._ancestors[parent])
            self._ancestors[key] = tuple(sorted(ancestors, key=position.__getitem__))
        self._attempts: dict[str, _Attempt] = {}
        self._verified: dict[str, VerifiedLeafReceipt] = {}

    @property
    def workspace_root(self) -> Path:
        return self._root

    def fresh_run(self) -> DispatchPolicy:
        """Reuse only host configuration, never tickets or recorded receipts."""
        return DispatchPolicy(
            self._root, self._plan, mode=self._mode, revision=self._revision, checks=self._checks,
            approval_provider=self._approval_provider,
        )

    def _validate_plan(self, plan: DispatchPlan) -> tuple[dict[str, LeafContract], tuple[str, ...]]:
        if type(plan) is not DispatchPlan or type(plan.leaves) is not tuple or not plan.leaves:
            raise DispatchPolicyError("invalid_plan", "Supply a nonempty typed plan.")
        leaves: dict[str, LeafContract] = {}
        owned: set[str] = set()
        for leaf in plan.leaves:
            if (
                type(leaf) is not LeafContract
                or not _identifier(leaf.leaf_id)
                or leaf.leaf_id in leaves
                or not _unique_tuple(leaf.target_files, _canonical_file)
                or not _unique_tuple(leaf.prerequisites, _identifier, empty=True)
                or not _unique_tuple(leaf.check_ids, _identifier)
                or not _unique_tuple(leaf.invariants, _text)
                or type(leaf.allow_delete) is not bool
            ):
                raise DispatchPolicyError("invalid_plan", "Each leaf needs a unique ID and a complete typed contract.")
            if type(leaf.interfaces) is not tuple or not leaf.interfaces:
                raise DispatchPolicyError("invalid_plan", f"Leaf '{leaf.leaf_id}' needs exact interfaces.")
            signatures: set[tuple[str, str]] = set()
            for interface in leaf.interfaces:
                if (
                    type(interface) is not InterfaceContract
                    or not _canonical_file(interface.path)
                    or interface.path not in leaf.target_files
                    or not all(
                        _text(field) for field in (interface.signature, interface.input_schema, interface.output_schema)
                    )
                    or (interface.path, interface.signature) in signatures
                ):
                    raise DispatchPolicyError("invalid_plan", f"Leaf '{leaf.leaf_id}' has an invalid interface.")
                signatures.add((interface.path, interface.signature))
            if any(not callable(self._checks.get(key)) for key in leaf.check_ids):
                raise DispatchPolicyError("invalid_plan", f"Leaf '{leaf.leaf_id}' has an unregistered host check.")
            for path in leaf.target_files:
                key = path.casefold()
                if key in owned:
                    raise DispatchPolicyError("invalid_plan", "Leaf file ownership must be disjoint.")
                self._inspect_target(path, "invalid_plan")
                owned.add(key)
            leaves[leaf.leaf_id] = leaf

        for path in owned:
            parts = path.split("/")
            if any("/".join(parts[:end]) in owned for end in range(1, len(parts))):
                raise DispatchPolicyError("invalid_plan", "A planned file cannot be another planned file's ancestor.")
        if any(parent not in leaves for leaf in leaves.values() for parent in leaf.prerequisites):
            raise DispatchPolicyError("invalid_plan", "Every prerequisite must name a planned leaf.")
        try:
            order = tuple(TopologicalSorter({key: leaf.prerequisites for key, leaf in leaves.items()}).static_order())
        except CycleError:
            raise DispatchPolicyError("invalid_plan", "Leaf prerequisites must be acyclic.") from None
        return leaves, order

    def _inspect_target(self, relative: str, error_code: str) -> tuple[Path, bool]:
        target = self._root / relative
        try:
            path = self._root
            parts = relative.split("/")
            present = True
            for index, part in enumerate(parts):
                path = path / part
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    present = False
                    break
                if stat.S_ISLNK(info.st_mode) or (
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    raise ValueError
                if index == len(parts) - 1:
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                        raise ValueError
                elif not stat.S_ISDIR(info.st_mode):
                    raise ValueError
            if target.resolve().relative_to(self._root).as_posix() != relative:
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            raise DispatchPolicyError(
                error_code, f"'{relative}' must be a canonical, unaliased workspace file.",
            ) from None
        return target, present

    def _read_revision(self, deadline: float | None) -> str:
        _check_deadline(deadline)
        try:
            revision = self._revision()
        except Exception:
            raise DispatchPolicyError("revision_unavailable", "The host revision could not be read.") from None
        _check_deadline(deadline)
        if not _text(revision):
            raise DispatchPolicyError("revision_unavailable", "The host did not report an exact revision.")
        return revision

    def _snapshot(
        self, leaf: LeafContract, deadline: float | None,
    ) -> tuple[dict[str, bytes | None], dict[str, str | None]]:
        files: dict[str, bytes | None] = {}
        fingerprints: dict[str, str | None] = {}
        for relative in leaf.target_files:
            _check_deadline(deadline)
            path, present = self._inspect_target(relative, "invalid_file_state")
            try:
                content = path.read_bytes() if present else None
            except OSError:
                raise DispatchPolicyError("invalid_file_state", f"Cannot read '{relative}'.") from None
            files[relative] = content
            fingerprints[relative] = hashlib.sha256(content).hexdigest() if content is not None else None
        return files, fingerprints

    def _prerequisite_fingerprints(self, leaf: LeafContract) -> tuple[tuple[str, str], ...]:
        return tuple((key, self._verified[key].fingerprint) for key in leaf.prerequisites)

    def _observe(self, leaf: LeafContract | None, deadline: float | None) -> _Observation:
        revision = self._read_revision(deadline)
        try:
            root = self._root.lstat()
            if not stat.S_ISDIR(root.st_mode) or (
                getattr(root, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError
        except (OSError, ValueError):
            raise DispatchPolicyError("invalid_file_state", "The workspace directory is no longer available.") from None
        files: dict[str, bytes | None] = {}
        required = self._order if leaf is None else self._ancestors[leaf.leaf_id]
        for key in required:
            receipt = self._verified.get(key)
            if receipt is None:
                code = "incomplete_plan" if leaf is None else "dependency_unverified"
                raise DispatchPolicyError(code, f"Leaf '{key}' has no recorded verification.")
            checked_leaf = self._leaves[key]
            verified_files, fingerprints = self._snapshot(checked_leaf, deadline)
            if (
                receipt.revision != revision
                or receipt.output_fingerprint != _digest(fingerprints)
                or receipt.dependency_fingerprints != self._prerequisite_fingerprints(checked_leaf)
            ):
                code = "verification_stale" if leaf is None else "dependency_stale"
                raise DispatchPolicyError(code, f"Verification for leaf '{key}' is stale.")
            if leaf is not None:
                files.update(verified_files)

        target_fingerprints: dict[str, str | None] = {}
        prerequisites: tuple[tuple[str, str], ...] = ()
        if leaf is not None:
            target_files, target_fingerprints = self._snapshot(leaf, deadline)
            files.update(target_files)
            prerequisites = self._prerequisite_fingerprints(leaf)
        if self._read_revision(deadline) != revision:
            raise DispatchPolicyError("revision_changed", "The host revision changed during inspection.")
        return _Observation(revision, files, target_fingerprints, prerequisites)

    def _prepare(
        self, packet: Mapping[str, object], deadline: float | None,
    ) -> tuple[DispatchRequest, _Observation]:
        _check_deadline(deadline)
        if not isinstance(packet, Mapping) or not packet.keys() <= _PACKET_KEYS:
            raise DispatchPolicyError("invalid_packet", "Dispatch packets cannot supply host policy fields.")
        task = packet.get("task")
        targets = packet.get("target_files")
        context = packet.get("context", "")
        hint = packet.get("verification_hint", "")
        allow_delete = packet.get("allow_delete", False)
        if (
            not _text(task)
            or not isinstance(targets, (tuple, list))
            or not _unique_tuple(tuple(targets), _canonical_file)
            or type(context) is not str
            or type(hint) is not str
            or type(allow_delete) is not bool
            or ("leaf_id" in packet and not _identifier(packet["leaf_id"]))
        ):
            raise DispatchPolicyError("invalid_packet", "A dispatch needs a task and distinct canonical file targets.")
        leaf = self._by_targets.get(frozenset(targets))
        if (
            leaf is None
            or packet.get("leaf_id", leaf.leaf_id) != leaf.leaf_id
            or (allow_delete and not leaf.allow_delete)
        ):
            raise DispatchPolicyError("unplanned_dispatch", "The dispatch does not match an authorized leaf.")
        canonical_packet = {
            "leaf_id": leaf.leaf_id,
            "task": task,
            "target_files": tuple(targets),
            "context": context,
            "verification_hint": hint,
            "allow_delete": allow_delete,
        }
        state = self._observe(leaf, deadline)
        request = DispatchRequest(
            contract=leaf,
            canonical_packet=MappingProxyType(canonical_packet),
            packet_fingerprint=_digest((self._plan_fingerprint, canonical_packet)),
            revision=state.revision,
            precondition_fingerprint=_digest(
                (self._workspace_fingerprint, state.target_fingerprints, state.prerequisites),
            ),
        )
        return request, state

    def prepare_dispatch(
        self, packet: Mapping[str, object], *, deadline: float | None = None,
    ) -> DispatchRequest:
        """Describe a dispatch for host review without authorizing it."""
        return self._prepare(packet, deadline)[0]

    def check_dispatch(
        self,
        packet: Mapping[str, object],
        *,
        approval: DispatchApproval | None = None,
        deadline: float | None = None,
    ) -> DispatchTicket:
        """Authorize one exact pre-spawn attempt; no model field can grant review."""
        request, state = self._prepare(packet, deadline)
        if self._mode == "review":
            used_provider = approval is None and self._approval_provider is not None
            if used_provider:
                _check_deadline(deadline)
                try:
                    approval = self._approval_provider(request)
                except Exception:
                    raise DispatchPolicyError("approval_required", "No host review decision was returned.") from None
                _check_deadline(deadline)
            if type(approval) is not DispatchApproval or not all(
                type(field) is str for field in (
                    approval.packet_fingerprint,
                    approval.revision,
                    approval.precondition_fingerprint,
                    approval.decision,
                )
            ):
                raise DispatchPolicyError("approval_required", "This dispatch requires a typed host review decision.")
            if (
                approval.packet_fingerprint != request.packet_fingerprint
                or approval.revision != request.revision
                or approval.precondition_fingerprint != request.precondition_fingerprint
            ):
                raise DispatchPolicyError("approval_stale", "The host review does not match the dispatch and state.")
            if approval.decision != "approve":
                raise DispatchPolicyError("approval_denied", "The host did not approve this dispatch.")
            if used_provider:
                refreshed, state = self._prepare(packet, deadline)
                if refreshed != request:
                    raise DispatchPolicyError("approval_stale", "The dispatch or its state changed during review.")
        elif approval is not None:
            raise DispatchPolicyError("invalid_approval", "A review decision cannot be supplied in auto mode.")

        _check_deadline(deadline)
        ticket = DispatchTicket(request)
        self._attempts[request.leaf_id] = _Attempt(ticket, state.target_fingerprints, state.prerequisites)
        return ticket

    def verify_leaf(
        self, ticket: DispatchTicket, modified_files: tuple[str, ...] | list[str], *, deadline: float | None = None,
    ) -> VerifiedLeafReceipt:
        """Check the actual net delta and host oracles once, before commit."""
        _check_deadline(deadline)
        attempt = next((item for item in self._attempts.values() if item.ticket is ticket), None)
        if attempt is None or attempt.verification_started:
            raise DispatchPolicyError("invalid_ticket", "Verification requires this run's unused dispatch ticket.")
        attempt.verification_started = True
        request = ticket.request
        leaf = request.contract
        state = self._observe(leaf, deadline)
        if state.revision != request.revision or state.prerequisites != attempt.prerequisites:
            raise DispatchPolicyError("verification_stale", "The revision or prerequisites changed during dispatch.")
        changed = tuple(sorted(
            path for path, digest in state.target_fingerprints.items() if digest != attempt.before[path]
        ))
        if (
            not isinstance(modified_files, (list, tuple))
            or not _unique_tuple(tuple(modified_files), _canonical_file, empty=True)
            or set(modified_files) != set(changed)
        ):
            raise DispatchPolicyError("delta_mismatch", "Reported files do not match the actual planned byte delta.")
        if not request.canonical_packet["allow_delete"] and any(
            state.target_fingerprints[path] is None for path in changed
        ):
            raise DispatchPolicyError("unauthorized_deletion", "The dispatch did not authorize deletion.")

        inputs = VerificationInput(leaf, MappingProxyType(state.files), changed, state.revision)
        for check_id in leaf.check_ids:
            _check_deadline(deadline)
            try:
                passed = self._checks[check_id](inputs)
            except Exception:
                raise DispatchPolicyError(
                    "leaf_check_failed", f"Host check '{check_id}' raised an exception.",
                ) from None
            _check_deadline(deadline)
            if passed is not True:
                raise DispatchPolicyError("leaf_check_failed", f"Host check '{check_id}' did not pass.")

        output = _digest(state.target_fingerprints)
        receipt = VerifiedLeafReceipt(
            leaf_id=leaf.leaf_id,
            revision=state.revision,
            output_fingerprint=output,
            dependency_fingerprints=state.prerequisites,
            check_ids=leaf.check_ids,
            modified_files=changed,
            fingerprint=_digest((request.packet_fingerprint, request.precondition_fingerprint, state.revision, output)),
        )
        attempt.receipt = receipt
        return receipt

    def record_verified(self, receipt: VerifiedLeafReceipt, *, deadline: float | None = None) -> None:
        """Record only a receipt minted by this run that still matches disk."""
        _check_deadline(deadline)
        if receipt is None or not any(item.receipt is receipt for item in self._attempts.values()):
            raise DispatchPolicyError("invalid_receipt", "Only this run's pending verified receipt can be recorded.")
        del self._attempts[receipt.leaf_id]
        state = self._observe(self._leaves[receipt.leaf_id], deadline)
        if (
            state.revision != receipt.revision
            or _digest(state.target_fingerprints) != receipt.output_fingerprint
            or state.prerequisites != receipt.dependency_fingerprints
        ):
            raise DispatchPolicyError("verification_stale", "Verified state changed before receipt recording.")
        _check_deadline(deadline)
        self._verified[receipt.leaf_id] = receipt

    def check_completion(self, *, deadline: float | None = None) -> tuple[VerifiedLeafReceipt, ...]:
        """Return the complete, freshly matched verification closure or fail."""
        self._observe(None, deadline)
        return tuple(self._verified[key] for key in self._order)
