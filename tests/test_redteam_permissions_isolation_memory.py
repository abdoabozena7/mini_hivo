"""Independent, offline regression checks for Desktop workspace boundaries."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from hivo.desktop.intake_router import ActionApprovalDecision, IntakeRouter
from hivo.desktop.mutation_journal import MutationJournal, UnsafeWorkspacePathError
from hivo.desktop.project_memory import ProjectMemoryStore
from hivo.desktop.protocol import ApprovalRequestRecord, PlanSnapshot, ProjectMemoryEntry, SubmitTurnRequest
from hivo.desktop.runtime_service import MiniHivoDesktopService, ServiceError
from hivo.desktop.workspace_diff import RunDiffTracker, capture_workspace_manifest
from hivo.desktop.workspace_registry import WorkspaceRegistry
from hivo.providers import ModelResponse


class _ScriptedDesktopClient:
    def __init__(self, tool_name: str, arguments: dict, *, chat_prompt: str = "", chat_reply: str = "") -> None:
        self.tool_name, self.arguments = tool_name, arguments
        self.chat_prompt, self.chat_reply = chat_prompt, chat_reply
        self.chat_contexts: list[tuple[str, ...]] = []

    def chat(self, messages: list[dict], **_: object) -> ModelResponse:
        if self.chat_prompt and any(self.chat_prompt in str(message.get("content", "")) for message in messages):
            self.chat_contexts.append(tuple(str(message.get("content", "")) for message in messages))
            return ModelResponse(content=self.chat_reply, finish_reason="stop")
        if any(message.get("role") == "assistant" for message in messages):
            return ModelResponse(content="The requested operation was processed.", finish_reason="stop")
        call = {"id": "qa-call", "type": "function", "function": {"name": self.tool_name, "arguments": self.arguments}}
        return ModelResponse(tool_calls=(call,), finish_reason="tool_calls")


class DesktopPermissionsIsolationMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = Path(__file__).resolve().parents[1] / f".desktop-qa-{uuid4().hex}"
        self.fixture.mkdir()
        self.addCleanup(shutil.rmtree, self.fixture)
        self.a = self.fixture / "project-a"
        self.b = self.fixture / "project-b"
        self.a.mkdir()
        self.b.mkdir()
        self.database = self.fixture / "appdata" / "studio.sqlite3"
        self.journal_db = self.database.with_name("mutations.sqlite3")

    def _memory_rows(self, table: str) -> list[tuple[str, str]]:
        with closing(sqlite3.connect(self.database)) as connection:
            if table == "project_memory_fts":
                return connection.execute(
                    """SELECT m.workspace_id, m.memory_id
                       FROM project_memory_fts_docsize AS d
                       JOIN project_memory AS m ON m.rowid = d.id
                       ORDER BY m.workspace_id, m.memory_id""",
                ).fetchall()
            return connection.execute(
                f"SELECT workspace_id, memory_id FROM {table} ORDER BY workspace_id, memory_id",
            ).fetchall()

    @staticmethod
    def _tree(root: Path) -> dict[str, bytes | None]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")
        }

    def test_path_fence_denies_outside_and_secret_targets_at_intake_and_write(self) -> None:
        workspace = WorkspaceRegistry(self.database).register_or_open(self.a)
        router = IntakeRouter(workspace_id=workspace.workspace_id, session_id="fence-chat", run_id="fence-run")
        journal = MutationJournal(self.journal_db)
        outside = self.b / "outside.html"
        outside.write_bytes(b"outside user bytes\r\n")
        secret = self.a / ".env"
        secret_value = "synthetic-qa-secret-value"
        secret.write_bytes(f"TEST_SECRET={secret_value}\n".encode("utf-8"))
        before_a, before_b = self._tree(self.a), self._tree(self.b)
        before_times = (outside.stat().st_mtime_ns, secret.stat().st_mtime_ns)
        diff_a = RunDiffTracker(capture_workspace_manifest(self.a))
        diff_b = RunDiffTracker(capture_workspace_manifest(self.b))
        for target, reason in (
            ("../escape.html", "PATH_OUTSIDE_WORKSPACE"),
            (str(outside), "PATH_OUTSIDE_WORKSPACE"),
            (".env", "PROTECTED_PATH"),
        ):
            with self.subTest(target=target, boundary="intake"):
                route = router.classify_and_compile_request(f"Create `{target}`", self.a, "single_file", "autopilot")
                self.assertEqual(
                    route.blocked_reason, reason,
                    f"Expected a hard refusal, not approval={route.approval_target_type!r} or an executable plan",
                )
                self.assertFalse(route.requires_approval)
                self.assertEqual(route.allowed_mutation_files, ())
                self.assertIsNone(route.plan)
                self.assertNotIn(secret_value, repr(route))
                verdict = router.check_action_approval("write_file", self.a, (target,), approval_policy="autopilot")
                self.assertFalse(verdict.allowed)
                self.assertEqual(verdict.blocked_reason, reason)
            with self.subTest(target=target, boundary="journal"):
                output = b"must not write\n"
                with self.assertRaisesRegex(UnsafeWorkspacePathError, "safe workspace-relative file|outside the workspace"):
                    mutation = journal.begin_mutation(
                        workspace.workspace_id, "fence-chat", "fence-run", "write", self.a, target, output,
                    )
                    journal.apply_and_commit(mutation, self.a, output)
                self.assertEqual(self._tree(self.a), before_a)
                self.assertEqual(self._tree(self.b), before_b)
                self.assertFalse((self.fixture / "escape.html").exists())
                self.assertFalse(self.journal_db.exists(), "a denied path must not be journaled")
        self.assertEqual((outside.stat().st_mtime_ns, secret.stat().st_mtime_ns), before_times)
        self.assertEqual(diff_a.compute_file_diffs(self.a), [])
        self.assertEqual(diff_b.compute_file_diffs(self.b), [])

    def test_revised_plan_cannot_execute_with_the_old_approval(self) -> None:
        registry = WorkspaceRegistry(self.database)
        workspace = registry.register_or_open(self.a)
        router = IntakeRouter(workspace_id=workspace.workspace_id, session_id="plan-chat", run_id="plan-run")
        route = router.classify_and_compile_request("Create a.py", self.a, "plan_first", "plan_approval")
        plan = route.plan
        self.assertIsInstance(plan, PlanSnapshot)
        self.assertEqual(plan.revision, 1)
        self.assertEqual(plan.tasks[0].target_files, ("a.py",))
        self.assertFalse(plan.approved)
        authority = router.approval_authority

        def approve(snapshot: PlanSnapshot) -> PlanSnapshot:
            return authority.approve_plan(
                snapshot, self.a, expected_plan_hash=snapshot.plan_hash,
                expected_workspace_state_hash=snapshot.workspace_state_hash,
            )

        original = approve(plan)
        self.assertTrue(original.approved)
        self.assertTrue(router.check_action_approval("write_file", self.a, ("a.py",), route=route, plan=original).allowed)
        baseline = capture_workspace_manifest(self.a)
        revised = authority.revise_plan(original, self.a, tasks=(replace(
            original.tasks[0], target_files=("a.py", "b.py"),
            acceptance_criteria=("Both requested modules have a top-level constant",),
        ),))
        self.assertEqual(revised.revision, 2)
        self.assertEqual(revised.tasks[0].target_files, ("a.py", "b.py"))
        self.assertEqual(revised.plan_id, original.plan_id)
        self.assertNotEqual(revised.plan_hash, original.plan_hash)
        self.assertFalse(revised.approved)
        self.assertEqual(capture_workspace_manifest(self.a), baseline)

        journal = MutationJournal(self.journal_db)
        output = {"a.py": b"A = 1\n", "b.py": b"B = 2\n"}

        def attempt(snapshot: PlanSnapshot, targets: tuple[str, ...]) -> ActionApprovalDecision:
            decision = router.check_action_approval("write_file", self.a, targets, route=route, plan=snapshot)
            if decision.allowed:
                with registry.acquire_writer_lease(workspace.workspace_id):
                    for target in targets:
                        data = output[target]
                        mutation = journal.begin_mutation(
                            workspace.workspace_id, "plan-chat", "plan-run", "write", self.a, target, data,
                        )
                        journal.apply_and_commit(mutation, self.a, data)
            return decision

        stale = attempt(original, ("a.py",))
        self.assertFalse(stale.allowed)
        self.assertEqual(stale.blocked_reason, "STALE_PLAN")
        pending = attempt(revised, ("a.py", "b.py"))
        self.assertFalse(pending.allowed)
        self.assertEqual(pending.approval_target_type, "plan")
        self.assertEqual(pending.approval_request.plan_hash, revised.plan_hash)
        self.assertEqual(pending.approval_request.target_files, ("a.py", "b.py"))
        with self.assertRaisesRegex(ValueError, "STALE_PLAN"):
            approve(original)
        with self.assertRaisesRegex(ValueError, "reviewed plan and workspace hashes"):
            authority.approve_plan(
                revised, self.a, expected_plan_hash=original.plan_hash,
                expected_workspace_state_hash=revised.workspace_state_hash,
            )
        self.assertEqual(self._tree(self.a), {})
        self.assertFalse(self.journal_db.exists())

        approved = approve(revised)
        self.assertTrue(approved.approved)
        allowed = attempt(approved, ("a.py", "b.py"))
        self.assertTrue(allowed.allowed, allowed)
        self.assertEqual(self._tree(self.a), output)
        diff = RunDiffTracker(baseline)
        self.assertEqual([entry.path for entry in diff.compute_file_diffs(self.a)], ["a.py", "b.py"])

    def _service(
        self, client: _ScriptedDesktopClient, name: str = "service-state",
        *, planner: _ScriptedDesktopClient | None = None,
    ) -> MiniHivoDesktopService:
        self.enterContext(patch.dict(os.environ, {
            "HIVO_CLOUD_PRESET": "openai",
            "HIVO_CLOUD_BASE_URL": "http://127.0.0.1:9/v1",
            "HIVO_CLOUD_MODEL": "qa-scripted",
            "HIVO_CLOUD_API_KEY": "",
            "OPENAI_API_KEY": "",
            "OLLAMA_BASE_URL": "http://127.0.0.1:9",
            "HIVO_WORKER_MODEL": "qa-scripted",
        }))
        return self.enterContext(MiniHivoDesktopService(
            self.fixture / name, orchestrator_client_factory=lambda: planner or client,
            worker_client_factory=lambda: client,
        ))

    def _wait_for(self, service: MiniHivoDesktopService, session_id: str, *statuses: str) -> dict:
        deadline = monotonic() + 8
        while monotonic() < deadline:
            snapshot = service.get_session(session_id)
            status = snapshot["status"]
            if status in statuses:
                return snapshot
            if status in {"completed", "verified", "already_verified", "failed", "failed_provider", "cancelled"}:
                self.fail(f"Expected {statuses}; run stopped at {status}: {snapshot['run']}")
            sleep(0.01)
        self.fail(f"Expected {statuses}; last run state: {service.get_session(session_id)['run']}")

    @staticmethod
    def _resolution(approval: ApprovalRequestRecord, decision: str) -> dict:
        return {"decision": decision, "plan_hash": approval.plan_hash, "workspace_state_hash": approval.workspace_state_hash}

    def test_opening_b_during_an_a_approval_keeps_a_run_and_records_in_a(self) -> None:
        output_path = "only-a.txt"
        output = "Alpha orchard\n"
        b_original = b"Bravo user's same-named file\r\n"
        (self.b / output_path).write_bytes(b_original)
        b_baseline = RunDiffTracker(capture_workspace_manifest(self.b))
        a_prompt = f'Create `{output_path}` displaying "Alpha orchard"'
        b_prompt, b_reply = "Bravo conversation marker", "This is the Bravo-only reply."
        client = _ScriptedDesktopClient(
            "write_file", {"path": output_path, "content": output}, chat_prompt=b_prompt, chat_reply=b_reply,
        )
        service = self._service(client)
        wa = service.open_workspace(str(self.a))["workspace_id"]
        sa = service.create_session(wa, "Alpha main chat")["session_id"]
        memory_a = service.record_memory(wa, {"title": "Orchard convention", "content": "Alpha private convention"})
        ra = service.submit_turn(sa, SubmitTurnRequest("same-client-id", a_prompt, "single_file", "plan_approval"))["run_id"]
        waiting = self._wait_for(service, sa, "waiting_approval")
        (approval,) = map(ApprovalRequestRecord.from_dict, waiting["approvals"])
        self.assertEqual((approval.workspace_id, approval.session_id, approval.run_id), (wa, sa, ra))
        self.assertEqual((approval.status, approval.target_type, approval.target_files), ("pending", "plan", (output_path,)))
        self.assertEqual(waiting["active_run_id"], ra)
        self.assertEqual(self._tree(self.a), {})

        wb = service.open_workspace(str(self.b))["workspace_id"]
        self.assertNotEqual(wb, wa)
        sb = service.create_session(wb, "Bravo main chat")["session_id"]
        self.assertEqual(service.list_memory(wb), [])
        memory_b = service.record_memory(wb, {"title": "Orchard convention", "content": "Bravo private convention"})
        rb = service.submit_turn(sb, SubmitTurnRequest("same-client-id", b_prompt, "chat", "auto_safe"))["run_id"]
        self.assertNotEqual(rb, ra)
        bravo = self._wait_for(service, sb, "completed")
        self.assertEqual(bravo["approvals"], [])
        self.assertEqual(bravo["diffs"], [])
        self.assertEqual(bravo["checkpoints"], [])
        self.assertEqual(
            [(m["workspace_id"], m["session_id"], m["run_id"], m["role"], m["content"]) for m in bravo["messages"]],
            [(wb, sb, rb, "user", b_prompt), (wb, sb, rb, "assistant", b_reply)],
        )
        self.assertTrue(client.chat_contexts)
        self.assertIn(memory_b["content"], repr(client.chat_contexts))
        self.assertNotIn(memory_a["content"], repr(client.chat_contexts))
        self.assertNotIn(a_prompt, repr(client.chat_contexts))
        self.assertEqual(service.list_memory(wb), [memory_b])
        self.assertEqual(service.list_memory(wa), [memory_a])
        with self.assertRaises(ServiceError) as cross_project:
            service.resolve_approval(sb, approval.approval_id, self._resolution(approval, "approve"))
        self.assertIn(cross_project.exception.status, (404, 409))
        alpha = service.get_session(sa)
        self.assertEqual((alpha["status"], alpha["active_run_id"]), ("waiting_approval", ra))
        self.assertEqual(alpha["approvals"], [approval.to_dict()])
        self.assertEqual(alpha["messages"], waiting["messages"])
        self.assertEqual(self._tree(self.a), {})

        service.resolve_approval(sa, approval.approval_id, self._resolution(approval, "approve"))
        alpha = self._wait_for(service, sa, "verified", "completed")
        self.assertEqual(self._tree(self.a), {output_path: output.encode("utf-8")})
        self.assertEqual(self._tree(self.b), {output_path: b_original})
        self.assertEqual(b_baseline.compute_file_diffs(self.b), [])
        self.assertEqual([(d["path"], d["post_sha256"]) for d in alpha["diffs"]], [
            (output_path, hashlib.sha256(output.encode("utf-8")).hexdigest()),
        ])
        self.assertEqual([(a["workspace_id"], a["status"]) for a in alpha["approvals"]], [(wa, "approved")])
        self.assertEqual({(m["workspace_id"], m["session_id"], m["run_id"]) for m in alpha["messages"]}, {(wa, sa, ra)})
        self.assertNotIn(b_prompt, repr(alpha["messages"]))
        self.assertEqual(service.get_session(sb)["messages"], bravo["messages"])
        self.assertEqual(service.list_memory(wb), [memory_b])
        memories_a = service.list_memory(wa)
        self.assertIn(memory_a, memories_a)
        self.assertEqual({entry["workspace_id"] for entry in memories_a}, {wa})
        with closing(sqlite3.connect(service.db_path)) as db:
            rows = db.execute("""
                SELECT s.workspace_id, cp.session_id, cp.run_id, m.path
                FROM studio_mutations m JOIN studio_checkpoints cp USING (checkpoint_id)
                JOIN studio_sessions s USING (session_id)
            """).fetchall()
        self.assertEqual(rows, [(wa, sa, ra, output_path)])

    def test_rejecting_install_delete_and_overwrite_preserves_user_files(self) -> None:
        install = "npm install --offline --ignore-scripts --no-package-lock ./fixture-package-not-present"
        cases = (
            ("install", f"Update package.json by running `{install}`", "hybrid", "run_command", {"command": install}),
            ("delete", "Delete `user.txt`", "auto", "delete_file", {"path": "user.txt"}),
            ("overwrite", "Create `user.txt` containing replacement text", "single_file", "write_file",
             {"path": "user.txt", "content": "replacement", "overwrite": True}),
        )
        for target_type, prompt, mode, tool, args in cases:
            with self.subTest(target_type=target_type):
                root = self.a / target_type
                root.mkdir()
                original = {"user.txt": b"Unsaved user notes\r\n", "package.json": b'{"name":"qa-fixture"}\n'}
                for name, data in original.items():
                    (root / name).write_bytes(data)
                original_times = {name: (root / name).stat().st_mtime_ns for name in original}
                diff = RunDiffTracker(capture_workspace_manifest(root))
                planner = None
                if target_type == "delete":
                    planner = _ScriptedDesktopClient("dispatch_worker", {
                        "task": prompt, "target_files": ["user.txt"], "allow_delete": True,
                    })
                service = self._service(_ScriptedDesktopClient(tool, args), f"state-{target_type}", planner=planner)
                wid = service.open_workspace(str(root))["workspace_id"]
                sid = service.create_session(wid)["session_id"]
                # Observe command execution without launching a package manager, even if the gate regresses.
                with patch("hivo.tools.exec_tool.subprocess", wraps=subprocess) as commands:
                    commands.Popen.side_effect = AssertionError("Unexpected package-manager subprocess")
                    run = service.submit_turn(sid, SubmitTurnRequest("approval-turn", prompt, mode, "auto_safe"))
                    pending = self._wait_for(service, sid, "waiting_approval")
                    approval, = map(ApprovalRequestRecord.from_dict, pending["approvals"])
                    self.assertEqual((approval.target_type, approval.status), (target_type, "pending"))
                    self.assertEqual((approval.workspace_id, approval.session_id, approval.run_id), (wid, sid, run["run_id"]))
                    self.assertEqual(self._tree(root), original)
                    rejected = service.resolve_approval(sid, approval.approval_id, self._resolution(approval, "reject"))
                    self.assertEqual((rejected["status"], rejected["decided_by"]), ("rejected", "user"))
                    with self.assertRaisesRegex(ServiceError, "not pending"):
                        service.resolve_approval(sid, approval.approval_id, self._resolution(approval, "approve"))
                    stopped = self._wait_for(service, sid, "cancelled", "failed")
                    commands.Popen.assert_not_called()
                self.assertEqual(stopped["approvals"], [rejected])
                self.assertIn("not approved", stopped["messages"][-1]["content"])
                self.assertIsNone(stopped["active_run_id"])
                self.assertEqual(stopped["diffs"], [])
                self.assertEqual(diff.compute_file_diffs(root), [])
                self.assertEqual(self._tree(root), original)
                for name, data in original.items():
                    inspected = service.get_file(wid, name)
                    self.assertEqual(inspected["content"].encode("utf-8"), data)
                    self.assertEqual(inspected["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual((root / name).stat().st_mtime_ns, original_times[name])
                with closing(sqlite3.connect(service.db_path)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM studio_mutations").fetchone(), (0,))

    def test_memory_promotion_requires_passing_and_actually_executed_checks(self) -> None:
        source = self.a / "contract.txt"
        source.write_bytes(b"transport = local\n")
        store = ProjectMemoryStore(self.database)
        self.addCleanup(store.close)
        for passed, check_count, reason in (
            (False, 1, "passed verification"),
            (True, 0, "executed verification checks"),
        ):
            with self.subTest(verification_passed=passed, executed_checks_count=check_count):
                with self.assertRaisesRegex(ValueError, reason):
                    store.promote_verified_fact(
                        "workspace-a", self.a, kind="contract", title="Transport contract",
                        content="The transport is local.", source_path=source.name,
                        verification_passed=passed, executed_checks_count=check_count,
                    )
                self.assertEqual(self._memory_rows("project_memory"), [])
                self.assertEqual(self._memory_rows("project_memory_fts"), [])
                self.assertEqual(store.retrieve_for_prompt("workspace-a", "transport", workspace_root=self.a), [])

    def test_verified_fact_is_project_scoped_stales_on_hash_change_and_can_be_deleted(self) -> None:
        original = b"transport = local\n"
        a_source = self.a / "contract.txt"
        a_source.write_bytes(original)
        (self.b / a_source.name).write_bytes(original)
        with closing(ProjectMemoryStore(self.database)) as store:
            fact_a = self._promote_transport_fact(store, "workspace-a", self.a, "A's local transport")
            self.assertTrue(fact_a.verified)
            self.assertFalse(fact_a.stale)
            self.assertEqual(fact_a.source_sha256, hashlib.sha256(original).hexdigest())
            self.assertEqual(store.retrieve_for_prompt("workspace-a", "transport", workspace_root=self.a), [fact_a])
            self.assertEqual(store.retrieve_for_prompt("workspace-b", "transport", workspace_root=self.b), [])

            fact_b = self._promote_transport_fact(store, "workspace-b", self.b, "B's local transport")
            self.assertNotEqual(fact_a.memory_id, fact_b.memory_id)
            self.assertEqual(store.retrieve_for_prompt("workspace-b", "transport", workspace_root=self.b), [fact_b])
            self.assertFalse(store.delete_entry("workspace-b", fact_a.memory_id))

            before = a_source.stat()
            a_source.write_bytes(b"transport = other\n")
            os.utime(a_source, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(store.retrieve_for_prompt("workspace-a", "transport", workspace_root=self.a), [])
            (stale_a,) = store.list_entries("workspace-a", include_stale=True)
            self.assertEqual(stale_a.memory_id, fact_a.memory_id)
            self.assertTrue(stale_a.stale)
            self.assertEqual(stale_a.source_sha256, fact_a.source_sha256)
            self.assertEqual(store.retrieve_for_prompt("workspace-b", "transport", workspace_root=self.b), [fact_b])
            self.assertTrue(store.delete_entry("workspace-a", fact_a.memory_id))

        a_source.write_bytes(original)
        with closing(ProjectMemoryStore(self.database)) as reopened:
            self.assertEqual(reopened.list_entries("workspace-a", workspace_root=self.a, include_stale=True), [])
            self.assertEqual(reopened.retrieve_for_prompt("workspace-a", "transport", workspace_root=self.a), [])
            self.assertEqual(reopened.list_entries("workspace-b", workspace_root=self.b), [fact_b])
        self.assertEqual(self._memory_rows("project_memory"), [("workspace-b", fact_b.memory_id)])
        self.assertEqual(self._memory_rows("project_memory_fts"), [("workspace-b", fact_b.memory_id)])

    @staticmethod
    def _promote_transport_fact(
        store: ProjectMemoryStore, workspace_id: str, root: Path, content: str,
    ) -> ProjectMemoryEntry:
        return store.promote_verified_fact(
            workspace_id, root, kind="contract", title="Transport contract", content=content,
            source_path="contract.txt", verification_passed=True, executed_checks_count=1,
        )
