"""Offline checks for v2 behavioral coverage and the worker handoff boundary."""

import ipaddress
import json
from pathlib import Path
from types import MappingProxyType
import unittest
from urllib.parse import urlsplit

from hivo.hybrid.obligations_and_packets import (
    bound_worker_packet,
    extract_prompt_obligations,
    validate_obligation_coverage,
    validate_requirement_ownership,
)
from hivo.providers import EndpointConfig


def _check(obligation, targets=(), steps=()):
    return {"obligation_id": obligation.obligation_id, "target_files": targets, "steps": steps}


def _count(expected):
    return {"action": "assert_text", "selector": "#count", "expected": expected}


_CLICK = {"action": "click", "selector": "#increment"}
_RELOAD = {"action": "reload"}


class BehavioralCoverageTests(unittest.TestCase):
    def test_extracts_source_spans_and_compound_obligations(self):
        clauses = (
            'Create `index.html`, "assets/my styles.css", and `src\\toggle.js`.',
            "Click the button to increment the count in `index.html`.",
            "Toggle the setting and persist it in localStorage after a page reload.",
        )
        prompt = "  " + "\n  ".join(clauses) + "\nSee https://example.test/click.html."
        obligations = extract_prompt_obligations(prompt)
        self.assertEqual([o.kind for o in obligations], ["file", "interaction", "persistence"])
        self.assertEqual(tuple(prompt[start:end] for start, end in (o.source_span for o in obligations)), clauses)
        self.assertEqual(obligations[0].target_files, ("index.html", "assets/my styles.css", "src/toggle.js"))
        self.assertFalse(obligations[0].requires_state_change)
        self.assertFalse(obligations[1].requires_reload)
        self.assertTrue(obligations[2].requires_reload)
        self.assertTrue(obligations[2].requires_state_change)
        self.assertEqual(len({o.obligation_id for o in obligations}), len(clauses))
        self.assertEqual(extract_prompt_obligations(prompt), obligations)

    def test_interaction_rejects_inert_or_unrelated_checks(self):
        obligations = extract_prompt_obligations("Click the increment button in index.html to update the count.")
        obligation, = obligations
        for steps in ((), (_CLICK,), (_count("0"), _CLICK, _count("0")),
                      (_count("0"), _count("1"), _CLICK)):
            with self.subTest(steps=steps), self.assertRaisesRegex(ValueError, "state-change"):
                validate_obligation_coverage(obligations, [_check(obligation, ["index.html"], steps)])
        changed = (_count("0"), _CLICK, _count("1"))
        with self.assertRaisesRegex(ValueError, "state-change"):
            validate_obligation_coverage(obligations, [
                _check(obligation, ["index.html"]), _check(obligation, ["other.html"], changed),
            ])
        validate_obligation_coverage(obligations, [_check(obligation, ["index.html"], changed)])

    def test_persistence_needs_same_observation_after_reload(self):
        obligations = extract_prompt_obligations("Click to increment the count and persist it across reloads in index.html.")
        obligation, = obligations
        changed = (_count("0"), _CLICK, _count("1"))
        title = {"action": "assert_text", "selector": "h1", "expected": "Counter"}
        for steps in (changed, (*changed, _RELOAD), (*changed, _RELOAD, _count("0")),
                      (*changed, _RELOAD, _CLICK, _count("1")), (*changed, title, _RELOAD, title)):
            with self.subTest(steps=steps), self.assertRaisesRegex(ValueError, "reload verification"):
                validate_obligation_coverage(obligations, [_check(obligation, ["index.html"], steps)])
        validate_obligation_coverage(obligations, [
            _check(obligation, ["index.html"], (*changed, _RELOAD, _count("1"))),
        ])

    def test_refresh_without_interaction_still_requires_a_matching_observation(self):
        obligations = extract_prompt_obligations("The saved count must survive a refresh.")
        obligation, = obligations
        self.assertTrue(obligation.requires_reload)
        self.assertFalse(obligation.requires_state_change)
        with self.assertRaisesRegex(ValueError, "reload verification"):
            validate_obligation_coverage(obligations, [_check(obligation, steps=(_RELOAD, _count("3")))])
        validate_obligation_coverage(obligations, [_check(obligation, steps=(_count("3"), _RELOAD, _count("3")))])

    def test_each_literal_file_must_be_covered_for_its_obligation(self):
        obligations = extract_prompt_obligations("Create index.html and assets/main.css; provide README.md.")
        assets, readme = obligations
        checks = [_check(assets, ["index.html"]), _check(readme, ["README.md", "assets/main.css"])]
        with self.assertRaisesRegex(ValueError, "file-target coverage for: assets/main.css"):
            validate_obligation_coverage(obligations, checks)
        validate_obligation_coverage(obligations, checks + [_check(assets, ["assets\\main.css"])])


