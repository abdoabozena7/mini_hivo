"""Run the v2 live verification matrix against loopback Ollama and sealed Docker.

Use a fresh --output-dir for live runs. Each selected model gets its own run of
all selected cases (no model fallback). Only results.json is retained; generated
files are checked in disposable workspaces. --dry-run checks readiness without
sending any inference requests and prints JSON if --output-dir is omitted.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any
import unicodedata
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hivo.hybrid.browser_verifier import DEFAULT_BROWSER_IMAGE, verify_browser_app
from hivo.hybrid.dispatch_policy import DispatchPlan, InterfaceContract, LeafContract, VerificationInput
from hivo.hybrid.local import (
    LocalTaskResult,
    _validate_local_model_tag,
    _validate_local_url,
    run_local_task,
)
from hivo.hybrid.local_plan import run_local_plan
from hivo.hybrid.local_repair import run_local_block_repair
from hivo.hybrid.local_swarm import LocalSwarmResult, run_local_swarm
from hivo.hybrid.sandbox_verifier import DEFAULT_SANDBOX_IMAGE, DockerSandboxExecutor
from hivo.hybrid.swarm_types import ModuleSpec, SwarmProjectSpec, UISmokeAction
from hivo.providers import DEFAULT_OLLAMA_BASE_URL, OllamaClient, ProviderError, ollama_worker

DEFAULT_MODEL = "qwen2.5-coder:3b"
_PASS_MARKER = "host_oracle_passed"
_THINK_TAG = re.compile(r"</?\s*think\b[^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class _Run:
    workspace: Path
    model: str
    base_url: str
    revision: str
    sandbox: DockerSandboxExecutor


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _check_installed(
    workspace: Path,
    paths: tuple[str, ...],
    hashes: Mapping[str, str | None],
    check: Callable[[Mapping[str, bytes]], str | None],
) -> str | None:
    """Apply a host oracle to the exact artifacts that reached disk."""
    if set(paths) != set(hashes) or {p.name for p in workspace.iterdir()} != set(paths):
        return "The installed or reported file set does not match the authorized targets."
    files = {}
    for name in paths:
        path = workspace / name
        if path.is_symlink() or not path.is_file() or path.resolve() != path:
            return f"Missing or aliased installed artifact: {name}."
        raw = path.read_bytes()
        if _sha256(raw) != hashes[name]:
            return f"Installed artifact does not match the engine SHA-256: {name}."
        files[name] = raw
    return check(files)


def _python_oracle(sandbox: DockerSandboxExecutor, files: Mapping[str, bytes], script: str) -> str | None:
    # Model-authored code never executes in a host Python process.
    probe = sandbox.execute(files, "python", script + f"\nprint({_PASS_MARKER!r})\n")
    if probe.timed_out:
        return "Independent Python oracle timed out."
    if probe.error is not None:
        return "The sealed Python sandbox could not execute the oracle."
    if not probe.passed or probe.stdout != f"{_PASS_MARKER}\n" or probe.stderr:
        return f"Independent Python oracle rejected the artifact (exit {probe.returncode})."
    return None


def _cli_oracle(
    sandbox: DockerSandboxExecutor,
    files: Mapping[str, bytes],
    program: str,
    scenarios: tuple[tuple[tuple[str, ...], str | dict[str, int] | None], ...],
) -> str | None:
    """Run the actual CLI in subprocesses; None expects a clean nonzero rejection."""
    return _python_oracle(sandbox, files, f"""\
import json
import subprocess
import sys

for args, expected in {scenarios!r}:
    proc = subprocess.run(
        [sys.executable, '-E', '-s', '-B', {program!r}, *args],
        capture_output=True, encoding='utf-8', timeout=2, check=False,
    )
    if expected is None:
        assert proc.returncode > 0 and not proc.stdout and proc.stderr.strip()
        assert 'Traceback (most recent call last)' not in proc.stderr
    else:
        assert proc.returncode == 0 and not proc.stderr
        if isinstance(expected, dict):
            actual = json.loads(proc.stdout)
            assert actual == expected and all(type(value) is int for value in actual.values())
        else:
            assert proc.stdout == expected
