"""Coordinate user input, persistence and read-only chat history."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Event
import time
from typing import Any, cast

from .commands import COMMAND_NAMES, dispatch_command, help_lines
from .config import TuiConfig, TuiMode
from .doctor import DoctorReport, run_doctor
from .routes import Route, RouteResult, build_route
from .safety import compact_line, redact_secrets
from .session_store import SessionRecord, SqliteSessionStore, TurnRecord
from .trace_sink import JsonlTraceSink, trace_path
from .view import TuiView, short_session_ref


_CHAT_HISTORY_LOOKBACK = 12
_INTERACTIVE_MODES = frozenset({"single_file", "hybrid"})  # Routes that can ask the user a question mid-run.


def _unquote(argument: str) -> str:
    if len(argument) >= 2 and argument[0] == argument[-1] and argument[0] in "'\"":
        return argument[1:-1]
    return argument


def display_doctor(view: TuiView, report: DoctorReport) -> None:
    for message in report.messages:
        view.line(message)
    view.line("Doctor: ready" if report.ok else "Doctor: setup needs attention", style="green" if report.ok else "yellow")


class TuiController:
    def __init__(
        self,
        config: TuiConfig,
        store: SqliteSessionStore,
        view: TuiView,
        *,
        route_factory: Callable[[TuiConfig], Route] | None = None,
        doctor_fn: Callable[[TuiConfig], DoctorReport] | None = None,
    ) -> None:
        if store.state_dir != config.state_dir:
            raise ValueError("Session store must use the configured state directory.")
        self.config = config
        self.store = store
        self.view = view
        self.session: SessionRecord | None = None
        self.last_turn: TurnRecord | None = None
        self._route_factory = route_factory or build_route
        self._doctor = doctor_fn or run_doctor
        self._cancel_event: Event | None = None

    def _current(self) -> SessionRecord:
        if self.session is None:
            raise ValueError("No session is open. Use /new.")
        return self.session

    def _workspace_sessions(self) -> list[SessionRecord]:
        return [row for row in self.store.list_sessions() if Path(row.workspace_path) == self.config.workspace_root]

    def _select(self, row: SessionRecord, *, announce: bool = True) -> SessionRecord:
        if Path(row.workspace_path) != self.config.workspace_root:
            raise ValueError("Session belongs to a different workspace; restart with the matching --workspace.")
        self.session = row
        if announce:
            self.view.show_header(self.config, row)
        return row

    def _create_session(self, name: str | None) -> SessionRecord:
        return self.store.create_session(
            self.config.workspace_root, name=name, mode=self.config.mode, model=self.config.model,
        )

    def initialize_session(
        self, *, ref: str | None = None, name: str | None = None, resume_latest: bool = False,
    ) -> SessionRecord:
        if ref is not None:
            row = self.store.resolve_session(ref)
        else:
            recent = self._workspace_sessions() if resume_latest else []
            row = recent[0] if recent else self._create_session(name)
        return self._select(row, announce=False)

    def new_session(self, name: str | None) -> None:
        self._select(self._create_session(name))

    def switch_session(self, ref: str) -> None:
        self._select(self.store.resolve_session(ref))

    def resume_session(self, ref: str | None) -> None:
        if ref is not None:
            self.switch_session(ref)
            return
        items = self._workspace_sessions()
        current_id = self.session.session_id if self.session else None
        if chosen := self.view.pick_session(items, current_id):
            self._select(self.store.get_session(chosen))

    def rename_session(self, name: str) -> None:
        self.session = self.store.rename_session(self._current().session_id, name)
        self.view.line(f"Session renamed: {compact_line(self.session.name)}")

    def show_sessions(self) -> list[SessionRecord]:
        records = self.store.list_sessions()
        if not records:
            self.view.line("No sessions yet. Use /new to start one.", style="dim")
            return records
        self.view.line("Sessions", style="bold")
        for row in records:
            marker = "*" if self.session and self.session.session_id == row.session_id else " "
            self.view.line(f"{marker} {short_session_ref(row, records)}  {compact_line(row.name)}  {row.mode}  {row.model}")
            self.view.line(f"    {row.workspace_path}", style="dim")
        return records

    def _change_settings(self, config: TuiConfig) -> None:
        self.session = self.store.configure_session(self._current().session_id, mode=config.mode, model=config.model)
        self.config = config

    def set_mode(self, argument: str) -> None:
        if argument:
            mode, *args = argument.split(maxsplit=1)
            if args and mode != "single_file":
                raise ValueError("Only single_file mode accepts a target file.")
            target = None
            if mode == "single_file":
                target = _unquote(args[0]) if args else self.config.target_file
            self._change_settings(replace(self.config, mode=cast(TuiMode, mode), target_file=target))
        label = f"Mode: {self.config.mode}"
        if self.config.mode == "single_file":
            label += f" · Target: {self.config.target_file or '(not set)'}"
        self.view.line(label)

    def set_model(self, argument: str) -> None:
        if argument:
            self._change_settings(replace(self.config, model=_unquote(argument)))
        self.view.line(f"Model: {self.config.model}")

    def show_doctor(self) -> None:
        display_doctor(self.view, self._doctor(self.config))

    def show_diff(self) -> None:
        diff = self.store.latest_diff(self._current().session_id)
        self.view.line(diff.rstrip("\n") if diff else "No recorded file changes.")

    def show_history(self) -> None:
        turns = self.store.history(self._current().session_id, limit=10)
        if not turns:
            self.view.line("No turns yet. Enter a prompt to begin.", style="dim")
        for turn in turns:
            self.view.line(f"{turn.status}: {compact_line(turn.prompt, 100)}")
            if turn.summary:
                self.view.line(f"  {compact_line(turn.summary)}", style="dim")

    def show_logs(self) -> None:
        turns = self.store.history(self._current().session_id, limit=1)
        if not turns:
            self.view.line("No diagnostic logs yet.", style="dim")
            return
        turn = turns[0]
        path = trace_path(self.config.state_dir, turn.session_id, turn.turn_id)
        if path.is_file():
            self.view.line(f"Log: {path}", style="dim")
        else:
            self.view.line("Latest turn has no diagnostic log.", style="yellow")

    def retry_last_turn(self) -> RouteResult | None:
        """Run the latest turn's saved prompt again as a new turn; the earlier record is left untouched."""
        turns = self.store.history(self._current().session_id, limit=1)
        if not turns:
            self.view.line("No previous turn to retry.", style="dim")
            return None
        return self.execute_prompt(turns[0].prompt)

    def show_help(self) -> None:
        for line in help_lines():
            self.view.line(line)

    def handle_input(self, text: str) -> bool:
        if not text.strip():
            return False
        if self._cancel_event is not None:
            self.view.line("Cancel the active request before submitting more input.", style="yellow")
            return False
        if text.lstrip().startswith("/"):
            try:
                return dispatch_command(self, text)
            except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
                self.view.line(compact_line(exc, 240), style="red")
        else:
            self.execute_prompt(text)
        return False

    def run_interactive(self) -> None:
        self.view.show_header(self.config, self._current())
        while True:
            try:
                text = self.view.read_input(COMMAND_NAMES)
            except EOFError:
                break
            except KeyboardInterrupt:
                self.view.line("Input cleared. /quit to exit.", style="dim")
                continue
            if self.handle_input(text):
                break
        self.view.line("Goodbye.", style="dim")

    def cancel(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()

    def execute_prompt(self, prompt: str) -> RouteResult:
        if self._cancel_event is not None:
            return RouteResult("blocked", "A request is already active. Cancel it first.")
        self.last_turn = None
        if not prompt.strip():
            return RouteResult("blocked", "Enter a non-empty prompt.")
        self._cancel_event = Event()
        try:
            return self._execute_prompt(prompt, self._cancel_event)
        finally:
            self._cancel_event = None

    def _chat_history(self, session_id: str) -> list[dict[str, str]]:
        """Completed chat exchanges, oldest first; ChatRoute bounds and sanitizes them before the request."""
        turns = reversed(self.store.history(session_id, limit=_CHAT_HISTORY_LOOKBACK))
        return [
            message for turn in turns
            if turn.status == "completed" and turn.mode == "chat" and turn.response_text.strip()
            for message in (
                {"role": "user", "content": turn.prompt}, {"role": "assistant", "content": turn.response_text},
            )
        ]

    def _can_ask_user(self) -> bool:
        can_ask = getattr(self.view, "can_ask_user", None)
        return callable(can_ask) and bool(can_ask())

    def _route_kwargs(self, config: TuiConfig, session_id: str) -> dict[str, Any]:
        """Chat memory for chat; a way to ask the user a question only when someone can answer it."""
        if config.mode == "chat":
            return {"prior_messages": self._chat_history(session_id)}
        if config.mode in _INTERACTIVE_MODES and self._can_ask_user():
            return {"user_prompter": self.view.ask_user}
        return {}

    def _reload_session(self, session_id: str) -> None:
        """Pick up what recording a turn changed, such as an automatic first-prompt title."""
        with suppress(ValueError, sqlite3.Error):
            self.session = self.store.get_session(session_id)

    def _execute_prompt(self, prompt: str, cancel: Event) -> RouteResult:
        started = time.monotonic()
        config = self.config
        try:
            session_id = self._current().session_id
            route_kwargs = self._route_kwargs(config, session_id)
            turn = self.store.start_turn(session_id, prompt, mode=config.mode, model=config.model)
            self.last_turn = turn
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            result = RouteResult("failed", "Request not run: turn could not be recorded.", error=redact_secrets(exc))
            self.view.show_outcome(result, 0.0, None)
            return result
        self._reload_session(session_id)

        result = None
        log_path = None
        trace_error = None
        try:
            with JsonlTraceSink(config.state_dir, turn.session_id, turn.turn_id) as sink:
                log_path = str(sink.path)
                sink.emit("turn_started", {"mode": config.mode, "model": config.model, "prompt_chars": len(prompt)})

                def progress(event: str, data: dict[str, Any]) -> None:
                    nonlocal trace_error
                    if trace_error is None:
                        try:
                            sink.emit(event, data)
                        except (OSError, ValueError) as exc:
                            trace_error = exc
                    self.view.progress(event, data)

                with self.view.activity(config.mode):
                    try:
                        result = self._route_factory(config).run(
                            prompt, turn_id=turn.turn_id, cancel_event=cancel,
                            event_callback=progress, on_text_delta=self.view.stream, **route_kwargs,
                        )
                    except KeyboardInterrupt:
                        cancel.set()
                        result = RouteResult("cancelled", "Cancelled.")
                    except Exception as exc:
                        result = RouteResult("failed", "Request failed.", error=redact_secrets(exc))
                if trace_error is not None:
                    raise trace_error
                sink.emit("turn_finished", {
                    "status": result.status, "summary": result.summary, "error": result.error,
                    "changed_files": result.changed_files, "streamed_chunks": result.streamed_chunks,
                })
        except KeyboardInterrupt:
            cancel.set()
            result = result if result is not None else RouteResult("cancelled", "Cancelled.")
        except (OSError, ValueError, RuntimeError) as exc:
            summary = "Request not run: diagnostic log unavailable." if result is None else "Diagnostic log could not be fully saved."
            result = self._recording_failure(result, summary, exc)

        elapsed_ms = (time.monotonic() - started) * 1000.0
        try:
            self.last_turn = self.store.finish_turn(
                turn.turn_id, status=result.status, summary=result.summary, response_text=result.response_text,
                changed_files=result.changed_files, unified_diff=result.unified_diff, elapsed_ms=elapsed_ms,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            result = self._recording_failure(result, "Outcome could not be saved to session history.", exc)
        self.view.show_outcome(result, elapsed_ms, log_path)
        return result

    @staticmethod
    def _recording_failure(result: RouteResult | None, summary: str, exc: Exception) -> RouteResult:
        error = redact_secrets(exc)
        if result is None:
            return RouteResult("failed", summary, error=error)
        if result.status == "cancelled":
            return replace(result, error=f"{summary} {error}")
        return replace(result, status="failed", summary=summary, error=error)
