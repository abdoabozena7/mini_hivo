"""Offline stress and restart checks for SQLite-backed desktop event replay."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from queue import Empty
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from hivo.desktop.event_bus import SessionEventBus
from hivo.desktop.protocol import JsonObject, ServerEventEnvelope
from hivo.desktop.storage import DesktopStorage, TurnResult


_ROOT = Path(__file__).resolve().parents[1]
_WORKSPACE = "workspace"
_SESSION = "session"
_WAIT = 15


class SQLiteRecoveryAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = Path(self.enterContext(TemporaryDirectory(prefix=".sqlite-recovery-", dir=_ROOT)))
        self.db_path = fixture / "state.sqlite3"
        self.workspace = fixture / "workspace"
        self.workspace.mkdir()

    def _seed_session(self, store: DesktopStorage) -> None:
        store.upsert_workspace(_WORKSPACE, "Audit workspace", self.workspace)
        store.upsert_session(_SESSION, _WORKSPACE, "Audit session")

    def test_wal_readers_replay_exactly_100_events_during_concurrent_writes(self) -> None:
        writer_count = reader_count = 4
        events_per_writer = 25
        batch_size = 5
        total = writer_count * events_per_writer
        writers = [self.enterContext(DesktopStorage(self.db_path)) for _ in range(writer_count)]
        readers = [self.enterContext(DesktopStorage(self.db_path)) for _ in range(reader_count)]
        self._seed_session(writers[0])
        bus = SessionEventBus(writers[-1])
        first_inserted = Event()
        checked_uncommitted = Barrier(reader_count + 1, timeout=_WAIT)
        checkpoint = Barrier(writer_count + reader_count, timeout=_WAIT)

        def write(worker: int) -> list[ServerEventEnvelope]:
            store = writers[worker]

            def append(index: int) -> ServerEventEnvelope:
                payload: JsonObject = {"index": worker * events_per_writer + index}
                if worker == writer_count - 1:
                    return bus.publish(_WORKSPACE, _SESSION, None, "message.created", payload)
                return store.append_event(_WORKSPACE, _SESSION, None, "message.created", payload)

            written = []
            if worker == 0:
                with store.write_transaction() as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                    written.append(append(0))
                    first_inserted.set()
                    checked_uncommitted.wait()
            else:
                self.assertTrue(first_inserted.wait(_WAIT), "writer did not insert the first event")

            for limit in range(batch_size, events_per_writer + 1, batch_size):
                written.extend(append(index) for index in range(len(written), limit))
                checkpoint.wait()
                # Readers catch up to this commit boundary before the next batch starts.
                checkpoint.wait()
            return written

        def read(store: DesktopStorage) -> list[ServerEventEnvelope]:
            self.assertTrue(first_inserted.wait(_WAIT), "writer did not insert the first event")
            self.assertEqual(store.list_events_after(_SESSION, 0), [], "uncommitted event was visible")
            checked_uncommitted.wait()
            seen = []

            def catch_up() -> None:
                cursor = len(seen)
                events = store.list_events_after(_SESSION, cursor)
                self.assertEqual([event.seq for event in events], list(range(cursor + 1, cursor + len(events) + 1)))
                seen.extend(events)

            committed_per_batch = writer_count * batch_size
            for expected in range(committed_per_batch, total + 1, committed_per_batch):
                catch_up()
                checkpoint.wait()
                catch_up()
                self.assertEqual(len(seen), expected)
                checkpoint.wait()
            self.assertEqual(store.list_events_after(_SESSION, total), [])
            return seen

        with ThreadPoolExecutor(max_workers=writer_count + reader_count) as pool:
            writes = [pool.submit(write, worker) for worker in range(writer_count)]
            reads = [pool.submit(read, store) for store in readers]
            try:
                for future in as_completed([*writes, *reads], timeout=2 * _WAIT):
                    future.result()
            except BaseException:
                first_inserted.set()
                checked_uncommitted.abort()
                checkpoint.abort()
                raise

        written = sorted((event for future in writes for event in future.result()), key=lambda event: event.seq)
        self.assertEqual([event.seq for event in written], list(range(1, total + 1)))
        self.assertCountEqual([event.payload["index"] for event in written], range(total))
        self.assertEqual(writers[0].list_events_after(_SESSION, 0), written)
        for reader, future in enumerate(reads):
            with self.subTest(reader=reader):
                self.assertEqual(future.result(), written)

    def test_three_reopens_resume_durable_replay_without_gaps_or_deltas(self) -> None:
        initial_events = 4
        with DesktopStorage(self.db_path) as store:
            self._seed_session(store)
            bus = SessionEventBus(store)
            history = [
                bus.publish(_WORKSPACE, _SESSION, None, "message.completed", {"content": f"Initial {number}"})
                for number in range(initial_events)
            ]

        for restart in range(1, 4):
            with self.subTest(restart=restart), DesktopStorage(self.db_path) as reopened:
                head = initial_events + restart - 1
                persisted = reopened.list_events_after(_SESSION, 0)
                self.assertEqual([event.seq for event in persisted], list(range(1, head + 1)))
                self.assertEqual(persisted, history)

                bus = SessionEventBus(reopened)
                cursor = head - 2
                subscriber = bus.subscribe(_SESSION, after_seq=cursor)
                delta = bus.publish(_WORKSPACE, _SESSION, None, "message.delta", {"delta": "transient"})
                event = bus.publish(
                    _WORKSPACE, _SESSION, None, "message.completed", {"content": f"After restart {restart}"},
                )
                self.assertTrue(delta.ephemeral)
                self.assertEqual((delta.seq, event.seq), (head, head + 1))
                expected = [*history[cursor:], delta, event]
                self.assertEqual([subscriber.get_nowait() for _ in expected], expected)
                with self.assertRaises(Empty):
                    subscriber.get_nowait()

                history.append(event)
                self.assertEqual(reopened.list_events_after(_SESSION, cursor), history[cursor:])
                self.assertEqual(reopened.list_events_after(_SESSION, head + 1), [])

    def test_client_message_id_retry_after_reopen_preserves_original_turn(self) -> None:
        with DesktopStorage(self.db_path) as store:
            self._seed_session(store)
            original = store.append_user_message_and_create_run(_WORKSPACE, _SESSION, "client-1", "Original prompt")
            self.assertTrue(original.created)
            completed = store.save_run_state(original.run.run_id, status="completed")
            session = store.get_session(_SESSION)

        with DesktopStorage(self.db_path) as reopened:
            retry = reopened.append_user_message_and_create_run(
                _WORKSPACE, _SESSION, "client-1", "Replacement prompt", "inspect", "plan_approval",
                run_id="replacement-run", message_id="replacement-message",
            )
            self.assertEqual(retry, TurnResult(original.message, completed, created=False))
            self.assertEqual(reopened.get_session(_SESSION), session)
            self.assertEqual(reopened.list_messages(_SESSION), [original.message])
            self.assertEqual(reopened.list_runs(_SESSION), [completed])

            fresh = reopened.append_user_message_and_create_run(_WORKSPACE, _SESSION, "client-2", "A new prompt")
            self.assertTrue(fresh.created)
            self.assertEqual(reopened.list_messages(_SESSION), [original.message, fresh.message])
            self.assertEqual(reopened.list_runs(_SESSION), [completed, fresh.run])


if __name__ == "__main__":
    unittest.main()
