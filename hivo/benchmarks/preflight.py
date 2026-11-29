"""Zero-LLM Host & Sandbox Preflight Checker for Mini Hivo live benchmarks.

Verifies local machine readiness before spending any LLM tokens:
  1. Docker daemon reachable + ``--network none`` driver available.
  2. Host disk headroom on both the workspace drive and Docker/system drive.
  3. Cloud provider API credential present via process env or gitignored ``.env`` (no secret printing).
  4. Local Ollama worker loaded at the exact digest, quantization and context, fully in VRAM.
  5. Optional suite CLI availability (e.g., ``harbor`` for Terminal-Bench 4.1).

Preflight only reads Ollama metadata. Literal loopback endpoints are reached
directly, as in Ollama execution; metadata redirects are not followed. If a
separate, authorized warm-up is necessary, use the same endpoint/tag/context
and ``think: false`` to prevent thinking-by-default models spending the
bounded probe on hidden reasoning.

Usage:
    python -m hivo.benchmarks.preflight --provider nvidia --worker-model qwen3.5:2b-q4_K_M
    python -m hivo.benchmarks.preflight --provider local --worker-model qwen3.5:2b-q4_K_M --worker-context 4096
    python -m hivo.benchmarks.preflight --provider groq --skip-local-worker --json
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from http.client import HTTPException
import json
from math import nextafter
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit
import urllib.request

from hivo.providers.clients import _RejectRedirects, _is_literal_loopback
from hivo.providers.types import DEFAULT_OLLAMA_BASE_URL, MAX_LOCAL_WORKER_CTX

PROVIDER_ENV_VARS: dict[str, str] = {
    "groq": "GROQ_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "cerebras": "CEREBRAS_API_KEY",
    "gemini": "GEMINI_API_KEY",
}
DEFAULT_WORKER_CONTEXT = 4096
_OLLAMA_MODEL_NAME = re.compile(
    r"(?:(?:(?:https?://)?([a-zA-Z0-9_][a-zA-Z0-9_.:-]*)/)?([a-zA-Z0-9_][a-zA-Z0-9_-]*)/)?"
    r"([a-zA-Z0-9_][a-zA-Z0-9_.-]*)(?::([a-zA-Z0-9_][a-zA-Z0-9_.-]*))?"
)
_SHA256 = re.compile(r"(?:sha256:)?([a-f0-9]{64})", re.IGNORECASE)


@dataclass(frozen=True)
class PreflightCheck:
    name: str
    required: bool
    ok: bool
    detail: str
    hint: str = ""


@dataclass
class _LocalWorkerEvidence:
    model: str | None
    requested_context: int
    requested_digest: str | None
    status: str = "unverifiable"
    base_url: str | None = None
    pulled: bool | None = None
    loaded: bool | None = None
    pulled_digest: str | None = None
    loaded_digest: str | None = None
    loaded_context: int | None = None
    quantization_level: str | None = None
    gpu_residency_pct: float | None = None


CmdRunner = Callable[[list[str], int], tuple[int, str, str]]
HttpJsonGetter = Callable[[str, float], object]
DiskUsageGetter = Callable[[Path], tuple[int, int, int]]
WhichGetter = Callable[[str], str | None]


def _default_cmd_runner(args: list[str], timeout: int) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Executable not found: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s"


def _default_http_json_getter(url: str, timeout: float) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": "MiniHivo-Preflight/0.1"}, method="GET")
    handlers: list[urllib.request.BaseHandler] = [_RejectRedirects()]
    if _is_literal_loopback(url):
        handlers.append(urllib.request.ProxyHandler({}))
    with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _default_disk_usage(path: Path) -> tuple[int, int, int]:
    usage = shutil.disk_usage(str(path))
    return usage.total, usage.used, usage.free


def _check_docker(cmd_runner: CmdRunner, *, required: bool) -> PreflightCheck:
    rc, out, err = cmd_runner(["docker", "info", "--format", "{{.ServerVersion}}"], 15)
    if rc != 0 or not out:
        return PreflightCheck(
            name="docker_sandbox",
            required=required,
            ok=False,
            detail=f"Docker daemon unreachable: {(err or out)[:180]}",
            hint="Start Docker Desktop / dockerd and verify `docker info` exits 0 before running containerized benchmarks.",
        )
    net_rc, net_out, net_err = cmd_runner(
        ["docker", "network", "ls", "--filter", "name=^none$", "--format", "{{.Name}}"],
        15,
    )
    has_none = net_rc == 0 and any(ln.strip() == "none" for ln in net_out.splitlines())
    if not has_none:
        return PreflightCheck(
            name="docker_sandbox",
            required=required,
            ok=False,
            detail=f"Docker {out} reachable, but `--network none` driver check failed: {net_err[:140]}",
            hint="Ensure Docker's built-in `none` network is available for sealed decontamination runs.",
        )
    return PreflightCheck(
        name="docker_sandbox",
        required=required,
        ok=True,
        detail=f"Docker {out} active; `--network none` isolation driver verified.",
    )


def _check_disk(
    workspace_dir: Path,
    min_free_gb: float,
    disk_usage: DiskUsageGetter,
) -> PreflightCheck:
    checked_roots: list[Path] = []
    ws_anchor = Path(workspace_dir.resolve().anchor or str(workspace_dir.resolve()))
    checked_roots.append(ws_anchor)
    sys_anchor = Path("C:\\") if os.name == "nt" else Path("/")
    if sys_anchor not in checked_roots and sys_anchor.exists():
        checked_roots.append(sys_anchor)

    parts: list[str] = []
    low: list[str] = []
    for root in checked_roots:
        try:
            _total, _used, free = disk_usage(root)
            free_gb = free / (1024 ** 3)
            label = str(root).rstrip("\\/") or "/"
            parts.append(f"{label}={free_gb:.1f} GB free")
            if free_gb < min_free_gb:
                low.append(f"{label} ({free_gb:.1f} GB < {min_free_gb:.1f} GB)")
        except OSError as exc:
            low.append(f"{root}: {exc}")

    if low:
        return PreflightCheck(
            name="disk_headroom",
            required=True,
            ok=False,
            detail="; ".join(parts) if parts else "; ".join(low),
            hint=f"Free space below {min_free_gb:.1f} GB threshold on {', '.join(low)}. Prune unused Docker images (`docker image prune`) or clear `output/`.",
        )
    return PreflightCheck(
        name="disk_headroom",
        required=True,
        ok=True,
        detail="; ".join(parts) + f" (threshold >= {min_free_gb:.1f} GB).",
    )


def _dotenv_value(path: Path, key: str) -> str | None:
    """Read one key using the runtime's dotenv syntax without mutating os.environ."""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for raw_line in stream:
                name, separator, raw_value = raw_line.strip().removeprefix("export ").partition("=")
                if not separator or name.strip() != key:
                    continue
                value = raw_value.strip()
                if value and value[0] not in "'\"":
                    value = value.split(" #", 1)[0].rstrip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                if value:
                    return value
    except FileNotFoundError:
        pass
    return None


