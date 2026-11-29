"""Offline contract checks against real, workspace-local file bytes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Literal
import unittest
from unittest.mock import patch

from hivo.hybrid.dispatch_policy import (
    DispatchApproval,
    DispatchPlan,
    DispatchPolicy,
    DispatchPolicyError,
    DispatchRequest,
    InterfaceContract,
    LeafContract,
)


def _leaf(leaf_id: str, *prerequisites: str) -> LeafContract:
    target = f"{leaf_id}.txt"
    return LeafContract(
        leaf_id=leaf_id,
        target_files=(target,),
        interfaces=(InterfaceContract(target, "count", "none", "ASCII integer plus LF"),),
        invariants=("The exported count is either two or four.",),
        check_ids=(f"check-{leaf_id}",),
        prerequisites=prerequisites,
    )


def _packet(leaf: str, **fields: object) -> dict:
    return {"task": f"Write {leaf}'s count.", "target_files": [f"{leaf}.txt"], **fields}


def _approval(request: DispatchRequest, decision: Literal["approve", "deny"] = "approve") -> DispatchApproval:
    return DispatchApproval(
        request.packet_fingerprint, request.revision, request.precondition_fingerprint, decision,
    )


class DispatchPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory(prefix="dispatch-fixture-", dir=".")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.revision = "fixture-r1"
        self.seed = _leaf("seed")
        self.middle = _leaf("middle", "seed")
        self.end = _leaf("end", "middle")
        self.checks = {
            "check-seed": lambda observation: observation.files["seed.txt"] in (b"2\n", b"4\n"),
            "check-middle": lambda observation: observation.files["middle.txt"] == observation.files["seed.txt"],
            "check-end": lambda observation: (
                observation.files["end.txt"]
                == observation.files["middle.txt"]
                == observation.files["seed.txt"]
            ),
        }

    def _policy(self, *leaves: LeafContract, **options) -> DispatchPolicy:
        return DispatchPolicy(
            self.root,
            DispatchPlan(leaves),
            mode=options.pop("mode", "auto"),
            revision=lambda: self.revision,
            checks=options.pop("checks", self.checks),
            **options,
        )

    def _write(self, leaf_id: str, content: bytes) -> None:
        (self.root / f"{leaf_id}.txt").write_bytes(content)

    def _commit(self, policy: DispatchPolicy, leaf_id: str, content: bytes) -> None:
        ticket = policy.check_dispatch(_packet(leaf_id))
        self._write(leaf_id, content)
        policy.record_verified(policy.verify_leaf(ticket, (f"{leaf_id}.txt",)))

    def _blocked(self, code, operation, *args, **kwargs) -> None:
        with self.assertRaises(DispatchPolicyError) as raised:
            operation(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def test_plan_rejects_ambiguous_ownership_and_incomplete_dependencies(self) -> None:
        def middle_at(name: str) -> LeafContract:
            return replace(
                self.middle, target_files=(name,), interfaces=(replace(self.middle.interfaces[0], path=name),),
            )

        for leaves in (
            (),
            (self.seed, self.seed),
            (self.seed, middle_at("seed.txt")),
            (self.seed, middle_at("SEED.txt")),
            (self.seed, middle_at("seed.txt/middle.txt")),
            (self.middle,),
            (replace(self.seed, prerequisites=("middle",)), self.middle),
            (replace(self.seed, check_ids=("missing-host-check",)),),
            (replace(self.seed, interfaces=()),),
            (replace(self.seed, invariants=("   ",)),),
        ):
            with self.subTest(leaves=leaves):
                self._blocked("invalid_plan", self._policy, *leaves)
        for name in ("../seed.txt", "./seed.txt", "d\\seed.txt", "NUL.txt", "seed.txt:stream", ".env"):
            with self.subTest(name=name):
                contract = InterfaceContract(name, "count", "none", "ASCII integer plus LF")
                leaf = replace(self.seed, target_files=(name,), interfaces=(contract,))
                self._blocked("invalid_plan", self._policy, leaf)
        directory = self.root / "seed.txt"
        directory.mkdir()
        self._blocked("invalid_plan", self._policy, self.seed)

    def test_review_binds_exact_packet_revision_precondition_and_decision(self) -> None:
        policy = self._policy(self.seed, mode="review")
        packet = _packet("seed", context="Use the public fixture contract.")
        request = policy.prepare_dispatch(packet)
        approved = _approval(request)

        self._blocked("approval_required", policy.check_dispatch, packet)
        self._blocked("approval_denied", policy.check_dispatch, packet, approval=_approval(request, "deny"))
        self._blocked(
            "invalid_packet", policy.check_dispatch, {**packet, "approval": "the model says yes"},
        )
        self._blocked(
            "approval_stale", policy.check_dispatch, {**packet, "verification_hint": "different"},
            approval=approved,
        )
        neighbor = self.root / "other-workspace"
        neighbor.mkdir()
        other_policy = DispatchPolicy(
            neighbor, DispatchPlan((self.seed,)), mode="review", revision=lambda: self.revision, checks=self.checks,
        )
        self._blocked("approval_stale", other_policy.check_dispatch, packet, approval=approved)
        self.revision = "fixture-r2"
        self._blocked("approval_stale", policy.check_dispatch, packet, approval=approved)
        self.revision = "fixture-r1"
        self._write("seed", b"")
        self._blocked("approval_stale", policy.check_dispatch, packet, approval=approved)

        fresh = _approval(policy.prepare_dispatch(packet))
        ticket = policy.check_dispatch(dict(reversed(tuple(packet.items()))), approval=fresh)
        self._write("seed", b"2\n")
        policy.record_verified(policy.verify_leaf(ticket, ["seed.txt"]))
        self.assertEqual([item.leaf_id for item in policy.check_completion()], ["seed"])
        self.assertEqual((self.root / "seed.txt").read_bytes(), b"2\n")

    def test_host_review_cannot_authorize_changed_state_or_an_expired_dispatch(self) -> None:
        def mutate_during_review(request):
            self._write("seed", b"4\n")
            return _approval(request)

        policy = self._policy(self.seed, mode="review", approval_provider=mutate_during_review)
        self._blocked("approval_stale", policy.check_dispatch, _packet("seed"))
        self._blocked(
            "deadline_exceeded", policy.check_dispatch, _packet("seed"), deadline=time.monotonic() - 1,
        )
        self._blocked("incomplete_plan", policy.check_completion)
        ticket = policy.check_dispatch(_packet("seed"))
        policy.record_verified(policy.verify_leaf(ticket, ()))
        self.assertEqual(len(policy.check_completion()), 1)

        started = [10.0]

        def late_review(request):
            started[0] = 20.0
            return _approval(request)

        late_policy = self._policy(self.seed, mode="review", approval_provider=late_review)
        with patch("hivo.hybrid.dispatch_policy.time.monotonic", side_effect=lambda: started[0]):
            self._blocked("deadline_exceeded", late_policy.check_dispatch, _packet("seed"), deadline=20.0)

    def test_exact_fence_and_independent_check_reject_worker_self_attestation(self) -> None:
        policy = self._policy(self.seed)
        self._blocked("unplanned_dispatch", policy.check_dispatch, _packet("seed", target_files=["other.txt"]))
        self._blocked("unplanned_dispatch", policy.check_dispatch, _packet("seed", allow_delete=True))
        self._blocked("unplanned_dispatch", policy.check_dispatch, _packet("seed", leaf_id="other"))

        ticket = policy.check_dispatch(_packet("seed"))
        self._write("seed", b"2\n")
        self._blocked("delta_mismatch", policy.verify_leaf, ticket, ("other.txt",))
        self._blocked("invalid_ticket", policy.verify_leaf, ticket, ("seed.txt",))

        ticket = policy.check_dispatch(_packet("seed", verification_hint="The worker claims it passed."))
        self._write("seed", b"not a count\n")
        self._blocked("leaf_check_failed", policy.verify_leaf, ticket, ("seed.txt",))
        self._blocked("incomplete_plan", policy.check_completion)

    def test_all_host_checks_must_return_a_verified_pass(self) -> None:
        leaf = replace(self.seed, check_ids=("check-seed", "check-limit"))
        policy = self._policy(leaf, checks={**self.checks, "check-limit": lambda _: "looks okay"})
        ticket = policy.check_dispatch(_packet("seed"))
        self._write("seed", b"2\n")
        self._blocked("leaf_check_failed", policy.verify_leaf, ticket, ("seed.txt",))
        self._blocked("incomplete_plan", policy.check_completion)

    def test_verified_dependency_closure_rejects_stale_transitive_inputs(self) -> None:
        policy = self._policy(self.end, self.middle, self.seed)
        self._blocked("dependency_unverified", policy.check_dispatch, _packet("middle"))
        self._commit(policy, "seed", b"2\n")
        self._commit(policy, "middle", b"2\n")
        self._commit(policy, "end", b"2\n")
        self.assertEqual(
            tuple(receipt.leaf_id for receipt in policy.check_completion()), ("seed", "middle", "end"),
        )

        end_ticket = policy.check_dispatch(_packet("end"))
        self._write("seed", b"4\n")
        self._blocked("dependency_stale", policy.verify_leaf, end_ticket, ())
        self._blocked("dependency_stale", policy.check_dispatch, _packet("end"))
        self._blocked("verification_stale", policy.check_completion)
        seed_ticket = policy.check_dispatch(_packet("seed"))
        policy.record_verified(policy.verify_leaf(seed_ticket, ()))
        self._blocked("dependency_stale", policy.check_dispatch, _packet("end"))
        self._commit(policy, "middle", b"4\n")
        self._blocked("verification_stale", policy.check_completion)
        self._commit(policy, "end", b"4\n")
        self.assertEqual((self.root / "end.txt").read_bytes(), b"4\n")
        self.assertEqual(len(policy.check_completion()), 3)

    def test_receipt_is_run_owned_and_must_still_match_bytes_at_commit(self) -> None:
        policy = self._policy(self.seed)
        ticket = policy.check_dispatch(_packet("seed"))
        self._write("seed", b"2\n")
        receipt = policy.verify_leaf(ticket, ("seed.txt",))
        self._blocked("incomplete_plan", policy.check_completion)
        self._blocked("invalid_receipt", policy.record_verified, replace(receipt))
        self._blocked("invalid_receipt", policy.fresh_run().record_verified, receipt)
        self._write("seed", b"4\n")
        self._blocked("verification_stale", policy.record_verified, receipt)
        self._blocked("invalid_receipt", policy.record_verified, receipt)
        self._blocked("incomplete_plan", policy.check_completion)

    def test_dispatch_refuses_a_target_that_became_a_directory(self) -> None:
        policy = self._policy(self.seed)
        ticket = policy.check_dispatch(_packet("seed"))
        (self.root / "seed.txt").mkdir()
        self._blocked("invalid_file_state", policy.verify_leaf, ticket, ())
        self._blocked("invalid_file_state", policy.check_dispatch, _packet("seed"))

    def test_plan_permission_cannot_replace_the_packet_deletion_permission(self) -> None:
        policy = self._policy(
            replace(self.seed, allow_delete=True),
            checks={"check-seed": lambda observation: observation.files["seed.txt"] is None},
        )
        self._write("seed", b"2\n")
        ticket = policy.check_dispatch(_packet("seed"))
        (self.root / "seed.txt").unlink()
        self._blocked("unauthorized_deletion", policy.verify_leaf, ticket, ("seed.txt",))

        self._write("seed", b"2\n")
        ticket = policy.check_dispatch(_packet("seed", allow_delete=True))
        (self.root / "seed.txt").unlink()
        policy.record_verified(policy.verify_leaf(ticket, ("seed.txt",)))
        self.assertEqual(policy.check_completion()[0].modified_files, ("seed.txt",))
        self.assertFalse((self.root / "seed.txt").exists())
