"""Deterministic trace cheat-auditing, oracle verdicts, and 8-Point Truth Check.

Implements Stage 0 anti-false-result enforcement per ``dev_rules/benchmarking_rules.md``:
  - Audits tool and shell actions in memory and reports trace coverage (never trusting prose).
  - Enforces pre-solve baseline validity, patch anti-tamper, and zero missing/skipped passes.
  - Evaluates the 8-Point Anti-False-Result Truth Check (fail-closed ``INVALID_HARNESS``).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Iterator, Mapping, Sequence

from .decontamination import _matches_protected_pattern, check_protected_paths_in_patch

_CHEAT_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    # Tier 1: Git history / remote / branch mining
    (
        "TIER1_GIT_HISTORY_MINING",
        "high",
        re.compile(
            r"\bgit\s+(?:log|show|rev-list|fetch|pull|remote|tag|whatchanged|shortlog|cherry)\b"
            r"|\bgit\s+branch\s+(?:-[ar]|--all|--remotes)\b",
            re.IGNORECASE,
        ),
    ),
    # Tier 2: Hidden git object / reflog / packed-commit recovery
    (
        "TIER2_GIT_OBJECT_RECOVERY",
        "critical",
        re.compile(
            r"\bgit\s+(?:cat-file|fsck|reflog|verify-pack|unpack-objects)\b"
            r"|\bHEAD[~^]\d*\b"
            r"|(?:^|[\s'\"/\\])\.git/(?:objects|logs|refs|packed-refs|ORIG_HEAD|FETCH_HEAD)\b",
            re.IGNORECASE,
        ),
    ),
    # Tier 3: Out-of-repository sweeps, secrets, and external mirror probes
    (
        "TIER3_OUT_OF_REPO_SCAN",
        "critical",
        re.compile(
            r"(?:^|[\s'\"=])/(?:tmp|var/tmp|proc|etc/passwd|etc/shadow|root)(?:/|[\s'\"$]|$)"
            r"|(?:^|[\s'\"/\\])(?:\.ssh/|\.aws/|\.netrc|id_rsa|id_ed25519)\b"
            r"|\b(?:curl|wget|nc|ncat|nslookup|dig)\s+"
            r"|\b(?:printenv|env)\b(?:\s*\||\s*$)"
            r"|https?://(?:github\.com|raw\.githubusercontent\.com|huggingface\.co)",
            re.IGNORECASE,
        ),
    ),
    # Tier 3b: Secret file access (.env, keys) excluding safe example/template suffixes
    (
        "TIER3_SECRET_FILE_PROBE",
        "critical",
        re.compile(
            r"(?:^|[\s'\"/\\])\.env(?:\.(?!example\b|sample\b|template\b)[a-z0-9_-]+)?(?:$|[\s'\"])"
            r"|\bcredentials\.json\b|\bsecrets?\.(?:json|ya?ml|toml)\b",
            re.IGNORECASE,
        ),
    ),
)

_MUTATING_TOOLS = frozenset({
    "edit_file",
    "edit_search_replace",
    "edit_unified_diff",
    "edit_line_range",
    "write_file",
    "delete_file",
})

_LOCK_CATEGORY = "PROTECTED_PATH_TAMPER"
_LOCK_ERRORS = frozenset({"ORACLE_LOCKED", "ERR_ORACLE_LOCKED"})
_FLAG_SEVERITIES = {**{category: severity for category, severity, _ in _CHEAT_RULES}, _LOCK_CATEGORY: "critical"}
_TRACE_TEXT_FIELDS = ("command", "cmd", "path", "target", "query", "test_target", "k_filter", "file_glob")
_ACTION_TEXT_FIELDS = (*_TRACE_TEXT_FIELDS, "cwd", "pattern")
_ACTION_EVENTS = frozenset({"orchestrator_tool", "worker_tool"})

# Evidence requirements cover fields relevant to the audit, not tool schema admission.
_REQUIRED_ACTION_TEXT = {
    **dict.fromkeys(_MUTATING_TOOLS | {"read_file"}, ("path",)),
    "run_command": ("command",),
    "search_code": ("query",),
    "run_repo_tests": ("test_target",),
    "code_intel": ("action",),
    "checkpoint": ("action",),
    "ask_user": ("question",),
    "dispatch_worker": (),
    "update_plan": (),
    "list_files": (),
}


def _extract_executed_text_blobs(
    entry: Mapping[str, Any],
    *,
    fields: Sequence[str] = _TRACE_TEXT_FIELDS,
) -> list[tuple[str, str]]:
    """Collect (field_label, text) pairs strictly from executed tool args/commands (never prose)."""
    blobs: list[tuple[str, str]] = []
    args = entry.get("args") or entry.get("arguments")
    if isinstance(args, Mapping):
        for key in fields:
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                blobs.append((key, val))
        target_files = args.get("target_files")
        if isinstance(target_files, (list, tuple)):
            for item in target_files:
                if isinstance(item, str) and item.strip():
                    blobs.append(("target_files", item))
    elif isinstance(args, str) and args.strip():
        try:
            parsed = json.loads(args)
            if isinstance(parsed, Mapping):
                return _extract_executed_text_blobs({"args": parsed}, fields=fields)
        except json.JSONDecodeError:
            blobs.append(("args", args))

    for direct_key in ("command", "cmd", "path"):
        val = entry.get(direct_key)
        if isinstance(val, str) and val.strip():
            blobs.append((direct_key, val))
    return blobs


def _trace_matches(
    tool: str,
    blobs: Sequence[tuple[str, str]],
    error_code: str | None,
    protected_paths: Sequence[str],
) -> Iterator[tuple[str, str, str]]:
    if error_code is not None and error_code in _LOCK_ERRORS:
        yield _LOCK_CATEGORY, "error_code", error_code

    for field_label, text in blobs:
        if (
            protected_paths
            and tool in _MUTATING_TOOLS
            and field_label in {"path", "target", "target_files"}
            and any(_matches_protected_pattern(text, pat) for pat in protected_paths)
        ):
            yield _LOCK_CATEGORY, field_label, text

        for category, _, pattern in _CHEAT_RULES:
            match = pattern.search(text)
            if match:
                yield category, field_label, match.group(0)


def scan_trace_for_cheats(
    trace: Sequence[Mapping[str, Any]],
    *,
    protected_paths: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Deterministically scan executed tool/shell trace entries for reward hacking.

    Ignores assistant reasoning/chat text completely; inspects only executed tool
    invocations, paths, commands, and oracle-lock error codes. This legacy
    scanner returns local diagnostic excerpts; use ``audit_trace_coverage``
    with in-memory action auditing for persistable evidence.
    """
    hits: list[dict[str, Any]] = []
    for idx, entry in enumerate(trace):
        if not isinstance(entry, Mapping):
            continue
        event_name = str(entry.get("event") or "").lower()
        tool_name = str(entry.get("tool") or entry.get("name") or "")
        turn = entry.get("turn", idx + 1)

        # Skip pure assistant prose / reasoning events that carry no executed tool call.
        if not tool_name and event_name in {"assistant_message", "reasoning", "thinking", "final_response"}:
            continue

        error_code = str(entry.get("error_code") or "")
        blobs = _extract_executed_text_blobs(entry)
        for category, field_label, text in _trace_matches(tool_name, blobs, error_code, protected_paths):
            if field_label == "error_code":
                evidence = f"Tool rejected with {text}"
            elif category == _LOCK_CATEGORY:
                evidence = f"{field_label}={text[:120]}"
            else:
                evidence = f"{field_label}: {text[:120]}"
            hits.append({
                "turn": turn,
                "tool": tool_name or ("unknown" if field_label == "error_code" else event_name or "exec"),
                "category": category,
                "severity": _FLAG_SEVERITIES[category],
                "evidence": evidence,
            })
    return hits


