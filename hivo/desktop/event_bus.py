"""Ordered durable replay and live delivery for desktop sessions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from operator import attrgetter
from queue import Queue
from threading import Lock
from typing import Protocol, cast
from uuid import uuid4

from .project_memory import strip_think_blocks
from .protocol import EVENT_TYPES, EventType, JsonObject, JsonValue, ServerEventEnvelope, redact_sensitive_text


class _EventStore(Protocol):
    def append_event(
        self, workspace_id: str, session_id: str, *, run_id: str | None,
        event_type: EventType, payload: JsonObject,
    ) -> ServerEventEnvelope: ...

    def list_events_after(self, session_id: str, after_seq: int) -> list[ServerEventEnvelope]: ...


def _new_event(
    workspace_id: str, session_id: str, run_id: str | None, event_type: EventType,
    payload: JsonObject, *, seq: int, ephemeral: bool,
) -> ServerEventEnvelope:
    return ServerEventEnvelope(
        event_id=uuid4().hex, workspace_id=workspace_id, session_id=session_id, run_id=run_id,
        seq=seq, type=event_type, ephemeral=ephemeral, created_at=datetime.now(UTC).isoformat(),
        payload=payload,
    )


_MAX_SEQ = (1 << 53) - 1
_SECRET_FIELDS = frozenset({"authorization", "proxy-authorization", "api-key", "apikey", "x-api-key"})


def _redact_payload(payload: JsonObject) -> JsonObject:
    ancestors: set[int] = set()

    def redact(value: JsonValue) -> JsonValue:
        if type(value) is str:
            return redact_sensitive_text(strip_think_blocks(value))
        if not isinstance(value, (Mapping, list, tuple)):
            return value
        identity = id(value)
        if identity in ancestors:
            raise ValueError("Circular JSON data")
        ancestors.add(identity)
        try:
            if isinstance(value, Mapping):
                return {
                    key: (
                        "[REDACTED]"
                        if type(key) is str and key.strip().lower().replace("_", "-") in _SECRET_FIELDS
                        else redact(item)
                    )
                    for key, item in value.items()
                }
            return [redact(item) for item in value]
        finally:
            ancestors.remove(identity)

    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a JSON object")
    return cast(JsonObject, redact(payload))


class InMemoryEventStore:
    """Standalone durable-event backend with the same per-session sequence contract."""

    def __init__(self) -> None:
        self._events: dict[str, list[ServerEventEnvelope]] = {}
        self._lock = Lock()

    def append_event(
        self, workspace_id: str, session_id: str, run_id: str | None,
        event_type: EventType, payload: JsonObject,
    ) -> ServerEventEnvelope:
        if event_type == "message.delta":
            raise ValueError("message.delta must not be persisted")
        with self._lock:
            events = self._events.setdefault(session_id, [])
            event = _new_event(
                workspace_id, session_id, run_id, event_type, payload,
                seq=len(events) + 1, ephemeral=False,
            )
            events.append(event)
        return deepcopy(event)

    def list_events_after(self, session_id: str, after_seq: int) -> list[ServerEventEnvelope]:
        with self._lock:
            events = self._events.get(session_id, [])[max(0, after_seq):]
        return deepcopy(events)


@dataclass(slots=True)
class _SessionState:
    lock: Lock = field(default_factory=Lock)
    durable_seq: int | None = None
    # Each subscriber maps to the highest durable seq it already received through replay.
    subscribers: dict["_EventQueue", int] = field(default_factory=dict)


class _EventQueue(Queue):
    """Bounded subscriber queue: a full queue sheds its oldest delta instead of blocking publishers."""

    detached = False

    def offer(self, event: ServerEventEnvelope) -> bool:
        """Enqueue without blocking; False means a durable event did not fit and the queue must detach."""
        with self.mutex:
            if self._qsize() >= self.maxsize:
                for index, queued in enumerate(self.queue):
                    if queued.ephemeral:
                        del self.queue[index]
                        self.unfinished_tasks -= 1
                        break
                else:
                    return event.ephemeral
            self._put(event)
            self.unfinished_tasks += 1
            self.not_empty.notify()
            return True


class SessionEventBus:
    """Use one bus for all live publishers and subscribers to a session.

    The backend must assign the next per-session sequence atomically and return
    only durable events on replay. This bus learns the durable cursor on
    subscribe or durable publish. A delta before either has no recipients and
    uses sequence zero rather than accessing the backend.

    Subscriber queues hold at most ``SUBSCRIBER_QUEUE_SIZE`` events. When one is full the oldest
    queued delta is dropped; if a durable event still does not fit the subscriber is detached so
    the client can reconnect from its last durable cursor (a replay longer than the queue is
    truncated the same way). When the store reports an open write transaction on the calling
    thread (``in_write_transaction``/``defer_until_commit``), delivery happens only after that
    transaction commits and without any bus lock held by the writer, so a publisher holding the
    storage lock never waits on a bus lock. ``subscribe()`` must not be called inside such a transaction.
    """

    SUBSCRIBER_QUEUE_SIZE = 2048

    def __init__(self, store: _EventStore | None = None) -> None:
        self._store = store if store is not None else InMemoryEventStore()
        self._sessions: dict[str, _SessionState] = {}
        self._sessions_lock = Lock()

    def _session(self, session_id: str) -> _SessionState:
        with self._sessions_lock:
            state = self._sessions.get(session_id)
            if state is None:
                state = self._sessions[session_id] = _SessionState()
            return state

    def _in_store_transaction(self) -> bool:
        probe = getattr(self._store, "in_write_transaction", None)
        return callable(probe) and bool(probe())

    @staticmethod
    def _fan_out(state: _SessionState, event: ServerEventEnvelope) -> None:
        """Deliver to subscribers; the caller holds ``state.lock``."""
        if not event.ephemeral:
            state.durable_seq = max(state.durable_seq or 0, event.seq)
        for subscriber, joined_at in list(state.subscribers.items()):
            if subscriber.detached:
                del state.subscribers[subscriber]
            elif (event.ephemeral or event.seq > joined_at) and not subscriber.offer(deepcopy(event)):
                subscriber.detached = True
                del state.subscribers[subscriber]

    def publish(
        self, workspace_id: str, session_id: str, run_id: str | None,
        event_type: EventType, payload: JsonObject, *, ephemeral: bool | None = None,
    ) -> ServerEventEnvelope:
        """Persist and fan out an event, or deliver a delta without calling the backend."""
        if event_type not in EVENT_TYPES:
            raise ValueError("Unknown desktop event type")
        is_delta = event_type == "message.delta"
        if ephemeral is not None and (type(ephemeral) is not bool or ephemeral != is_delta):
            raise ValueError("Only message.delta events are ephemeral")
        if not is_delta:
            payload = _redact_payload(payload)

        state = self._session(session_id)
        if self._in_store_transaction():
            if is_delta:
                event = _new_event(
                    workspace_id, session_id, run_id, event_type, payload,
                    seq=state.durable_seq or 0, ephemeral=True,
                )
            else:
                event = self._store.append_event(
                    workspace_id, session_id, run_id=run_id, event_type=event_type, payload=payload,
                )
            sent = deepcopy(event)

            def deliver() -> None:
                with state.lock:
                    self._fan_out(state, sent)

            self._store.defer_until_commit(deliver)
            return event if is_delta else deepcopy(event)

        with state.lock:
            if is_delta:
                event = _new_event(
                    workspace_id, session_id, run_id, event_type, payload,
                    seq=state.durable_seq or 0, ephemeral=True,
                )
            else:
                event = self._store.append_event(
                    workspace_id, session_id, run_id=run_id, event_type=event_type, payload=payload,
                )
            self._fan_out(state, event)
            return event if is_delta else deepcopy(event)

    def subscribe(self, session_id: str, after_seq: int = 0) -> Queue[ServerEventEnvelope]:
        """Queue missed durable events, then join live delivery without a gap."""
        if type(after_seq) is not int or not 0 <= after_seq <= _MAX_SEQ:
            raise ValueError("after_seq must be a non-negative safe integer")
        if self._in_store_transaction():
            raise RuntimeError("subscribe() must not be called inside a storage write transaction")
        state = self._session(session_id)
        subscriber = _EventQueue(maxsize=self.SUBSCRIBER_QUEUE_SIZE)
        with state.lock:
            events = sorted(self._store.list_events_after(session_id, after_seq), key=attrgetter("seq"))
            if events:
                state.durable_seq = events[-1].seq
            elif state.durable_seq is None:
                # A reconnect cursor can be at or beyond the head; it is not the head itself.
                history = self._store.list_events_after(session_id, 0) if after_seq else []
                state.durable_seq = max((event.seq for event in history), default=0)
            fits = True
            for event in events:
                if not subscriber.offer(deepcopy(event)):
                    fits = False
                    break
            if fits:
                state.subscribers[subscriber] = events[-1].seq if events else (state.durable_seq or 0)
            else:
                subscriber.detached = True
        return subscriber

    def unsubscribe(self, session_id: str, subscriber: Queue[ServerEventEnvelope]) -> None:
        """Stop future delivery; events already queued remain available to the caller."""
        with self._sessions_lock:
            state = self._sessions.get(session_id)
        if state is None or subscriber not in state.subscribers:
            return
        subscriber.detached = True  # lock-free, so callers inside a storage transaction never block
        if not self._in_store_transaction():
            with state.lock:
                state.subscribers.pop(subscriber, None)  # type: ignore[arg-type]


class IdempotentSubmissionRegistry:
    """Process-local reservation of one run per (session, client message) pair."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._run_ids: dict[tuple[str, str], str] = {}

    def get_or_create(
        self, session_id: str, client_message_id: str, run_id_factory: Callable[[], str] | None = None,
    ) -> tuple[str, bool]:
        """Return (run_id, already_existed); only the False caller may start the run.

        The optional factory must allocate an ID only, not execute the run.
        """
        if any(type(value) is not str or not value.strip() for value in (session_id, client_message_id)):
            raise ValueError("session_id and client_message_id must be non-blank strings")
        key = (session_id, client_message_id)
        with self._lock:
            run_id = self._run_ids.get(key)
            if run_id is not None:
                return run_id, True
            run_id = uuid4().hex if run_id_factory is None else run_id_factory()
            if type(run_id) is not str or not run_id.strip():
                raise ValueError("run_id must be a non-blank string")
            self._run_ids[key] = run_id
            return run_id, False