class RequirementOwnershipTests(unittest.TestCase):
    def test_all_requirements_need_a_leaf_with_implementation_scope(self):
        allowed = ["src/main.js", "index.html"]
        ids = ["REQ-1", "REQ-2"]
        script = {"requirement_ids": ["REQ-1"], "implementation_paths": ["src\\main.js"]}
        page = {"requirement_ids": ["REQ-2"], "implementation_paths": ["index.html"]}
        for other in ([], [{**page, "role": "parent"}], [{**page, "verification_only": True}],
                      [{"requirement_ids": ["REQ-2"], "verification_targets": ["index.html"]}]):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "unowned requirement IDs: REQ-2"):
                validate_requirement_ownership(ids, [script, *other], allowed)
        validate_requirement_ownership(ids, [script, {**page, "role": "parent"}, page], allowed)

    def test_ownership_rejects_outside_scope_and_unknown_source_ids(self):
        ids = ["REQ-1"]
        assignment = {"requirement_ids": ids, "implementation_paths": ["main.js"]}
        with self.assertRaisesRegex(ValueError, "outside allowed file fence"):
            validate_requirement_ownership(ids, [assignment], ["other/main.js"])
        with self.assertRaisesRegex(ValueError, "workspace-relative"):
            validate_requirement_ownership(ids, [{**assignment, "implementation_paths": ["src/../main.js"]}], ["main.js"])
        with self.assertRaisesRegex(ValueError, "unknown requirement IDs: invented"):
            validate_requirement_ownership(ids, [{**assignment, "requirement_ids": ["REQ-1", "invented"]}], ["main.js"])


