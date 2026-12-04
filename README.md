# Mini Hivo

Mini Hivo is an **asymmetric two-tier coding-agent architecture (v2)** that pairs a **cloud reasoning Orchestrator** with a **lightweight, 100% GPU-resident local Worker** over a standalone, framework-free tool and verification harness.

- **Current Status & Roadmap:** [`docs/PROJECT_STATUS.md`](docs/PROJECT_STATUS.md) · [`docs/worklogs/INDEX.md`](docs/worklogs/INDEX.md) *(newest-first team radar)*
- **Branch Layout & Runbook:** [`docs/BRANCH_GUIDE.md`](docs/BRANCH_GUIDE.md) *(`main` = engine + TUI; `feat/studio-gui` = `main` + Desktop & Web Studio)*
- **Living Architecture Docs:** [`docs/TOOLS_ARCHITECTURE.md`](docs/TOOLS_ARCHITECTURE.md) · [`docs/ORCHESTRATION_ARCHITECTURE.md`](docs/ORCHESTRATION_ARCHITECTURE.md) · [`docs/TUI_ARCHITECTURE.md`](docs/TUI_ARCHITECTURE.md) · [`docs/APP_CORE_ARCHITECTURE.md`](docs/APP_CORE_ARCHITECTURE.md) · [`docs/HYBRID_MODEL_STRATEGY.md`](docs/HYBRID_MODEL_STRATEGY.md) · [`docs/DESKTOP_STUDIO_ARCHITECTURE.md`](docs/DESKTOP_STUDIO_ARCHITECTURE.md) · [`docs/BENCHMARKING_ARCHITECTURE.md`](docs/BENCHMARKING_ARCHITECTURE.md) · [`docs/BENCHMARK_SCORECARD.md`](docs/BENCHMARK_SCORECARD.md)
- **Engineering Rules & Workflows:** [`AGENTS.md`](AGENTS.md) · [`dev_rules/tool_rules.md`](dev_rules/tool_rules.md) · [`dev_rules/orchestration_rules.md`](dev_rules/orchestration_rules.md) · [`dev_rules/benchmarking_rules.md`](dev_rules/benchmarking_rules.md) · [`dev_rules/documentation_rules.md`](dev_rules/documentation_rules.md)

---

## Two-Branch Repository Guide

| Branch | Contents | Relationship |
| :--- | :--- | :--- |
| **`main`** | The standalone, headless **v2 engine**: `hivo/tools/`, `hivo/providers/` (including `chat_stream` SSE/NDJSON streaming), `hivo/hybrid/` (including the 5-layer swarm verifiers, `contract_completeness` $\kappa$ scorer and obligation/packet checks), `hivo/benchmarks/` and the benchmark suites, plus the offline gate (`scripts/check.py`) and live verification runner. No GUI code. | Source of truth for the engine; the offline gate (`python scripts/check.py`) and the live matrix runner target this branch. |
| **`feat/studio-gui`** | **`main` plus the full React 19 + TypeScript + Vite Studio and Tauri v2 Windows host** (`apps/studio/`), the loopback Desktop service (`hivo/desktop/`), `scripts/launch_studio.py`, `scripts/build_windows_release.py`, the Desktop/Studio live runners and test suites. | Builds directly on `main`: it consumes the engine above and adds the Mini Hivo Desktop & Web Studio. Engine changes land on `main` first. Run, build and verify it with [`docs/BRANCH_GUIDE.md`](docs/BRANCH_GUIDE.md). |

Develop and verify engine and TUI work on `main`-based branches; keep Studio GUI work on `feat/studio-gui`. Full layout, run commands and verification suites: [`docs/BRANCH_GUIDE.md`](docs/BRANCH_GUIDE.md).

---

## Architecture (Active v2 Codebase)

