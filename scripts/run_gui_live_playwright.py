"""Run live Studio GUI workflows in Chromium against the real service and local Ollama.

The built Studio bundle is served by `hivo.desktop.http_server --allow-browser-bootstrap`, which uses the
installed Ollama model. Playwright (apps/studio/e2e/live_ollama.spec.ts) opens it through the single-use
`#hivo_bootstrap=<ticket>` URL. Use a fresh --output-dir for each run: `results.json`, `playwright-metrics.json`
and PNG screenshots are written there, while workspaces and SQLite state are retained in `run-*`.
--dry-run only checks syntax and imports; it makes no probes, files, builds or model calls.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
STUDIO = ROOT / "apps" / "studio"
SPEC = STUDIO / "e2e" / "live_ollama.spec.ts"
if __name__ == "__main__":
    sys.dont_write_bytecode = True
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from hivo.desktop.process_supervisor import spawn_managed_process, terminate_process_tree  # noqa: E402
from hivo.desktop.protocol import HandshakeInfo  # noqa: E402
from hivo.providers import DEFAULT_OLLAMA_BASE_URL  # noqa: E402

Json = dict[str, Any]
OLLAMA = urlsplit(DEFAULT_OLLAMA_BASE_URL)
CASE_IDS = (
    "case1_english_hello",
    "case2_arabic_hello",
    "case3_full_orchcode_component_and_swarm_showcase",
)
STARTUP_TIMEOUT_SEC = 30
CASE3_SEED_README = (
    "# OrchCode Showcase Workspace\n\n"
    "Seed Git repository for Mini Hivo Studio live component and 5-layer swarm verification.\n"
)


class GuiLiveError(RuntimeError):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise GuiLiveError(message)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def report_bytes(report: Json) -> bytes:
    return (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def write_report(path: Path, report: Json) -> None:
    scratch = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    scratch.write_bytes(report_bytes(report))
    os.replace(scratch, path)


def request(port: int, path: str, *, method: str = "GET", body: Json | None = None, token: str | None = None,
            timeout: float = 15) -> Json:
    headers = {"Accept": "application/json", "Connection": "close"}
    data = None
    if token:
        headers["X-Hivo-Auth-Token"] = token
    if method != "GET":
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=data, headers=headers)
        with connection.getresponse() as response:
            payload = response.read(4 * 1024 * 1024)
            require(200 <= response.status < 300, f"{method} {path}: HTTP {response.status}")
    finally:
        connection.close()
    parsed = json.loads(payload)
    require(isinstance(parsed, dict), f"{method} {path} did not return a JSON object.")
    return parsed


def preflight_ollama(model: str) -> Json:
    connection = HTTPConnection(OLLAMA.hostname, OLLAMA.port, timeout=5)
    try:
        connection.request("GET", "/api/tags", headers={"Connection": "close"})
        with connection.getresponse() as response:
            require(response.status == 200, f"Ollama /api/tags returned HTTP {response.status}.")
            tags = json.loads(response.read(1024 * 1024))["models"]
    except (OSError, ValueError, KeyError) as error:
        raise GuiLiveError(f"Ollama /api/tags is unavailable or invalid ({type(error).__name__}).") from None
    finally:
        connection.close()
    wanted = {model.casefold()} | ({f"{model.casefold()}:latest"} if ":" not in model else set())
    for row in tags if isinstance(tags, list) else ():
        if isinstance(row, dict) and any(str(row.get(field, "")).casefold() in wanted for field in ("name", "model")):
            require(not (row.get("remote_host") or row.get("remote_model")), "The Ollama tag refers to a remote model.")
            return {"status": "passed", "model": model, "base_url": DEFAULT_OLLAMA_BASE_URL}
    raise GuiLiveError(f"Ollama is reachable, but {model} is not installed. Pull it before running.")


def preflight_tooling(skip_build: bool) -> Json:
    node, npm, npx = (shutil.which(name) for name in ("node", "npm", "npx"))
    require(node and npm and npx, "Node.js, npm and npx are required on PATH.")
    require((STUDIO / "node_modules" / "@playwright" / "test").is_dir(),
            "Studio dependencies are missing; run `npm ci` in apps/studio.")
    if skip_build:
        require((STUDIO / "dist" / "index.html").is_file(), "--skip-build needs an existing apps/studio/dist build.")
    return {"status": "passed", "node": node, "build": "skipped" if skip_build else "npm run build"}


def preflight_service_chromium() -> Json:
    # The service's own web verifier launches Chromium through Python Playwright.
    from hivo.desktop.web_verifier import _headless_chromium
    try:
        with _headless_chromium(5000) as browser:
            page = browser.new_page()
            page.set_content("<h1>ready</h1>", timeout=5000)
            require(page.get_by_role("heading", name="ready").is_visible(), "Chromium did not render the probe.")
            return {"status": "passed", "version": browser.version}
    except Exception as error:
        raise GuiLiveError(f"Service Chromium readiness failed ({type(error).__name__}); run "
                           "`python -m playwright install chromium`.") from None


def build_studio() -> None:
    result = subprocess.run([shutil.which("npm") or "npm", "run", "build"], cwd=STUDIO, check=False)
    require(result.returncode == 0, f"`npm run build` failed (exit {result.returncode}).")
    require((STUDIO / "dist" / "index.html").is_file(), "Studio build did not produce dist/index.html.")


def service_environment(scratch: Path, model: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if not (name.upper().endswith("_API_KEY") or name.upper().startswith("HIVO_CLOUD_")
                   or name.upper().startswith("HIVO_LIVE_") or name == "HIVO_STUDIO_BOOTSTRAP_TICKET")}
    env.pop("OPENAI_BASE_URL", None)
    env.update(OLLAMA_BASE_URL=DEFAULT_OLLAMA_BASE_URL, HIVO_WORKER_MODEL=model, PYTHONDONTWRITEBYTECODE="1",
               PYTHONIOENCODING="utf-8", TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch))
    return env


def start_service(state: Path, handshake_path: Path, env: dict[str, str]):
    process, job = spawn_managed_process(
        [sys.executable, "-B", "-m", "hivo.desktop.http_server", "--host", "127.0.0.1", "--port", "0",
         "--handshake-file", str(handshake_path), "--app-data-dir", str(state), "--allow-browser-bootstrap"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
    try:
        while time.monotonic() < deadline:
            require(process.poll() is None, f"Desktop service exited before readiness (exit code {process.poll()}).")
            try:
                handshake = HandshakeInfo.from_dict(json.loads(handshake_path.read_text(encoding="utf-8")))
                health = request(handshake.port, "/api/health", token=handshake.auth_token, timeout=2)
            except (OSError, ValueError, GuiLiveError):
                time.sleep(0.1)
                continue
            if health.get("ok"):
                return process, job, handshake
        raise GuiLiveError(f"Desktop service was not healthy within {STARTUP_TIMEOUT_SEC}s.")
    except BaseException:
        terminate_process_tree(process, job=job)
        raise


def configure_local_ollama(handshake: HandshakeInfo, model: str) -> Json:
    request(handshake.port, "/api/settings/providers", method="POST", token=handshake.auth_token, body={
        "cloud_preset": "local_only", "mode": "local_only",
        "ollama": {"base_url": DEFAULT_OLLAMA_BASE_URL, "model": model},
    })
    settings = request(handshake.port, "/api/settings/providers", token=handshake.auth_token)
    require(settings["mode"] == "local_only" and settings["cloud_preset"] == "local_only"
            and not settings["keys_saved"] and settings["ollama"] == {"base_url": DEFAULT_OLLAMA_BASE_URL, "model": model},
            "The service is not configured for local Ollama only.")
    return {"mode": settings["mode"], "ollama": settings["ollama"]}


def write_playwright_config(path: Path, run_root: Path, turn_timeout_sec: float) -> None:
    # Reuse apps/studio/playwright.config.ts (cached Chromium discovery) without its Vite dev server.
    studio = STUDIO.as_posix()
    path.write_text("\n".join([
        f"import base from {json.dumps(f'{studio}/playwright.config.ts')};",
        "export default {",
        "  ...base,",
        f"  testDir: {json.dumps(f'{studio}/e2e')},",
        f"  testMatch: {json.dumps(SPEC.name)},",
        f"  outputDir: {json.dumps((run_root / 'playwright-artifacts').as_posix())},",
        f"  timeout: {int(turn_timeout_sec * 1000) + 240_000},",
        "  retries: 0,",
        "  webServer: undefined,",
        f"  reporter: [[\"list\"], [\"json\", {{ outputFile: {json.dumps((run_root / 'playwright-report.json').as_posix())} }}]],",
        "};",
        "",
    ]), encoding="utf-8")


def seed_git_workspace(folder: Path) -> None:
    git = shutil.which("git")
    require(git, "git is required on PATH to initialize the Case 3 workspace.")
    (folder / "README.md").write_bytes(CASE3_SEED_README.encode("utf-8"))
    init = subprocess.run([git, "init", "-b", "main"], cwd=folder, check=False, capture_output=True, text=True)
    if init.returncode != 0:
        init = subprocess.run([git, "init"], cwd=folder, check=False, capture_output=True, text=True)
    require(init.returncode == 0, f"git init failed in {folder.name}: {init.stderr.strip()[:200]}")
    add = subprocess.run(
        [git, "-c", "core.autocrlf=false", "add", "README.md"],
        cwd=folder, check=False, capture_output=True, text=True,
    )
    require(add.returncode == 0, f"git add failed in {folder.name}: {add.stderr.strip()[:200]}")
    commit = subprocess.run(
        [git, "-c", "core.autocrlf=false", "-c", "user.name=Mini Hivo", "-c", "user.email=hivo@localhost",
         "-c", "commit.gpgsign=false", "commit", "-m", "Initial seed commit"],
        cwd=folder, check=False, capture_output=True, text=True,
    )
    require(commit.returncode == 0, f"git commit failed in {folder.name}: {commit.stderr.strip()[:200]}")


def run_playwright(args: argparse.Namespace, output: Path, run_root: Path, handshake: HandshakeInfo,
                   workspaces: tuple[Path, Path, Path], ticket: str) -> int:
    config = run_root / "playwright.live.config.ts"
    write_playwright_config(config, run_root, args.timeout_seconds)
    env = os.environ.copy()
    for name in [name for name in env if name.upper().endswith("_API_KEY")]:
        env.pop(name)
    env.update(
        HIVO_LIVE_OLLAMA_E2E="1", HIVO_LIVE_STUDIO_URL=f"http://127.0.0.1:{handshake.port}",
        HIVO_LIVE_BOOTSTRAP_TICKET=ticket, HIVO_LIVE_WORKSPACE_1=str(workspaces[0]),
        HIVO_LIVE_WORKSPACE_2=str(workspaces[1]), HIVO_LIVE_WORKSPACE_3=str(workspaces[2]),
        HIVO_LIVE_OUTPUT_DIR=str(output),
        HIVO_LIVE_TURN_TIMEOUT_MS=str(int(args.timeout_seconds * 1000)), HIVO_LIVE_MODEL=args.worker_model,
    )
    command = [shutil.which("npx") or "npx", "playwright", "test", "--config", str(config)]
    try:
        return subprocess.run(
            command, cwd=STUDIO, env=env, timeout=len(CASE_IDS) * args.timeout_seconds + 600, check=False,
        ).returncode
    except subprocess.TimeoutExpired:
        return 124


def collect_cases(output: Path) -> tuple[Json, Json]:
    metrics = json.loads((output / "playwright-metrics.json").read_text(encoding="utf-8"))
    cases = metrics.get("cases", {})
    require(isinstance(cases, dict), "playwright-metrics.json has an invalid cases object.")
    return metrics, cases


def run_live(args: argparse.Namespace) -> int:
    output = args.output_dir.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    results_path = output / "results.json"
    run_root = output / f"run-{uuid4().hex}"
    report: Json = {
        "meta": {
            "type": "live-model end-to-end (real Chromium GUI, real http_server, real Ollama)", "started_at": utc_now(),
            "run_dir": run_root.name, "worker_model": args.worker_model, "ollama_base_url": DEFAULT_OLLAMA_BASE_URL,
            "turn_timeout_seconds": args.timeout_seconds, "spec": SPEC.relative_to(ROOT).as_posix(),
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "spec_sha256": sha256(SPEC.read_bytes()).hexdigest(),
            "latency_definition": {
                "first_stream_visible_ms": "Browser clock from the Enter keydown submitting the prompt to the first "
                                           "nonempty streaming assistant bubble in the Studio conversation.",
                "verified_complete_ms": "Browser clock from the same submission to the toolbar run status becoming 'verified'.",
            },
            "preflight": {},
        },
        "summary": {"status": "in_progress", "total": len(CASE_IDS)},
        "cases": {},
    }
    try:
        with results_path.open("xb") as stream:
            stream.write(report_bytes(report))
    except FileExistsError:
        raise GuiLiveError("results.json already exists; choose a fresh --output-dir to preserve earlier evidence.") from None

    preflight = report["meta"]["preflight"]
    status, exit_code = "failed", 1
    service = None
    try:
        with suppress(OSError, subprocess.SubprocessError):
            report["meta"]["git_head"] = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
        blocked = False
        for name, probe in {"ollama": lambda: preflight_ollama(args.worker_model),
                            "tooling": lambda: preflight_tooling(args.skip_build),
                            "service_chromium": preflight_service_chromium}.items():
            try:
                preflight[name] = probe()
            except Exception as error:
                preflight[name] = {"status": "failed", "detail": str(error)[:300]}
                print(f"Preflight {name}: {preflight[name]['detail']}", file=sys.stderr)
                blocked = True
        if blocked:
            status, exit_code = "blocked", 2
        else:
            if not args.skip_build:
                build_studio()
            scratch = run_root / "scratch"
            workspaces = (
                run_root / "case-1-workspace",
                run_root / "case-2-workspace",
                run_root / "case-3-workspace",
            )
            for folder in (scratch, *workspaces):
                folder.mkdir(parents=True, mode=0o700)
            seed_git_workspace(workspaces[2])
            process, job, handshake = start_service(run_root / "state", run_root / "handshake.json",
                                                    service_environment(scratch, args.worker_model))
            service = (process, job)
            report["meta"]["service_pid"] = handshake.pid
            report["meta"]["provider"] = configure_local_ollama(handshake, args.worker_model)
            ticket = request(handshake.port, "/api/bootstrap-ticket", method="POST", token=handshake.auth_token)["ticket"]
            print(f"Running Studio GUI live cases against http://127.0.0.1:{handshake.port}/ ...", flush=True)
            playwright_code = run_playwright(args, output, run_root, handshake, workspaces, ticket)
            report["meta"]["playwright_exit_code"] = playwright_code
            try:
                metrics, cases = collect_cases(output)
            except (OSError, ValueError, GuiLiveError) as error:
                cases = {}
                report["meta"]["metrics_error"] = f"Could not read playwright-metrics.json: {error}"
            report["cases"] = {case_id: cases.get(case_id, {"case_id": case_id, "status": "not_run"}) for case_id in CASE_IDS}
            for case in report["cases"].values():
                if case["status"] == "passed":
                    # Independent re-read of the retained workspace artifacts and SQLite state.
                    if case["case_id"] in CASE_IDS[:2]:
                        folder = workspaces[0] if case["case_id"] == CASE_IDS[0] else workspaces[1]
                        hello = folder / "hello.html"
                        digest = sha256(hello.read_bytes()).hexdigest() if hello.is_file() else None
                        case["independent_file_check"] = {
                            "hello_html_sha256": digest, "matches_gui_metrics": digest == case["hello_html"]["sha256"],
                        }
                    else:
                        folder = workspaces[2]
                        readme = folder / "README.md"
                        calc_core = folder / "calc_core.py"
                        cli = folder / "cli.py"
                        readme_sha = sha256(readme.read_bytes()).hexdigest() if readme.is_file() else None
                        calc_sha = sha256(calc_core.read_bytes()).hexdigest() if calc_core.is_file() else None
                        cli_sha = sha256(cli.read_bytes()).hexdigest() if cli.is_file() else None
                        artifacts = case.get("swarm_artifacts", {})
                        matches = (
                            readme_sha is not None
                            and readme_sha == case.get("seed_readme", {}).get("sha256")
                            and calc_sha is not None
                            and calc_sha == artifacts.get("calc_core.py", {}).get("sha256")
                            and cli_sha is not None
                            and cli_sha == artifacts.get("cli.py", {}).get("sha256")
                            and len(case.get("screenshots", [])) == 11
                        )
                        case["independent_file_check"] = {
                            "readme_sha256": readme_sha,
                            "calc_core_py_sha256": calc_sha,
                            "cli_py_sha256": cli_sha,
                            "matches_gui_metrics": matches,
                        }
                    case["screenshots_present"] = all((output / name).is_file() for name in case.get("screenshots", []))
                    if not (case["independent_file_check"]["matches_gui_metrics"] and case["screenshots_present"]
                            and case["console_error_count"] == 0 and case["page_error_count"] == 0):
                        case["status"] = "failed"
            if playwright_code == 0 and all(case["status"] == "passed" for case in report["cases"].values()):
                status, exit_code = "passed", 0
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
    except (GuiLiveError, OSError, subprocess.SubprocessError, KeyError, ValueError) as error:
        report["meta"]["error"] = str(error)[:500]
        print(f"Studio GUI live run failed: {error}", file=sys.stderr)
    finally:
        if service is not None:
            with suppress(Exception):
                terminate_process_tree(service[0], job=service[1])
        report["meta"]["finished_at"] = utc_now()
        cases = list(report["cases"].values())
        report["summary"] = {"status": status, "total": len(CASE_IDS), **{
            label: sum(case.get("status") == label for case in cases) for label in ("passed", "failed", "not_run")
        }}
        write_report(results_path, report)
        print(f"Studio GUI live run {status}: {results_path}", flush=True)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--worker-model", default="qwen2.5-coder:3b", help="Installed local Ollama tag (default: %(default)s).")
    parser.add_argument("--output-dir", type=Path, default=Path("output", "gui-live-playwright"),
                        help="Fresh output directory for results.json and PNGs (default: %(default)s).")
    parser.add_argument("--timeout-seconds", type=float, default=900,
                        help="Per-turn deadline for live work and verification in the browser (default: %(default)s).")
    parser.add_argument("--skip-build", action="store_true", help="Reuse the existing apps/studio/dist instead of npm run build.")
    parser.add_argument("--dry-run", action="store_true", help="Check syntax and imports without probes, files, builds or model calls.")
    args = parser.parse_args(argv)
    if not args.worker_model or len(args.worker_model) > 240 or not args.worker_model.isprintable() or " " in args.worker_model:
        parser.error("--worker-model must be a printable Ollama tag of at most 240 characters")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be finite and positive")
    if args.dry_run:
        compile(Path(__file__).read_bytes(), str(__file__), "exec")
        require(SPEC.is_file(), f"Missing {SPEC.relative_to(ROOT)}.")
        require("HIVO_LIVE_OLLAMA_E2E" in SPEC.read_text(encoding="utf-8"), "The live spec is not gated by HIVO_LIVE_OLLAMA_E2E.")
        print("Dry run passed: syntax, imports and live spec present; no preflight, build or live calls.")
        return 0
    try:
        return run_live(args)
    except (GuiLiveError, OSError) as error:
        print(f"Studio GUI live run could not start: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