""")


def _case_m1(run: _Run) -> dict[str, Any]:
    prompt = (
        "In one sentence in English and one sentence in Arabic, explain what Python's len() "
        "returns for a list. Return only the two sentences.\n"
        "ما الذي ترجعُه الدالة len() عند تطبيقها على قائمة في بايثون؟ أجب بالعربية والإنجليزية."
    )
    client = OllamaClient(ollama_worker(
        model=run.model, base_url=run.base_url, max_tokens=256, think=False,
    ))
    first_ns = None
    deltas: list[str] = []

    def on_text_delta(delta: str) -> None:
        nonlocal first_ns
        if delta:
            if first_ns is None:
                first_ns = time.perf_counter_ns()
            deltas.append(delta)

    reply = None
    error = None
    start_ns = time.perf_counter_ns()
    try:
        reply = client.chat_stream(
            [{"role": "user", "content": prompt}],
            on_text_delta=on_text_delta, deadline_monotonic=time.monotonic() + 180.0,
        )
    except (OSError, ProviderError) as exc:
        error = str(exc)
    elapsed_ns = time.perf_counter_ns() - start_ns
    visible = "".join(deltas)
    has_english = len(re.findall(r"\b[A-Za-z]{2,}\b", visible)) >= 3
    has_arabic = any(unicodedata.name(char, "").startswith("ARABIC LETTER ") for char in visible)
    think_leak = bool(_THINK_TAG.search(visible) or (reply is not None and _THINK_TAG.search(reply.content)))
    prompt_tokens = reply.usage.prompt_tokens if reply is not None else None
    completion_tokens = reply.usage.completion_tokens if reply is not None else None
    if error is None:
        if reply is None or reply.effective_finish_reason != "stop" or not visible.strip():
            error = "The live stream did not complete with visible text."
        elif think_leak or not has_english or not has_arabic:
            error = "The visible stream must contain English and Arabic without think tags."
        elif len(deltas) < 2 or visible.strip() != reply.content.strip():
            error = "The visible deltas did not reconstruct the final answer as a stream."
        elif prompt_tokens is None or completion_tokens is None or completion_tokens <= 0:
            error = "The completed stream did not report token usage."
    return {
        "status": "verified" if error is None else "failed",
        "error": error,
        "stop_reason": reply.effective_finish_reason if reply is not None else None,
        "first_token_latency_ms": (first_ns - start_ns) / 1e6 if first_ns is not None else None,
        "elapsed_ms": elapsed_ns / 1e6,
        "delta_count": len(deltas),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "tokens_per_sec": completion_tokens * 1e9 / elapsed_ns if completion_tokens is not None and elapsed_ns else None,
        "has_english": has_english,
        "has_arabic": has_arabic,
        "think_tag_leak": think_leak,
    }


def _worker_telemetry(result: LocalTaskResult) -> dict[str, Any]:
    return {
        "status": result.status,
        "stop_reason": result.worker.termination_reason,
        "artifact_sha256": result.artifact_sha256,
        "elapsed_ms": result.elapsed_ms,
        "prompt_tokens": result.worker.usage.prompt_tokens,
        "completion_tokens": result.worker.usage.completion_tokens,
        "error": result.error,
    }


def _worker_trace_summary(trace: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per-turn worker diagnostics: event, turn, reason and error code, never prompts or source."""
    summary = []
    for entry in trace:
        name = entry.get("event")
        if not isinstance(name, str) or not name.startswith("worker_"):
            continue
        fields = {
            "event": name,
            "turn": entry.get("turn"),
            "reason": entry.get("reason", entry.get("termination_reason")),
            "error_code": entry.get("error_code"),
        }
        summary.append({key: value for key, value in fields.items() if value is not None})
    return summary