def _check_provider_key(
    provider: str,
    dotenv_path: Path,
    env: Mapping[str, str],
) -> PreflightCheck:
    provider_id = provider.strip().lower()
    if provider_id == "local":
        return PreflightCheck(
            name="provider_credentials", required=False, ok=True,
            detail="Local Ollama mode; no cloud credentials required.",
        )
    key_name = PROVIDER_ENV_VARS.get(provider_id)
    if not key_name:
        return PreflightCheck(
            name="provider_credentials",
            required=True,
            ok=False,
            detail=f"Unsupported provider {provider!r}.",
            hint=f"Use one of: {', '.join(sorted((*PROVIDER_ENV_VARS, 'local')))}.",
        )
    present = bool(str(env.get(key_name) or "").strip())
    if not present:
        try:
            present = bool((_dotenv_value(dotenv_path, key_name) or "").strip())
        except OSError:
            return PreflightCheck(
                name="provider_credentials", required=True, ok=False,
                detail=f"Cannot read local dotenv configuration for `{key_name}` (value redacted).",
            )
    if not present:
        return PreflightCheck(
            name="provider_credentials",
            required=True,
            ok=False,
            detail=f"Environment variable `{key_name}` is unset or empty (provider={provider}).",
            hint=f"Set `{key_name}` in your local gitignored `.env` or shell environment (never commit `.env`).",
        )
    # Never print or return the key value or prefix.
    return PreflightCheck(
        name="provider_credentials",
        required=True,
        ok=True,
        detail=f"`{key_name}` resolved cleanly for provider `{provider}` (value redacted).",
    )


