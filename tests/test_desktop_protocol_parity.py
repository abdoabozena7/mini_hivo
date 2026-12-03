"""Offline wire compatibility checks for the Python and TypeScript desktop contracts."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from hivo.desktop import PROTOCOL_VERSION, protocol

_ROOT = Path(__file__).resolve().parents[1]
_ENUMS = {
    "RUN_STATUSES": "RunStatus",
    "ROUTING_MODES": "RoutingMode",
    "APPROVAL_POLICIES": "ApprovalPolicy",
    "DIFF_FILE_STATES": "DiffFileState",
    "VERIFICATION_STATUSES": "VerificationStatus",
    "AGENT_ACTIVITY_STATES": "AgentActivityState",
    "APPROVAL_TARGET_TYPES": "ApprovalTargetType",
    "EVENT_TYPES": "EventType",
}

_TIME = "2026-12-02T18:00:00Z"
_DIGEST = "3a" * 32
_HANDSHAKE = {
    "protocol_version": "1.0.0", "port": 49152, "pid": 101, "started_at": _TIME,
    "auth_token": "fixture-local-auth-token",
}
_TASK = {
    "task_id": "task-1", "title": "Write greeting", "description": "Create a new page",
    "target_files": ["hello.html"], "depends_on": [], "acceptance_criteria": ["Renders Hello"],
    "status": "pending", "verification_status": "not_run", "verification_detail": None,
}
_PLAN = {
    "plan_id": "plan-1", "goal": "A greeting page", "tasks": [_TASK], "plan_hash": _DIGEST,
    "workspace_state_hash": _DIGEST, "revision": 1, "approved": False,
}
_EVENT = {
    "event_id": "event-1", "workspace_id": "ws-1", "session_id": "s-1", "run_id": None,
    "seq": 1, "type": "message.delta", "ephemeral": True, "created_at": _TIME,
    "payload": {"message_id": "msg-1", "delta": "مرحبًا\nHello", "metadata": {"chunks": [1, None]}},
}
_TURN = {
    "client_message_id": "client-1", "message": "Create hello.html",
    "mode": "single_file", "approval_policy": "auto_safe",
}
_WIRE_FIXTURES = (
    (protocol.HandshakeInfo, _HANDSHAKE),
    (protocol.WorkspaceRecord, {
        "workspace_id": "ws-1", "name": "Workspace", "path": r"C:\example\workspace",
        "created_at": _TIME, "last_opened_at": None, "available": False,
    }),
    (protocol.ChatMessage, {
        "message_id": "msg-1", "workspace_id": "ws-1", "session_id": "s-1", "run_id": "r-1",
        "role": "assistant", "content": "مرحبًا", "client_message_id": None,
        "token_usage": {"input_tokens": 9, "output_tokens": 3}, "created_at": _TIME,
    }),
    (protocol.PlanTaskItem, _TASK),
    (protocol.PlanSnapshot, _PLAN),
    (protocol.ApprovalRequestRecord, {
        "approval_id": "approval-1", "workspace_id": "ws-1", "session_id": "s-1", "run_id": "r-1",
        "target_type": "install", "summary": "Add declared dependencies", "target_files": ["package.json"],
        "command": "npm install", "plan_hash": None, "workspace_state_hash": _DIGEST, "status": "pending",
        "decided_by": None, "created_at": _TIME, "decided_at": None,
    }),
    (protocol.FileDiffRecord, {
        "path": "hello.html", "state": "written", "change_type": "create", "unified_diff": "+<h1>Hello</h1>\n",
        "pre_sha256": None, "post_sha256": _DIGEST, "verified": False,
    }),
    (protocol.VerificationCheckRecord, {
        "check_id": "check-1", "kind": "unit", "name": "Greeting check", "status": "verified_passed",
        "summary": "Greeting renders", "details": {"exit_code": 0}, "artifacts": ["report.json"],
    }),
    (protocol.ProjectMemoryEntry, {
        "memory_id": "mem-1", "workspace_id": "ws-1", "kind": "decision", "title": "Greeting",
        "content": "Use Hello", "source_type": "explicit_user_decision", "source_path": None,
        "source_sha256": None, "verified": True, "stale": False, "created_at": _TIME, "updated_at": _TIME,
    }),
    (protocol.ServerEventEnvelope, _EVENT),
    (protocol.SubmitTurnRequest, _TURN),
)


def _ts_type(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return {"str": "string", "int": "number", "bool": "boolean"}.get(node.id, node.id)
    if isinstance(node, ast.Constant) and node.value is None:
        return "null"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return f"{_ts_type(node.left)} | {_ts_type(node.right)}"
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "tuple":
        item, ellipsis = node.slice.elts
        if isinstance(ellipsis, ast.Constant) and ellipsis.value is Ellipsis:
            item_type = _ts_type(item)
            return f"({item_type})[]" if isinstance(item, ast.BinOp) else f"{item_type}[]"
    raise AssertionError(f"Unhandled wire annotation: {ast.unparse(node)}")


class ProtocolParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.python = ast.parse((_ROOT / "hivo" / "desktop" / "protocol.py").read_text(encoding="utf-8"))
        cls.typescript = (_ROOT / "apps" / "studio" / "src" / "protocol" / "types.ts").read_text(encoding="utf-8")
        cls.assignments = {
            node.targets[0].id: node.value
            for node in cls.python.body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        }
        cls.classes = {node.name: node for node in cls.python.body if isinstance(node, ast.ClassDef)}

    def ts_constant(self, name: str) -> object:
        match = re.search(rf"^export const {name}\s*=\s*(.*?)\s+as const\b", self.typescript, re.M | re.S)
        self.assertIsNotNone(match, f"Missing TypeScript constant {name}")
        return json.loads(match[1])

    def test_version_matches_package_export_and_wire_types(self) -> None:
        python_version = ast.literal_eval(self.assignments["PROTOCOL_VERSION"])
        self.assertEqual(python_version, "1.0.0")
        self.assertEqual(PROTOCOL_VERSION, python_version)
        self.assertEqual(self.ts_constant("PROTOCOL_VERSION"), python_version)
        self.assertEqual(ast.literal_eval(self.assignments["ProtocolVersion"].slice), python_version)
        self.assertRegex(self.typescript, r"export type ProtocolVersion = typeof PROTOCOL_VERSION;")

    def test_all_constant_tuples_match_literal_and_typescript_types(self) -> None:
        for name, alias in _ENUMS.items():
            with self.subTest(constant=name):
                values = ast.literal_eval(self.assignments[name])
                self.assertIsInstance(values, tuple)
                self.assertEqual(len(values), len(set(values)))
                self.assertEqual(self.ts_constant(name), list(values))
                self.assertEqual(ast.literal_eval(self.assignments[alias].slice), values)
                self.assertRegex(self.typescript, rf"export type {alias} = \(typeof {name}\)\[number\];")

    def test_slash_registry_matches_every_field_and_predicate(self) -> None:
        spec = self.classes["SlashCommandSpec"]
        fields = [node.target.id for node in spec.body if isinstance(node, ast.AnnAssign)]
        commands = self.assignments["SLASH_COMMANDS"]
        self.assertIsInstance(commands, ast.Tuple)
        python_registry = []
        for constructor in commands.elts:
            self.assertIsInstance(constructor, ast.Call)
            self.assertEqual(ast.unparse(constructor.func), "SlashCommandSpec")
            self.assertFalse(constructor.keywords)
            python_registry.append(dict(zip(fields, map(ast.literal_eval, constructor.args), strict=True)))
        self.assertEqual(self.ts_constant("SLASH_COMMANDS"), python_registry)
        self.assertEqual(
            [item["command"] for item in python_registry],
            ["/plan", "/todo", "/diff", "/live", "/trace", "/pause", "/resume", "/cancel",
             "/rollback", "/memory", "/models", "/doctor", "/mode", "/access", "/new", "/clear-memory"],
        )
        for wire, command in zip(python_registry, protocol.SLASH_COMMANDS, strict=True):
            self.assertEqual(command.to_dict(), wire)
            self.assertEqual(protocol.SlashCommandSpec.from_dict(wire), command)

    def test_interfaces_match_required_fields_types_and_nullability(self) -> None:
        for name in ("SlashCommandSpec", *(record.__name__ for record, _ in _WIRE_FIXTURES)):
            with self.subTest(record=name):
                python_fields = {
                    node.target.id: _ts_type(node.annotation)
                    for node in self.classes[name].body if isinstance(node, ast.AnnAssign)
                }
                match = re.search(rf"^export interface {name}\s*\{{(.*?)^\}}", self.typescript, re.M | re.S)
                self.assertIsNotNone(match, f"Missing TypeScript interface {name}")
                ts_fields = {}
                for line in match[1].strip().splitlines():
                    field = re.fullmatch(r"\s*(\w+)\s*:\s*([^;]+);\s*", line)
                    self.assertIsNotNone(field, f"Not a required wire field: {line}")
                    self.assertNotIn(field[1], ts_fields)
                    ts_fields[field[1]] = field[2]
                self.assertEqual(ts_fields, python_fields)
        roles = ast.literal_eval(self.assignments["MessageRole"].slice)
        match = re.search(r"^export type MessageRole = (.+);$", self.typescript, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(tuple(json.loads(role) for role in match[1].split(" | ")), roles)


class WireRecordTests(unittest.TestCase):
    def test_records_round_trip_from_independent_wire_fixtures(self) -> None:
        for record_type, wire in _WIRE_FIXTURES:
            with self.subTest(record=record_type.__name__):
                record = record_type.from_dict(wire)
                self.assertEqual(record.to_dict(), wire)
                decoded = json.loads(protocol.canonical_json(record))
                self.assertEqual(decoded, wire)
                self.assertEqual(record_type.from_dict(decoded), record)

    def test_handshake_rejects_unsupported_versions_before_other_fields(self) -> None:
        for version in ("0.9.9", "2.0.0", "1.0.0-preview", 1, None):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "protocol_version"):
                protocol.HandshakeInfo.from_dict({"protocol_version": version, "new_version_field": True})
        with self.assertRaisesRegex(ValueError, "protocol_version"):
            protocol.HandshakeInfo(**dict(_HANDSHAKE, protocol_version="2.0.0"))

    def test_handshake_validates_endpoint_and_does_not_log_the_token_in_repr(self) -> None:
        for port in (0, 65536, True, "49152"):
            with self.subTest(port=port), self.assertRaisesRegex(ValueError, "port"):
                protocol.HandshakeInfo.from_dict(dict(_HANDSHAKE, port=port))
        for port in (1, 65535):
            self.assertEqual(protocol.HandshakeInfo.from_dict(dict(_HANDSHAKE, port=port)).port, port)
        with self.assertRaisesRegex(ValueError, "pid"):
            protocol.HandshakeInfo.from_dict(dict(_HANDSHAKE, pid=0))
        with self.assertRaisesRegex(ValueError, "auth_token"):
            protocol.HandshakeInfo.from_dict(dict(_HANDSHAKE, auth_token=" "))
        self.assertNotIn(_HANDSHAKE["auth_token"], repr(protocol.HandshakeInfo.from_dict(_HANDSHAKE)))

    def test_nested_plan_is_typed_and_frozen(self) -> None:
        plan = protocol.PlanSnapshot.from_dict(_PLAN)
        self.assertIsInstance(plan.tasks[0], protocol.PlanTaskItem)
        self.assertEqual(plan.tasks[0].target_files, ("hello.html",))
        with self.assertRaises(FrozenInstanceError):
            plan.approved = True
        invalid_task = dict(_TASK, verification_status="finished")
        with self.assertRaisesRegex(ValueError, "verification_status"):
            protocol.PlanSnapshot.from_dict(dict(_PLAN, tasks=[invalid_task]))
        with self.assertRaisesRegex(ValueError, "target_files"):
            protocol.PlanTaskItem.from_dict(dict(_TASK, target_files="hello.html"))

    def test_rejects_unknown_enums(self) -> None:
        fields = (
            (protocol.ChatMessage, "role"),
            (protocol.ApprovalRequestRecord, "target_type"),
            (protocol.FileDiffRecord, "state"),
            (protocol.VerificationCheckRecord, "status"),
            (protocol.ServerEventEnvelope, "type"),
            (protocol.SubmitTurnRequest, "mode"),
            (protocol.SubmitTurnRequest, "approval_policy"),
        )
        fixtures = dict(_WIRE_FIXTURES)
        for record, field in fields:
            with self.subTest(record=record.__name__, field=field), self.assertRaisesRegex(ValueError, field):
                record.from_dict(dict(fixtures[record], **{field: "not_a_wire_enum"}))

    def test_requires_exact_fields_including_nullable_fields(self) -> None:
        missing = dict(_EVENT)
        del missing["run_id"]
        with self.assertRaisesRegex(ValueError, "missing fields: run_id"):
            protocol.ServerEventEnvelope.from_dict(missing)
        with self.assertRaisesRegex(ValueError, "unexpected fields"):
            protocol.SubmitTurnRequest.from_dict(dict(_TURN, extra=True))
        with self.assertRaisesRegex(ValueError, "must be a JSON object"):
            protocol.SubmitTurnRequest.from_dict([_TURN])

    def test_sequence_requires_safe_integer_and_rejects_bool_and_coercion(self) -> None:
        for seq in (-1, 2**53, True, 1.0, "1", None):
            with self.subTest(seq=seq), self.assertRaisesRegex(ValueError, "seq"):
                protocol.ServerEventEnvelope.from_dict(dict(_EVENT, seq=seq))
        for seq in (0, 2**53 - 1):
            self.assertEqual(protocol.ServerEventEnvelope.from_dict(dict(_EVENT, seq=seq)).seq, seq)
        with self.assertRaisesRegex(ValueError, "ephemeral"):
            protocol.ServerEventEnvelope.from_dict(dict(_EVENT, ephemeral=1))

    def test_payload_is_a_detached_json_object_and_keeps_delta_content(self) -> None:
        chunks = [1, None]
        envelope = protocol.ServerEventEnvelope.from_dict(dict(_EVENT, payload={"chunks": chunks}))
        chunks.append(2)
        exported = envelope.to_dict()
        exported["payload"]["chunks"].append(3)
        self.assertEqual(envelope.to_dict()["payload"], {"chunks": [1, None]})
        text = protocol.canonical_json(protocol.ServerEventEnvelope.from_dict(_EVENT))
        self.assertNotIn("\n", text)
        self.assertEqual(json.loads(text)["payload"]["delta"], "مرحبًا\nHello")
        with self.assertRaisesRegex(ValueError, "payload"):
            protocol.ServerEventEnvelope.from_dict(dict(_EVENT, payload=[]))
        with self.assertRaisesRegex(ValueError, "finite"):
            protocol.ServerEventEnvelope.from_dict(dict(_EVENT, payload={"bad": float("nan")}))


class ProtocolHelperTests(unittest.TestCase):
    def test_json_is_compact_deterministic_and_preserves_utf8(self) -> None:
        expected = '{"a":{"a":null,"z":true},"z":["مرحبًا",1]}'
        left = protocol.canonical_json({"z": ("مرحبًا", 1), "a": {"z": True, "a": None}})
        right = protocol.canonical_json({"a": {"a": None, "z": True}, "z": ["مرحبًا", 1]})
        self.assertEqual(left, expected)
        self.assertEqual(right, expected)
        self.assertEqual(protocol.sha256_hex(left), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(
            protocol.sha256_hex(b"abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )

    def test_strict_json_rejects_unsupported_values(self) -> None:
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                protocol.canonical_json({"nested": [value]})
        for value in ({1: "number key"}, {"set": {"item"}}, {"bytes": b"raw"}):
            with self.subTest(value=value), self.assertRaises(TypeError):
                protocol.canonical_json(value)
        with self.assertRaises(UnicodeEncodeError):
            protocol.canonical_json("\ud800")
        circular = []
        circular.append(circular)
        with self.assertRaisesRegex(ValueError, "Circular"):
            protocol.canonical_json(circular)

    def test_redacts_credentials_without_changing_newline_boundaries(self) -> None:
        text = (
            "before\r\nAuthorization: Basic ZmFrZS10b2tlbg==\r\n\n"
            "bearer\tfixture.jwt+v/1=, keep this\n"
            "a=sk-sample-secret b=gsk_sample_secret\r\nc=nvapi-sample-secret d=AIzafake_key_01\n"
            "after\n"
        )
        expected = (
            "before\r\nAuthorization: [REDACTED]\r\n\n"
            "bearer\t[REDACTED], keep this\n"
            "a=[REDACTED] b=[REDACTED]\r\nc=[REDACTED] d=[REDACTED]\n"
            "after\n"
        )
        redacted = protocol.redact_sensitive_text(text)
        self.assertEqual(redacted, expected)
        self.assertEqual(protocol.redact_sensitive_text(redacted), redacted)

    def test_redacts_quoted_headers_without_consuming_other_fields_or_blank_lines(self) -> None:
        text = '{"authorization":"Basic secret", "other":"visible"}\nAuthorization: \t\r\ntask-list\n'
        expected = '{"authorization":"[REDACTED]", "other":"visible"}\nAuthorization: \t\r\ntask-list\n'
        self.assertEqual(protocol.redact_sensitive_text(text), expected)


if __name__ == "__main__":
    unittest.main()