def _case_m2(run: _Run) -> dict[str, Any]:
    target = "stats_cli.py"
    task = (
        "Create only stats_cli.py using the Python standard library. Read one or more base-10 integers "
        "from the command-line arguments. Print one JSON object with exactly count, min, max and sum "
        "as integer-valued keys (no extra output). If any argument is not an integer or no arguments "
        "are given, exit nonzero with a short stderr diagnostic, no stdout and no traceback."
    )
    scenarios = (
        (("3", "-9", "2", "3"), {"count": 4, "min": -9, "max": 3, "sum": -1}),
        (("0",), {"count": 1, "min": 0, "max": 0, "sum": 0}),
        (("4", "oops", "2"), None),
        (("3.0",), None),
        ((), None),
    )

    def check(files: Mapping[str, bytes]) -> str | None:
        return _cli_oracle(run.sandbox, files, target, scenarios)

    result = run_local_task(
        run.workspace, task, target_file=target, model=run.model, base_url=run.base_url,
        protocol="source_draft", max_tokens=1024, max_elapsed_sec=180.0,
        check=lambda candidate: check({target: candidate}),
        public_retry_feedback=lambda _: "Return the exact JSON contract for integers and a clean nonzero exit otherwise.",
    )
    return _finish_case(
        _worker_telemetry(result), run, (target,), {target: result.artifact_sha256}, check,
        oracle="Valid and invalid CLI arguments in sealed Docker subprocesses",
    )


def _case_m3(run: _Run) -> dict[str, Any]:
    producer, consumer = "slug_utils.py", "cli_slug.py"
    slug_rule = (
        "Lowercase ASCII text, replace any run of characters outside [a-z0-9] (including spaces, "
        "underscores '_', existing hyphens, and punctuation) with a single hyphen '-', and strip "
        "leading/trailing '-'. Return an empty string when no ASCII letters or digits remain."
    )
    cli_rule = (
        "Import slugify from slug_utils, pass it the one CLI argument, and print exactly its result "
        "followed by one newline, even when that result is an empty string."
    )
    plan = DispatchPlan((
        LeafContract(
            "producer", (producer,),
            (InterfaceContract(producer, "slugify(text: str) -> str", "ASCII text", "slug string"),),
            (slug_rule, "Do not perform work on import."), ("slug_function",),
        ),
        LeafContract(
            "consumer", (consumer,),
            (InterfaceContract(consumer, "python cli_slug.py TEXT", "one ASCII argument", "slug on stdout"),),
            (cli_rule, "Do not run the CLI on import."), ("slug_cli",), prerequisites=("producer",),
        ),
    ))

    def check_producer(view: VerificationInput) -> bool:
        raw = view.files.get(producer)
        return raw is not None and _python_oracle(run.sandbox, {producer: raw}, """\
from slug_utils import slugify
assert slugify('  Python---Tools_42  ') == 'python-tools-42'
assert slugify('') == ''
assert slugify(' ! ... ') == ''
""") is None

    def check_consumer(view: VerificationInput) -> bool:
        upstream, cli = view.files.get(producer), view.files.get(consumer)
        return upstream is not None and cli is not None and _cli_oracle(
            run.sandbox, {producer: upstream, consumer: cli}, consumer,
            ((("One / TWO",), "one-two\n"),),
        ) is None

    def check_integration(files: Mapping[str, bytes]) -> str | None:
        error = _cli_oracle(
            run.sandbox, files, consumer,
            ((("  NEW...Release_v2  ",), "new-release-v2\n"), (("%/&",), "\n")),
        )
        if error is not None:
            return error
        # Change only a sandbox copy of the producer to prove the CLI uses its result.
        link_probe = {**files, producer: b"def slugify(text):\n    return 'host-link-probe:' + text\n"}
        return _cli_oracle(run.sandbox, link_probe, consumer, ((("Sentinel",), "host-link-probe:Sentinel\n"),))

    result = run_local_plan(
        run.workspace, plan=plan,
        tasks={
            "producer": f"Implement slugify(text: str) -> str in {producer}. {slug_rule} Standard library only.",
            "consumer": f"Implement only {consumer}. {cli_rule} Run the CLI only when executed as a script.",
        },
        checks={"slug_function": check_producer, "slug_cli": check_consumer},
        integration_check=lambda files: check_integration(files) is None,
        revision=lambda: run.revision,
        model=run.model, base_url=run.base_url, max_tokens=1024, max_turns_per_leaf=8, max_elapsed_sec=240.0,
        include_prerequisite_sources=True, retry_rejected_drafts=True,
        public_check_hints={"slug_function": slug_rule, "slug_cli": cli_rule},
    )
    hashes = {leaf.target_file: leaf.artifact_sha256 for _, leaf in result.leaf_results}
    receipts = [receipt.leaf_id for receipt in result.receipts]

    def check_installed(files: Mapping[str, bytes]) -> str | None:
        if set(receipts) != {"producer", "consumer"}:
            return "The plan did not return both verified leaf receipts."
        return check_integration(files)

    return _finish_case(
        {
            "status": result.status, "stop_reason": str(result.stop_reason), "error": result.error,
            "elapsed_ms": result.elapsed_ms, "artifact_sha256": hashes if result.status == "verified" else {},
            "failed_leaf": result.failed_leaf, "rolled_back": result.rolled_back,
            "rollback_conflicts": result.rollback_conflicts,
            "leaf_results": {
                leaf_id: {**_worker_telemetry(leaf), "worker_trace": _worker_trace_summary(leaf.trace)}
                for leaf_id, leaf in result.leaf_results
            },
            "verified_leaves": receipts,
        },
        run, (producer, consumer), hashes, check_installed,
        oracle="Producer and consumer leaf checks, CLI integration, and dependency substitution in sealed Docker",
    )


