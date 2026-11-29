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