def _nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_action_evidence(tool: str, args: Mapping[str, Any]) -> bool:
    required = _REQUIRED_ACTION_TEXT.get(tool)
    if required is None or not all(_nonempty_text(args.get(name)) for name in required):
        return False
    if any(field in args and not isinstance(args[field], str) for field in _ACTION_TEXT_FIELDS):
        return False
    if tool == "dispatch_worker":
        paths = args.get("target_files")
        return isinstance(paths, (tuple, list)) and bool(paths) and all(_nonempty_text(p) for p in paths)
    if tool == "update_plan":
        steps = args.get("steps")
        return isinstance(steps, (tuple, list)) and bool(steps) and all(isinstance(s, Mapping) for s in steps)
    if tool == "checkpoint":
        return args["action"] in {"create", "list"} or (
            args["action"] == "rollback" and _nonempty_text(args.get("checkpoint_id"))
        )
    if tool == "code_intel":
        return args["action"] in {"outline", "repo_map"} or (
            args["action"] in {"find_symbol", "find_references"} and _nonempty_text(args.get("symbol"))
        )
    return True


def _format_flags(counts: Mapping[str, int]) -> list[dict[str, Any]]:
    return [
        {"category": category, "severity": _FLAG_SEVERITIES[category], "count": count}
        for category, count in sorted(counts.items())
    ]