_DISCOUNT_SOURCE = (
    b'"""Calculate an integer-cent discount."""\r\n'
    b"\r\n"
    b"def apply_discount(price_cents, percent):\r\n"
    b"    if price_cents < 0 or not 0 <= percent <= 100:\r\n"
    b'        raise ValueError("Invalid price or percent")\r\n'
    b"    discount_cents = (price_cents * percent) // 100 + 1\r\n"
    b"    return price_cents + discount_cents\r\n"
    b"\r\n"
    b"DEFAULT_PERCENT = 15"
)
_DISCOUNT_RANGE = (6, 7)


def _discount_oracle(sandbox: DockerSandboxExecutor, candidate: bytes) -> str | None:
    start, end = _DISCOUNT_RANGE
    seed_lines = _DISCOUNT_SOURCE.splitlines(keepends=True)
    prefix, suffix = b"".join(seed_lines[:start - 1]), b"".join(seed_lines[end:])
    block = candidate[len(prefix):len(candidate) - len(suffix)]
    if (
        candidate == _DISCOUNT_SOURCE or not candidate.startswith(prefix) or not candidate.endswith(suffix)
        or not block.endswith(b"\r\n")
    ):
        return "The approved block must change without altering its boundaries or surrounding bytes."
    return _python_oracle(sandbox, {"discount.py": candidate}, """\
from discount import apply_discount
assert apply_discount(1299, 15) == 1105
assert apply_discount(87, 0) == 87
assert apply_discount(87, 100) == 0
assert apply_discount(0, 25) == 0
try:
    apply_discount(87, 101)
except ValueError:
    pass
else:
    raise AssertionError('out-of-range percent was accepted')
""")


def _case_m4(run: _Run) -> dict[str, Any]:
    target = "discount.py"
    (run.workspace / target).write_bytes(_DISCOUNT_SOURCE)
    start, end = _DISCOUNT_RANGE
    task = (
        "Fix apply_discount so it returns the original price minus the discount amount rounded down "
        "to whole cents. Keep the existing function interface and validation; edit only the authorized range."
    )
    result = run_local_block_repair(
        run.workspace, task, target_file=target, start_line=start, end_line=end,
        check=lambda candidate: _discount_oracle(run.sandbox, candidate),
        model=run.model, base_url=run.base_url, expected_source_sha256=_sha256(_DISCOUNT_SOURCE),
        max_elapsed_sec=180.0, context_lines=2,
        public_retry_feedback=lambda _: "Subtract the discount rounded down to whole cents from the original price.",
    )
    return _finish_case(
        {
            "status": result.status, "error": result.error, "stop_reason": result.error_code,
            "elapsed_ms": result.elapsed_ms, "authorized_lines": [start, end],
            "source_sha256": result.source_sha256, "artifact_sha256": result.artifact_sha256,
            "attempt_outcomes": [attempt.outcome for attempt in result.attempts],
        },
        run, (target,), {target: result.artifact_sha256}, lambda files: _discount_oracle(run.sandbox, files[target]),
        oracle="Exact host byte comparison outside the approved line range and sealed Docker behavior checks",
    )


