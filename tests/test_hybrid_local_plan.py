"""Controlled local-plan runs; only the Ollama client is scripted."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hivo.hybrid.dispatch_policy import DispatchApproval, DispatchPlan, InterfaceContract, LeafContract
from hivo.hybrid.local_plan import LocalPlanStop, run_local_plan
from hivo.providers import ModelResponse
from hivo.tools.base import ERR_PATH_SECURITY


_SEED = b"def seed():\n    return 7  # IMPLEMENTATION_NOT_IN_HANDOFF\n"
_USE = b"from seed import seed\n\ndef use():\n    return seed() + 1\n"


def _leaf(name, path, *prerequisites):
    return LeafContract(
        name, (path,),
        (InterfaceContract(path, f"{name}()", "no arguments", "int"),),
        (f"{name}() returns a positive integer.",),
        (f"private-grader-{name}",), prerequisites,
    )


def _draft(body):
    return ModelResponse(content=f"```python\n{body.decode('utf-8')}```", finish_reason="stop")


def _action(tool, **arguments):
    return ModelResponse(content=json.dumps({"tool": tool, "arguments": arguments}), finish_reason="stop")


class _ScriptedClient:
    def __init__(self, *responses):
        self._responses = iter(responses)
        self.calls = []

    def chat(self, messages, **options):
        self.calls.append((tuple(dict(message) for message in messages), options))
        return next(self._responses)


class LocalPlanTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="local-plan-fixture-", dir=".")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        (self.root / "untouched.txt").write_bytes(b"keep\r\n")
        self.seed = _leaf("seed", "seed.py")
        self.consumer = _leaf("use", "use.py", "seed")

    def _run(self, client, *leaves, **kwargs):
        options = {
            "plan": DispatchPlan(leaves),
            "tasks": {leaf.leaf_id: f"Implement {leaf.leaf_id}." for leaf in leaves},
            "checks": {f"private-grader-{leaf.leaf_id}": lambda _: True for leaf in leaves},
            "integration_check": lambda _: self.fail("Integration ran without verified leaves."),
            "revision": lambda: "fixture-r1",
            "model": "pinned:local",
            **kwargs,
        }
        with patch("hivo.hybrid.local.create_client", return_value=client) as factory:
            result = run_local_plan(self.root, **options)
        for call in factory.call_args_list:
            endpoint = call.args[0]
            self.assertEqual(endpoint.provider_type, "ollama")
            self.assertEqual(endpoint.model, "pinned:local")
            self.assertFalse(endpoint.think)
        return result

    def test_syntax_valid_wrong_producer_is_rolled_back_before_consumer_or_root(self):
        client = _ScriptedClient(_draft(b"def seed():\n    return 99\n"))
        result = self._run(
            client, self.consumer, self.seed,
            checks={"private-grader-seed": lambda item: item.files["seed.py"] == _SEED,
                    "private-grader-use": lambda _: self.fail("Unverified prerequisite was dispatched.")},
        )
        self.assertEqual(result.status, "failed")
        self.assertIs(result.stop_reason, LocalPlanStop.LEAF_CHECK_FAILED)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.receipts, ())
        self.assertEqual(result.rolled_back, ("seed.py",))
        self.assertEqual(set(path.name for path in self.root.iterdir()), {"untouched.txt"})
        self.assertEqual((self.root / "untouched.txt").read_bytes(), b"keep\r\n")

    def test_verified_dependency_handoff_is_declarative_and_root_gets_exact_bytes(self):
        client = _ScriptedClient(_draft(_SEED), _draft(_USE))
        observed = []

        def verify_seed(item):
            observed.append(item.contract.leaf_id)
            return item.files == {"seed.py": _SEED} and item.modified_files == ("seed.py",)

        def verify_use(item):
            observed.append(item.contract.leaf_id)
            return item.files == {"seed.py": _SEED, "use.py": _USE} and item.revision == "fixture-r1"

        def integrate(files):
            observed.append("root")
            with self.assertRaises(TypeError):
                files["seed.py"] = b"tampered"
            return files == {"seed.py": _SEED, "use.py": _USE} and all(
                (self.root / name).read_bytes() == data for name, data in files.items()
            )

        result = self._run(
            client, self.consumer, self.seed,
            checks={"private-grader-seed": verify_seed, "private-grader-use": verify_use},
            integration_check=integrate,
        )
        self.assertEqual(result.status, "verified")
        self.assertIs(result.stop_reason, LocalPlanStop.COMPLETED)
        self.assertEqual(observed, ["seed", "use", "root"])
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(tuple(receipt.leaf_id for receipt in result.receipts), ("seed", "use"))
        self.assertEqual(result.receipts[1].dependency_fingerprints, (("seed", result.receipts[0].fingerprint),))
        first, second = (messages[-1]["content"] for messages, _ in client.calls)
        self.assertNotIn("use.py", first)
        self.assertIn("seed.py", second)
        self.assertIn("seed() returns a positive integer.", second)
        self.assertIn("no arguments", second)
        self.assertNotIn("IMPLEMENTATION_NOT_IN_HANDOFF", second)
        self.assertNotIn("private-grader", second)
        self.assertEqual((self.root / "use.py").read_bytes(), _USE)
        self.assertEqual((self.root / "untouched.txt").read_bytes(), b"keep\r\n")

    def test_opt_in_retry_rejects_staged_producer_before_any_installation(self):
        wrong = b"def seed():\n    return 99\n"
        client = _ScriptedClient(_draft(wrong), _draft(_SEED), _draft(_USE))
        observed = []

        def verify_seed(item):
            candidate = item.files["seed.py"]
            if candidate == wrong:
                self.assertFalse((self.root / "seed.py").exists())
                self.assertFalse((self.root / "use.py").exists())
            observed.append(candidate)
            return candidate == _SEED

        result = self._run(
            client, self.consumer, self.seed, retry_rejected_drafts=True,
            checks={"private-grader-seed": verify_seed,
                    "private-grader-use": lambda item: item.files["seed.py"] == _SEED},
            integration_check=lambda files: files == {"seed.py": _SEED, "use.py": _USE},
        )
        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual(observed, [wrong, _SEED, _SEED])
        self.assertEqual(len(client.calls), 3)
        self.assertNotIn("temperature", client.calls[0][1])
        self.assertEqual(client.calls[1][1]["temperature"], 0.25)
        self.assertNotIn("temperature", client.calls[2][1])
        self.assertEqual((self.root / "seed.py").read_bytes(), _SEED)
        self.assertEqual((self.root / "use.py").read_bytes(), _USE)

    def test_public_retry_hint_is_bound_to_the_failed_staged_check(self):
        wrong = b"def seed():\n    return -1\n"
        failed_hint = "Return a positive integer from seed()."
        other_hint = "Preserve the expected callable interface."
        second = replace(self.seed, check_ids=("private-grader-seed", "private-grader-interface"))
        client = _ScriptedClient(_draft(wrong), _draft(_SEED), _draft(_USE))
        checked = []

        def verify_seed(item):
            candidate = item.files["seed.py"]
            checked.append(candidate)
            if candidate == wrong:
                self.assertFalse((self.root / "seed.py").exists())
                self.assertFalse((self.root / "use.py").exists())
            return candidate == _SEED

        result = self._run(
            client, second, self.consumer, retry_rejected_drafts=True,
            checks={"private-grader-seed": verify_seed, "private-grader-interface": lambda _: True,
                    "private-grader-use": lambda item: item.files["seed.py"] == _SEED},
            public_check_hints={"private-grader-seed": failed_hint, "private-grader-interface": other_hint},
            integration_check=lambda files: files == {"seed.py": _SEED, "use.py": _USE},
        )
        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual(checked, [wrong, _SEED, _SEED])
        first, retry, consumer = (str(messages) for messages, _ in client.calls)
        self.assertNotIn(failed_hint, first)
        self.assertIn(failed_hint, retry)
        self.assertNotIn(other_hint, retry)
        self.assertNotIn(failed_hint, consumer)
        self.assertNotIn("private-grader", first + retry + consumer)
        self.assertEqual((self.root / "use.py").read_bytes(), _USE)

    def test_invalid_public_hint_configuration_stops_before_dispatch(self):
        client = _ScriptedClient()
        for enabled, hints in (
            (False, {"private-grader-seed": "Public text."}),
            (True, {"undeclared-check": "Public text."}),
            (True, {"private-grader-seed": "Newline\nnot allowed."}),
        ):
            with self.subTest(enabled=enabled, hints=hints):
                result = self._run(
                    client, self.seed, retry_rejected_drafts=enabled, public_check_hints=hints,
                )
                self.assertIs(result.stop_reason, LocalPlanStop.INVALID_CONFIGURATION)
        self.assertEqual(client.calls, [])
        self.assertEqual(set(path.name for path in self.root.iterdir()), {"untouched.txt"})

    def test_multiple_failed_staged_checks_aggregate_distinct_hints(self):
        wrong_both = b"def seed():\n    return -2\n"
        wrong_even = b"def seed():\n    return 8\n"
        pos_hint = "Return a positive integer from seed()."
        odd_hint = "Ensure seed() returns an odd integer."
        multi = replace(
            self.seed,
            check_ids=("private-check-unmapped", "private-check-pos", "private-check-odd", "private-check-dup"),
        )
        evaluated = []

        def record(cid, predicate):
            def _check(item):
                candidate = item.files["seed.py"]
                evaluated.append((cid, candidate))
                return predicate(candidate)

            return _check

        client = _ScriptedClient(_draft(wrong_both), _draft(wrong_even), _draft(_SEED), _draft(_USE))
        result = self._run(
            client, multi, self.consumer, retry_rejected_drafts=True,
            checks={
                "private-check-unmapped": record("private-check-unmapped", lambda c: c in (wrong_even, _SEED)),
                "private-check-pos": record("private-check-pos", lambda c: c in (wrong_even, _SEED)),
                "private-check-odd": record("private-check-odd", lambda c: c == _SEED),
                "private-check-dup": record("private-check-dup", lambda c: c in (wrong_even, _SEED)),
                "private-grader-use": lambda item: item.files["seed.py"] == _SEED,
            },
            public_check_hints={
                "private-check-pos": pos_hint,
                "private-check-odd": odd_hint,
                "private-check-dup": pos_hint,
            },
            integration_check=lambda files: files == {"seed.py": _SEED, "use.py": _USE},
        )
        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual(
            [cid for cid, candidate in evaluated if candidate == wrong_both],
            list(multi.check_ids),
        )
        first_retry = client.calls[1][0][-1]["content"]
        second_retry = client.calls[2][0][-1]["content"]
        self.assertIn(f"Public obligation: {pos_hint} | {odd_hint}\n", first_retry)
        self.assertEqual(first_retry.count(pos_hint), 1)
        self.assertIn(f"Public obligation: {odd_hint}\n", second_retry)
        self.assertNotIn(pos_hint, second_retry)
        all_prompts = "\n".join(str(messages) for messages, _ in client.calls)
        self.assertNotIn("private-check", all_prompts)
        self.assertNotIn("private-grader", all_prompts)

    def test_combined_public_retry_hints_exceeding_limit_are_cleanly_bounded(self):
        wrong = b"def seed():\n    return -2\n"
        long_a = "Obligation A: " + ("alpha " * 26).strip() + "."
        long_b = "Obligation B: " + ("bravo " * 26).strip() + "."
        long_c = "Obligation C: " + ("charlie " * 22).strip() + "."
        cases = (
            (long_a, long_b, long_c, f"{long_a} | Obligation B: "),
            ("X" * 315, "Second hint.", "Third hint.", "X" * 315 + "..."),
            ("Y" * 320, "Second hint.", "Third hint.", "Y" * 317 + "..."),
        )
        long_leaf = replace(
            self.seed,
            check_ids=("private-long-a", "private-long-b", "private-long-c"),
        )
        for first_hint, second_hint, third_hint, expected_prefix in cases:
            with self.subTest(first_len=len(first_hint)):
                self.assertGreater(len(f"{first_hint} | {second_hint} | {third_hint}"), 320)
                client = _ScriptedClient(_draft(wrong), _draft(_SEED))
                result = self._run(
                    client, long_leaf, retry_rejected_drafts=True,
                    checks={cid: (lambda item: item.files["seed.py"] == _SEED) for cid in long_leaf.check_ids},
                    public_check_hints={
                        "private-long-a": first_hint,
                        "private-long-b": second_hint,
                        "private-long-c": third_hint,
                    },
                    integration_check=lambda files: files == {"seed.py": _SEED},
                )
                self.assertEqual(result.status, "verified", result.error)
                retry_prompt = client.calls[1][0][-1]["content"]
                obligation_line = next(
                    line.removeprefix("Public obligation: ")
                    for line in retry_prompt.splitlines()
                    if line.startswith("Public obligation: ")
                )
                self.assertLessEqual(len(obligation_line), 320)
                self.assertEqual(obligation_line, obligation_line.strip())
                self.assertTrue(obligation_line.isprintable())
                self.assertTrue(obligation_line.startswith(expected_prefix))
                self.assertTrue(obligation_line.endswith("..."))
                self.assertNotIn(" |...", obligation_line)
                self.assertNotIn("private-long", "\n".join(str(messages) for messages, _ in client.calls))
                (self.root / "seed.py").unlink()

    def test_include_prerequisite_sources_exposes_fenced_verified_sources_when_opted_in(self):
        fenced_seed = (
            b'DOC = "Example: ```py\\nseed()\\n```"\n'
            b"def seed():\n"
            b"    return 7  # IMPLEMENTATION_IN_OPT_IN_HANDOFF\n"
        )
        opt_in_client = _ScriptedClient(_draft(fenced_seed), _draft(_USE))
        opt_in_res = self._run(
            opt_in_client, self.seed, self.consumer,
            include_prerequisite_sources=True,
            checks={
                "private-grader-seed": lambda item: item.files["seed.py"] == fenced_seed,
                "private-grader-use": lambda item: item.files["use.py"] == _USE,
            },
            integration_check=lambda files: files == {"seed.py": fenced_seed, "use.py": _USE},
        )
        self.assertEqual(opt_in_res.status, "verified", opt_in_res.error)
        producer_prompt = opt_in_client.calls[0][0][-1]["content"]
        consumer_prompt = opt_in_client.calls[1][0][-1]["content"]
        self.assertNotIn("Verified prerequisite files in workspace", producer_prompt)
        expected_header = (
            "Verified prerequisite files in workspace (READ-ONLY DATA — already loaded/available; "
            "import or call their exact exports/globals/DOM IDs directly and NEVER redefine, shadow, "
            "or copy them into your file):\n"
        )
        self.assertIn(expected_header, consumer_prompt)
        self.assertIn(
            f"File: seed.py\n````\n{fenced_seed.decode('utf-8')}````",
            consumer_prompt,
        )
        self.assertNotIn("private-grader", producer_prompt + consumer_prompt)

    def test_include_prerequisite_sources_enforces_size_caps_and_bool_config(self):
        invalid_client = _ScriptedClient()
        for bad_flag in (1, 0, "true", None):
            with self.subTest(include_prerequisite_sources=bad_flag):
                bad_res = self._run(invalid_client, self.seed, include_prerequisite_sources=bad_flag)
                self.assertIs(bad_res.stop_reason, LocalPlanStop.INVALID_CONFIGURATION)
        self.assertEqual(invalid_client.calls, [])
        self.assertEqual(set(path.name for path in self.root.iterdir()), {"untouched.txt"})

        oversized_body = ("# OVERSIZED_BODY_OMITTED\n" + "x = 1\n" * 420).encode("utf-8")
        self.assertGreater(len(oversized_body.decode("utf-8")), 2400)
        dep_a_body = ("# DEP_A_INCLUDED\n" + "a = 1\n" * 350).encode("utf-8")
        dep_b_body = ("# DEP_B_INCLUDED\n" + "b = 2\n" * 350).encode("utf-8")
        dep_c_body = ("# DEP_C_OMITTED_BY_TOTAL_CAP\n" + "c = 3\n" * 350).encode("utf-8")
        for body in (dep_a_body, dep_b_body, dep_c_body):
            self.assertLessEqual(len(body.decode("utf-8")), 2400)

        leaf_over = _leaf("oversized", "oversized.py")
        leaf_a = _leaf("dep_a", "dep_a.py")
        leaf_b = _leaf("dep_b", "dep_b.py")
        leaf_c = _leaf("dep_c", "dep_c.py")
        leaf_join = _leaf("join", "join.py", "oversized", "dep_a", "dep_b", "dep_c")
        join_body = b"def join():\n    return 1\n"
        bounded_client = _ScriptedClient(
            _draft(oversized_body), _draft(dep_a_body), _draft(dep_b_body), _draft(dep_c_body), _draft(join_body),
        )
        bounded_res = self._run(
            bounded_client, leaf_over, leaf_a, leaf_b, leaf_c, leaf_join,
            include_prerequisite_sources=True,
            integration_check=lambda files: files["join.py"] == join_body,
        )
        self.assertEqual(bounded_res.status, "verified", bounded_res.error)
        join_prompt = bounded_client.calls[-1][0][-1]["content"]
        self.assertIn("oversized()", join_prompt)
        self.assertNotIn("OVERSIZED_BODY_OMITTED", join_prompt)
        self.assertIn("DEP_A_INCLUDED", join_prompt)
        self.assertIn("DEP_B_INCLUDED", join_prompt)
        self.assertNotIn("DEP_C_OMITTED_BY_TOTAL_CAP", join_prompt)
        prereq_section = "\n\nVerified prerequisite files in workspace" + join_prompt.split(
            "\n\nVerified prerequisite files in workspace", 1,
        )[1]
        self.assertLessEqual(len(prereq_section), 6000)

    def test_review_is_host_only_and_worker_cannot_write_a_neighbor(self):
        def deny(request):
            return DispatchApproval(
                request.packet_fingerprint, request.revision, request.precondition_fingerprint, "deny",
            )

        client = _ScriptedClient()
        for approval, code in ((None, LocalPlanStop.APPROVAL_REQUIRED), (deny, LocalPlanStop.APPROVAL_DENIED)):
            with self.subTest(code=code):
                result = self._run(client, self.seed, mode="review", approval_provider=approval)
                self.assertIs(result.stop_reason, code)
        self.assertEqual(client.calls, [])

        target = _leaf("seed", "seed.txt")
        forbidden = _action("write_file", path="untouched.txt", content="clobbered", overwrite=True)
        client = _ScriptedClient(forbidden, forbidden)
        result = self._run(client, target)
        self.assertIs(result.stop_reason, LocalPlanStop.WORKER_FAILED)
        self.assertEqual(result.receipts, ())
        worker = result.leaf_results[0][1]
        self.assertEqual(worker.worker.error_code, ERR_PATH_SECURITY)
        self.assertEqual((self.root / "untouched.txt").read_bytes(), b"keep\r\n")
        self.assertFalse((self.root / "seed.txt").exists())

    def test_review_mode_does_not_inherit_authority_from_an_earlier_auto_run(self):
        created = self._run(
            _ScriptedClient(_draft(_SEED)), self.seed, mode="auto",
            integration_check=lambda files: files == {"seed.py": _SEED},
        )
        self.assertEqual(created.status, "verified", created.error)

        unapproved = _ScriptedClient()
        reviewed = self._run(unapproved, self.seed, mode="review")
        self.assertIs(reviewed.stop_reason, LocalPlanStop.APPROVAL_REQUIRED)
        self.assertEqual(unapproved.calls, [])
        self.assertEqual(reviewed.receipts, ())
        self.assertEqual((self.root / "seed.py").read_bytes(), _SEED)

    def test_invalid_fences_or_remote_model_stop_before_any_inference(self):
        client = _ScriptedClient()
        for leaf in (
            replace(self.seed, target_files=("seed.py", "spare.py")),
            replace(self.seed, allow_delete=True),
        ):
            with self.subTest(contract=leaf):
                self.assertIs(self._run(client, leaf).stop_reason, LocalPlanStop.INVALID_PLAN)
        remote = self._run(client, self.seed, base_url="https://example.invalid")
        self.assertIs(remote.stop_reason, LocalPlanStop.INVALID_CONFIGURATION)
        cloud = self._run(client, self.seed, model="example:cloud")
        self.assertIs(cloud.stop_reason, LocalPlanStop.INVALID_CONFIGURATION)
        self.assertEqual(client.calls, [])
        self.assertEqual(set(path.name for path in self.root.iterdir()), {"untouched.txt"})

    def test_dependency_changed_during_review_cannot_spawn_the_consumer(self):
        client = _ScriptedClient(_draft(_SEED))
        external = b"def seed():\n    return 71\n"
        reviewed = []

        def approve(request):
            reviewed.append(request.leaf_id)
            if request.leaf_id == "use":
                (self.root / "seed.py").write_bytes(external)
            return DispatchApproval(
                request.packet_fingerprint, request.revision, request.precondition_fingerprint, "approve",
            )

        result = self._run(
            client, self.seed, self.consumer, mode="review", approval_provider=approve,
            checks={"private-grader-seed": lambda item: item.files["seed.py"] == _SEED,
                    "private-grader-use": lambda _: self.fail("A stale dependency was dispatched.")},
        )
        self.assertIs(result.stop_reason, LocalPlanStop.DEPENDENCY_STALE)
        self.assertEqual(reviewed, ["seed", "use"])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.rollback_conflicts, ("seed.py",))
        self.assertEqual((self.root / "seed.py").read_bytes(), external)
        self.assertFalse((self.root / "use.py").exists())

    def test_independent_root_rejection_restores_exact_old_bytes_and_removes_new_file(self):
        original = b"\xef\xbb\xbfprevious value\r\n"
        (self.root / "seed.txt").write_bytes(original)
        seed = _leaf("seed", "seed.txt")
        consumer = _leaf("use", "new/use.txt", "seed")
        final = ModelResponse(content='{"final":"The worker claims all tests passed."}', finish_reason="stop")
        client = _ScriptedClient(
            _action("write_file", path="seed.txt", content="7\n", overwrite=True), final,
            _action("write_file", path="new/use.txt", content="15\n"), final,
        )
        graded = []

        def independent_root(files):
            graded.append(dict(files))
            return int(files["new/use.txt"]) == 2 * int(files["seed.txt"])

        result = self._run(
            client, seed, consumer, integration_check=independent_root,
            checks={"private-grader-seed": lambda item: int(item.files["seed.txt"]) > 0,
                    "private-grader-use": lambda item: int(item.files["new/use.txt"]) > 0},
        )
        self.assertIs(result.stop_reason, LocalPlanStop.INTEGRATION_FAILED)
        self.assertEqual(graded, [{"seed.txt": b"7\r\n", "new/use.txt": b"15\n"}])
        self.assertEqual(result.receipts, ())
        self.assertEqual(result.rolled_back, ("new/use.txt", "seed.txt"))
        self.assertEqual(result.rollback_conflicts, ())
        self.assertEqual((self.root / "seed.txt").read_bytes(), original)
        self.assertEqual(set(path.name for path in self.root.iterdir()), {"seed.txt", "untouched.txt"})

    def test_rollback_does_not_remove_a_replaced_output_even_if_bytes_match(self):
        client = _ScriptedClient(_draft(_SEED), _draft(_USE))
        replaced = []

        def change_during_root(files):
            other = self.root / "external.py"
            other.write_bytes(files["seed.py"])
            other.replace(self.root / "seed.py")
            replaced.append((self.root / "seed.py").stat().st_ino)
            return False

        result = self._run(client, self.seed, self.consumer, integration_check=change_during_root)
        self.assertIs(result.stop_reason, LocalPlanStop.INTEGRATION_FAILED)
        self.assertEqual(result.rolled_back, ("use.py",))
        self.assertEqual(result.rollback_conflicts, ("seed.py",))
        self.assertFalse((self.root / "use.py").exists())
        self.assertEqual((self.root / "seed.py").read_bytes(), _SEED)
        self.assertEqual((self.root / "seed.py").stat().st_ino, replaced[0])

    def test_deadline_after_trusted_leaf_check_stops_plan_and_rolls_back(self):
        now = [100.0]
        client = _ScriptedClient(_draft(_SEED))

        def expire(_):
            now[0] = 106.0
            return True

        with patch("hivo.hybrid.local_plan.time.monotonic", side_effect=lambda: now[0]):
            result = self._run(
                client, self.seed, self.consumer, max_elapsed_sec=5.0,
                checks={"private-grader-seed": expire, "private-grader-use": lambda _: False},
            )
        self.assertIs(result.stop_reason, LocalPlanStop.DEADLINE_EXCEEDED)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.rolled_back, ("seed.py",))
        self.assertEqual(set(path.name for path in self.root.iterdir()), {"untouched.txt"})