Mini Hivo is built as six stdlib-first Python packages under `hivo/` (the interactive TUI's optional `rich` and `prompt_toolkit` are imported lazily), plus `hivo/desktop/` and `apps/studio/` on `feat/studio-gui`:

| Package | Responsibility | Key Entrypoints / Specs |
| :--- | :--- | :--- |
| [`hivo/tools/`](hivo/tools/) | Standalone framework-free tool layer: Hashline `edit_file`, AST/brace `code_intel`, `@scratch/` checkpoints, `run_command` confinement, `ToolProtocolAdapter` (`native` / `grammar_json` / GBNF / `xml_tags`), static `ToolBinding`, `spawn_worker_binding()` fencing, and opt-in `git_status` / `get_diff` / `manage_process` specs (not in the default 15-tool registry) | [`docs/TOOLS_ARCHITECTURE.md`](docs/TOOLS_ARCHITECTURE.md) |
| [`hivo/providers/`](hivo/providers/) | Stdlib-only (`urllib.request`) provider-agnostic transport for OpenAI-compatible cloud endpoints (`groq`, `nvidia`, `openrouter`, `cerebras`, `gemini`) and local Ollama, with `.env` secret isolation, `<think>`/`reasoning_content` telemetry stripping, deadline-clamped `429`/`5xx` backoff, and `chat_stream` (OpenAI-compatible SSE, Ollama NDJSON; incremental visible-text callbacks, tool calls returned only after the terminal event) | [`docs/ORCHESTRATION_ARCHITECTURE.md`](docs/ORCHESTRATION_ARCHITECTURE.md), [`docs/HYBRID_MODEL_STRATEGY.md`](docs/HYBRID_MODEL_STRATEGY.md) |
| [`hivo/hybrid/`](hivo/hybrid/) | Asymmetric two-tier runtime (`HybridAgentRunner`): cloud thinking Orchestrator (`think=True`, read/plan/verify/delegate only — never writes code directly) + fenced 3-tool local Worker (`read_file`, `edit_file`, `write_file`; `think=False`, capped `num_ctx`, `O(target_files)` atomic byte rollback, 2-pass anchor-pinned history compaction); local 5-layer swarm verifiers; standalone 5-dimension `contract_completeness` $\kappa$ scorer ([`docs/DECOMPOSITION_CAPABILITY_PAPER.md`](docs/DECOMPOSITION_CAPABILITY_PAPER.md), [`evidence/asymmetric-decomposition-scaling/`](evidence/asymmetric-decomposition-scaling/README.md)) and `obligations_and_packets.py` planning checks; free-tier example config [`configs/hybrid-free.example.json`](configs/hybrid-free.example.json) | [`docs/ORCHESTRATION_ARCHITECTURE.md`](docs/ORCHESTRATION_ARCHITECTURE.md) |
| [`hivo/tui/`](hivo/tui/) | Interactive local-first terminal shell over the engine: `chat`, `single_file`, `hybrid` and `swarm` routes, slash commands (`/new`, `/resume`, `/mode`, `/diff`, `/doctor`, ...), SQLite session store and JSONL per-turn traces kept outside the workspace, literal terminal rendering with secret redaction (delegated to `hivo/app_core/`), first-prompt session auto-titles, `/retry`, mid-run `ask_user` questions answered in the terminal, and headless `--prompt` / `--doctor` / `--sessions` with `--json-report`. Run with `python -m hivo.tui` or `python scripts/launch_tui.py`; `python scripts/run_tui_live_smoke.py` is its live smoke (`4/4` verified on `qwen2.5-coder:3b`, re-run `4/4` on `2026-12-04` after the shared-core change) | [`docs/TUI_ARCHITECTURE.md`](docs/TUI_ARCHITECTURE.md) |
| [`hivo/app_core/`](hivo/app_core/) | Standard-library-only application core shared by the TUI and the Desktop service so a policy exists once: secret redaction and streamed `<think>`/credential filtering, loopback-endpoint and credential-scope validation, workspace path fences, session auto-titles and bounded read-only chat history, and agent-node normalization. Imports nothing outside the standard library, and the two surfaces never import each other; `tests/test_app_core_parity.py` (`51` offline tests) fails if a surface forks a shared policy | [`docs/APP_CORE_ARCHITECTURE.md`](docs/APP_CORE_ARCHITECTURE.md) |
| [`hivo/benchmarks/`](hivo/benchmarks/) | Sealed evaluation & verification core: `.git` history stripping, `--network none` isolation, pre-solve Baseline Oracle quarantine (`INVALID_BASELINE`), final-diff protected-path anti-tamper gating, deterministic trace cheat-scanner, 3-key KPI aggregator (`pass^k`, `$/resolved`, cache hit `%`), and zero-LLM host preflight CLI | [`docs/BENCHMARKING_ARCHITECTURE.md`](docs/BENCHMARKING_ARCHITECTURE.md), [`docs/BENCHMARK_SCORECARD.md`](docs/BENCHMARK_SCORECARD.md) |
| [`hivo/desktop/`](hivo/desktop/) + [`apps/studio/`](apps/studio/) *(`feat/studio-gui` only)* | Mini Hivo Desktop & Web Studio: an authenticated loopback HTTP/SSE service (single AppData SQLite authority, per-workspace writer leases, pre-write mutation journal, approvals, `auto`/`swarm`/`hybrid` routes) driving the engine above, independent Chromium/Docker behavioral verifiers, a React 19 UI (slash palette, Plan/Todo, Diff, Live, Advanced Trace) and a Tauri v2 Windows host with a DPAPI key vault | [`docs/DESKTOP_STUDIO_ARCHITECTURE.md`](docs/DESKTOP_STUDIO_ARCHITECTURE.md) |

---

## Quick Start

### 1. Offline Verification Gate (No API Keys, Ollama, or Docker Required)

Every contributor and CI run shares the same strictly offline check suite:

```powershell
python scripts/check.py                  # Full offline suite: engine + TUI + Desktop + worklog INDEX check
python scripts/check.py --tools          # hivo/tools offline tests only
python scripts/check.py --orchestration  # providers, hybrid, TUI, and app-core offline tests only
python scripts/check.py --tui            # hivo/tui offline tests only
python scripts/check.py --benchmarks     # Stage 0 benchmark self-tests only
python scripts/check.py --worklogs       # Worklog & INDEX.md hygiene checks only
python scripts/check.py --desktop        # Desktop service/verifier offline tests only (feat/studio-gui)
python scripts/check.py --studio         # Studio tsc + Vitest + Rust tests (feat/studio-gui; needs npm ci and cargo)
```

`scripts/check.py` runs its child processes with the inherited `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_*` and `GIT_CONFIG_VALUE_*` variables removed, so tests that build their own Git repositories are not affected by a caller's Git configuration.

### 2. Local-Only Task (No Cloud Credentials)

For a task scoped to one file, use an installed Ollama model and an existing disposable workspace. The v2 worker handles the prompt directly; there is no cloud planner, shell tool, or model fallback.

```powershell
python scripts/run_local_hivo.py --workspace .\scratch-workspace --prompt-file .\request.txt --target result.py --model qwen2.5-coder:3b --json-report .\local-run.json
```

Only the relative path in `--target` is writable. The default local policy asks for a single source block when creating a code file, and uses structured anchored edits for existing files. `--protocol native` is available for a qualified model. The CLI exits `3` for an unverified candidate, `1` for failure, and `2` for setup errors. For an exact-content task, pass a trusted `--expected-sha256` to require byte-for-byte verification (`0` on pass). For functional checks, call [`run_local_task`](hivo/hybrid/local.py) with a host-owned, independent checker. An accepted, syntax-clean byte change can stop the run without another model turn. Checker inputs and expected results never enter the prompt. Run generated programs only in your own isolation boundary.

### 3. Interactive TUI (Local Ollama, No Cloud Credentials)

Start Ollama with an installed model (default `qwen2.5-coder:3b`), pick an existing disposable workspace and a state directory **outside** it:

```powershell
python -m hivo.tui --workspace .\scratch-workspace --state-dir .\tui-state            # interactive shell (/help lists commands)
python scripts/launch_tui.py --workspace .\scratch-workspace --state-dir .\tui-state --mode swarm --prompt "Build a two-file CLI ..." --json-report .\tui-report.json
python -m hivo.tui --doctor --workspace .\scratch-workspace --state-dir .\tui-state   # readiness check, no model call
python scripts/run_tui_live_smoke.py --dry-run --output-dir output/tui-live-smoke-next  # zero-LLM check of the live smoke
```

Modes are `chat`, `single_file` (with `--target-file`), `hybrid` (`--cloud-provider <preset>` or `--local-orchestrator`) and `swarm`. Measured on `qwen2.5-coder:3b` (single trial): live TUI smoke `4/4` verified and the live `M1`–`M6` matrix `6/6` verified on `2026-12-03` ([dossier](docs/worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md)), and the TUI smoke `4/4` again on `2026-12-04` against the shared `hivo/app_core/` ([dossier](docs/worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md)); details and limits in [`docs/TUI_ARCHITECTURE.md`](docs/TUI_ARCHITECTURE.md).

### 4. Local + Cloud Setup (For Hybrid Live Runs)

1. **Configure a cloud orchestrator API key in gitignored `.env`:**
   ```powershell
   Copy-Item .env.example .env
   ```
   Fill in one OpenAI-compatible provider key (`GROQ_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, or `CEREBRAS_API_KEY`). Switching providers or moving from free dev endpoints to paid production endpoints requires changing `EndpointConfig` only — zero architecture changes. See [`docs/HYBRID_MODEL_STRATEGY.md`](docs/HYBRID_MODEL_STRATEGY.md).
2. **Start Ollama with a GPU-resident local worker** (e.g., `qwen3.5:2b-q4_K_M` for 4 GB VRAM hosts):
   ```powershell
   ollama pull qwen3.5:2b-q4_K_M
   ```
3. **Run the zero-LLM host preflight before spending tokens:**
   ```powershell
   python -m hivo.benchmarks.preflight --provider groq --worker-model qwen3.5:2b-q4_K_M
   # Add --skip-docker when running outside containerized benchmarks
   ```

### 5. Running Live Probes, Prompts & Benchmarks

- **Smoke probe & disposable live E2E test** ([`scripts/probe_hybrid_models.py`](scripts/probe_hybrid_models.py)):
  ```powershell
  python scripts/probe_hybrid_models.py --local-only --worker-model qwen3.5:2b-q4_K_M
  python scripts/probe_hybrid_models.py --provider groq --worker-model qwen3.5:2b-q4_K_M --live-e2e
  ```
- **Run a task programmatically via `HybridAgentRunner`:**
  ```python
  from hivo.hybrid import HybridAgentRunner, HybridRunConfig
  from hivo.providers import groq_orchestrator, load_dotenv, ollama_worker

  load_dotenv(".env")
  runner = HybridAgentRunner(
      workspace_root="path/to/workspace",
      config=HybridRunConfig(
          orchestrator=groq_orchestrator(model="qwen/qwen3.8-27b"),
          worker=ollama_worker(model="qwen3.5:2b-q4_K_M", num_ctx=4096, think=False),
      ),
  )
  result = runner.run("Describe the coding task here.")
  print(result.status, result.modified_files, result.final_response)
  ```
- **Sealed containerized SWE-bench calibration** ([`scripts/run_swebench_hybrid.py`](scripts/run_swebench_hybrid.py), requires Docker):
  ```powershell
  python scripts/run_swebench_hybrid.py --provider groq --worker-model qwen3.5:2b-q4_K_M --preflight-only
  ```
- **Live `main` verification matrix (M1–M6)** ([`scripts/run_main_live_verification.py`](scripts/run_main_live_verification.py), requires loopback Ollama and sealed Docker): measures live bilingual streaming, single-file synthesis, a multi-file DAG, a brownfield line repair, a Python swarm, and a Chromium web swarm. It writes a new `results.json` and never overwrites an existing one. Results and limits: [`docs/worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md`](docs/worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md) (two models, `8/12`) and [`docs/worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md`](docs/worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md) (`qwen2.5-coder:3b`, `5/6` then `6/6` after the single-fenced-block fix).
  ```powershell
  python scripts/run_main_live_verification.py --dry-run
  python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --secondary-model qwen3.5:2b-q4_K_M --output-dir output/main-live-verification-next
  ```

### 6. Mini Hivo Desktop & Web Studio (`feat/studio-gui` only)

On `feat/studio-gui` (`git switch feat/studio-gui`), install the Studio dependencies once (`npm ci --prefix apps/studio`) and use a local Ollama model plus Docker for real runs:

```powershell
python scripts/launch_studio.py --web        # Web Studio in the browser (authenticated loopback service + Vite)
python scripts/launch_studio.py --desktop    # native Tauri desktop window
python scripts/build_windows_release.py --output-dir output/windows-release   # Windows x64 exe + per-user Start Menu installer
python scripts/check.py --studio             # Studio tsc + Vitest + Rust tests
npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts   # browser E2E (scripted streaming)
python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/desktop-live-next   # 7 live Desktop API journeys
python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-next                               # 2 live Chromium GUI journeys
```

Measured on `3887c51` plus the Studio tree with local Ollama `qwen2.5-coder:3b`: `7/7` live Desktop API journeys (including `mode="swarm"`) and `2/2` live Chromium GUI journeys (first visible streamed text `356.6 ms` / `303.5 ms`, verified completion `2,417.6 ms` / `2,220.1 ms`, `0` console/page errors). These are single-trial samples (`N=7`, `N=2`), local-only, with an unsigned release build; see [`docs/worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md`](docs/worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md) and the full runbook in [`docs/BRANCH_GUIDE.md`](docs/BRANCH_GUIDE.md).

---

## Contributing & Worklogs

- Follow [`AGENTS.md`](AGENTS.md) and read the matching subsystem guardrail in `dev_rules/` before editing code.
- Record active team work in `docs/worklogs/<person>/` (Tier 2 dossiers or Tier 1 `LOG.md`) and regenerate [`docs/worklogs/INDEX.md`](docs/worklogs/INDEX.md) with `python scripts/update_worklog_index.py`.
- All rule files (`AGENTS.md`, `CLAUDE.md`, `**/AGENTS.md`, `dev_rules/*.md`) are strictly read-only during normal work (propose updates via worklogs).

---

## Historical Archive (Retired v1 — Do Not Use)

Mini Hivo is **v2 only**. The legacy **v1 single-local-model prototype** and its old experiment pipeline are **retired and no longer used or maintained**:

- `mini.py` and legacy single-model `hivo/*.py` modules (`SingleModelPolicy`, `gemma4:e4b` CLI, legacy `list/project-N` sessions)
- The legacy experiment route (`scripts/experiment1_*.py`–`scripts/experiment22_*.py`, `reports/experiment1`–`reports/experiment22`, `docs/EXPERIMENT_HISTORY.md`)
- `reports/` and `updates/` (chronological historical records preserved read-only for provenance — including Experiment 23's pre-Stage-0 v2 Day-0 anchor)
- Legacy v1 charters and reports in `docs/` (`PROJECT_GOAL.md`, `AGENT_ARCHITECTURE.md`, `RESEARCH_PAPER.md`, `RESEARCH_DIRECTION.md`, `RESEARCH_AUDIT_NOTE.md`, `TERMINAL_SESSIONS.md`, `LIVE_E2E_VALIDATION.md`, `MANUAL_RUN_ANALYSIS.md`, `BRANCH_CONSOLIDATION.md`, `EXPERIMENT_HISTORY.md`), each explicitly marked as retired historical archive.

Keep these historical artifacts untouched for provenance; build, test, and run exclusively on the **v2** packages (`hivo/tools/`, `hivo/providers/`, `hivo/hybrid/`, `hivo/benchmarks/`).