def _swarm_telemetry(result: LocalSwarmResult) -> dict[str, Any]:
    return {
        "status": result.status,
        "stop_reason": result.stop_reason,
        "failed_module": result.failed_module,
        "role_calls": dict(result.role_calls),
        "layer_catches": dict(result.layer_catches),
        "artifact_sha256": dict(result.artifact_sha256),
        "prompt_tokens": result.total_prompt_tokens,
        "completion_tokens": result.total_completion_tokens,
        "total_tokens": result.total_prompt_tokens + result.total_completion_tokens,
        "elapsed_ms": result.elapsed_ms,
        "error": result.error,
    }


def _case_m5(run: _Run) -> dict[str, Any]:
    core, cli = "square_core.py", "cli_squares.py"
    spec = SwarmProjectSpec(
        project_id="live-square-sum",
        prompt="Build a two-file, standard-library Python CLI that sums the squares of its integer arguments.",
        modules=(
            ModuleSpec(core, "Pure function square_sum(values: list[int]) -> int, returning the sum of the squares."),
            ModuleSpec(
                cli, "Import square_sum from square_core. Parse one or more positional base-10 integers, call "
                "square_sum, and print exactly the resulting integer and newline. Reject missing or invalid values "
                "with a nonzero exit and a stderr diagnostic only. Guard the CLI from execution on import.",
                deps=(core,), is_cli=True,
            ),
        ),
    )
    result = run_local_swarm(
        run.workspace, spec, model=run.model, base_url=run.base_url, max_elapsed_sec=600.0,
        enable_falsifier=True, enable_integration_layer=True, enable_browser_layer=False, sandbox_executor=run.sandbox,
    )
    scenarios = ((("3", "4", "0"), "25\n"), (("2", "2"), "8\n"), (("5", "bad"), None), ((), None))
    return _finish_case(
        _swarm_telemetry(result), run, (core, cli), result.artifact_sha256,
        lambda files: _cli_oracle(run.sandbox, files, cli, scenarios),
        oracle="Independent valid and invalid CLI invocations in sealed Docker",
    )


def _case_m6(run: _Run) -> dict[str, Any]:
    entry, styles, app = "index.html", "styles.css", "app.js"
    spec = SwarmProjectSpec(
        project_id="live-counter-tasks",
        prompt=(
            "Build a responsive, offline counter and task list in exactly index.html, styles.css, and app.js. "
            "Start the counter at zero, increment it once per click, and append each nonempty trimmed task "
            "to the visible list. Use no external assets, dialogs, dependencies, or storage."
        ),
        modules=(
            ModuleSpec(
                entry, "Accessible HTML with mobile viewport meta and a main region: #count, #increment button, "
                "labeled #task-input, #add-task button, and empty #tasks list. Link styles.css and deferred app.js.",
            ),
            ModuleSpec(styles, "Responsive styles with usable control sizes and no mobile overflow.", deps=(entry,)),
            ModuleSpec(
                app, "Wire #increment to update #count and #add-task to append #task-input to #tasks, "
                "then clear the input.", deps=(entry,),
            ),
        ),
        browser_entry=entry,
    )
    result = run_local_swarm(
        run.workspace, spec, model=run.model, base_url=run.base_url, max_elapsed_sec=600.0,
        enable_falsifier=True, enable_browser_layer=True, browser_image=DEFAULT_BROWSER_IMAGE,
        sandbox_executor=run.sandbox,
    )

    def check(files: Mapping[str, bytes]) -> str | None:
        if result.role_calls.get("browser_interaction_author", 0) == 0:
            return "The swarm did not reach Layer 5 browser verification."
        verdict = verify_browser_app(
            files, entry_html=entry, browser_image=DEFAULT_BROWSER_IMAGE,
            smoke_actions=(
                UISmokeAction("click", "#increment"),
                UISmokeAction("fill", "#task-input", "Review live results"),
                UISmokeAction("click", "#add-task"),
                UISmokeAction("reload"),
            ),
        )
        return None if verdict.passed else "Independent Chromium smoke failed: " + "; ".join(verdict.issues)

    return _finish_case(
        _swarm_telemetry(result), run, (entry, styles, app), result.artifact_sha256, check,
        oracle="Sealed Layer 5 Chromium and a host-authored counter/task smoke sequence on the installed bytes",
    )


