"""Offline behavior checks for the desktop event and submission boundaries."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from queue import Empty, Queue
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from weakref import ref

from hivo.desktop.event_bus import IdempotentSubmissionRegistry, InMemoryEventStore, SessionEventBus
from hivo.desktop.protocol import ServerEventEnvelope


_WAIT = 5


def _drain(events: Queue[ServerEventEnvelope]) -> list[ServerEventEnvelope]:
    pending = []
    while True:
        try:
            pending.append(events.get_nowait())
        except Empty:
            return pending


class _ObservedStore:
    def __init__(self):
        self.memory = InMemoryEventStore()
        self.appends = []
        self.reads = []

    def append_event(self, workspace_id, session_id, run_id, event_type, payload):
        self.appends.append((session_id, event_type))
        return self.memory.append_event(workspace_id, session_id, run_id, event_type, payload)

    def list_events_after(self, session_id, after_seq):
        self.reads.append((session_id, after_seq))
        return self.memory.list_events_after(session_id, after_seq)


class _PausedReplayStore(_ObservedStore):
    def __init__(self):
        super().__init__()
        self.snapshot_taken = Event()
        self.release_replay = Event()

    def append_event(self, workspace_id, session_id, event_type, payload, *, run_id=None):
        return super().append_event(workspace_id, session_id, run_id, event_type, payload)

    def list_events_after(self, session_id, after_seq):
        events = super().list_events_after(session_id, after_seq)
        if (session_id, after_seq) == ("session", 1):
            self.snapshot_taken.set()
            if not self.release_replay.wait(_WAIT):
                raise TimeoutError("test did not release replay")
        return events[::-1]


class SessionEventBusTests(unittest.TestCase):
    def test_two_windows_receive_exact_replay_and_overlapping_live_publish(self):
        store = _PausedReplayStore()
        bus = SessionEventBus(store)
        bus.publish("workspace", "session", "run", "message.created", {"content": "Hello"})
        bus.publish("workspace", "session", "run", "tool.completed", {"kind": "install"})
        bus.publish("workspace", "session", "run", "step.rationale", {"summary": "Verified"})
        first = bus.subscribe("session")
        publishing = Event()

        def publish_during_replay():
            publishing.set()
            return bus.publish("workspace", "session", "run", "message.completed", {"content": "Done"})

        with ThreadPoolExecutor(max_workers=3) as pool:
            reconnect = pool.submit(bus.subscribe, "session", 1)
            try:
                self.assertTrue(store.snapshot_taken.wait(_WAIT))
                live = pool.submit(publish_during_replay)
                self.assertTrue(publishing.wait(_WAIT))
                other_session = pool.submit(bus.publish, "workspace", "other", None, "run.status", {})
                self.assertEqual(other_session.result(timeout=_WAIT).seq, 1)
                with self.assertRaises(TimeoutError):
                    live.result(timeout=0.1)
            finally:
                store.release_replay.set()
            second = reconnect.result(timeout=_WAIT)
            self.assertEqual(live.result(timeout=_WAIT).seq, 4)

        delta = bus.publish("workspace", "session", "next-run", "message.delta", {"delta": "Next"})
        bus.publish("workspace", "session", "next-run", "run.status", {"status": "running"})
        stored = store.memory.list_events_after("session", 0)
        self.assertEqual([event.seq for event in stored], [1, 2, 3, 4, 5])
        self.assertEqual(delta.seq, 4)
        live_history = [*stored[:4], delta, stored[4]]
        self.assertEqual(_drain(first), live_history)
        self.assertEqual(_drain(second), live_history[1:])
        self.assertEqual(store.reads, [("session", 0), ("session", 1)])
        self.assertEqual(
            [kind for session, kind in store.appends if session == "session"],
            ["message.created", "tool.completed", "step.rationale", "message.completed", "run.status"],
        )

    def test_deltas_never_call_persistence_and_only_durable_events_replay(self):
        store = _ObservedStore()
        bus = SessionEventBus(store)
        window = bus.subscribe("session")

        def delta(text):
            before = list(store.reads), list(store.appends)
            event = bus.publish("workspace", "session", "run", "message.delta", {"delta": text})
            self.assertEqual((store.reads, store.appends), before)
            return event

        lead = delta("prelude")
        created = bus.publish("workspace", "session", "run", "message.created", {"message_id": "m"})
        first = delta("one")
        second = delta(" two")
        content = "one two\n\u062a\u0645"
        done = bus.publish("workspace", "session", "run", "message.completed", {"content": content})
        trail = delta("postlude")

        events = _drain(window)
        self.assertEqual(events, [lead, created, first, second, done, trail])
        self.assertEqual([(event.seq, event.ephemeral) for event in events], [
            (0, True), (1, False), (1, True), (1, True), (2, False), (2, True),
        ])
        self.assertEqual(len({event.event_id for event in events}), 6)
        self.assertEqual([first.payload["delta"], second.payload["delta"]], ["one", " two"])
        self.assertEqual(done.payload["content"], content)
        self.assertEqual(_drain(SessionEventBus(store).subscribe("session")), [created, done])
        self.assertEqual(store.appends, [("session", "message.created"), ("session", "message.completed")])

    def test_first_reconnect_at_or_ahead_of_head_uses_real_durable_cursor(self):
        for cursor in (2, 99):
            with self.subTest(cursor=cursor):
                store = _ObservedStore()
                store.memory.append_event("workspace", "session", "run", "message.created", {})
                store.memory.append_event("workspace", "session", "run", "message.completed", {})
                bus = SessionEventBus(store)
                window = bus.subscribe("session", cursor)
                self.assertEqual(_drain(window), [])
                reads_before = list(store.reads)
                delta = bus.publish(
                    "workspace", "session", "next-run", "message.delta", {"delta": "next"}, ephemeral=True,
                )
                self.assertEqual(store.reads, reads_before)
                self.assertEqual(store.appends, [])
                self.assertEqual(delta.seq, 2)
                completed = bus.publish("workspace", "session", "next-run", "message.completed", {})
                self.assertEqual(completed.seq, 3)
                self.assertEqual(_drain(window), [delta, completed])

    def test_publish_redacts_nested_credentials_before_storage_and_isolates_payloads(self):
        store = InMemoryEventStore()
        bus = SessionEventBus(store)
        first = bus.subscribe("session")
        second = bus.subscribe("session")
        payload = {
            "trace": ["Authorization: Basic synthetic-fixture\r\nnext line", {"key": "sk-fake-fixture"}],
            "headers": {"aUtHoRiZaTiOn": "Basic synthetic-fixture", "api_key": "opaque-test-value"},
            "exit_code": 0,
        }
        raw_payload = deepcopy(payload)
        expected = {
            "trace": ["Authorization: [REDACTED]\r\nnext line", {"key": "[REDACTED]"}],
            "headers": {"aUtHoRiZaTiOn": "[REDACTED]", "api_key": "[REDACTED]"},
            "exit_code": 0,
        }
        event = bus.publish("workspace", "session", "run", "tool.completed", payload)
        self.assertEqual(payload, raw_payload)
        self.assertEqual(event.payload, expected)
        first_event = first.get_nowait()
        self.assertEqual(first_event.payload, expected)
        first_event.payload["headers"]["api_key"] = "local-edit"
        event.payload["trace"].clear()
        self.assertEqual(second.get_nowait().payload, expected)
        self.assertEqual(store.list_events_after("session", 0)[0].payload, expected)

    def test_unsubscribe_drops_only_that_queue_without_losing_replay(self):
        bus = SessionEventBus()
        removed = bus.subscribe("session")
        sibling = bus.subscribe("session")
        bus.unsubscribe("other", removed)
        first = bus.publish("workspace", "session", "run", "message.created", {})
        bus.unsubscribe("session", removed)
        bus.unsubscribe("session", removed)
        second = bus.publish("workspace", "session", "run", "message.completed", {})
        self.assertEqual(_drain(removed), [first])
        self.assertEqual(_drain(sibling), [first, second])
        removed_ref = ref(removed)
        del removed
        self.assertIsNone(removed_ref())
        bus.unsubscribe("session", sibling)
        unseen_delta = bus.publish("workspace", "session", "run", "message.delta", {"delta": "discarded"})
        self.assertEqual(unseen_delta.seq, 2)
        self.assertEqual(_drain(bus.subscribe("session", 1)), [second])

    def test_failed_or_invalid_durable_publish_does_not_change_live_cursor(self):
        store = _ObservedStore()
        bus = SessionEventBus(store)
        window = bus.subscribe("session")
        first = bus.publish("workspace", "session", "run", "message.created", {})
        with patch.object(store, "append_event", side_effect=OSError("failed write")):
            with self.assertRaisesRegex(OSError, "failed write"):
                bus.publish("workspace", "session", "run", "message.completed", {})
        with self.assertRaisesRegex(ValueError, "Only message.delta"):
            bus.publish("workspace", "session", "run", "run.status", {}, ephemeral=True)
        with self.assertRaisesRegex(ValueError, "Unknown desktop event"):
            bus.publish("workspace", "session", "run", "not.an.event", {})
        for invalid_cursor in (-1, True, 1 << 53):
            with self.subTest(after_seq=invalid_cursor), self.assertRaisesRegex(ValueError, "after_seq"):
                bus.subscribe("session", invalid_cursor)
        self.assertEqual(store.reads, [("session", 0)])
        delta = bus.publish("workspace", "session", "run", "message.delta", {"delta": "still live"})
        second = bus.publish("workspace", "session", "run", "message.completed", {})
        self.assertEqual((delta.seq, second.seq), (1, 2))
        self.assertEqual(_drain(window), [first, delta, second])
        self.assertEqual(store.memory.list_events_after("session", 0), [first, second])
        self.assertEqual(store.appends, [("session", "message.created"), ("session", "message.completed")])


class IdempotentSubmissionRegistryTests(unittest.TestCase):
    def test_concurrent_double_click_reserves_and_starts_exactly_one_run(self):
        registry = IdempotentSubmissionRegistry()
        ready = Barrier(2)
        factory_calls = Queue()
        started_runs = Queue()
        release_factory = Event()

        def allocate():
            factory_calls.put("allocation")
            if not release_factory.wait(_WAIT):
                raise TimeoutError("test did not release allocator")
            return "first-run"

        def submit():
            ready.wait(timeout=_WAIT)
            result = registry.get_or_create("session", "client-message", allocate)
            if not result[1]:
                started_runs.put(result[0])
            return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(submit) for _ in range(2)]
            try:
                self.assertEqual(factory_calls.get(timeout=_WAIT), "allocation")
                with self.assertRaises(Empty):
                    factory_calls.get(timeout=0.1)
            finally:
                release_factory.set()
            results = [attempt.result(timeout=_WAIT) for attempt in attempts]

        self.assertCountEqual(results, [("first-run", False), ("first-run", True)])
        self.assertEqual(started_runs.get_nowait(), "first-run")
        with self.assertRaises(Empty):
            started_runs.get_nowait()

    def test_reservations_are_scoped_by_both_ids_and_reject_invalid_ids(self):
        registry = IdempotentSubmissionRegistry()
        with self.assertRaises(ValueError):
            registry.get_or_create("session", " ")
        with self.assertRaises(ValueError):
            registry.get_or_create("session", "client-message", lambda: "")
        keys = [("session", "client-message"), ("session", "other-message"), ("other", "client-message")]
        results = [registry.get_or_create(*key) for key in keys]
        self.assertEqual(len({run_id for run_id, _ in results}), 3)
        self.assertTrue(all(not existed for _, existed in results))
        self.assertEqual(registry.get_or_create(*keys[0]), (results[0][0], True))


if __name__ == "__main__":
    unittest.main()