def _resolve_ollama_base_url(
    explicit: str | None, env: Mapping[str, str], dotenv_path: Path,
) -> str:
    base = explicit if explicit is not None else (
        env.get("OLLAMA_BASE_URL") or _dotenv_value(dotenv_path, "OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE_URL
    )
    base = base.strip().rstrip("/")
    parts = urlsplit(base)
    if (
        parts.scheme not in {"http", "https"} or not parts.hostname or parts.port == 0
        or parts.username is not None or any(ch.isspace() or ch in "?#\\" for ch in base)
    ):
        raise ValueError("Invalid Ollama base URL")
    return base


def _canonical_model_name(value: object) -> str | None:
    match = _OLLAMA_MODEL_NAME.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return None
    registry, namespace, model, tag = match.groups()
    # Ollama displays the default registry/namespace implicitly and fills in :latest.
    ref = f"{model}:{tag or 'latest'}"
    if registry and registry.casefold() != "registry.ollama.ai":
        return f"{registry}/{namespace}/{ref}"
    if namespace and namespace.casefold() != "library":
        return f"{namespace}/{ref}"
    return ref


def _exact_model(payload: object, wanted: str) -> Mapping[str, Any] | None:
    models = payload.get("models") if isinstance(payload, Mapping) else None
    if not isinstance(models, list):
        raise ValueError("Expected an Ollama models list")
    matches = []
    for item in models:
        if not isinstance(item, Mapping):
            raise ValueError("Invalid Ollama model entry")
        names = {
            _canonical_model_name(item[field])
            for field in ("name", "model") if item.get(field) not in (None, "")
        }
        if len(names) != 1 or None in names:
            raise ValueError("Missing or conflicting Ollama model names")
        if wanted in names:
            matches.append(item)
    if len(matches) > 1:
        raise ValueError("Ambiguous Ollama model entries for the exact tag")
    return matches[0] if matches else None


def _digest(value: object) -> str | None:
    match = _SHA256.fullmatch(value.strip()) if isinstance(value, str) else None
    return match[1].lower() if match else None


def _quantization(item: Mapping[str, Any]) -> str | None:
    details = item.get("details")
    value = details.get("quantization_level") if isinstance(details, Mapping) else None
    level = value.strip().upper() if isinstance(value, str) else ""
    return level if level and not level.startswith("UNKNOWN") and level not in {"N/A", "UNSPECIFIED"} else None


def _check_local_worker(
    *,
    worker_model: str,
    worker_context: int,
    worker_digest: str | None,
    ollama_base_url: str | None,
    env: Mapping[str, str],
    dotenv_path: Path,
    http_get: HttpJsonGetter,
) -> tuple[PreflightCheck, _LocalWorkerEvidence]:
    wanted = _canonical_model_name(worker_model)
    expected_digest = _digest(worker_digest)
    evidence = _LocalWorkerEvidence(wanted, worker_context, expected_digest)

    def finish(status: str, detail: str, hint: str = "") -> tuple[PreflightCheck, _LocalWorkerEvidence]:
        evidence.status = status
        return PreflightCheck("local_worker_ollama", True, status == "ready", detail, hint), evidence

    if wanted is None or (worker_digest is not None and expected_digest is None):
        return finish("unverifiable", "Invalid worker tag or digest; use an Ollama tag and a full SHA-256 digest.")
    if type(worker_context) is not int or not 512 <= worker_context <= MAX_LOCAL_WORKER_CTX:
        return finish("unverifiable", f"Worker context must be an integer from 512 to {MAX_LOCAL_WORKER_CTX}.")
    try:
        base = _resolve_ollama_base_url(ollama_base_url, env, dotenv_path)
    except (OSError, ValueError):
        return finish(
            "unverifiable", "Could not resolve a valid Ollama endpoint.",
            "Use an absolute HTTP(S) base URL without credentials, query, or fragment.",
        )
    evidence.base_url = base

    try:
        pulled = _exact_model(http_get(f"{base}/api/tags", 5.0), wanted)
    except (OSError, ValueError, HTTPException):
        return finish("unverifiable", f"Could not verify /api/tags metadata at {base}.")
    evidence.pulled = pulled is not None
    if pulled is None:
        return finish(
            "absent", f"Exact Ollama worker `{wanted}` is not pulled at {base}.",
            f"Install the exact tag `{wanted}` on the configured endpoint before benchmarking.",
        )

    evidence.pulled_digest = _digest(pulled.get("digest"))
    pulled_quant = _quantization(pulled)
    if pulled.get("remote_model") or pulled.get("remote_host"):
        return finish("unverifiable", f"`{wanted}` points to a remote model, not a local worker.")
    if not evidence.pulled_digest or not pulled_quant:
        return finish("unverifiable", f"Pulled worker `{wanted}` lacks a verifiable digest or quantization.")
    if expected_digest is not None and evidence.pulled_digest != expected_digest:
        return finish("digest_mismatch", f"Pulled worker `{wanted}` does not match the requested digest.")

    try:
        loaded = _exact_model(http_get(f"{base}/api/ps", 5.0), wanted)
    except (OSError, ValueError, HTTPException):
        return finish("unverifiable", f"Worker `{wanted}` is pulled, but /api/ps at {base} is unverifiable.")
    evidence.loaded = loaded is not None
    if loaded is None:
        return finish(
            "pulled_unloaded", f"Worker `{wanted}` is pulled at {base}, but the exact tag is not loaded.",
            f"Warm that tag separately with `think: false` and `options.num_ctx: {worker_context}`, then recheck.",
        )

    evidence.loaded_digest = _digest(loaded.get("digest"))
    evidence.quantization_level = _quantization(loaded)
    context = loaded.get("context_length")
    if type(context) is int and context > 0:
        evidence.loaded_context = context
    if not evidence.loaded_digest or not evidence.quantization_level or evidence.loaded_context is None:
        return finish("unverifiable", f"Loaded worker `{wanted}` lacks digest, quantization, or context evidence.")
    if evidence.loaded_digest != evidence.pulled_digest:
        return finish("digest_mismatch", f"Loaded worker `{wanted}` differs from the exact pulled digest.")
    if evidence.quantization_level != pulled_quant:
        return finish("quant_mismatch", f"Loaded worker `{wanted}` differs from the pulled quantization.")
    if evidence.loaded_context != worker_context:
        return finish(
            "context_mismatch", f"Loaded worker `{wanted}` uses context {context}, requested {worker_context}.",
        )

    size, vram = loaded.get("size"), loaded.get("size_vram")
    if type(size) is not int or type(vram) is not int or size <= 0 or not 0 <= vram <= size:
        return finish("unverifiable", f"Loaded worker `{wanted}` lacks valid memory residency measurements.")
    if vram != size:
        # A rounded percentage must not turn a nonzero CPU spill into a 100% measurement.
        evidence.gpu_residency_pct = min(100 * vram / size, nextafter(100.0, 0.0))
        return finish(
            "cpu_spill", f"Worker `{wanted}` shows CPU spill: {vram}/{size} bytes in VRAM.",
            "Use a quantization or context that fits in VRAM and rerun with the updated configuration.",
        )
    evidence.gpu_residency_pct = 100.0
    return finish(
        "ready", f"Worker `{wanted}` loaded at {base} with {evidence.loaded_digest}, "
        f"{pulled_quant}, context {context}, and 100% GPU residency.",
    )


def _check_harbor(which_fn: WhichGetter, *, required: bool) -> PreflightCheck:
    found = which_fn("harbor")
    if found:
        return PreflightCheck(
            name="harbor_cli",
            required=required,
            ok=True,
            detail="Harbor CLI detected on PATH (ready for Terminal-Bench 4.1).",
        )
    return PreflightCheck(
        name="harbor_cli",
        required=required,
        ok=not required,
        detail="Harbor CLI not installed on PATH" + (" (required for Terminal-Bench 4.1)." if required else " (optional until Terminal-Bench 4.1 runs)."),
        hint="Install Harbor when ready to run Stage 1 Terminal-Bench 4.1 (`uv tool install harbor` or `pip install harbor`).",
    )


def run_preflight(
    *,
    repo_root: Path,
    provider: str = "groq",
    worker_model: str = "qwen3.5:2b-q4_K_M",
    worker_context: int = DEFAULT_WORKER_CONTEXT,
    worker_digest: str | None = None,
    ollama_base_url: str | None = None,
    require_docker: bool = True,
    require_local_worker: bool = True,
    require_harbor: bool = False,
    min_free_gb: float = 5.0,
    env: Mapping[str, str] | None = None,
    cmd_runner: CmdRunner = _default_cmd_runner,
    http_get: HttpJsonGetter = _default_http_json_getter,
    disk_usage: DiskUsageGetter = _default_disk_usage,
    which_fn: WhichGetter = shutil.which,
) -> dict[str, Any]:
    """Return read-only readiness and local-worker evidence; never load or generate.

    Ollama endpoint precedence is explicit URL, process environment, repo dotenv,
    then the runtime default. If no digest is pinned, the exact pulled digest
    defines the expected loaded identity for this probe.
    """
    env_map = env if env is not None else os.environ
    dotenv_path = repo_root / ".env"
    checks: list[PreflightCheck] = []

    checks.append(_check_docker(cmd_runner, required=require_docker))
    checks.append(_check_disk(repo_root, min_free_gb, disk_usage))
    checks.append(_check_provider_key(provider, dotenv_path, env_map))

    worker: _LocalWorkerEvidence | None = None
    if require_local_worker or provider.strip().lower() == "local":
        worker_check, worker = _check_local_worker(
            worker_model=worker_model,
            worker_context=worker_context,
            worker_digest=worker_digest,
            ollama_base_url=ollama_base_url,
            env=env_map,
            dotenv_path=dotenv_path,
            http_get=http_get,
        )
        checks.append(worker_check)

    checks.append(_check_harbor(which_fn, required=require_harbor))

    failed_required = [c.name for c in checks if c.required and not c.ok]
    return {
        "ready": len(failed_required) == 0,
        "provider": provider,
        "worker_model": worker_model if worker is not None else None,
        "gpu_residency_pct": worker.gpu_residency_pct if worker is not None else None,
        "local_worker": asdict(worker) if worker is not None else None,
        "failed_required": failed_required,
        "checks": [asdict(c) for c in checks],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mini Hivo Stage 0 Host & Sandbox Preflight Checker (zero LLM calls).")
    parser.add_argument(
        "--provider",
        choices=tuple(sorted((*PROVIDER_ENV_VARS, "local"))),
        default="groq",
        help="Cloud orchestrator whose credentials should be checked, or local for keyless Ollama.",
    )
    parser.add_argument("--worker-model", default="qwen3.5:2b-q4_K_M", help="Local Ollama worker model tag.")
    parser.add_argument(
        "--worker-context", type=int, default=DEFAULT_WORKER_CONTEXT,
        help="Exact loaded Ollama context length to verify (default: %(default)s).",
    )
    parser.add_argument(
        "--worker-digest", help="Optional exact worker SHA-256 pin; otherwise match the pulled tag's digest.",
    )
    parser.add_argument(
        "--ollama-base-url", help="Ollama URL override (before OLLAMA_BASE_URL from environment or repo dotenv).",
    )
    parser.add_argument("--skip-docker", action="store_true", help="Do not require Docker daemon.")
    parser.add_argument("--skip-local-worker", action="store_true", help="Skip Ollama for cloud-only runs.")
    parser.add_argument("--require-harbor", action="store_true", help="Require Harbor CLI for Terminal-Bench 4.1.")
    parser.add_argument("--min-free-gb", type=float, default=5.0, help="Minimum free disk space in GB.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    args = parser.parse_args(argv)
    if args.provider == "local" and args.skip_local_worker:
        parser.error("--provider local requires the Ollama worker check")

    repo_root = Path(__file__).resolve().parent.parent.parent
    report = run_preflight(
        repo_root=repo_root,
        provider=args.provider,
        worker_model=args.worker_model,
        worker_context=args.worker_context,
        worker_digest=args.worker_digest,
        ollama_base_url=args.ollama_base_url,
        require_docker=not args.skip_docker,
        require_local_worker=not args.skip_local_worker,
        require_harbor=args.require_harbor,
        min_free_gb=args.min_free_gb,
    )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Mini Hivo Benchmark Preflight — ready={report['ready']}")
        for chk in report["checks"]:
            tag = "PASS" if chk["ok"] else ("FAIL" if chk["required"] else "INFO")
            print(f"  [{tag:4s}] {chk['name']}: {chk['detail']}")
            if not chk["ok"] and chk.get("hint"):
                print(f"         hint: {chk['hint']}")

    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