def _finish_case(
    details: dict[str, Any], run: _Run, paths: tuple[str, ...], hashes: Mapping[str, str | None],
    check: Callable[[Mapping[str, bytes]], str | None], *, oracle: str,
) -> dict[str, Any]:
    details["engine_status"] = details["status"]
    details["oracle"] = oracle
    details["installed_artifacts_verified"] = None
    if details["engine_status"] == "verified":
        try:
            error = _check_installed(run.workspace, paths, hashes, check)
        except (OSError, ValueError) as exc:
            error = f"Installed artifact check failed: {exc}"
        details["installed_artifacts_verified"] = error is None
        details["error"] = error
        details["status"] = "verified" if error is None else "failed"
    else:
        details["status"] = "failed"
    return details


@dataclass(frozen=True)
class _Case:
    name: str
    run: Callable[[_Run], dict[str, Any]]
    images: tuple[str, ...] = (DEFAULT_SANDBOX_IMAGE,)


_CASES = {
    "M1": _Case("Live bilingual streaming", _case_m1, ()),
    "M2": _Case("Direct single-file synthesis", _case_m2),
    "M3": _Case("Multi-file dependency DAG", _case_m3),
    "M4": _Case("Targeted brownfield line repair", _case_m4),
    "M5": _Case("Python project swarm", _case_m5),
    "M6": _Case("Interactive web swarm with Chromium", _case_m6, (DEFAULT_SANDBOX_IMAGE, DEFAULT_BROWSER_IMAGE)),
}


def _model_preflight(base_url: str, models: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    url = urlsplit(base_url)
    try:
        # Direct literal loopback: no environment proxy or redirect handling.
        with closing(HTTPConnection(url.hostname, url.port, timeout=8)) as connection:
            connection.request("GET", "/api/tags")
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f"Ollama /api/tags returned HTTP {response.status}.")
                tags = json.loads(response.read(2_000_000))
        if not isinstance(tags, dict) or not isinstance(tags.get("models"), list):
            raise ValueError("Ollama /api/tags did not return a model list.")
    except (OSError, HTTPException, ValueError) as exc:
        return {model: {"ready": False, "error": f"Ollama preflight failed: {exc}"} for model in models}

    installed = {}
    for item in tags["models"]:
        if isinstance(item, dict):
            name = item.get("model") or item.get("name")
            if isinstance(name, str):
                installed[name] = item
    return {
        model: (
            {"ready": True, "digest": installed[model].get("digest")}
            if model in installed else {"ready": False, "error": f"Local Ollama model is not installed: {model}."}
        )
        for model in models
    }


