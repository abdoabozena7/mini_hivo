"""Slash-command grammar and dispatch for the terminal shell."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .safety import compact_line

if TYPE_CHECKING:
    from .controller import TuiController


@dataclass(frozen=True)
class _Command:
    usage: str
    help: str
    argument: Literal["none", "optional", "required"] = "none"
    run: Callable[[TuiController, str], None] | None = None


_COMMANDS = {
    "/new": _Command("/new [name]", "Start a session in this workspace", "optional", lambda c, a: c.new_session(a or None)),
    "/sessions": _Command("/sessions", "List sessions", run=lambda c, _: c.show_sessions()),
    "/switch": _Command("/switch <ref>", "Select a session by ID or name", "required", lambda c, a: c.switch_session(a)),
    "/resume": _Command("/resume [ref]", "Choose a session without replaying its turns", "optional", lambda c, a: c.resume_session(a or None)),
    "/rename": _Command("/rename <name>", "Rename the current session", "required", lambda c, a: c.rename_session(a)),
    "/mode": _Command("/mode [chat|single_file|hybrid|swarm] [target_file]", "Show or change the execution route", "optional", lambda c, a: c.set_mode(a)),
    "/model": _Command("/model [tag]", "Show or change the local model", "optional", lambda c, a: c.set_model(a)),
    "/doctor": _Command("/doctor", "Check local endpoint and state readiness", run=lambda c, _: c.show_doctor()),
    "/diff": _Command("/diff", "Show the last recorded diff", run=lambda c, _: c.show_diff()),
    "/history": _Command("/history", "Show recorded turns", run=lambda c, _: c.show_history()),
    "/logs": _Command("/logs", "Find the latest turn's diagnostic log", run=lambda c, _: c.show_logs()),
    "/retry": _Command("/retry", "Re-run the latest prompt as a fresh turn", run=lambda c, _: c.retry_last_turn()),
    "/help": _Command("/help", "Show commands and keyboard shortcuts", run=lambda c, _: c.show_help()),
    "/quit": _Command("/quit", "Exit Hivo"),
}
COMMAND_NAMES = tuple(_COMMANDS)


def help_lines() -> tuple[str, ...]:
    return tuple(f"{command.usage}  —  {command.help}" for command in _COMMANDS.values()) + (
        "Enter send · Alt+Enter newline · Ctrl+C cancel · Ctrl+N new · Ctrl+R sessions",
    )


def dispatch_command(controller: TuiController, text: str) -> bool:
    """Return true only for a valid /quit; other input never exits the loop."""
    text = text.lstrip()
    name = text.split(maxsplit=1)[0]
    # Model and session names must reach validation with control whitespace intact.
    argument = text[len(name):].strip(" " if name in {"/model", "/rename"} else None)
    command = _COMMANDS.get(name)
    if command is None:
        controller.view.line(f"Unknown command: {compact_line(name)}. Use /help.", style="red")
        return False
    if (argument and command.argument == "none") or (not argument and command.argument == "required"):
        controller.view.line(f"Usage: {command.usage}", style="yellow")
        return False
    if command.run is None:
        return True
    command.run(controller, argument)
    return False
