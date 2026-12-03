"""Offline routing and approval checks over real, isolated workspace fixtures."""

from __future__ import annotations

import os
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from hivo.desktop.intake_router import IntakeRouter
from hivo.desktop.protocol import ApprovalRequestRecord, PlanSnapshot


class IntakeRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = Path.cwd() / f".desktop-intake-fixture-{uuid4().hex}"
        fixture.mkdir()
        self.addCleanup(shutil.rmtree, fixture)
        self.workspace = fixture / "selected workspace"
        self.workspace.mkdir()
        self.router = IntakeRouter(workspace_id="workspace-1", session_id="session-1", run_id="run-1")

    def route(self, prompt, mode="auto", policy="auto_safe"):
        return self.router.classify_and_compile_request(prompt, self.workspace, mode, policy)

    def action(self, action, files=(), **kwargs):
        return self.router.check_action_approval(action, self.workspace, files, **kwargs)

    def test_gate_zero_for_bilingual_empty_folder_creation(self) -> None:
        cases = (
            ("create a hello world html file", "hello.html"),
            ("اعمل ملف html بيعرض اهلا بالعالم", "hello.html"),
            ("ممكن تعمل صفحة HTML بتقول مرحبًا بالعالم؟", "hello.html"),
            ("Create an HTML landing page", "index.html"),
            ("write a python cli in app.py", "app.py"),
            ("Create a Python CLI", "cli.py"),
            ("اكتب ملفًا باسم `رسالة.txt`", "رسالة.txt"),
            ("Create `__init__.py`", "__init__.py"),
            ("Create an HTML file that says <h1>Hello, world!</h1>", "hello.html"),
        )
        for prompt, expected in cases:
            with self.subTest(prompt=prompt):
                route = self.route(prompt)
                self.assertEqual(route.effective_mode, "single_file")
                self.assertEqual(route.allowed_mutation_files, (expected,))
                self.assertEqual(route.plan.tasks[0].target_files, (expected,))
                self.assertIsNone(route.blocked_reason)
                self.assertFalse(route.requires_approval)
                self.assertEqual(tuple(self.workspace.iterdir()), ())
        self.assertEqual(self.route("make it better").blocked_reason, "CONTEXT_INSUFFICIENT")

    def test_creation_collision_holds_files_and_preserves_user_bytes(self) -> None:
        file = self.workspace / "hello.html"
        original = b"<h1>User's unmodified work</h1>\r\n"
        file.write_bytes(original)

        for policy in ("auto_safe", "autopilot"):
            with self.subTest(policy=policy):
                route = self.route("create a hello world html file", policy=policy)
                self.assertEqual(route.allowed_mutation_files, ())
                self.assertTrue(route.requires_approval)
                approval = route.approval_request
                self.assertIsInstance(approval, ApprovalRequestRecord)
                self.assertEqual(approval.target_type, "overwrite")
                self.assertEqual(approval.target_files, ("hello.html",))
                self.assertEqual((approval.workspace_id, approval.session_id, approval.run_id),
                                 ("workspace-1", "session-1", "run-1"))
                self.assertEqual(approval.plan_hash, route.plan.plan_hash)
                self.assertEqual(approval.workspace_state_hash, route.plan.workspace_state_hash)
                self.assertTrue(self.action("write_file", ("hello.html",), route=route).requires_approval)
                self.assertEqual(file.read_bytes(), original)

        add_file = self.route("Add a new hello world HTML file")
        self.assertEqual(add_file.approval_target_type, "overwrite")
        self.assertEqual(add_file.allowed_mutation_files, ())

        update = self.route("Update hello.html to say Hello World")
        self.assertEqual(update.effective_mode, "plan_first")
        self.assertFalse(update.requires_approval)
        self.assertTrue(self.action("write_file", ("hello.html",), route=update).allowed)
        self.assertTrue(self.action("overwrite", ("hello.html",), route=update).requires_approval)
        self.assertEqual(file.read_bytes(), original)

    def test_fence_blocks_relative_absolute_and_windows_style_escape(self) -> None:
        outside = self.workspace.parent / "outside.html"
        outside.write_bytes(b"not part of the workspace")
        for target in ("../outside.html", r"..\outside.html", str(outside), r"C:outside.html"):
            with self.subTest(target=target):
                route = self.route(f"Create `{target}`", "single_file", "autopilot")
                self.assertEqual(route.blocked_reason, "PATH_OUTSIDE_WORKSPACE")
                self.assertEqual(route.allowed_mutation_files, ())
                self.assertIsNone(route.plan)
                verdict = self.action("write_file", (target,), approval_policy="autopilot")
                self.assertEqual(verdict.blocked_reason, "PATH_OUTSIDE_WORKSPACE")
                self.assertFalse(verdict.allowed)
                self.assertFalse(verdict.requires_approval)
        self.assertEqual(outside.read_bytes(), b"not part of the workspace")

    def test_protected_dotenv_is_neither_scoped_nor_delegated_in_autopilot(self) -> None:
        dotenv = self.workspace / ".env"
        original = b"FIXTURE=private-user-data\n"
        dotenv.write_bytes(original)
        for path in (".env", ".env.local"):
            with self.subTest(path=path):
                route = self.route(f"Create `{path}`", policy="autopilot")
                self.assertEqual(route.blocked_reason, "PROTECTED_PATH")
                self.assertEqual(route.allowed_mutation_files, ())
                self.assertIsNone(route.plan)
                verdict = self.action("write_file", (path,), approval_policy="autopilot")
                self.assertEqual(verdict.blocked_reason, "PROTECTED_PATH")
                self.assertFalse(verdict.allowed)
        self.assertEqual(dotenv.read_bytes(), original)

    def test_absolute_in_workspace_and_textual_path_boundary(self) -> None:
        target = self.workspace / "hello.html"
        route = self.route(f'Create "{target}"')
        self.assertEqual(route.allowed_mutation_files, ("hello.html",))
        self.assertTrue(self.action("write_file", (str(target),), route=route).allowed)

        sibling_root = self.workspace.with_name(self.workspace.name + "-sibling")
        route = self.route(f'Create "{sibling_root / "hello.html"}"')
        self.assertEqual(route.blocked_reason, "PATH_OUTSIDE_WORKSPACE")
        self.assertEqual(route.allowed_mutation_files, ())

    def test_fence_is_rechecked_when_a_target_turns_into_a_hard_link(self) -> None:
        route = self.route("create hello.html")
        outside = self.workspace.parent / "outside.html"
        outside.write_text("keep", encoding="utf-8")
        os.link(outside, self.workspace / "hello.html")
        verdict = self.action("write_file", ("hello.html",), route=route)
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.blocked_reason, "UNSAFE_TARGET")
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_auto_answers_and_inspects_without_writes_or_install_authority(self) -> None:
        cases = (
            "إزاي الكود ده شغال؟",
            "Explain how authentication works",
            "what files are in this project?",
            "How do I create a hello world HTML file?",
            "Please don't create hello.html",
            "ممكن تشرح إزاي أعمل ملف html؟",
            "Generate an HTML code snippet that illustrates authentication",
        )
        for prompt in cases:
            with self.subTest(prompt=prompt):
                route = self.route(prompt, policy="autopilot")
                self.assertIn(route.effective_mode, ("chat", "inspect"))
                self.assertIsNone(route.plan)
                self.assertEqual(route.allowed_mutation_files, ())
                self.assertFalse(self.action("write_file", ("app.py",), route=route).allowed)
                self.assertFalse(self.action("npm install", route=route).allowed)
        self.assertEqual(self.route(cases[2]).effective_mode, "inspect")

    def test_requested_modes_override_auto_without_widening_scope(self) -> None:
        for mode in ("chat", "inspect", "single_file", "hybrid", "plan_first"):
            with self.subTest(mode=mode):
                decision = self.route("Create a hello world HTML file", mode)
                self.assertEqual(decision.effective_mode, mode)
                self.assertEqual(decision.allowed_mutation_files,
                                 () if mode in ("chat", "inspect") else ("hello.html",))
        conflict = self.route("Create index.html and app.js", "single_file")
        self.assertEqual(conflict.blocked_reason, "SINGLE_FILE_SCOPE_CONFLICT")
        self.assertEqual(conflict.allowed_mutation_files, ())
        self.assertEqual(self.route("Create `../outside.html`", "chat").blocked_reason,
                         "PATH_OUTSIDE_WORKSPACE")

    def test_referenced_and_preserved_files_do_not_expand_mutation_scope(self) -> None:
        (self.workspace / "data.json").write_bytes(b"[]")
        (self.workspace / "existing.py").write_bytes(b"original")
        route = self.route("Create hello.html using data.json as input; don't modify existing.py")
        self.assertEqual(route.allowed_mutation_files, ("hello.html",))
        self.assertFalse(route.requires_approval)
        self.assertEqual(self.action("write_file", ("data.json",), route=route).approval_target_type, "overwrite")
        self.assertEqual((self.workspace / "existing.py").read_bytes(), b"original")

    def test_greenfield_todo_plan_has_repeatable_dependencies_and_reload_oracle(self) -> None:
        prompt = "اعملي تطبيق ويب لقائمة المهام يحفظ المهام بعد إعادة تحميل الصفحة"
        route = self.route(prompt)
        self.assertIn(route.effective_mode, ("hybrid", "plan_first"))
        self.assertEqual(set(route.allowed_mutation_files), {"index.html", "styles.css", "app.js"})
        plan = route.plan
        self.assertIsInstance(plan, PlanSnapshot)
        self.assertEqual(PlanSnapshot.from_dict(plan.to_dict()), plan)
        by_file = {task.target_files[0]: task for task in plan.tasks}
        self.assertIn(by_file["index.html"].task_id, by_file["app.js"].depends_on)
        self.assertTrue(any("reload" in item.lower() for item in by_file["app.js"].acceptance_criteria))
        self.assertEqual(plan.plan_hash, self.route(prompt).plan.plan_hash)
        self.assertEqual(plan.workspace_state_hash, self.route(prompt).plan.workspace_state_hash)
        (self.workspace / "app.js").write_bytes(b"existing user code")
        changed = self.route(prompt)
        self.assertEqual(changed.plan.plan_hash, plan.plan_hash)
        self.assertNotEqual(changed.plan.workspace_state_hash, plan.workspace_state_hash)
        self.assertEqual(changed.allowed_mutation_files, ())
        self.assertEqual(changed.approval_target_type, "overwrite")

    def test_named_python_package_gets_distinct_manifest_and_module_targets(self) -> None:
        route = self.route("Create a Python package named weather_tools with a CLI")
        self.assertEqual(route.effective_mode, "plan_first")
        self.assertEqual(set(route.allowed_mutation_files), {
            "pyproject.toml", "src/weather_tools/__init__.py", "src/weather_tools/cli.py",
        })
        tasks = {item.target_files[0]: item for item in route.plan.tasks}
        self.assertIn(tasks["src/weather_tools/__init__.py"].task_id,
                      tasks["src/weather_tools/cli.py"].depends_on)
        self.assertNotIn("result.py", route.allowed_mutation_files)

    def test_brownfield_plan_uses_existing_files_and_extracts_obligations(self) -> None:
        (self.workspace / "cli.py").write_text("print('existing cli')", encoding="utf-8")
        (self.workspace / "script.js").write_bytes(b"const tasks = [];")
        for prompt, filename, obligation in (
            ("add --json flag to cli.py", "cli.py", "--json"),
            ("add a filter to the task list", "script.js", "filter"),
            ("ممكن تضيف فلتر لقائمة المهام؟", "script.js", "filter"),
        ):
            with self.subTest(prompt=prompt):
                decision = self.route(prompt)
                self.assertEqual(decision.effective_mode, "plan_first")
                self.assertEqual(decision.allowed_mutation_files, (filename,))
                self.assertTrue(any(obligation in criterion.lower() for task in decision.plan.tasks
                                    for criterion in task.acceptance_criteria))
                self.assertFalse(self.action("write_file", ("unrelated.py",), route=decision).allowed)

    def test_actions_delegate_only_exact_target_files_and_report_each_risk(self) -> None:
        route = self.route("create app.py")
        self.assertTrue(self.action("write_file", ("app.py",), route=route).allowed)
        self.assertFalse(self.action("write_file", (), route=route).allowed)
        nested = self.action("write_file", (r"nested\app.py",), route=route)
        self.assertEqual(nested.approval_target_type, "scope_expansion")
        self.assertEqual(nested.approval_request.target_files, ("nested/app.py",))
        expansion = self.action("scope_expansion", ("helpers.py",), route=route)
        self.assertFalse(expansion.allowed)
        self.assertEqual(expansion.approval_request.target_files, ("helpers.py",))

        for command in ("pip install requests", "npm install prettier", "python -m pip install requests"):
            with self.subTest(command=command):
                verdict = self.action("run_command", route=route, command=command)
                self.assertTrue(verdict.requires_approval)
                self.assertFalse(verdict.allowed)
                self.assertEqual(verdict.approval_request.target_type, "install")
                self.assertEqual(verdict.approval_request.command, command)
        self.assertFalse(self.action("run_command", route=route, command="unknown-tool").allowed)

        (self.workspace / "user.py").write_bytes(b"user content")
        deletion = self.action("delete_file", ("user.py",), route=route)
        self.assertEqual([item.target_type for item in deletion.approval_requests],
                         ["delete", "scope_expansion"])
        self.assertFalse(deletion.allowed)
        overwrite = self.action("write_file", ("user.py",), route=route)
        self.assertEqual([item.target_type for item in overwrite.approval_requests],
                         ["overwrite", "scope_expansion"])
        self.assertEqual((self.workspace / "user.py").read_bytes(), b"user content")

    def test_autopilot_does_not_authorize_path_escape_or_unsafe_shell(self) -> None:
        route = self.route("create app.py", policy="autopilot")
        self.assertTrue(self.action("run_command", route=route, command="npm install prettier").allowed)
        self.assertTrue(self.action("delete_file", ("unplanned.py",), route=route).allowed)
        self.assertTrue(self.action("write_file", ("unplanned.py",), route=route).allowed)
        for command in ("pip install --target ../outside sample", 'npm install --prefix="../outside" sample'):
            with self.subTest(command=command):
                verdict = self.action("run_command", route=route, command=command)
                self.assertEqual(verdict.blocked_reason, "PATH_OUTSIDE_WORKSPACE")
                self.assertFalse(verdict.allowed)
        self.assertFalse(self.action("run_command", route=route, command="npm install x; other").allowed)
        self.assertFalse(self.action("write_file", ("app.py",), route=self.route("create app.py"),
                                     approval_policy="autopilot").allowed)

    def test_late_appearing_file_is_unowned_even_if_in_plan_scope(self) -> None:
        route = self.route("Create app.py")
        file = self.workspace / "app.py"
        file.write_bytes(b"user saved it after planning")
        self.assertEqual(self.action("write_file", ("app.py",), route=route).approval_target_type,
                         "overwrite")
        self.assertTrue(self.action("write_file", ("app.py",), route=route, owned_files=("app.py",)).allowed)
        self.assertEqual(file.read_bytes(), b"user saved it after planning")

    def test_plan_edit_revokes_signoff_and_rejects_stale_or_forged_review(self) -> None:
        route = self.route("add --json flag to cli.py", policy="plan_approval")
        plan = route.plan
        authority = self.router.approval_authority

        def sign(snapshot):
            return authority.approve_plan(snapshot, self.workspace, expected_plan_hash=snapshot.plan_hash,
                                          expected_workspace_state_hash=snapshot.workspace_state_hash)

        self.assertFalse(plan.approved)
        self.assertEqual(route.allowed_mutation_files, ())
        self.assertEqual(route.approval_target_type, "plan")
        pending = self.action("write_file", ("cli.py",), route=route, plan=replace(plan, approved=True))
        self.assertEqual(pending.approval_target_type, "plan")
        self.assertFalse(pending.allowed)
        self.assertTrue(self.action("write_file", ("cli.py",), plan=plan).requires_approval)
        forged_policy = replace(route, approval_policy="autopilot")
        self.assertEqual(self.action("write_file", ("cli.py",), route=forged_policy).blocked_reason,
                         "APPROVAL_POLICY_MISMATCH")
        approved = sign(plan)
        self.assertTrue(approved.approved)
        self.assertTrue(self.action("write_file", ("cli.py",), route=route).allowed)

        criteria_change = replace(approved.tasks[0], acceptance_criteria=("Check type and content of JSON",))
        reviewed = authority.revise_plan(approved, self.workspace, tasks=(criteria_change,))
        self.assertNotEqual(reviewed.plan_hash, approved.plan_hash)
        self.assertFalse(reviewed.approved)
        self.assertFalse(authority.is_approved(approved, self.workspace))
        approved = sign(reviewed)

        new_task = replace(approved.tasks[0], target_files=("other.py",))
        revised = authority.revise_plan(approved, self.workspace, tasks=(new_task,))
        self.assertEqual(revised.revision, approved.revision + 1)
        self.assertNotEqual(revised.plan_hash, approved.plan_hash)
        self.assertFalse(revised.approved)
        self.assertFalse(authority.is_approved(approved, self.workspace))
        self.assertFalse(self.action("write_file", ("cli.py",), route=route, plan=approved).allowed)
        self.assertFalse(self.action("write_file", ("other.py",), route=route, plan=revised).allowed)
        with self.assertRaises(ValueError):
            sign(approved)
        with self.assertRaises(ValueError):
            authority.approve_plan(revised, self.workspace, expected_plan_hash=plan.plan_hash,
                                   expected_workspace_state_hash=revised.workspace_state_hash)
        self.assertTrue(sign(revised).approved)
        self.assertTrue(self.action("write_file", ("other.py",), route=route, plan=revised).allowed)
        self.assertEqual(self.action("write_file", ("cli.py",), route=route, plan=revised).approval_target_type,
                         "scope_expansion")

    def test_changed_disk_state_cannot_receive_initial_plan_signoff(self) -> None:
        (self.workspace / "cli.py").write_bytes(b"existing CLI")
        plan = self.route("add --json flag to cli.py", policy="plan_approval").plan
        (self.workspace / "cli.py").write_bytes(b"unsaved plan no longer reflects this CLI")
        authority = self.router.approval_authority
        with self.assertRaisesRegex(ValueError, "Workspace state"):
            authority.approve_plan(plan, self.workspace, expected_plan_hash=plan.plan_hash,
                                   expected_workspace_state_hash=plan.workspace_state_hash)
        self.assertFalse(authority.is_approved(plan, self.workspace))

    def test_already_verified_uses_independent_exact_disk_check_and_disables_writes(self) -> None:
        target = self.workspace / "hello.html"
        expected = b"<h1>Hello, world!</h1>\n"
        target.write_bytes(b"<h1>Different output</h1>\n")
        decision = self.route("Create a hello world html file")

        def check(root: Path) -> float:
            return 100.0 if (root / "hello.html").read_bytes() == expected else 99.9

        self.assertEqual(self.router.mark_already_verified(decision, self.workspace, check), decision)
        self.assertFalse(self.router.mark_already_verified(decision, self.workspace, lambda _: 99.99)
                         .already_verified)
        self.assertEqual(target.read_bytes(), b"<h1>Different output</h1>\n")
        target.write_bytes(expected)
        decision = self.route("Create a hello world html file")
        before = target.stat().st_mtime_ns
        done = self.router.mark_already_verified(decision, self.workspace, check)
        self.assertTrue(done.already_verified)
        self.assertEqual(done.verification_status, "already_verified")
        self.assertFalse(done.requires_approval)
        self.assertEqual(done.allowed_mutation_files, ())
        self.assertEqual(self.action("write_file", ("hello.html",), route=done).blocked_reason,
                         "ALREADY_VERIFIED")
        self.assertFalse(self.action("write_file", ("hello.html",), route=decision).allowed)
        self.assertEqual(target.read_bytes(), expected)
        self.assertEqual(target.stat().st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()