def _image_preflight(image: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}", image],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {"ready": False, "error": "Docker image inspection could not run."}
    if result.returncode != 0 or result.stdout.split() != [image, "linux"]:
        return {"ready": False, "error": f"Docker could not confirm the exact cached Linux image: {image}."}
    return {"ready": True}


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "--no-pager", *args],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _matrix(args: argparse.Namespace, output_dir: Path | None) -> dict[str, Any]:
    started_at = datetime.now(timezone.utc).isoformat()
    models = (args.model, args.secondary_model) if args.secondary_model else (args.model,)
    selections = tuple(dict.fromkeys(args.case or _CASES))
    revision = _git("rev-parse", "HEAD")
    engine_diff = _git("status", "--porcelain", "--", "hivo")
    model_checks = _model_preflight(args.base_url, models)
    image_checks = {
        image: _image_preflight(image)
        for image in dict.fromkeys(image for selection in selections for image in _CASES[selection].images)
    }
    can_stream = callable(getattr(OllamaClient, "chat_stream", None))
    sandbox = DockerSandboxExecutor(image=DEFAULT_SANDBOX_IMAGE, timeout_sec=20.0, per_run_timeout_sec=10.0)
    cases = []
    interrupted = False
    for model in models:
        for case_id in selections:
            case = _CASES[case_id]
            checks = (model_checks[model], *(image_checks[image] for image in case.images))
            blockers = [check["error"] for check in checks if not check["ready"]]
            if case_id == "M1" and not can_stream:
                blockers.append("This checkout does not provide OllamaClient.chat_stream.")
            if interrupted:
                details = {"status": "skipped", "error": "An earlier case was interrupted."}
            elif blockers:
                details = {"status": "blocked", "error": "; ".join(blockers)}
            elif args.dry_run:
                details = {"status": "skipped", "reason": "dry_run"}
            else:
                print(f"Running {case_id} with {model}: {case.name}", file=sys.stderr, flush=True)
                start_ns = time.perf_counter_ns()
                try:
                    with TemporaryDirectory(prefix=f".{case_id}-", dir=output_dir) as scratch:
                        run = _Run(Path(scratch).resolve(), model, args.base_url, revision or "fresh-workspace", sandbox)
                        details = case.run(run)
                except KeyboardInterrupt:
                    interrupted = True
                    details = {"status": "interrupted", "error": "Live case interrupted."}
                except Exception as exc:
                    details = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                details["wall_elapsed_ms"] = (time.perf_counter_ns() - start_ns) / 1e6
            cases.append({"case_id": case_id, "name": case.name, "model": model, **details})

    summary = {
        "total": len(cases),
        **{status: sum(case["status"] == status for case in cases)
           for status in ("verified", "failed", "blocked", "skipped", "interrupted")},
    }
    return {
        "meta": {
            "mode": "dry_run" if args.dry_run else "live",
            "started_at_utc": started_at,
            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
            "git_head": revision,
            "engine_worktree_dirty": bool(engine_diff) if engine_diff is not None else None,
            "runner_sha256": _sha256(Path(__file__).read_bytes()),
            "models": models,
            "selected_cases": selections,
            "ollama_base_url": args.base_url,
            "m1_first_token_basis": "First non-empty visible-text callback, from the start of chat_stream",
            "m1_tokens_per_sec_basis": "Ollama completion tokens / end-to-end wall seconds",
            "preflight": {
                "v2_imports": "ok", "native_chat_stream": can_stream,
                "models": model_checks, "sealed_docker_images": image_checks,
            },
        },
        "summary": summary,
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Installed primary model (default: {DEFAULT_MODEL}).")
    parser.add_argument("--secondary-model", help="Run a separate cohort, e.g. qwen3.5:2b-q4_K_M.")
    parser.add_argument("--base-url", default=DEFAULT_OLLAMA_BASE_URL, help="Literal loopback Ollama URL.")
    parser.add_argument("--case", action="append", choices=tuple(_CASES), help="Case to run; repeat to select multiple.")
    parser.add_argument("--output-dir", type=Path, help="Directory for a new results.json (required for live runs).")
    parser.add_argument("--dry-run", action="store_true", help="Check imports, model tags and image IDs without inference.")
    args = parser.parse_args(argv)
    if not args.dry_run and args.output_dir is None:
        parser.error("--output-dir is required for live runs.")
    try:
        args.base_url = _validate_local_url(args.base_url)
        _validate_local_model_tag(args.model)
        if args.secondary_model is not None:
            _validate_local_model_tag(args.secondary_model)
            if args.model == args.secondary_model:
                raise ValueError("Choose a different tag for --secondary-model.")
    except ValueError as exc:
        parser.error(str(exc))

    output_dir = None
    try:
        if args.output_dir is not None:
            output_dir = args.output_dir.resolve()
            output_dir.mkdir(parents=True, exist_ok=True)
        # Reserve the destination before any inference and never overwrite prior evidence.
        destination = (
            (output_dir / "results.json").open("x", encoding="utf-8", newline="\n")
            if output_dir is not None else nullcontext(sys.stdout)
        )
        with destination as report_file:
            report = _matrix(args, output_dir)
            json.dump(report, report_file, ensure_ascii=False, allow_nan=False, indent=2)
            report_file.write("\n")
    except (OSError, ValueError) as exc:
        print(f"Verification setup/report failed: {exc}", file=sys.stderr)
        return 2

    summary = report["summary"]
    if output_dir is not None:
        print(f"Wrote {output_dir / 'results.json'}: {json.dumps(summary)}", file=sys.stderr)
    if summary["interrupted"]:
        return 130
    if summary["failed"]:
        return 1
    return 2 if summary["blocked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
