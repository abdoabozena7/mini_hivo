"""Offline tests for spawn-time tool and worker-file fences."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hivo.tools import (
    ALL_TOOLS,
    ERR_HOOK_BLOCKED,
    ERR_INVALID_TARGET,
    ERR_PATH_SECURITY,
    ERR_TOOL_SCHEMA,
    HookRegistry,
    ToolContext,
    ToolProfile,
    ToolSpec,
    create_tool_binding,
    ok_result,
)


class ToolBindingBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(fixture.cleanup)
        self.workspace = Path(fixture.name)
        self.context = ToolContext(workspace_root=self.workspace)

    def test_spawn_keeps_canonical_dotted_file_names(self) -> None:
        target = self.workspace / ".editorconfig"
        target.write_bytes(b"root = true\n")
        binding = create_tool_binding("orchestrator", context=self.context)
        worker = binding.spawn_worker_binding({"target_files": ["./.editorconfig", ".editorconfig"]})

        self.assertEqual(worker.context.allowed_paths, (".editorconfig",))
        read, _ = worker.execute_call("read_file", {"path": ".editorconfig"})
        self.assertTrue(read["ok"], read)
        self.assertIn("root = true", read["data"]["content"])
        denied, _ = worker.execute_call("read_file", {"path": "editorconfig"})
        self.assertEqual(denied["error_code"], ERR_PATH_SECURITY)

    def test_new_file_target_does_not_grant_descendants(self) -> None:
        binding = create_tool_binding("orchestrator", context=self.context)
        worker = binding.spawn_worker_binding({"target_files": ["out/note.txt"]})
        [(call, denied, _)] = worker.execute_response([
            {"name": "write_file", "arguments": {"path": "out/note.txt/extra.txt", "content": "extra\n"}},
        ])

        self.assertIsNone(call.parse_error)
        self.assertEqual(denied["error_code"], ERR_PATH_SECURITY)
        target = self.workspace / "out" / "note.txt"
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "orchestrator"):
            worker.spawn_worker_binding({"target_files": ["out/note.txt"]})
        written, _ = worker.execute_call("write_file", {"path": "out/note.txt", "content": "note\n"})
        self.assertTrue(written["ok"], written)
        self.assertEqual(target.read_bytes(), b"note\n")

    def test_worker_cap_keeps_deletion_only_for_an_explicit_opt_in(self) -> None:
        target = self.workspace / "empty.txt"
        target.write_bytes(b"")
        binding = create_tool_binding("orchestrator", context=self.context)
        profile = ToolProfile(max_active_tools=3)
        packet = {"target_files": ["empty.txt"]}

        worker = binding.spawn_worker_binding(packet, worker_profile=profile)
        denied, _ = worker.execute_call("delete_file", {"path": "empty.txt"})
        self.assertEqual(denied["error_code"], ERR_TOOL_SCHEMA)
        self.assertTrue(target.is_file())

        worker = binding.spawn_worker_binding({**packet, "allow_delete": True}, worker_profile=profile)
        self.assertEqual(len(worker.render_tools()["tools"]), 3)
        deleted, _ = worker.execute_call("delete_file", {"path": "empty.txt"})
        self.assertTrue(deleted["ok"], deleted)
        self.assertFalse(target.exists())

        with self.assertRaisesRegex(ValueError, "allow_delete.*boolean"):
            binding.spawn_worker_binding({**packet, "allow_delete": "false"}, worker_profile=profile)

    def test_spawn_rejects_invalid_worker_snapshot_targets(self) -> None:
        (self.workspace / "folder").mkdir()
        (self.workspace / "note.txt").write_bytes(b"note\n")
        binding = create_tool_binding("orchestrator", context=self.context)

        invalid_targets = [
            (["folder"], "directory"),
            (["note.txt/other.txt"], "parent"),
            (["absent", "absent/other.txt"], "nested"),
            ([""], "non-empty"),
            ([42], "workspace-relative"),
            ([], "non-empty"),
        ]
        if self.context.workspace_root.drive:
            invalid_targets.append((["absent/note?.txt"], "Windows file path"))
        for targets, reason in invalid_targets:
            with self.subTest(targets=targets), self.assertRaisesRegex(ValueError, reason):
                binding.spawn_worker_binding({"target_files": targets})

        with patch.object(Path, "open", side_effect=PermissionError("test storage detail")):
            with self.assertRaisesRegex(ValueError, "note.txt.*snapshot"):
                binding.spawn_worker_binding({"target_files": ["note.txt"]})

    def test_code_intel_cannot_expand_a_file_fence_after_a_type_change(self) -> None:
        target = self.workspace / "notes.py"
        target.write_bytes(b"def note():\n    pass\n")
        (self.workspace / "other.py").write_bytes(b"def other():\n    pass\n")
        binding = create_tool_binding("orchestrator", context=self.context)
        worker = binding.spawn_worker_binding({"target_files": ["notes.py"]})

        original, _ = worker.execute_call("code_intel", {"action": "repo_map"})
        self.assertEqual([item["path"] for item in original["data"]["files"]], ["notes.py"])
        target.unlink()
        target.mkdir()
        (target / "new.py").write_bytes(b"def new_note():\n    pass\n")
        changed, _ = worker.execute_call("code_intel", {"action": "repo_map"})
        self.assertEqual(changed["error_code"], ERR_INVALID_TARGET)

    def test_exported_native_schema_cannot_change_binding_validation(self) -> None:
        binding = create_tool_binding("orchestrator", context=self.context)
        before = binding.schema_hash()
        tools = binding.render_tools()["tools"]
        dispatch = next(tool["function"] for tool in tools if tool["function"]["name"] == "dispatch_worker")
        items = dispatch["parameters"]["properties"]["target_files"]["items"]
        self.addCleanup(items.__setitem__, "type", "string")
        items["type"] = "boolean"

        self.assertEqual(binding.schema_hash(), before)
        response, _ = binding.execute_call(
            "dispatch_worker", {"task": "Review note", "target_files": [True]},
        )
        self.assertEqual(response["error_code"], ERR_TOOL_SCHEMA)

    def test_final_cap_preserves_requested_verification_and_dispatch(self) -> None:
        verification = ToolSpec(
            name="verify.workspace",
            description="Check an offline workspace result.",
            effect="exec",
            model_tier="orchestrator_only",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args, _ctx: ok_result({"passed": True}),
        )
        options = {
            "context": self.context,
            "omit_names": ("read_file", "ask_user"),
            "extra_specs": (verification,),
            "include_run_command": True,
        }
        binding = create_tool_binding("orchestrator", profile=ToolProfile(max_active_tools=4), **options)
        self.assertEqual(
            [tool["function"]["name"] for tool in binding.render_tools()["tools"]],
            ["list_files", "dispatch_worker", "run_command", "verify.workspace"],
        )
        result, _ = binding.execute_call("verify.workspace", {})
        self.assertEqual(result["data"], {"passed": True})

        with self.assertRaisesRegex(ValueError, "max_active_tools"):
            create_tool_binding("orchestrator", profile=ToolProfile(max_active_tools=2), **options)
        with self.assertRaisesRegex(ValueError, "dispatch_worker"):
            create_tool_binding("orchestrator", context=self.context, omit_names=("dispatch_worker",))
        with self.assertRaisesRegex(ValueError, "write_file"):
            create_tool_binding("orchestrator", context=self.context, extra_specs=(ALL_TOOLS["write_file"],))
        with self.assertRaisesRegex(ValueError, "disabled core tool"):
            create_tool_binding("orchestrator", context=self.context, extra_specs=(ALL_TOOLS["run_command"],))
        with self.assertRaisesRegex(ValueError, "verify.workspace"):
            create_tool_binding("coder_worker", context=self.context, extra_specs=(verification,))

    def test_pre_tool_exception_blocks_mutation_without_details(self) -> None:
        hooks = HookRegistry()

        @hooks.on_pre_tool
        def fail_hook(*_args):
            raise RuntimeError("private test detail")

        binding = create_tool_binding(
            "orchestrator", context=ToolContext(workspace_root=self.workspace, hooks=hooks),
        )
        worker = binding.spawn_worker_binding({"target_files": ["note.txt"]})
        result, observation = worker.execute_call("write_file", {"path": "note.txt", "content": "note\n"})

        self.assertEqual(set(result), {"ok", "data", "error", "error_code", "hint", "truncated"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], ERR_HOOK_BLOCKED)
        self.assertNotIn("private test detail", observation)
        self.assertFalse((self.workspace / "note.txt").exists())
