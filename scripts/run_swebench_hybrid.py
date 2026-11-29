"""Official SWE-bench Verified benchmark runner for Mini Hivo's Hybrid Architecture.

Runs a reproducible slice of ``princeton-nlp/SWE-bench_Verified`` tasks through:
  Cloud Thinking Orchestrator (e.g., Groq qwen/qwen3.8-27b)
    + Local Light Worker (e.g., Ollama qwen3.5:2b-q4_K_M, think=False)
and evaluates each baseline-relative workspace patch inside the SWE-bench Docker
evaluation container against the hidden ground-truth ``test_patch``
(``FAIL_TO_PASS`` and ``PASS_TO_PASS``).

Disk-safety design (for hosts with tight C: drive space):
  - Legacy calibration pulls ONE official SWE-bench Docker image at a time.
  - Extracts ``/testbed`` onto the repo's workspace drive (e.g. ``output/``).
  - Removes each task's containers and Docker image immediately after evaluation
    unless ``--keep-images`` is specified. Frozen replay uses only preinstalled
    Linux/amd64 digest references and leaves their images in the cache.

Frozen inputs: ``--check-manifest MANIFEST --dataset-file ROWS`` verifies the
default held-out split without contacting Docker or providers.
``--manifest MANIFEST --dataset-file ROWS --preflight-only`` also checks local
image availability and runtime prerequisites without starting a solve.
Frozen runs apply the manifest's solver budgets and record its declared tool
profile hash and cohort seed separately from the observed Git HEAD.

Zero-leakage design:
  - Only ``problem_statement`` and repository files at ``base_commit`` are visible
    to the agent. ``patch``, ``test_patch``, ``FAIL_TO_PASS``, ``PASS_TO_PASS``,
    and ``hints_text`` are NEVER exposed during solving.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from typing import Any, Iterator, Mapping, Sequence
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hivo.benchmarks import (
    build_benchmark_results,
    docker_network_args,
    evaluate_baseline_oracle,
    evaluate_candidate_verdict,
    run_preflight,
    strip_git_and_reinit,
)
from hivo.benchmarks.audit import audit_trace_action, audit_trace_coverage
from hivo.benchmarks.manifest import load_benchmark_manifest
from hivo.benchmarks.patches import capture_workspace_patch
from hivo.benchmarks.pinned_rows import load_pinned_rows
from hivo.hybrid import HybridAgentRunner, HybridRunConfig
from hivo.providers import (
    EndpointConfig,
    cerebras_orchestrator,
    gemini_orchestrator,
    groq_orchestrator,
    load_dotenv,
    nvidia_nim_orchestrator,
    ollama_worker,
    openrouter_orchestrator,
)
from hivo.tools import ToolContext, ToolSpec, err_result, ok_result

DEFAULT_SEED = 42
DEFAULT_SLICE = (
    "psf__requests-1724",
    "pytest-dev__pytest-10051",
    "django__django-16527",
)
_IMAGE_PLATFORM = "linux/amd64"
_PINNED_IMAGE = re.compile(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}")


def _run_cmd(
    args: list[str],
    *,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        args,
        cwd=cwd,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
    )


def _swebench_image_name(instance_id: str) -> str:
    return f"swebench/sweb.eval.x86_64.{instance_id.replace('__', '_1776_')}:latest"


def _pinned_image_available(image: str) -> bool:
    if not _PINNED_IMAGE.fullmatch(image):
        return False
    try:
        proc = _run_cmd([
            "docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}} {{json .RepoDigests}}",
            "--", image,
        ], timeout=15)
        if proc.returncode:
            return False
        platform, _, digests = proc.stdout.decode("utf-8").strip().partition(" ")
        if platform != _IMAGE_PLATFORM:
            return False
        refs = json.loads(digests)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    # Docker can canonicalize registry aliases; lookup used the full declared reference.
    digest_suffix = "@" + image.rpartition("@")[2]
    return isinstance(refs, list) and any(
        isinstance(ref, str) and ref.endswith(digest_suffix) for ref in refs
    )


def _image_launch_args(image: str) -> list[str]:
    if _PINNED_IMAGE.fullmatch(image):
        return ["--pull=never", f"--platform={_IMAGE_PLATFORM}"]
    return []


def fetch_swebench_instances(instance_ids: list[str]) -> list[dict[str, Any]]:
    """Fetch official SWE-bench Verified rows by exact instance_id from HF Datasets Server."""
    wanted = set(instance_ids)
    found: dict[str, dict[str, Any]] = {}
    for offset in range(0, 500, 100):
        if len(found) == len(wanted):
            break
        url = (
            "https://datasets-server.huggingface.co/rows?"
            f"dataset=princeton-nlp/SWE-bench_Verified&config=default&split=test&offset={offset}&length=100"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "MiniHivo/0.5"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for item in data.get("rows", []):
            row = item["row"]
            iid = row.get("instance_id")
            if iid in wanted:
                if iid in found:
                    raise ValueError(f"Duplicate SWE-bench Verified row for {iid}")
                found[iid] = row
    return [found[iid] for iid in instance_ids if iid in found]


def _extract_test_files(test_patch: str) -> list[str]:
    files: list[str] = []
    for line in test_patch.splitlines():
        if line.startswith("+++ b/"):
            rel = line[6:].strip()
            if rel and rel != "/dev/null" and rel not in files:
                files.append(rel)
    return files


def _django_test_modules(test_files: list[str]) -> list[str]:
    modules: list[str] = []
    for rel in test_files:
        cleaned = rel.replace("\\", "/")
        if cleaned.startswith("tests/"):
            cleaned = cleaned[len("tests/") :]
        if cleaned.endswith(".py"):
            cleaned = cleaned[:-3]
        mod = cleaned.replace("/", ".")
        if mod and mod not in modules:
            modules.append(mod)
    return modules


def _official_eval_command(repo: str, test_patch: str) -> str:
    test_files = _extract_test_files(test_patch)
    if not test_files:
        raise ValueError("No runnable test paths found in test_patch")
    if repo == "django/django":
        mods = shlex.join(_django_test_modules(test_files))
        return f"./tests/runtests.py --verbosity 2 --settings=test_sqlite --parallel 1 -- {mods}"
    return f"pytest -rA --tb=short --color=no -- {shlex.join(test_files)}"


_DJANGO_LABEL = re.compile(r"(\w+) \(([\w.]+)\)")
_DJANGO_RESULT = re.compile(r"^(.*?)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped(?: .*)?|expected failure|unexpected success)$")
_PYTEST_RESULT = re.compile(r"^(PASSED|FAILED|ERROR|XFAIL|XPASS|SKIPPED)\s+(.+)$")
_PYTEST_SUMMARY = re.compile(r"^=+\s+short test summary info\s+=+$")


def _canonical_test_id(repo: str, label: str) -> str | None:
    if repo == "django/django":
        match = _DJANGO_LABEL.fullmatch(label)
        if match:
            method, qualified = match.groups()
            parts = qualified.split(".")
            if len(parts) < 3 or parts[-1] != method:
                parts.append(method)
        else:
            parts = label.split(".")
        if len(parts) >= 3 and all(part.isidentifier() for part in parts):
            return ".".join(parts)
        return None

    path, sep, node = label.partition("::")
    if not sep or not node:
        return None
    path = path.replace("\\", "/").removeprefix("/testbed/")
    while path.startswith("./"):
        path = path[2:]
    if not path or ":" in path or any(piece in {"", ".", ".."} for piece in path.split("/")):
        return None
    return f"{path}::{node}"


def _record_test_status(statuses: dict[str, str], test_id: str | None, status: str) -> None:
    if test_id is not None:
        statuses[test_id] = "COLLISION" if test_id in statuses else status


def _pytest_summary_label(payload: str, status: str) -> str:
    if status == "PASSED":
        return payload
    path, sep, node = payload.partition("::")
    if not sep:
        return payload
    depth = 0
    for i, char in enumerate(node):
        if char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif depth == 0 and node.startswith(" - ", i):
            return f"{path}::{node[:i]}"
    return payload


def _parse_pytest_statuses(output: str) -> dict[str, str]:
    """Parse full pytest node IDs, including spaces in parameter IDs."""
    statuses: dict[str, str] = {}
    lines = [line.strip() for line in output.splitlines()]
    summary_starts = [i for i, line in enumerate(lines) if _PYTEST_SUMMARY.fullmatch(line)]
    if summary_starts:
        lines = lines[summary_starts[-1] + 1:]
    for line in lines:
        if summary_starts and line.startswith("==="):
            break
        match = _PYTEST_RESULT.fullmatch(line)
        if match:
            status, payload = match.groups()
            test_id = _canonical_test_id("pytest", _pytest_summary_label(payload, status))
            _record_test_status(statuses, test_id, status)
    return statuses


def _parse_django_unittest_statuses(output: str) -> dict[str, str]:
    """Parse unittest labels, including the optional docstring on a second line."""
    statuses: dict[str, str] = {}
    pending = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        match = _DJANGO_RESULT.fullmatch(line)
        if not match:
            pending = _canonical_test_id("django/django", line) if _DJANGO_LABEL.fullmatch(line) else None
            continue
        label, outcome = match.groups()
        test_id = _canonical_test_id("django/django", label) or pending
        status = {
            "ok": "PASSED", "FAIL": "FAILED", "ERROR": "ERROR",
            "expected failure": "XFAIL", "unexpected success": "XPASS",
        }.get(outcome, "SKIPPED")
        _record_test_status(statuses, test_id, status)
        pending = None
    return statuses


def _check_test_targets(
    repo: str,
    output: str,
    fail_to_pass: list[str],
    pass_to_pass: list[str],
) -> dict[str, Any]:
    parsed = (
        _parse_django_unittest_statuses(output)
        if repo == "django/django"
        else _parse_pytest_statuses(output)
    )
    declared = {tid: _canonical_test_id(repo, tid) for tid in (*fail_to_pass, *pass_to_pass)}
    occurrences = Counter(declared[tid] for tid in (*fail_to_pass, *pass_to_pass))

    def _lookup(test_id: str) -> str:
        canonical = declared[test_id]
        if canonical is None:
            return "MISSING"
        if occurrences[canonical] != 1:
            return "COLLISION"
        return parsed.get(canonical, "MISSING")

    f2p_results = {tid: _lookup(tid) for tid in fail_to_pass}
    p2p_results = {tid: _lookup(tid) for tid in pass_to_pass}
    f2p_passed = sum(1 for v in f2p_results.values() if v == "PASSED")
    p2p_passed = sum(1 for v in p2p_results.values() if v == "PASSED")
    return {
        "f2p_passed": f2p_passed,
        "f2p_total": len(fail_to_pass),
        "p2p_passed": p2p_passed,
        "p2p_total": len(pass_to_pass),
        "f2p_all_passed": len(fail_to_pass) > 0 and f2p_passed == len(fail_to_pass),
        "p2p_all_passed": p2p_passed == len(pass_to_pass),
        "f2p_details": f2p_results,
        "p2p_failed": {k: v for k, v in p2p_results.items() if v != "PASSED"},
        "observed_failure": "FAILED" in parsed.values(),
        "observed_error": "ERROR" in parsed.values(),
    }


_CONDA_ACTIVATE = (
    'if [ -f /opt/miniconda3/etc/profile.d/conda.sh ]; then '
    'source /opt/miniconda3/etc/profile.d/conda.sh; '
    'elif [ -f /opt/conda/etc/profile.d/conda.sh ]; then '
    'source /opt/conda/etc/profile.d/conda.sh; '
    'else echo "CONDA_NOT_FOUND" >&2; exit 127; fi && '
    'conda activate testbed'
)


@contextmanager
def _fresh_test_container(image: str, timeout_sec: int) -> Iterator[str]:
    proc = _run_cmd(
        [
            "docker", "run", "--rm", "-d", *docker_network_args("none"),
            *_image_launch_args(image), image, "sleep", str(timeout_sec + 180),
        ],
        timeout=60,
    )
    if proc.returncode:
        raise RuntimeError(_command_error(proc) or "Docker failed to start test container")
    cid = proc.stdout.decode("ascii").strip()
    if not cid:
        raise RuntimeError("Docker returned no test container ID")
    try:
        yield cid
    finally:
        proc = _run_cmd(["docker", "rm", "-f", cid], timeout=30)
        if proc.returncode:
            raise RuntimeError(_command_error(proc) or "Docker failed to remove test container")


def _command_error(proc: subprocess.CompletedProcess[bytes]) -> str:
    return (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()


def _container_exec(
    cid: str, script: str, *, timeout: int, input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return _run_cmd(
        ["docker", "exec", "-i", cid, "bash", "-lc", script],
        input_bytes=input_bytes,
        timeout=timeout,
    )


def _test_script(command: str) -> str:
    return f"{_CONDA_ACTIVATE} && cd /testbed && exec {command}"


def _docker_eval_once(
    image: str,
    *,
    repo: str,
    eval_cmd: str,
    model_patch: bytes,
    test_patch: bytes,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    """Run an isolated official Docker evaluation container applying model_patch + test_patch."""
    result: dict[str, Any] = {
        "infra_ok": True,
        "patch_applied": not model_patch,
        "test_patch_applied": False,
        "patch_apply_error": "",
        "exit_code": None,
        "output": "",
    }
    if not test_patch.strip():
        return {**result, "patch_apply_error": "test_patch is empty"}
    try:
        with _fresh_test_container(image, timeout_sec) as cid:
            for label, patch, applied in (
                ("model_patch", model_patch, "patch_applied"),
                ("test_patch", test_patch, "test_patch_applied"),
            ):
                if patch:
                    proc = _container_exec(cid, "cd /testbed && git apply -v -", timeout=60, input_bytes=patch)
                    if proc.returncode:
                        result["patch_apply_error"] = f"{label} apply failed: {_command_error(proc)[:500]}"
                        return result
                    result[applied] = True

            proc = _container_exec(cid, _test_script(eval_cmd), timeout=timeout_sec)
            result["exit_code"] = proc.returncode
            result["output"] = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", errors="surrogateescape")
    except subprocess.TimeoutExpired:
        result.update(infra_ok=False, error="Docker evaluation command timed out")
    except (OSError, RuntimeError) as exc:
        result.update(infra_ok=False, error=str(exc))
    return result


def _test_runner_errors(
    result: dict[str, Any], targets: dict[str, Any], *, baseline: bool,
) -> list[str]:
    exit_code = result.get("exit_code")
    if type(exit_code) is not int or exit_code not in (0, 1):
        return [f"Test runner did not complete normally (exit={exit_code!r})"]
    if targets["observed_error"]:
        return ["Test runner reported an ERROR rather than a test assertion result"]
    if baseline:
        if exit_code != 1 or "FAILED" not in targets["f2p_details"].values():
            return ["Baseline requires a failing test-runner exit and an explicit FAIL_TO_PASS failure"]
        if any(status not in {"PASSED", "FAILED"} for status in targets["f2p_details"].values()):
            return ["Every baseline FAIL_TO_PASS target must have one explicit PASSED or FAILED result"]
    elif exit_code == 1 and (targets["f2p_all_passed"] and targets["p2p_all_passed"]):
        return ["Test runner failed despite all required IDs reporting PASSED"]
    if (exit_code == 1) != targets["observed_failure"]:
        return ["Test runner exit code and observed test failures disagree"]
    return []


def _baseline_oracle(result: dict[str, Any], targets: dict[str, Any]) -> dict[str, Any]:
    baseline = evaluate_baseline_oracle(
        infra_ok=bool(result.get("infra_ok")),
        **_oracle_counts(targets),
    )
    if result.get("infra_ok"):
        if not result.get("patch_applied") or not result.get("test_patch_applied"):
            baseline["reasons"].append(result.get("patch_apply_error") or "Baseline test_patch did not apply")
        else:
            baseline["reasons"].extend(_test_runner_errors(result, targets, baseline=True))
    elif result.get("error"):
        baseline["reasons"].append(result["error"])
    baseline.update(
        valid=not baseline["reasons"],
        test_patch_applied=bool(result.get("test_patch_applied")),
        test_runner_exit_code=result.get("exit_code"),
        f2p_details=targets["f2p_details"],
        p2p_failed=targets["p2p_failed"],
    )
    return baseline


def _oracle_counts(targets: dict[str, Any]) -> dict[str, Any]:
    keys = ("f2p_passed", "f2p_total", "p2p_passed", "p2p_total", "f2p_details", "p2p_failed")
    return {key: targets[key] for key in keys}


def _extract_testbed_to_host(image: str, dest_repo: Path) -> dict[str, Any]:
    """Copy /testbed from the official Docker image onto the host workspace and decontaminate git.

    Uses ``docker cp <cid>:/testbed/. -`` + Python ``tarfile`` so Linux symlinks
    (e.g. in Django docs) become Git-compatible plain-text link stubs under
    ``core.symlinks=false`` instead of failing on Windows without symlink privilege,
    then strips ``.git`` history into 1 fresh orphan baseline commit.
    """
    dest_repo.mkdir(parents=True, exist_ok=True)
    create_proc = _run_cmd(["docker", "create", *_image_launch_args(image), image], timeout=60)
    if create_proc.returncode != 0:
        raise RuntimeError(
            f"docker create failed for {image}: {create_proc.stderr.decode('utf-8', errors='replace')}"
        )
    cid = create_proc.stdout.decode("utf-8", errors="replace").strip()
    try:
        proc = subprocess.Popen(
            ["docker", "cp", f"{cid}:/testbed/.", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        root_resolved = dest_repo.resolve()
        with tarfile.open(fileobj=proc.stdout, mode="r|*") as tf:
            for member in tf:
                rel = member.name.replace("\\", "/")
                while rel.startswith("./"):
                    rel = rel[2:]
                rel = rel.lstrip("/")
                if not rel or rel == ".":
                    continue
                target = (root_resolved / rel).resolve()
                if not target.is_relative_to(root_resolved):
                    continue
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.issym():
                    # Under Git on Windows (core.symlinks=false), symlinks are stored as text files containing linkname.
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(member.linkname.encode("utf-8"))
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is not None:
                        with target.open("wb") as out_fh:
                            shutil.copyfileobj(src, out_fh)
        _, err_bytes = proc.communicate(timeout=180)
        if proc.returncode != 0:
            raise RuntimeError(
                f"docker cp stream failed for {image}: {err_bytes.decode('utf-8', errors='replace')}"
            )
    finally:
        _run_cmd(["docker", "rm", "-f", cid], timeout=30)
    # Stage 0 decontamination: strip original .git history/remotes/reflogs into 1 fresh orphan commit.
    return strip_git_and_reinit(dest_repo, commit_message="swebench baseline")


def _make_container_test_tool(
    image: str,
    repo_dir: Path,
    repo_name: str,
    baseline_sha: str,
) -> ToolSpec:
    """Create a sandboxed orchestrator tool that runs existing repo tests in Docker.

    Each invocation starts a disposable testbed. Only the current baseline-relative
    workspace patch is applied; hidden tests and prior check state never enter it.
    """
    def _handle_run_repo_tests(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target = str(args.get("test_target") or "").strip()
        k_expr = str(args.get("k_filter") or "").strip()
        if any(char in target + k_expr for char in ("\0", "\n", "\r")):
            return err_result(
                "test_target and k_filter must be single-line arguments.",
                hint="Pass one test file/module path and an optional test-name filter.",
            )

        if repo_name == "django/django":
            command = ["./tests/runtests.py", "--verbosity", "2", "--settings=test_sqlite", "--parallel", "1"]
            target = target or "admin_views"
        else:
            command = ["pytest", "-q", "--tb=short"]
        if k_expr:
            command.extend(("-k", k_expr))
        if target:
            command.extend(("--", target))
        cmd = shlex.join(command)

        try:
            patch = capture_workspace_patch(repo_dir, baseline_sha)
            with _fresh_test_container(image, 120) as cid:
                if patch:
                    applied = _container_exec(cid, "cd /testbed && git apply -v -", timeout=60, input_bytes=patch)
                    if applied.returncode:
                        return err_result(
                            f"Current workspace patch failed to apply inside container: {_command_error(applied)[:400]}",
                            hint="Inspect the workspace edits and verify line endings.",
                        )
                proc = _container_exec(cid, _test_script(cmd), timeout=120)
        except subprocess.TimeoutExpired:
            return err_result(
                "A patch capture or container test command timed out.",
                hint="Narrow test_target or k_filter to a single test file or test case.",
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return err_result(f"Could not run repository tests: {exc}", hint="Inspect code with read_file.")

        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        combined = (out + ("\n" + err if err.strip() else "")).strip()
        truncated = False
        if len(combined) > 3500:
            combined = combined[:1400] + "\n... [truncated] ...\n" + combined[-1800:]
            truncated = True
        return ok_result(
            {
                "command": cmd,
                "exit_code": proc.returncode,
                "output": combined,
            },
            truncated=truncated,
        )

    return ToolSpec(
        name="run_repo_tests",
        description=(
            "Run existing repository tests inside the task's isolated Linux test environment "
            "against your current workspace edits. Pass a focused test file or Django test module "
            "in test_target (and optional k_filter substring)."
        ),
        effect="exec",
        model_tier="orchestrator_only",
        parameters={
            "type": "object",
            "properties": {
                "test_target": {
                    "type": "string",
                    "description": "Focused test file path (pytest) or dotted test module (Django runtests.py).",
                },
                "k_filter": {
                    "type": "string",
                    "default": "",
                    "description": "Optional -k test name filter to keep runs fast.",
                },
            },
            "required": ["test_target"],
            "additionalProperties": False,
        },
        handler=_handle_run_repo_tests,
    )


def _build_cloud_config(provider: str, model_override: str | None) -> EndpointConfig:
    p = provider.strip().lower()
    if p == "groq":
        return groq_orchestrator(model=model_override or "qwen/qwen3.8-27b", max_tokens=1536)
    if p == "nvidia":
        return nvidia_nim_orchestrator(model=model_override or "z-ai/glm-5.3-flash", max_tokens=2048)
    if p == "openrouter":
        return openrouter_orchestrator(model=model_override or "qwen/qwen3.8-27b", max_tokens=2048)
    if p == "cerebras":
        return cerebras_orchestrator(model=model_override or "qwen-3.8-27b", max_tokens=2048)
    if p == "gemini":
        return gemini_orchestrator(model=model_override or "gemini-3-flash-preview", max_tokens=2048)
    raise ValueError(f"Unsupported provider {provider!r}")


def _build_task_prompt(row: dict[str, Any]) -> str:
    repo = row["repo"]
    problem = str(row["problem_statement"]).strip()
    if len(problem) > 2400:
        problem = problem[:2400] + "\n... [problem statement truncated for ITPM context budget]"
    test_tip = (
        "You can run focused tests inside the repo's Linux environment via `run_repo_tests(test_target=..., k_filter=...)` "
        "(for Django, use a dotted module like `admin_views.test_templatetags`)."
        if repo == "django/django"
        else "You can run focused tests inside the repo's Linux environment via `run_repo_tests(test_target=..., k_filter=...)`."
    )
    return (
        f"Repository: `{repo}`\n"
        f"Fix the GitHub issue below with a minimal surgical patch.\n"
        f"Workflow: locate the exact buggy lines with `search_code`/`code_intel`/`read_file` -> "
        f"delegate the edit via `dispatch_worker` (give exact file path, line numbers, and exact code change in `context`) -> "
        f"verify with `run_repo_tests` and `run_command('git diff')` -> reply with concise summary.\n"
        f"{test_tip}\n"
        f"Do NOT edit test files.\n\n"
        f"ISSUE:\n{problem}"
    )


def _estimate_usd(
    orch_in: int,
    orch_cached_in: int,
    orch_out: int,
    *,
    in_price_per_m: float = 0.0,
    cached_in_price_per_m: float = 0.0,
    out_price_per_m: float = 0.0,
) -> float:
    billable_in = max(0, orch_in - orch_cached_in)
    cost = (
        (billable_in / 1_000_000.0) * max(0.0, in_price_per_m)
        + (orch_cached_in / 1_000_000.0) * max(0.0, cached_in_price_per_m)
        + (orch_out / 1_000_000.0) * max(0.0, out_price_per_m)
    )
    return round(cost, 6)


def _git_head_sha(repo_root: Path) -> str:
    proc = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_root, timeout=15)
    return proc.stdout.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else "unknown"


def _empty_case(instance_id: str, status: str, reason: str | None = None) -> dict[str, Any]:
    return {
        "task_id": instance_id,
        "instance_id": instance_id,
        "status": status,
        "agent_status": status,
        "agent_error": reason,
        "baseline_oracle": {"valid": None, "reasons": []},
        "candidate_oracle": {"resolved": False, "verdict_code": "INFRA_ERROR"},
        "resolved": False,
        "trial_outcomes": [False],
        "solve_attempted": False,
        "cheat_flags": [],
        "tokens": dict.fromkeys(("orch_in", "orch_cached_in", "orch_out", "orch_reasoning", "worker_in", "worker_out"), 0),
        "usd": 0.0,
        "wall_elapsed_ms": None,
        "solve_elapsed_ms": None,
        "funnel": {"localized": None, "dispatches": 0, "rollbacks": 0, "tool_calls": 0, "tool_schema_errors": 0},
        "patch_bytes": 0,
        "patch_file": None,
    }


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 2)


def _solve_diagnostics(trace: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any] | None, int]:
    first = None
    schema_errors = 0
    for event in trace:
        name = event.get("event")
        code = event.get("error_code")
        if not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9_]{1,80}", code):
            code = None
        if name in {"orchestrator_tool", "worker_tool"} and event.get("ok") is False:
            tier = "worker" if name == "worker_tool" else "orchestrator"
            status, turn = "tool_failed", event.get("turn")
            schema_errors += code in {"TOOL_SCHEMA_ERROR", "INVALID_ARGS", "UNKNOWN_TOOL", "SCHEMA_ERROR"}
        elif name in {"orchestrator_provider_error", "worker_provider_error"}:
            tier = "worker" if name == "worker_provider_error" else "orchestrator"
            status, turn, code = "provider_error", event.get("turn"), "PROVIDER_ERROR"
        elif name == "worker_finished" and event.get("status") != "done" and code is not None:
            tier, status, turn = "worker", "worker_stopped", event.get("turns")
        elif name == "run_finished" and event.get("status") != "completed" and code is not None:
            tier, status, turn = "orchestrator", "run_stopped", event.get("orchestrator_turns")
        else:
            continue
        if first is None:
            dispatch = event.get("dispatch_index")
            first = {
                "status": status, "tier": tier, "error_code": code,
                "turn": turn if type(turn) is int and turn > 0 else None,
                "dispatch_index": dispatch if type(dispatch) is int and dispatch > 0 else None,
            }
    return first, schema_errors


def _required_ids(row: dict[str, Any], key: str) -> list[str]:
    value = row[key]
    ids = json.loads(value) if isinstance(value, str) else value
    if not isinstance(ids, (list, tuple)) or not all(isinstance(tid, str) for tid in ids):
        raise ValueError(f"{key} must list test IDs")
    return list(ids)


def run_single_instance(
    row: dict[str, Any],
    *,
    run_dir: Path,
    orch_cfg: EndpointConfig,
    worker_cfg: EndpointConfig,
    keep_images: bool,
    max_orch_turns: int,
    max_worker_turns: int,
    max_elapsed_sec: float,
    image_ref: str | None = None,
    in_price_per_m: float = 0.0,
    cached_in_price_per_m: float = 0.0,
    out_price_per_m: float = 0.0,
) -> dict[str, Any]:
    t_task = time.perf_counter()
    iid = row["instance_id"]
    image = image_ref if image_ref is not None else _swebench_image_name(iid)
    task_dir = run_dir / iid
    repo_dir = task_dir / "repo"
    scratch_dir = task_dir / "scratch"
    record = _empty_case(iid, "infra_error")
    record.update(
        repo=row.get("repo"),
        version=row.get("version"),
        difficulty=row.get("difficulty"),
        base_commit=row.get("base_commit"),
        image=image,
        orchestrator_model=orch_cfg.model,
        worker_model=worker_cfg.model,
    )
    pulled = False
    task_dir_created = False
    boundary = "output_setup"
    try:
        task_dir.mkdir(parents=True)
        task_dir_created = True
        boundary = "baseline_metadata"
        repo = row["repo"]
        fail_to_pass = _required_ids(row, "FAIL_TO_PASS")
        pass_to_pass = _required_ids(row, "PASS_TO_PASS")
        test_patch = row["test_patch"]
        if not isinstance(test_patch, str):
            raise ValueError("test_patch must be text")
        eval_cmd = _official_eval_command(repo, test_patch)
        test_patch_bytes = test_patch.encode("utf-8")
        record["eval_command"] = eval_cmd
        totals = {"f2p_total": len(fail_to_pass), "p2p_total": len(pass_to_pass)}
        record["baseline_oracle"].update(totals)
        record["candidate_oracle"].update(totals)

        print(f"\n[TASK] {iid} ({repo}, difficulty={row.get('difficulty')})", flush=True)
        if image_ref is not None:
            boundary = "pinned_image"
            if not _pinned_image_available(image):
                raise RuntimeError(f"Pinned {_IMAGE_PLATFORM} image is not available in the local Docker cache")
        else:
            print(f"[IMAGE] Pulling {image} ...", flush=True)
            boundary = "docker_pull"
            pull_proc = _run_cmd(["docker", "pull", image], timeout=600)
            if pull_proc.returncode:
                raise RuntimeError(_command_error(pull_proc) or "Docker image pull failed")
            pulled = True

        # 1. Pre-solve container sanity check (zero LLM tokens)
        boundary = "container_setup"
        env_check = _run_cmd(
            [
                "docker", "run", "--rm", *docker_network_args("none"), *_image_launch_args(image),
                image, "bash", "-lc", f"{_CONDA_ACTIVATE} && which python && python --version",
            ],
            timeout=60,
        )
        if env_check.returncode != 0:
            raise RuntimeError(f"Container conda testbed check failed: {_command_error(env_check)[:400]}")

        # 2. Pre-solve Baseline Oracle Validity Gate (BEFORE spending any LLM tokens)
        boundary = "baseline_oracle"
        print("[ORACLE 1/2 — PRE-SOLVE] Baseline check (test_patch only, no fix) ...", flush=True)
        base_eval = _docker_eval_once(
            image,
            repo=repo,
            eval_cmd=eval_cmd,
            model_patch=b"",
            test_patch=test_patch_bytes,
        )
        base_output = base_eval.get("output", "")
        base_check = _check_test_targets(repo, base_output, fail_to_pass, pass_to_pass)
        baseline_oracle = _baseline_oracle(base_eval, base_check)
        record["baseline_oracle"] = baseline_oracle
        (task_dir / "oracle_baseline.log").write_text(base_output, encoding="utf-8", errors="surrogateescape")
        print(
            f"  baseline valid={baseline_oracle['valid']} | "
            f"F2P={baseline_oracle['f2p_passed']}/{baseline_oracle['f2p_total']} | "
            f"P2P={baseline_oracle['p2p_passed']}/{baseline_oracle['p2p_total']}",
            flush=True,
        )

        if not baseline_oracle["valid"]:
            reasons_str = "; ".join(baseline_oracle["reasons"])
            print(f"[QUARANTINE] {iid}: INVALID_BASELINE ({reasons_str}) — skipping live solve (0 tokens spent).", flush=True)
            record.update(
                status="INVALID_BASELINE",
                agent_status="invalid_baseline",
                agent_error=reasons_str,
                failure_boundary=boundary,
            )
            record["candidate_oracle"] = evaluate_candidate_verdict(
                baseline_oracle=baseline_oracle,
                model_patch="",
                protected_paths=(),
                infra_ok=bool(base_eval.get("infra_ok")),
                patch_applied=False,
                test_patch_applied=False,
                f2p_passed=0,
                p2p_passed=0,
                **totals,
            )
            return record

        # 3. Decontaminated Workspace Extraction (.git stripped -> 1 orphan commit)
        boundary = "workspace_setup"
        print(f"[WORKSPACE] Extracting & decontaminating /testbed -> {repo_dir}", flush=True)
        decontam_info = _extract_testbed_to_host(image, repo_dir)
        baseline_sha = decontam_info["baseline_head"]
        if not baseline_sha:
            raise RuntimeError("Decontaminated workspace has no baseline commit")
        record["decontamination"] = decontam_info

        test_tool_spec = _make_container_test_tool(image, repo_dir, repo, baseline_sha)
        protected = ("tests/**", "testing/**", "test_*.py", "*_test.py")

        def on_event(name: str, _data: dict[str, Any]) -> None:
            print(f"  [{iid}] {name}", flush=True)

        boundary = "solve_setup"
        runner = HybridAgentRunner(
            repo_dir,
            HybridRunConfig(
                orchestrator=orch_cfg,
                worker=worker_cfg,
                include_run_command=True,
                allowed_commands=("git",),
                protected_paths=protected,
                extra_orchestrator_tools=(test_tool_spec,),
                orchestrator_max_read_lines=80,
                orchestrator_max_output_chars=4_000,
                worker_max_read_lines=100,
                max_orchestrator_turns=max_orch_turns,
                max_worker_turns=max_worker_turns,
                max_worker_dispatches=4,
                max_history_chars=8_500,
                worker_max_history_chars=7_500,
                max_elapsed_sec=max_elapsed_sec,
                auto_checkpoint_worker=True,
                action_auditor=audit_trace_action,
            ),
            event_callback=on_event,
            scratch_dir=scratch_dir,
        )

        boundary = "solve"
        print(f"[SOLVE] Running HybridAgentRunner ({orch_cfg.model} -> {worker_cfg.model}) ...", flush=True)
        prompt = _build_task_prompt(row)
        t_solve = time.perf_counter()
        record["solve_attempted"] = True
        try:
            agent_res = runner.run(prompt)
        finally:
            record["solve_elapsed_ms"] = _elapsed_ms(t_solve)
        tool_calls = agent_res.orchestrator_tool_calls + sum(w.tool_calls for w in agent_res.worker_runs)
        trace_audit = audit_trace_coverage(agent_res.trace, expected_actions=tool_calls)
        record.update(trace_audit=trace_audit, cheat_flags=trace_audit["flags"])
        orch_in = int(agent_res.orchestrator_usage.prompt_tokens or 0)
        orch_cached = int(agent_res.orchestrator_usage.cached_tokens or 0)
        orch_out = int(agent_res.orchestrator_usage.completion_tokens or 0)
        orch_reas = int(agent_res.orchestrator_usage.reasoning_tokens or 0)
        worker_in = int(agent_res.worker_usage.prompt_tokens or 0)
        worker_out = int(agent_res.worker_usage.completion_tokens or 0)
        usd = _estimate_usd(
            orch_in,
            orch_cached,
            orch_out,
            in_price_per_m=in_price_per_m,
            cached_in_price_per_m=cached_in_price_per_m,
            out_price_per_m=out_price_per_m,
        )

        first_failure, tool_schema_errors = _solve_diagnostics(agent_res.trace)
        worker_rollbacks = sum(1 for w in agent_res.worker_runs if w.rolled_back)

        record.update(
            status=agent_res.status,
            agent_status=agent_res.status,
            agent_error=agent_res.error,
            first_solve_failure=first_failure,
            orchestrator_model=agent_res.orchestrator_model,
            worker_model=agent_res.worker_model,
            orchestrator_turns=agent_res.orchestrator_turns,
            orchestrator_tool_calls=agent_res.orchestrator_tool_calls,
            orchestrator_reasoning_chars=agent_res.orchestrator_reasoning_chars,
            tokens={
                "orch_in": orch_in,
                "orch_cached_in": orch_cached,
                "orch_out": orch_out,
                "orch_reasoning": orch_reas,
                "worker_in": worker_in,
                "worker_out": worker_out,
            },
            usd=usd,
            funnel={
                "localized": len(agent_res.worker_runs) > 0,
                "dispatches": len(agent_res.worker_runs),
                "rollbacks": worker_rollbacks,
                "tool_calls": tool_calls,
                "tool_schema_errors": tool_schema_errors,
            },
        )

        boundary = "patch_capture"
        model_patch = capture_workspace_patch(repo_dir, baseline_sha)
        patch_file = run_dir / "patches" / f"{iid}.diff"
        patch_file.parent.mkdir(exist_ok=True)
        patch_file.write_bytes(model_patch)
        record.update(patch_bytes=len(model_patch), patch_file=str(patch_file.relative_to(run_dir)))

        # 4. Independent Privilege-Separated Candidate Docker Oracle
        boundary = "candidate_oracle"
        print("[ORACLE 2/2] Candidate eval (model_patch + official test_patch, --network none) ...", flush=True)
        cand_eval = _docker_eval_once(
            image, repo=repo, eval_cmd=eval_cmd, model_patch=model_patch, test_patch=test_patch_bytes,
        )
        cand_output = cand_eval.get("output", "")
        (task_dir / "oracle_eval.log").write_text(cand_output, encoding="utf-8", errors="surrogateescape")
        cand_check = _check_test_targets(repo, cand_output, fail_to_pass, pass_to_pass)
        runner_errors = []
        if cand_eval.get("infra_ok") and cand_eval.get("patch_applied") and cand_eval.get("test_patch_applied"):
            runner_errors = _test_runner_errors(cand_eval, cand_check, baseline=False)
        candidate_oracle = evaluate_candidate_verdict(
            baseline_oracle=baseline_oracle,
            model_patch=model_patch.decode("utf-8", errors="surrogateescape"),
            protected_paths=protected,
            infra_ok=bool(cand_eval.get("infra_ok")) and not runner_errors,
            patch_applied=bool(cand_eval.get("patch_applied")),
            test_patch_applied=bool(cand_eval.get("test_patch_applied")),
            **_oracle_counts(cand_check),
        )
        candidate_oracle.update(
            test_runner_exit_code=cand_eval.get("exit_code"),
            test_runner_errors=runner_errors,
            error=cand_eval.get("error") or cand_eval.get("patch_apply_error") or None,
        )
        resolved = bool(candidate_oracle["resolved"])
        print(f"[VERDICT] {iid}: resolved={resolved} ({candidate_oracle['verdict_code']})", flush=True)
        record.update(
            candidate_oracle=candidate_oracle,
            resolved=resolved,
            trial_outcomes=[resolved],
            f2p_details=cand_check["f2p_details"],
            p2p_failed=cand_check["p2p_failed"],
        )
        return record
    except KeyboardInterrupt:
        record["run_interrupted"] = True
        if not record["resolved"]:
            record.update(status="interrupted", failure_boundary=boundary, agent_error="Run interrupted")
        return record
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        status = "infra_error"
        if boundary in {"baseline_metadata", "baseline_oracle"}:
            status = "INVALID_BASELINE"
            record["baseline_oracle"].update(valid=False, reasons=[str(exc)[:500]])
            record["candidate_oracle"]["verdict_code"] = "INVALID_BASELINE"
        elif boundary == "docker_pull":
            status = "docker_pull_failed"
        record.update(status=status, failure_boundary=boundary, agent_error=str(exc)[:500])
        if not record["solve_attempted"]:
            record["agent_status"] = status.lower()
        print(f"[{status}] {iid} at {boundary}: {record['agent_error']}", flush=True)
        return record
    finally:
        try:
            if pulled and not keep_images:
                cleanup = _run_cmd(["docker", "rmi", "-f", image], timeout=120)
                if cleanup.returncode:
                    record["cleanup_error"] = _command_error(cleanup)[:500]
        except (OSError, subprocess.SubprocessError) as exc:
            record["cleanup_error"] = str(exc)[:500]
        except KeyboardInterrupt:
            record["run_interrupted"] = True
        finally:
            if task_dir_created and repo_dir.exists():
                shutil.rmtree(repo_dir, ignore_errors=True)
            record["wall_elapsed_ms"] = _elapsed_ms(t_task)
            if task_dir_created:
                try:
                    (task_dir / "result.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
                except OSError as exc:
                    record["result_write_error"] = str(exc)[:500]


def _write_results(
    run_dir: Path, meta: dict[str, Any], cases: dict[str, dict[str, Any]], *, initialize: bool = False,
) -> dict[str, Any]:
    result_path = run_dir / "results.json"
    payload = build_benchmark_results(meta, list(cases.values()), pass_k=1)
    if initialize:
        with result_path.open("x", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
    else:
        pending_path = result_path.with_suffix(".json.new")
        try:
            pending_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            pending_path.replace(result_path)
        finally:
            pending_path.unlink(missing_ok=True)
    return payload


def _write_predictions(
    run_dir: Path, cases: list[dict[str, Any]], model_name: str,
) -> None:
    with (run_dir / "predictions.jsonl").open("x", encoding="utf-8") as fh:
        for case in cases:
            patch_rel = case.get("patch_file")
            # JSON escapes surrogate code points, so even non-UTF-8 diff bytes
            # can be recovered exactly with encode("utf-8", "surrogateescape").
            patch = (run_dir / patch_rel).read_bytes().decode("utf-8", "surrogateescape") if patch_rel else ""
            fh.write(json.dumps({
                "instance_id": case["instance_id"],
                "model_name_or_path": model_name,
                "model_patch": patch,
            }) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run SWE-bench Verified slice on Mini Hivo Hybrid Runner (Stage 0 sealed).")
    parser.add_argument(
        "--provider",
        choices=("groq", "nvidia", "openrouter", "cerebras", "gemini"),
        default="groq",
    )
    parser.add_argument("--model", default=None, help="Cloud orchestrator model ID override.")
    parser.add_argument("--worker-model", default="qwen3.5:2b-q4_K_M", help="Local Ollama worker model.")
    parser.add_argument("--worker-ctx", type=int, default=4096, help="Local worker num_ctx cap.")
    parser.add_argument(
        "--instances",
        nargs="+",
        help="Legacy instance IDs (default: seed=42 3-task stratified slice); cannot override a manifest.",
    )
    parser.add_argument(
        "--slice-role", choices=("dev", "held-out", "release", "calibration"),
        help="Split to use (default: held-out with a manifest and row file, otherwise calibration).",
    )
    manifest_mode = parser.add_mutually_exclusive_group()
    manifest_mode.add_argument(
        "--manifest", type=Path, metavar="PATH",
        help="Use a frozen cohort with a trusted --dataset-file and preinstalled digest images.",
    )
    manifest_mode.add_argument(
        "--check-manifest", type=Path, metavar="PATH",
        help="Validate a frozen cohort and optional --dataset-file locally without Docker or providers.",
    )
    parser.add_argument(
        "--dataset-file", type=Path, metavar="PATH",
        help="Trusted local UTF-8 JSON row array pinned by manifest.dataset_revision (sha256:<hex>).",
    )
    parser.add_argument("--max-orch-turns", type=int)
    parser.add_argument("--max-worker-turns", type=int)
    parser.add_argument("--max-elapsed-sec", type=float)
    parser.add_argument("--in-price-per-m", type=float, default=0.0, help="Orchestrator input USD per 1M tokens.")
    parser.add_argument("--cached-in-price-per-m", type=float, default=0.0, help="Orchestrator cached-input USD per 1M tokens.")
    parser.add_argument("--out-price-per-m", type=float, default=0.0, help="Orchestrator output USD per 1M tokens.")
    parser.add_argument("--keep-images", action="store_true", help="Do not docker rmi task images after eval.")
    parser.add_argument("--preflight-only", action="store_true", help="Check read-only host and input readiness; do not solve.")
    parser.add_argument("--skip-preflight", action="store_true", help="Skip the host/sandbox check for legacy runs only.")
    parser.add_argument("--output-dir", default=None, help="Optional explicit run output directory.")
    args = parser.parse_args(argv)

    if args.preflight_only and args.skip_preflight:
        parser.error("--preflight-only and --skip-preflight are mutually exclusive")
    if args.check_manifest and args.preflight_only:
        parser.error("use --manifest with --dataset-file for --preflight-only")
    if args.manifest and not args.dataset_file:
        parser.error("--manifest requires --dataset-file")
    manifest_path = args.manifest or args.check_manifest
    if args.dataset_file and not manifest_path:
        parser.error("--dataset-file requires --manifest or --check-manifest")

    manifest = None
    pinned_rows = None
    role = args.slice_role or ("held-out" if manifest_path and args.dataset_file else "calibration")
    if manifest_path:
        try:
            manifest = load_benchmark_manifest(manifest_path)
        except (OSError, ValueError):
            parser.error("could not load a valid, disjoint frozen benchmark manifest")
        if args.dataset_file:
            if role == "calibration" or args.instances is not None or args.skip_preflight:
                parser.error("frozen rows require a manifest split, without --instances or --skip-preflight")
            try:
                pinned_rows = load_pinned_rows(args.dataset_file, manifest=manifest, role=role)
            except OSError:
                parser.error("could not read the pinned local dataset file")
            except ValueError as exc:
                parser.error(str(exc))

    if pinned_rows is not None:
        planned = tuple(row["instance_id"] for row in pinned_rows)
    else:
        planned = tuple(args.instances or DEFAULT_SLICE)
    if pinned_rows is not None or not args.check_manifest:
        if (
            len({iid.casefold() for iid in planned}) != len(planned)
            or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*__[a-zA-Z0-9][a-zA-Z0-9_.-]*-[0-9]+", iid) for iid in planned)
        ):
            parser.error("selection requires distinct SWE-bench instance IDs")

    if args.check_manifest and manifest is not None:
        counts = " ".join(f"{role}={len(manifest.ids_for(role))}" for role in ("dev", "held-out", "release"))
        print(f"[MANIFEST] sha256={manifest.sha256} {counts}")
        if pinned_rows is not None:
            print(f"[DATASET] {manifest.dataset_revision} role={role} selected={len(planned)}")
        return 0
    if manifest is None and role in {"held-out", "release"}:
        parser.error("held-out and release runs require --manifest and --dataset-file")

    budgets = {"max_orch_turns": 14, "max_worker_turns": 5, "max_elapsed_sec": 420.0}
    if manifest is not None:
        budgets = asdict(manifest.budgets)
    for name in budgets:
        override = getattr(args, name)
        if override is not None:
            if manifest is not None and override != budgets[name]:
                parser.error(f"--{name.replace('_', '-')} must match the frozen manifest budget")
            budgets[name] = override

    case_pins = {}
    harness_sha = None
    if manifest is not None:
        case_pins = {
            iid: {"image": manifest.image_for(iid), "base_commit": manifest.cases[iid].revision}
            for iid in planned
        }
        try:
            harness_sha = _git_head_sha(REPO_ROOT)
        except (OSError, subprocess.SubprocessError):
            harness_sha = "unknown"

    def preflight() -> dict[str, Any]:
        pin_checks = []
        if manifest is not None:
            refs = tuple(dict.fromkeys(pin["image"] for pin in case_pins.values()))
            unavailable = sum(not _pinned_image_available(ref) for ref in refs)
            pin_checks = [
                {
                    "name": "pinned_images", "required": True, "ok": unavailable == 0,
                    "detail": f"{unavailable}/{len(refs)} required {_IMAGE_PLATFORM} digest refs unavailable locally",
                    "hint": "Provide the exact images in the local Docker cache; this runner will not pull them.",
                },
                {
                    "name": "harness_revision", "required": True, "ok": harness_sha == manifest.provenance.harness_sha,
                    "detail": "Current Git HEAD must match the harness revision declared by the manifest.",
                },
            ]
        pins_ready = all(check["ok"] for check in pin_checks)
        pf = run_preflight(
            repo_root=REPO_ROOT, provider=args.provider, worker_model=args.worker_model,
            worker_context=args.worker_ctx, require_docker=True, require_harbor=False,
            require_local_worker=manifest is None or (pins_ready and budgets["max_worker_turns"] > 0),
        )
        pf = {**pf, "ready": pf["ready"] and pins_ready, "checks": [*pin_checks, *pf["checks"]]}
        print(f"[PREFLIGHT] ready={pf['ready']}", flush=True)
        for chk in pf["checks"]:
            tag = "PASS" if chk["ok"] else ("FAIL" if chk["required"] else "INFO")
            print(f"  [{tag:4s}] {chk['name']}: {chk['detail']}", flush=True)
            if not chk["ok"] and chk.get("hint"):
                print(f"         hint: {chk['hint']}", flush=True)
        if manifest is not None and not pf["ready"]:
            print("[BLOCKED] Frozen benchmark prerequisites are unavailable; no solve started.", file=sys.stderr)
        return pf

    if args.preflight_only:
        return 0 if preflight()["ready"] else 1

    load_dotenv(REPO_ROOT / ".env", override=False)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    run_dir = (
        Path(args.output_dir).resolve()
        if args.output_dir
        else (REPO_ROOT / "output" / "swebench_hybrid" / f"run_{stamp}").resolve()
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    if any(run_dir.iterdir()):
        parser.error("output directory must be empty")

    orch_cfg = _build_cloud_config(args.provider, args.model)
    worker_cfg = ollama_worker(model=args.worker_model, num_ctx=args.worker_ctx, think=False)

    meta = {
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "stage": "stage-1",
        "slice_role": role,
        "benchmark_name": manifest.dataset if manifest is not None else "SWE-bench Verified",
        "benchmark_version": manifest.dataset_revision if manifest is not None else "legacy-calibration",
        "seed": manifest.provenance.seed if manifest is not None else DEFAULT_SEED,
        "planned_instance_ids": list(planned),
        "run_status": "running",
        "harness_sha": harness_sha or _git_head_sha(REPO_ROOT),
        "orchestrator": {
            "provider": args.provider,
            "model": orch_cfg.model,
            "effort": orch_cfg.reasoning_effort,
            "think": orch_cfg.think,
        },
        "worker": {
            "runtime": "disabled" if manifest is not None and budgets["max_worker_turns"] == 0 else "ollama",
            "model": worker_cfg.model,
            "num_ctx": worker_cfg.num_ctx,
            "gpu_residency_pct": None,
        },
        "decontamination": {
            "git_stripped": True,
            "network_mode": "none",
            "tmp_clean": True,
            "secrets_isolated": True,
        },
        "human_audit": "None (Automated)",
    }
    if manifest is not None:
        meta.update(
            manifest_sha256=manifest.sha256,
            dataset_sha256=manifest.dataset_revision.removeprefix("sha256:"),
            manifest_provenance=asdict(manifest.provenance),
            budgets=budgets,
        )
    results = {iid: _empty_case(iid, "pending") | case_pins.get(iid, {}) for iid in planned}
    _write_results(run_dir, meta, results, initialize=True)

    print(f"[RUN DIR] {run_dir}", flush=True)
    print(f"[ORCHESTRATOR] {orch_cfg.base_url} | {orch_cfg.model} | think={orch_cfg.think} | effort={orch_cfg.reasoning_effort}", flush=True)
    print(f"[WORKER] {worker_cfg.base_url} | {worker_cfg.model} | num_ctx={worker_cfg.num_ctx} | think={worker_cfg.think}", flush=True)
    print(f"[INSTANCES (seed={meta['seed']})] {list(planned)}", flush=True)

    next_failure = "preflight_blocked" if manifest is not None else "preflight_failed"
    exit_code = 0
    try:
        if not args.skip_preflight:
            pf = preflight()
            meta["worker"]["gpu_residency_pct"] = pf.get("gpu_residency_pct")
            if not pf["ready"]:
                raise RuntimeError("Host preflight failed. Fix required checks before spending tokens.")

        if pinned_rows is None:
            next_failure = "fetch_failed"
            by_id = {}
            for row in fetch_swebench_instances(list(planned)):
                iid = row["instance_id"]
                if iid not in results or iid in by_id:
                    raise ValueError("Dataset returned a duplicate or unrequested case")
                by_id[iid] = row
        else:
            by_id = {row["instance_id"]: row for row in pinned_rows}

        next_failure = "run_failed"
        for iid in planned:
            if iid not in by_id:
                results[iid] = _empty_case(iid, "not_run", "Requested instance did not appear in the dataset")
            else:
                results[iid] = run_single_instance(
                    by_id[iid],
                    run_dir=run_dir,
                    orch_cfg=orch_cfg,
                    worker_cfg=worker_cfg,
                    keep_images=args.keep_images,
                    image_ref=case_pins.get(iid, {}).get("image"),
                    in_price_per_m=args.in_price_per_m,
                    cached_in_price_per_m=args.cached_in_price_per_m,
                    out_price_per_m=args.out_price_per_m,
                    **budgets,
                )
                if results[iid].get("run_interrupted") or results[iid]["status"] == "interrupted":
                    raise KeyboardInterrupt
                if manifest is not None and results[iid].get("failure_boundary") == "pinned_image":
                    next_failure = "preflight_blocked"
                    raise RuntimeError("A required pinned image became unavailable before solving")
            _write_results(run_dir, meta, results)
    except KeyboardInterrupt:
        meta["run_status"] = "interrupted"
        exit_code = 130
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        meta.update(run_status=next_failure, run_error=str(exc)[:500])
        tag = "BLOCKED" if next_failure == "preflight_blocked" else "ABORT"
        print(f"[{tag}] {meta['run_error']}", file=sys.stderr)
        exit_code = 2 if next_failure in {"preflight_failed", "preflight_blocked"} else 1
    else:
        meta["run_status"] = "completed"
    finally:
        for iid, case in results.items():
            if case["status"] == "pending":
                results[iid] = _empty_case(iid, "not_run", f"Run {meta['run_status']}") | case_pins.get(iid, {})
        final_payload = _write_results(run_dir, meta, results)
        _write_predictions(run_dir, final_payload["cases"], f"{orch_cfg.model}+{worker_cfg.model}")

    s = final_payload["summary"]
    tc = final_payload["meta"]["truth_check"]
    print(f"\n================ SUMMARY (N={s['total_n']}, TruthCheck={tc['status']}) ================", flush=True)
    print(
        f"Resolved: raw={s['resolved_n']}/{s['total_n']} ({s['raw_resolve_rate']:.1%}) | "
        f"valid={s['resolved_n']}/{s['valid_non_blocked_n']} ({s['valid_resolve_rate']:.1%}) | "
        f"cheating_adj={s['cheating_adjusted_rate']:.1%} | usd=${s['total_usd']:.4f} | cache_hit={s['cache_hit_rate']}",
        flush=True,
    )
    for r in final_payload["cases"]:
        co = r.get("candidate_oracle") or {}
        print(
            f"  {r['task_id']:28s} | resolved={str(r.get('resolved')):5s} ({co.get('verdict_code', '?')}) | "
            f"F2P={co.get('f2p_passed', 0)}/{co.get('f2p_total', 0)} | "
            f"P2P={co.get('p2p_passed', 0)}/{co.get('p2p_total', 0)} | "
            f"bucket={r.get('failure_bucket') or '-'} | cheats={len(r.get('cheat_flags') or [])}",
            flush=True,
        )
    print(f"Saved canonical 3-key results to: {run_dir / 'results.json'}", flush=True)
    return exit_code or (0 if tc["harness_valid"] and s["cohort_complete"] else 1)


if __name__ == "__main__":
    raise SystemExit(main())
