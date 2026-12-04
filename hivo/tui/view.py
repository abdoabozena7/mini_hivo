"""Literal rendering, with optional Rich and keyboard-native interactive input."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
import sys
from typing import TYPE_CHECKING, Any, Protocol, TextIO

from .safety import StreamRedactor, compact_line, escape_terminal_text, redact_secrets

if TYPE_CHECKING:
    from .config import TuiConfig, TuiMode
    from .routes import RouteResult
    from .session_store import SessionRecord

_STATUS_STYLES = {"completed": "green", "failed": "red", "blocked": "yellow", "cancelled": "yellow"}
_ACTIVITY = {"single_file": "Single-file worker", "hybrid": "Coordinating workers", "swarm": "Planning swarm stages"}
# Same display bounds as the desktop clarification record.
_MAX_OPTIONS = 20
_MAX_QUESTION_CHARS = 2_000
_MAX_OPTION_CHARS = 500
_ANSWER_ATTEMPTS = 2


def short_session_ref(item: SessionRecord, records: Sequence[SessionRecord]) -> str:
    for size in range(8, len(item.session_id)):
        ref = item.session_id[:size]
        if not any(
            row.session_id != item.session_id and (row.session_id.startswith(ref) or row.name.casefold() == ref)
            for row in records
        ):
            return ref
    return item.session_id


def _progress_label(event: str, data: dict[str, Any]) -> str:
    label = str(data.get("label") or event.replace("_", " "))
    index = data.get("dispatch_index")
    if index is not None:
        label = f"Worker {index} · {label}"
    for key in ("current_action", "stage", "phase", "target_file", "module", "tool"):
        if detail := data.get(key):
            label += f" · {detail}"
    return label


def resolve_answer(answer: str, options: Sequence[str]) -> str:
    """Map a 1-based option number to that option; any other reply is a free-text answer."""
    if answer.isdecimal() and len(answer) <= 3 and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1]
    return answer


def _isatty(stream: object) -> bool:
    isatty = getattr(stream, "isatty", None)
    try:
        return callable(isatty) and bool(isatty())
    except (ValueError, OSError):
        return False


class TuiView(Protocol):
    def line(self, value: Any = "", *, style: str = "") -> None: ...
    def show_header(self, config: TuiConfig, session: SessionRecord) -> None: ...
    def show_outcome(self, result: RouteResult, elapsed_ms: float, log_path: str | None) -> None: ...
    def activity(self, mode: TuiMode) -> AbstractContextManager[None]: ...
    def stream(self, text: str) -> None: ...
    def progress(self, event: str, data: dict[str, Any]) -> None: ...
    def read_input(self, command_names: Sequence[str]) -> str: ...
    def pick_session(self, items: Sequence[SessionRecord], current_id: str | None) -> str | None: ...
    def can_ask_user(self) -> bool: ...
    def ask_user(self, question: str, options: Sequence[str] = ()) -> str: ...


class PlainTuiView:
    """Dependency-free view. ``input_stream`` is a text stream or a zero-argument line reader such as ``input``."""

    def __init__(
        self, output: TextIO | None = None, *, verbose: bool = False,
        input_stream: TextIO | Callable[[], str] | None = None,
    ) -> None:
        self._output = output if output is not None else sys.stdout
        self._input_stream = input_stream
        self.verbose = verbose
        self._filter = StreamRedactor()
        self._stream_open = False

    def _write(self, value: str, *, style: str = "", end: str = "\n") -> None:
        text = value + end
        try:
            self._output.write(text)
        except UnicodeEncodeError:
            encoding = self._output.encoding or "ascii"
            self._output.write(text.encode(encoding, errors="backslashreplace").decode(encoding))
        self._output.flush()

    def line(self, value: Any = "", *, style: str = "") -> None:
        self._write(escape_terminal_text(redact_secrets(value)), style=style)

    def show_header(self, config: TuiConfig, session: SessionRecord) -> None:
        self.line(f"Hivo v2 · {config.model} · mode={config.mode}", style="bold")
        self.line(f"Session: {compact_line(session.name)} ({session.session_id[:8]})")
        self.line(f"Workspace: {config.workspace_root}", style="dim")
        self.line("/help commands  /quit exit", style="dim")

    def show_outcome(self, result: RouteResult, elapsed_ms: float, log_path: str | None) -> None:
        if result.response_text and not result.streamed_chunks:
            self.line(result.response_text)
        self.line(f"{result.status.capitalize()} · {elapsed_ms / 1000:.1f}s", style=_STATUS_STYLES[result.status])
        self.line(compact_line(result.summary, 280))
        if result.error and result.error != result.summary:
            self.line(compact_line(result.error, 240), style=_STATUS_STYLES[result.status])
        if result.changed_files:
            names = ", ".join(result.changed_files[:4])
            extra = len(result.changed_files) - 4
            if extra > 0:
                names += f" (+{extra} more)"
            self.line(f"Files: {compact_line(names)}", style="dim")
        if log_path is not None:
            self.line(f"Log: {log_path}", style="dim")

    def _write_delta(self, visible: str) -> None:
        if visible:
            self._write(escape_terminal_text(visible), end="")
            self._stream_open = not visible.endswith("\n")

    def stream(self, text: str) -> None:
        self._write_delta(self._filter.feed(text))

    @contextmanager
    def activity(self, mode: TuiMode) -> Iterator[None]:
        try:
            yield
        finally:
            self._write_delta(self._filter.finish())
            if self._stream_open:
                self._write("")
            self._stream_open = False

    def progress(self, event: str, data: dict[str, Any]) -> None:
        if self.verbose:
            self.line(compact_line(_progress_label(event, data)), style="cyan")

    def read_input(self, command_names: Sequence[str]) -> str:
        line = self._readline()
        if not line:
            raise EOFError
        return line.rstrip("\n")

    def _readline(self) -> str:
        """Return the next raw line, or an empty string once input is exhausted."""
        source = self._input_stream
        try:
            if source is None:
                line = sys.stdin.readline()
            elif hasattr(source, "readline"):
                line = source.readline()
            else:
                line = source()
        except EOFError:
            return ""
        return line if isinstance(line, str) else ""

    def pick_session(self, items: Sequence[SessionRecord], current_id: str | None) -> str | None:
        self.line("Use /sessions to list and /resume <ref> to select a session.", style="dim")
        return None

    def can_ask_user(self) -> bool:
        # Never block a pipe or CI run: someone must be able to both see the prompt and type the answer.
        return self._input_stream is not None or (_isatty(sys.stdin) and _isatty(self._output))

    def _show_question(self, question: str, options: Sequence[str]) -> list[str]:
        if self._stream_open:
            self._write("")
            self._stream_open = False
        choices = [str(option) for option in options][:_MAX_OPTIONS]
        self.line(f"Question: {str(question)[:_MAX_QUESTION_CHARS]}", style="bold yellow")
        for number, option in enumerate(choices, 1):
            self.line(f"  [{number}] {option[:_MAX_OPTION_CHARS]}")
        return choices

    def ask_user(self, question: str, options: Sequence[str] = ()) -> str:
        """Ask once and retry once on a blank reply; return an empty string when nobody can answer."""
        if not self.can_ask_user():
            return ""
        choices = self._show_question(question, options)
        for _ in range(_ANSWER_ATTEMPTS):
            self._write("Answer> ", end="")
            line = self._readline()
            if self._input_stream is not None:
                self._write("")  # A supplied stream does not echo the user's newline.
            if not line:
                return ""
            if answer := line.strip():
                return resolve_answer(answer, choices)
        return ""


class RichTuiView(PlainTuiView):
    def __init__(self, *, verbose: bool = False) -> None:
        from rich.console import Console
        from rich.text import Text

        super().__init__(verbose=verbose)
        self._console = Console()
        self._text = Text
        self._status = None
        self._input = None
        self._session_id = None

    def _write(self, value: str, *, style: str = "", end: str = "\n") -> None:
        self._console.print(self._text(value, style=style), end=end, highlight=False, markup=False, soft_wrap=True)

    def show_header(self, config: TuiConfig, session: SessionRecord) -> None:
        if session.session_id != self._session_id:
            self._input = None
            self._session_id = session.session_id
        super().show_header(config, session)

    def read_input(self, command_names: Sequence[str]) -> str:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.completion import WordCompleter
        from prompt_toolkit.formatted_text import FormattedText
        from prompt_toolkit.key_binding import KeyBindings

        if self._input is None:
            keys = KeyBindings()

            @keys.add("enter")
            def submit(event):
                event.current_buffer.validate_and_handle()

            @keys.add("escape", "enter")
            def newline(event):
                event.current_buffer.insert_text("\n")

            @keys.add("c-n")
            def new_session(event):
                event.app.exit(result="/new")

            @keys.add("c-r")
            def choose_session(event):
                event.app.exit(result="/resume")

            self._input = PromptSession(
                multiline=True, key_bindings=keys, completer=WordCompleter(command_names, sentence=True),
                complete_while_typing=False,
            )
        return self._input.prompt(
            FormattedText([("bold ansicyan", "You> ")]),
            bottom_toolbar="Enter send  Alt+Enter newline  Ctrl+N new  Ctrl+R sessions  Ctrl+C cancel",
        )

    def pick_session(self, items: Sequence[SessionRecord], current_id: str | None) -> str | None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import FormattedText
        from prompt_toolkit.key_binding import KeyBindings

        if not items:
            return None
        index = next((i for i, item in enumerate(items) if item.session_id == current_id), 0)
        keys = KeyBindings()

        @keys.add("up")
        def previous(event):
            nonlocal index
            index = (index - 1) % len(items)

        @keys.add("down")
        def following(event):
            nonlocal index
            index = (index + 1) % len(items)

        @keys.add("enter")
        def select(event):
            event.app.exit(result=items[index].session_id)

        @keys.add("escape", eager=True)
        @keys.add("c-c")
        @keys.add("c-d")
        def cancel(event):
            event.app.exit(result=None)

        @keys.add("<any>")
        def ignore_text(event):
            pass

        def label():
            item = items[index]
            text = f"{index + 1}/{len(items)}  {short_session_ref(item, items)}  {item.name}"
            return FormattedText([("bold", compact_line(text, max(10, self._console.width - 2)) + " ")])

        picker = PromptSession(key_bindings=keys, erase_when_done=True)
        try:
            return picker.prompt(label, bottom_toolbar="Up/Down select  Enter resume  Esc cancel")
        except (KeyboardInterrupt, EOFError):
            return None

    def can_ask_user(self) -> bool:
        return True

    def ask_user(self, question: str, options: Sequence[str] = ()) -> str:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import FormattedText

        status = self._status
        if status is not None:
            status.stop()  # The spinner must not repaint over the question or the typed answer.
        try:
            choices = self._show_question(question, options)
            session = PromptSession()
            for _ in range(_ANSWER_ATTEMPTS):
                try:
                    line = session.prompt(FormattedText([("bold ansicyan", "Answer> ")]))
                except (EOFError, KeyboardInterrupt):
                    raise KeyboardInterrupt from None
                if answer := line.strip():
                    return resolve_answer(answer, choices)
            return ""
        finally:
            if status is not None:
                status.start()

    @contextmanager
    def activity(self, mode: TuiMode) -> Iterator[None]:
        with super().activity(mode):
            if mode not in _ACTIVITY or not self._console.is_interactive:
                yield
                return
            self._status = self._console.status(
                self._text(_ACTIVITY[mode]), spinner="line", spinner_style="cyan", refresh_per_second=6,
            )
            try:
                with self._status:
                    yield
            finally:
                self._status = None

    def progress(self, event: str, data: dict[str, Any]) -> None:
        if self._status is not None:
            label = compact_line(_progress_label(event, data), max(10, self._console.width - 5))
            self._status.update(self._text(label))
        super().progress(event, data)
