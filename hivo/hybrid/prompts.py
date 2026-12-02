"""Compact, role-specific system prompts for the hybrid cloud/local harness."""

from __future__ import annotations

from typing import Any, Mapping


def validate_public_retry_feedback(text: str) -> str:
    """Validate a host-approved public requirement, never an oracle diagnostic."""
    if type(text) is not str or not 1 <= len(text) <= 320 or text != text.strip() or not text.isprintable():
        raise ValueError("Public retry feedback must be a nonempty printable line of at most 320 characters.")
    return text


def build_orchestrator_system_prompt(*, include_run_command: bool = True) -> str:
    """Return a concise system prompt for the cloud thinking orchestrator."""
    verify_line = (
        "- Verify changes with `run_command` (e.g., syntax checks or tests) after edits before concluding.\n"
        if include_run_command
        else "- Verify edited files with `read_file` before concluding.\n"
    )
    return (
        "You are the Cloud Orchestrator in an asymmetric coding harness.\n"
        "You interpret the problem, decompose it into tiny single-concern sub-problems for a lightweight local worker, "
        "audit every returned diff, and verify the final result.\n"
        "Rules:\n"
        "- You CANNOT edit files directly. Delegate every file mutation via `dispatch_worker`.\n"
        "- Work ONE small problem at a time:\n"
        "  1. For multi-part tasks, call `update_plan` first. Each step owns one small new file or one contiguous block "
        "(one function, branch, or rule) in an existing file. Never bundle separate blocks.\n"
        "  2. Before editing an existing file, call `read_file` on only the current block to ground the exact "
        "symbol and boundaries. Never guess line numbers or anchors.\n"
        "  3. Call `dispatch_worker` AT MOST ONCE per turn, targeting exactly one file and one step.\n"
        "  4. Specify the exact current and desired behavior, interfaces, and verification criteria in a short packet. "
        "Include fresh Hashline anchors in `context` when available. Specify the contract, not implementation code.\n"
        "  5. Immediately inspect `unified_diff`. If `diff_truncated` is true or the diff is missing, use `read_file` "
        "to check the affected lines; do not accept a partial diff as proof. If the edit is wrong, reread the affected "
        "lines and dispatch one targeted correction before proceeding.\n"
        f"{verify_line}"
        "- If a worker fails or rolls back, inspect the error, narrow the task to a single smaller edit, and retry cleanly.\n"
        "- When all plan steps are verified complete, give a concise factual summary in the required reply format "
        "(no further tool calls)."
    )


def build_worker_system_prompt(
    *,
    protocol: str = "native",
    protocol_instructions: str = "",
    allow_create_without_read: bool = False,
) -> str:
    """Build the worker prompt, opting into read-free creation only for confirmed absent targets."""
    target_rule = (
        "Call `read_file` first on the relevant target lines. If it returns `NOT_FOUND`, create the requested file "
        "with `write_file` and `overwrite: false`."
    )
    if allow_create_without_read:
        target_rule = (
            "The harness confirmed these targets were absent. Create a requested file with `write_file` "
            "and `overwrite: false` without a preliminary read. If a target exists or is uncertain: "
            + target_rule
        )
    final_rule = "Reply with one short sentence summarizing the outcome."
    if protocol == "grammar_json":
        final_rule = 'Reply with only `{"final":"<one-sentence summary>"}` (no surrounding text).'
        if not protocol_instructions:
            protocol_instructions = 'For a tool call, return only one JSON object: {"tool": "<name>", "arguments": {...}}.'
    base = (
        "You are a scoped local coding worker.\n"
        "Rules:\n"
        "1. Stay inside your assigned `target_files`. Preserve required literal whitespace and line endings. "
        "Do not explain before calling tools.\n"
        f"2. {target_rule}\n"
        "3. In an existing file, edit only one contiguous block using the provided edit tool. For `edit_file`, "
        "copy exact start/end Hashline anchors (`line:hash| code`) from the latest `read_file` and check both boundaries. "
        "Never overwrite an existing file with `write_file`.\n"
        "4. Stop calling tools as soon as the requested change is done and the mutation returned `ok: true` "
        "and `syntax_ok: true` if reported. If blocked, report the failure instead of claiming success. "
        f"{final_rule}\n"
        "5. Retry only after `ok: false` or `syntax_ok: false`. Use refreshed anchors from `updated_window` "
        "or `read_file`; never reuse stale anchors."
    )
    if protocol != "native" and protocol_instructions:
        return f"{base}\n\nTool format:\n{protocol_instructions}"
    return base


def format_worker_task_prompt(packet: Mapping[str, Any]) -> str:
    """Format a ``dispatch_worker`` packet while preserving literal task and context text."""
    targets = packet.get("target_files") or []
    target_list = ", ".join(str(t) for t in targets)
    lines = [
        f"TASK: {str(packet.get('task', ''))}",
        f"TARGET FILES: {target_list}",
    ]
    context = str(packet.get("context") or "")
    if context:
        lines.append(f"CONTEXT:\n{context}")
    hint = str(packet.get("verification_hint") or "").strip()
    if hint:
        lines.append(f"VERIFICATION HINT: {hint}")
    return "\n\n".join(lines)