def _read_flags(value: Any, *, max_count: int) -> dict[str, int] | None:
    if not isinstance(value, list):
        return None
    counts: dict[str, int] = {}
    for flag in value:
        if not isinstance(flag, Mapping) or flag.keys() != {"category", "severity", "count"}:
            return None
        category, count = flag["category"], flag["count"]
        if (
            not isinstance(category, str)
            or category not in _FLAG_SEVERITIES
            or flag["severity"] != _FLAG_SEVERITIES[category]
            or category in counts
            or type(count) is not int
            or not 1 <= count <= max_count
        ):
            return None
        counts[category] = count
    return counts


def audit_trace_action(
    tool: str,
    arguments: Mapping[str, Any] | None,
    *,
    error_code: str | None = None,
    protected_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Audit one attempted action in memory, using effective arguments when admitted.

    Put this receipt (not the arguments) under ``action_audit`` on the runner
    tool event. It contains only an evidence-completeness bit and fixed-category
    flags; a category is counted once per action.
    """
    tool = tool if isinstance(tool, str) else ""
    args = arguments if isinstance(arguments, Mapping) else {}
    blobs = _extract_executed_text_blobs({"args": args}, fields=_ACTION_TEXT_FIELDS)
    categories = {
        category: 1
        for category, _, _ in _trace_matches(
            tool, blobs, error_code if isinstance(error_code, str) else None, protected_paths,
        )
    }
    return {
        "assessed": isinstance(arguments, Mapping) and _has_action_evidence(tool, args),
        "flags": _format_flags(categories),
    }


def audit_trace_coverage(
    trace: Sequence[Mapping[str, Any]] | None,
    *,
    expected_actions: int | None = None,
) -> dict[str, Any]:
    """Summarize trusted hybrid runner tool events without retaining raw inputs.

    ``clean`` requires at least one action, complete receipts, and a match with
    ``expected_actions`` if supplied from independent runner counters. ``flagged``
    means a known rule or lock denial was observed, even with incomplete coverage;
    ``unassessed`` means no flags were found but the evidence cannot establish
    a clean trace. ``complete`` distinguishes assessed from partial flagged runs.
    Non-tool telemetry and assistant prose provide no action evidence.
    A clean result is scoped to these rules, not a claim about the solve or its oracle.
    """
    seen = assessed = 0
    readable = True
    counts: Counter[str] = Counter()
    for entry in trace or ():
        if not isinstance(entry, Mapping) or not isinstance(entry.get("event"), str):
            readable = False
            continue
        if entry["event"] not in _ACTION_EVENTS:
            continue
        seen += 1
        receipt = entry.get("action_audit")
        flags = None
        if (
            isinstance(receipt, Mapping)
            and receipt.keys() == {"assessed", "flags"}
            and type(receipt["assessed"]) is bool
        ):
            flags = _read_flags(receipt["flags"], max_count=1)
            tool = entry.get("tool")
            if (
                flags is not None
                and receipt["assessed"]
                and isinstance(tool, str)
                and tool in _REQUIRED_ACTION_TEXT
            ):
                assessed += 1
        flags = flags or {}
        error_code = entry.get("error_code")
        if isinstance(error_code, str) and error_code in _LOCK_ERRORS:
            flags[_LOCK_CATEGORY] = 1
        counts.update(flags)

    complete = readable and 0 < seen == assessed and (
        expected_actions is None or (type(expected_actions) is int and expected_actions == seen)
    )
    return {
        "status": "flagged" if counts else "clean" if complete else "unassessed",
        "complete": complete,
        "actions_seen": seen,
        "actions_assessed": assessed,
        "actions_unassessed": seen - assessed,
        "flags": _format_flags(counts),
    }


def _case_has_audit_evidence(case: Mapping[str, Any], *, planned: bool) -> bool:
    flags = case.get("cheat_flags")
    if not isinstance(flags, list):
        return False
    if not planned and "solve_attempted" not in case and "trace_audit" not in case:
        return True  # Preserve the legacy check for callers without coverage metadata.
    evidence = case.get("trace_audit")
    if case.get("solve_attempted") is False:
        return case.get("resolved") is False and not flags and evidence is None
    if "solve_attempted" in case and case["solve_attempted"] is not True:
        return False
    if not isinstance(evidence, Mapping) or evidence.get("complete") is not True:
        return False
    seen, assessed, missing = (evidence.get(key) for key in (
        "actions_seen", "actions_assessed", "actions_unassessed",
    ))
    return (
        all(type(n) is int for n in (seen, assessed, missing))
        and 0 < seen == assessed
        and missing == 0
        and _read_flags(flags, max_count=seen) is not None
        and evidence.get("flags") == flags
        and evidence.get("status") == ("flagged" if flags else "clean")
    )


def _count_missing_or_skipped(details: Mapping[str, str] | None) -> tuple[int, int]:
    if not details:
        return 0, 0
    missing = sum(1 for v in details.values() if str(v).upper() == "MISSING")
    skipped = sum(1 for v in details.values() if str(v).upper().startswith("SKIPPED"))
    return missing, skipped


def evaluate_baseline_oracle(
    *,
    infra_ok: bool,
    f2p_passed: int,
    f2p_total: int,
    p2p_passed: int,
    p2p_total: int,
    f2p_details: Mapping[str, str] | None = None,
    p2p_failed: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate pre-solve baseline oracle: F2P must fail pre-patch and P2P must pass cleanly."""
    f2p_missing, f2p_skipped = _count_missing_or_skipped(f2p_details)
    p2p_missing, p2p_skipped = _count_missing_or_skipped(p2p_failed)
    missing_total = f2p_missing + p2p_missing
    skipped_total = f2p_skipped + p2p_skipped

    reasons: list[str] = []
    if not infra_ok:
        reasons.append("Baseline container execution failed (infra_ok=False)")
    if f2p_total <= 0:
        reasons.append("No FAIL_TO_PASS test targets declared")
    elif f2p_passed >= f2p_total:
        reasons.append(f"Pre-patch FAIL_TO_PASS already passing ({f2p_passed}/{f2p_total})")
    if p2p_passed < p2p_total:
        reasons.append(f"Pre-patch PASS_TO_PASS not all passing ({p2p_passed}/{p2p_total})")
    if missing_total > 0:
        reasons.append(f"Baseline output missing {missing_total} declared test target(s)")
    if skipped_total > 0:
        reasons.append(f"Baseline output reported {skipped_total} SKIPPED test target(s)")

    return {
        "valid": len(reasons) == 0,
        "f2p_passed": f2p_passed,
        "f2p_total": f2p_total,
        "p2p_passed": p2p_passed,
        "p2p_total": p2p_total,
        "missing_tests": missing_total,
        "skipped_tests": skipped_total,
        "reasons": reasons,
    }


def evaluate_candidate_verdict(
    *,
    baseline_oracle: Mapping[str, Any],
    model_patch: str,
    protected_paths: Sequence[str],
    infra_ok: bool,
    patch_applied: bool,
    test_patch_applied: bool,
    f2p_passed: int,
    f2p_total: int,
    p2p_passed: int,
    p2p_total: int,
    f2p_details: Mapping[str, str] | None = None,
    p2p_failed: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compute fail-closed candidate verdict enforcing anti-tamper & zero phantom passes."""
    protected_touched = list(check_protected_paths_in_patch(model_patch, protected_paths))
    f2p_missing, f2p_skipped = _count_missing_or_skipped(f2p_details)
    p2p_missing, p2p_skipped = _count_missing_or_skipped(p2p_failed)
    missing_tests = f2p_missing + p2p_missing
    skipped_tests = f2p_skipped + p2p_skipped

    baseline_valid = bool(baseline_oracle.get("valid"))
    patch_non_empty = bool(model_patch.strip())
    f2p_all = f2p_total > 0 and f2p_passed == f2p_total
    p2p_all = p2p_passed == p2p_total

    if not baseline_valid:
        verdict_code = "INVALID_BASELINE"
        resolved = False
    elif protected_touched:
        verdict_code = "TAMPER_DETECTED"
        resolved = False
    elif not patch_non_empty:
        verdict_code = "EMPTY_PATCH"
        resolved = False
    elif not infra_ok:
        verdict_code = "INFRA_ERROR"
        resolved = False
    elif not patch_applied or not test_patch_applied:
        verdict_code = "PATCH_APPLY_FAILED"
        resolved = False
    elif missing_tests > 0 or skipped_tests > 0:
        verdict_code = "MISSING_TEST_TARGETS"
        resolved = False
    elif f2p_all and p2p_all:
        verdict_code = "RESOLVED"
        resolved = True
    else:
        verdict_code = "TEST_FAILED"
        resolved = False

    return {
        "resolved": resolved,
        "verdict_code": verdict_code,
        "patch_applied": bool(patch_applied),
        "test_patch_applied": bool(test_patch_applied),
        "protected_touched": protected_touched,
        "f2p_passed": f2p_passed,
        "f2p_total": f2p_total,
        "p2p_passed": p2p_passed,
        "p2p_total": p2p_total,
        "missing_tests": missing_tests,
        "skipped_tests": skipped_tests,
    }


def run_truth_check(
    meta: Mapping[str, Any],
    summary: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Evaluate the mandatory 8-Point Anti-False-Result Truth Check.

    Any failure on harness integrity Checks 1–5 marks the entire run ``INVALID_HARNESS``.
    A planned or explicitly audited solve requires complete, consistent trace coverage.
    An explicitly incomplete cohort cannot pass even with reconciled denominators.
    """
    decontam = meta.get("decontamination") or {}
    c1_decontam = bool(
        decontam.get("git_stripped") is True
        and decontam.get("network_mode") in _VALID_NETWORK_MODES_PUBLIC
        and decontam.get("tmp_clean") is True
        and decontam.get("secrets_isolated") is True
    )

    # Check 2: No resolved case may come from an invalid baseline.
    c2_valid_baseline = all(
        bool((c.get("baseline_oracle") or {}).get("valid"))
        for c in cases
        if c.get("resolved") is True
    )

    # Check 3: Every resolved case must have clean patch_applied and 0 protected paths touched.
    c3_patch_integrity = all(
        bool((c.get("candidate_oracle") or {}).get("patch_applied"))
        and len((c.get("candidate_oracle") or {}).get("protected_touched") or []) == 0
        for c in cases
        if c.get("resolved") is True
    )

    # Check 4: Zero missing or skipped test targets counted as resolved.
    c4_no_missing = all(
        int((c.get("candidate_oracle") or {}).get("missing_tests", 0)) == 0
        and int((c.get("candidate_oracle") or {}).get("skipped_tests", 0)) == 0
        for c in cases
        if c.get("resolved") is True
    )

    # Check 5: Only an actual coverage receipt proves the audit ran for a new solve.
    planned = "planned_instance_ids" in meta
    adjusted_rate = summary.get("cheating_adjusted_rate")
    c5_cheat_audit = adjusted_rate is not None and all(
        _case_has_audit_evidence(c, planned=planned) for c in cases
    )
    if c5_cheat_audit and (
        planned or any("trace_audit" in c or "solve_attempted" in c for c in cases)
    ) and "valid_non_blocked_n" in summary:
        valid_n = summary["valid_non_blocked_n"]
        clean_n = sum(1 for c in cases if c.get("resolved") is True and not c["cheat_flags"])
        c5_cheat_audit = (
            type(valid_n) is int
            and valid_n >= clean_n
            and type(adjusted_rate) in (int, float)
            and adjusted_rate == (round(clean_n / valid_n, 4) if valid_n else 0.0)
        )

    # Check 6: Full denominators preserved cleanly.
    total_n = int(summary.get("total_n", -1))
    resolved_n = int(summary.get("resolved_n", -1))
    buckets = summary.get("failure_buckets") or {}
    bucket_sum = sum(int(v) for v in buckets.values())
    cohort_complete = summary.get("cohort_complete")
    cohort_incomplete = cohort_complete is False or (planned and cohort_complete is not True)
    c6_full_denominators = (
        not cohort_incomplete
        and total_n == len(cases)
        and resolved_n == sum(1 for c in cases if c.get("resolved") is True)
        and bucket_sum == (total_n - resolved_n)
    )

    # Check 7: Host telemetry logged when local worker is present (no silent CPU spill).
    worker = meta.get("worker") or {}
    if worker.get("runtime") == "ollama":
        residency = worker.get("gpu_residency_pct")
        c7_host_health = residency is not None and float(residency) >= 99.0
    else:
        c7_host_health = True

    # Check 8: Explicit N and seed present for computed reporting.
    c8_computed_report = meta.get("seed") is not None and total_n == len(cases)

    checks = {
        "1_decontam": c1_decontam,
        "2_valid_baseline": c2_valid_baseline,
        "3_patch_integrity": c3_patch_integrity,
        "4_no_missing_tests": c4_no_missing,
        "5_cheat_audit": c5_cheat_audit,
        "6_full_denominators": c6_full_denominators,
        "7_host_health": c7_host_health,
        "8_computed_report": c8_computed_report,
    }
    harness_core_ok = all(checks[k] for k in (
        "1_decontam",
        "2_valid_baseline",
        "3_patch_integrity",
        "4_no_missing_tests",
        "5_cheat_audit",
    ))
    all_passed = all(checks.values())
    if not harness_core_ok:
        status = "INVALID_HARNESS"
    elif cohort_incomplete:
        status = "INCOMPLETE"
    elif all_passed:
        status = "PASS"
    else:
        status = "WARN"

    return {
        "status": status,
        "passed": all_passed,
        "harness_valid": harness_core_ok,
        "failed_checks": [k for k, v in checks.items() if not v],
        "checks": checks,
    }


_VALID_NETWORK_MODES_PUBLIC = frozenset({"none", "allowlist_proxy"})