def _encoded(packet):
    return json.dumps(packet, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


class WorkerPacketTests(unittest.TestCase):
    def setUp(self):
        self.packet = {
            "task": "  \u0639\u062f\u0651\u0644 the counter.\n",
            "target_files": ["src\\\u0639\u062f\u0627\u062f.js"],
            "verification_hint": "Compare the \u0642\u064a\u0645\u0629 before and after.",
        }

    def test_multibyte_and_escaped_context_compacts_without_losing_contract(self):
        context = ('\u0639\u062f\u0627\u062f "\u2705"\n\\ ' * 1000)
        original = {**self.packet, "context": context, "leaf_id": "counter"}
        limit = 340
        self.assertGreater(len(_encoded(original)), limit)
        bounded = bound_worker_packet(MappingProxyType(original), max_utf8_bytes=limit,
                                      allowed_paths=["src/\u0639\u062f\u0627\u062f.js"])
        wire = _encoded(bounded)
        self.assertLessEqual(len(wire), limit)
        self.assertEqual(json.loads(wire.decode("utf-8", errors="strict")), bounded)
        for key in ("task", "target_files", "verification_hint", "leaf_id"):
            self.assertEqual(bounded[key], original[key])
        self.assertEqual(original["context"], context)
        prefix = bounded["context"].removesuffix("\u2026")
        self.assertGreater(len(prefix), 0)
        self.assertLess(len(prefix), len(context))
        self.assertTrue(context.startswith(prefix))
        longer = {**bounded, "context": context[:len(prefix) + 1] + "\u2026"}
        self.assertGreater(len(_encoded(longer)), limit)

    def test_fits_exact_byte_budget_or_compacts_only_optional_context(self):
        exact = len(_encoded(self.packet))
        self.assertEqual(bound_worker_packet(self.packet, max_utf8_bytes=exact), self.packet)
        self.assertEqual(bound_worker_packet({**self.packet, "context": "extra"}, max_utf8_bytes=exact), self.packet)
        with self.assertRaisesRegex(ValueError, "without context exceeds"):
            bound_worker_packet({**self.packet, "context": "extra"}, max_utf8_bytes=exact - 1)

    def test_fence_is_exact_and_rejects_escaping_aliases(self):
        for path in ("src/other.js", "src/counter.js.bak", "other/counter.js"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "outside allowed file fence"):
                bound_worker_packet({**self.packet, "target_files": [path]}, allowed_paths=["src/counter.js"])
        for path in ("src/../counter.js", "src\\..\\counter.js", "/src/counter.js", "C:counter.js",
                     "\\\\server\\share\\counter.js", "src/counter.js:stream", "src/counter.js. ", "src/NUL.txt"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "workspace-relative"):
                bound_worker_packet({**self.packet, "target_files": [path]}, allowed_paths=["src/counter.js"])
        with self.assertRaisesRegex(ValueError, "outside allowed file fence"):
            bound_worker_packet(self.packet, allowed_paths=[])

    def test_malformed_packet_cannot_be_compacted_into_validity(self):
        for fields, reason in (({"context": "\ud800"}, "valid UTF-8 JSON"),
                               ({"task": " "}, "nonempty task"),
                               ({"target_files": "src/main.js"}, "must be a sequence"),
                               ({"target_files": []}, "explicit target_files")):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, reason):
                bound_worker_packet({**self.packet, **fields})


class HybridExampleConfigTests(unittest.TestCase):
    def test_example_matches_endpoint_config_without_inline_credentials(self):
        path = Path(__file__).resolve().parents[1] / "configs" / "hybrid-free.example.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"version", "orchestrator", "worker"})
        self.assertEqual(data["version"], 2)
        cloud = data["orchestrator"]
        self.assertEqual(set(cloud), {"provider_type", "base_url", "model", "api_key_env", "think", "max_tokens"})
        orchestrator = EndpointConfig(**cloud)
        cloud_url = urlsplit(orchestrator.base_url)
        self.assertEqual(orchestrator.provider_type, "openai_compat")
        self.assertEqual(cloud_url.scheme, "https")
        self.assertIsNone(cloud_url.username)
        self.assertFalse(cloud_url.query or cloud_url.fragment)
        self.assertRegex(orchestrator.api_key_env, r"^[A-Z][A-Z0-9_]*_API_KEY$")
        self.assertTrue(orchestrator.model.endswith(":free"))
        self.assertIs(orchestrator.think, True)
        worker_fields = data["worker"]
        self.assertEqual(set(worker_fields), {"provider_type", "base_url", "model", "think", "num_ctx", "max_tokens"})
        worker = EndpointConfig(**worker_fields)
        local_url = urlsplit(worker.base_url)
        self.assertEqual(worker.provider_type, "ollama")
        self.assertEqual((local_url.scheme, local_url.port), ("http", 11434))
        self.assertTrue(ipaddress.ip_address(local_url.hostname).is_loopback)
        self.assertIsNone(local_url.username)
        self.assertFalse(local_url.query or local_url.fragment)
        self.assertIsNone(worker.api_key_env)
        self.assertIn(worker.model, {"qwen3.5:2b-q4_K_M", "qwen2.5-coder:3b"})
        self.assertEqual(worker.num_ctx, 4096)
        self.assertLess(worker.max_tokens, worker.num_ctx)
        self.assertIs(worker.think, False)
