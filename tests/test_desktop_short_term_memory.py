"""Offline tests for desktop chat state and full-payload compaction."""

from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy

from hivo.desktop.short_term_memory import (
    ShortTermContextState,
    ShortTermMemoryManager,
    build_budgeted_messages,
    estimate_serialized_payload_chars,
)


def _wire_size(system_prompt, messages, tools=None):
    return len(system_prompt) + len(json.dumps(messages, ensure_ascii=False)) + (
        0 if tools is None else len(json.dumps(tools, ensure_ascii=False))
    )


def _call(call_id, arguments="{}"):
    return {"id": call_id, "type": "function", "function": {"name": "inspect", "arguments": arguments}}


def _assistant(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def _tool(call_id, content):
    return {"role": "tool", "tool_call_id": call_id, "name": "inspect", "content": content}


def _state(**fields):
    return ShortTermContextState("session", "workspace", **{
        "goal": "Repair the report exporter",
        "constraints": ("Do not change existing filenames", "Keep offline mode"),
        "next_step": "Verify Unicode exports",
        **fields,
    })


class ShortTermContextStateTests(unittest.TestCase):
    def test_round_trip_through_sqlite_without_private_reasoning(self):
        state = _state(
            goal="Repair the <think>hidden goal\n<think>nested secret</think></think>report exporter",
            constraints=("Keep offline mode", "Keep filenames<THINK>unfinished secret"),
            decisions=("Use UTF-8<Think>hidden decision</Think>",),
            compacted_summary="Export works.<think>hidden check</think> Next: verify.",
        )
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE TABLE short_term_context (state_json TEXT NOT NULL)")
            connection.execute("INSERT INTO short_term_context VALUES (?)", (state.to_json(),))
            stored, = connection.execute("SELECT state_json FROM short_term_context").fetchone()
        for forbidden in ("think", "hidden", "secret", "reasoning_content"):
            self.assertNotIn(forbidden, stored.casefold())
        self.assertEqual(ShortTermContextState.from_json(stored), state)
        self.assertEqual(json.loads(stored), {
            "session_id": "session",
            "workspace_id": "workspace",
            "goal": "Repair the report exporter",
            "constraints": ["Keep offline mode", "Keep filenames"],
            "decisions": ["Use UTF-8"],
            "next_step": "Verify Unicode exports",
            "compacted_summary": "Export works. Next: verify.",
        })

    def test_deserializing_legacy_fields_scrubs_reasoning_and_detaches_arrays(self):
        data = _state().to_dict()
        data["reasoning_content"] = {"content": "do not retain this"}
        data["next_step"] = "Check<think>not for memory</think> export"
        state = ShortTermContextState.from_dict(data)
        data["constraints"].append("not in the immutable state")
        state.to_dict()["constraints"].clear()
        self.assertEqual(state.constraints, ("Do not change existing filenames", "Keep offline mode"))
        self.assertEqual(state.next_step, "Check export")
        self.assertNotIn("reasoning_content", state.to_dict())
        with self.assertRaises((TypeError, ValueError)):
            ShortTermContextState.from_dict({**data, "constraints": "not an array"})


class ShortTermMemoryManagerTests(unittest.TestCase):
    def assert_complete_tool_groups(self, messages):
        pending = set()
        for message in messages:
            if message["role"] == "tool":
                self.assertIn(message["tool_call_id"], pending)
                pending.remove(message["tool_call_id"])
            else:
                self.assertFalse(pending, "A tool exchange ended before all results arrived")
                if message["role"] == "assistant":
                    pending.update(call["id"] for call in message.get("tool_calls", ()))
        self.assertFalse(pending, "The outgoing payload ended with an incomplete exchange")

    def test_exact_estimate_includes_nested_calls_ids_metadata_and_schemas(self):
        system = 'System prompt with "quotes", a newline\n and caf\u00e9.'
        messages = [
            _assistant(_call("call:\u00e9\\1", json.dumps({"data": 'quoted "\u00e9"\n' * 40}))),
            _tool("call:\u00e9\\1", "line\nresult"),
        ]
        messages[0]["metadata"] = {"nested": [{"value": "a\tb"}]}
        tools = [{"type": "function", "function": {"name": "inspect", "description": "sch\u00e9ma\n"}}]
        for schemas in (None, [], tools):
            with self.subTest(schemas=schemas):
                self.assertEqual(
                    estimate_serialized_payload_chars(system, messages, schemas),
                    _wire_size(system, messages, schemas),
                )
        self.assertGreater(
            estimate_serialized_payload_chars(system, messages, tools),
            estimate_serialized_payload_chars(system, [{"role": "assistant", "content": None}]),
        )

    def test_massive_tool_call_arguments_do_not_bypass_the_budget(self):
        system, prompt, limit = "Answer accurately.", "What changed?", 1_200
        tools = [{"type": "function", "function": {"name": "inspect", "description": "s" * 240}}]
        history = [
            {"role": "user", "content": "Earlier export check"},
            _assistant(_call("huge", json.dumps({"data": 'x\\"\n' * 20_000}))),
            _tool("huge", "Small earlier <think>private older trace</think>observation"),
            _assistant(_call("small")),
            _tool("small", "The new export passed"),
        ]
        original = deepcopy(history)
        self.assertLess(sum(len(message.get("content") or "") for message in history), limit)
        self.assertGreater(_wire_size(system, history, tools), limit)
        manager = ShortTermMemoryManager()
        result = manager.build_budgeted_messages(
            system, _state(), history, prompt, max_payload_chars=limit, tools=tools,
        )
        self.assertLessEqual(_wire_size(system, result, tools), limit)
        self.assertEqual(
            manager.estimate_serialized_payload_chars(system, result, tools), _wire_size(system, result, tools),
        )
        self.assert_complete_tool_groups(result)
        self.assertEqual([msg for msg in result if msg["role"] == "tool"], [history[-1]])
        self.assertIn(history[-2], result)
        self.assertIn("[STRUCTURAL SUMMARY]", result[1]["content"])
        self.assertNotIn("private older trace", json.dumps(result))
        self.assertEqual(history, original)
        self.assertEqual(result, manager.build_budgeted_messages(
            system, _state(), history, prompt, max_payload_chars=limit, tools=tools,
        ))

    def test_large_recent_observation_is_shortened_without_splitting_parallel_calls(self):
        old = {"role": "user", "content": "Older question " + ("x" * 3_000)}
        calls = _assistant(_call("large", '{"file":"report.txt"}'), _call("tiny"))
        large = _tool("large", 'escaped \\ " \n \u00e9 ' * 4_000)
        tiny = _tool("tiny", "checksum: ok")
        history = [old, calls, large, tiny]
        result = build_budgeted_messages("System", _state(), history, "Check it", max_payload_chars=1_500)

        self.assertLessEqual(_wire_size("System", result), 1_500)
        self.assert_complete_tool_groups(result)
        self.assertNotIn(old, result)
        self.assertIn(calls, result)
        results = [message for message in result if message["role"] == "tool"]
        self.assertEqual([message["tool_call_id"] for message in results], ["large", "tiny"])
        self.assertEqual(results[1], tiny)
        self.assertEqual(results[0]["name"], large["name"])
        self.assertIn("truncated", results[0]["content"].lower())
        self.assertLess(len(results[0]["content"]), len(large["content"]))
        self.assertIn("Older question", result[1]["content"])

    def test_malformed_exchanges_never_emit_orphaned_or_partial_results(self):
        valid = [_assistant(_call("a"), _call("b")), _tool("b", "B"), _tool("a", "A")]
        history = [
            _tool("orphan", "No preceding call"),
            valid[0],
            valid[1],
            _tool("unrelated", "Not a result for a or b"),
            valid[2],
            _assistant(_call("partial"), _call("missing")),
            _tool("partial", "Cannot replay just one result"),
            _assistant(_call("duplicate")),
            _tool("duplicate", "First result"),
            _tool("duplicate", "Duplicate result"),
            {"role": "assistant", "content": "Done"},
            _tool("missing", "Too late to complete an earlier batch"),
        ]
        result = build_budgeted_messages("System", _state(), history, "Continue")
        self.assert_complete_tool_groups(result)
        self.assertEqual(result[2:-1], valid + [{"role": "assistant", "content": "Done"}])

    def test_history_and_anchor_are_public_but_current_prompt_is_verbatim(self):
        history = [{
            "role": "assistant",
            "content": "Public answer<think>private trace</think>",
            "reasoning_content": "provider trace",
            "thinking": "private provider trace",
            "metadata": {"reasoning_content": "nested trace", "public": True},
        }]
        state = _state(
            decisions=("Use UTF-8",), compacted_summary="Prior summary<think>memory trace</think>",
        )
        prompt = "  Discuss the literal <think> tag, not the previous task.\r\n\t"
        result = build_budgeted_messages("System", state, history, prompt)
        anchor = result[1]
        self.assertEqual(anchor["role"], "user")
        self.assertIn("[CHAT CONTEXT]", anchor["content"])
        self.assertIn("current user request", anchor["content"])
        for text in (state.goal, *state.constraints, *state.decisions, state.next_step, "Prior summary"):
            self.assertIn(text, anchor["content"])
        self.assertEqual(
            result[2], {"role": "assistant", "content": "Public answer", "metadata": {"public": True}},
        )
        self.assertNotIn("trace", json.dumps(result[:-1]))
        self.assertIn("reasoning_content", history[0])
        self.assertEqual(result[-1], {"role": "user", "content": prompt})

    def test_pinned_context_fits_at_exact_budget_and_failure_is_explicit_below_it(self):
        system = 'Preserve this line\n"and this one".'
        prompt = "\t current instruction \r\n\u2603 "
        tools = [{"type": "function", "function": {"name": "inspect", "parameters": {"type": "object"}}}]
        minimum = build_budgeted_messages(system, _state(), [], prompt, tools=tools)
        exact = _wire_size(system, minimum, tools)
        state = _state(decisions=("A" * 10_000,), compacted_summary="stale " * 10_000)
        history = [_assistant(_call("a")), _tool("a", "earlier result")]
        result = build_budgeted_messages(system, state, history, prompt, max_payload_chars=exact, tools=tools)
        self.assertEqual(_wire_size(system, result, tools), exact)
        self.assertEqual(result, minimum)
        self.assertEqual(result[0], {"role": "system", "content": system})
        self.assertEqual(result[-1]["content"], prompt)
        for text in (state.goal, *state.constraints, state.next_step):
            self.assertIn(text, result[1]["content"])
        with self.assertRaisesRegex(ValueError, "budget"):
            build_budgeted_messages(system, state, history, prompt, max_payload_chars=exact - 1, tools=tools)


if __name__ == "__main__":
    unittest.main()
