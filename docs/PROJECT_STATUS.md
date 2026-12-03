# Mini Hivo — Project Status & Active v2 Roadmap (`docs/PROJECT_STATUS.md`)

> - **Status:** Living v2 project status (`2026-12-03`)
> - **Scope:** Mini Hivo is **v2 only** (asymmetric Cloud Thinking Orchestrator + Local Quantized Worker under `hivo/tools/`, `hivo/providers/`, `hivo/hybrid/`, `hivo/tui/` (on `refactor/v2-engine-and-tui`), and `hivo/benchmarks/`).
> - **Retired v1 Notice:** The legacy v1 single-local-model system (`mini.py`, `SingleModelPolicy`, `gemma4:e4b`, Experiments 1–22, `reports/`, `updates/`) is **retired historical archive only** and is no longer used or maintained.
> - **Live Activity Radar:** [`worklogs/INDEX.md`](worklogs/INDEX.md) *(newest-first team activity)* · [`BENCHMARK_SCORECARD.md`](BENCHMARK_SCORECARD.md)

---

## 1. Active v2 Subsystems

| Subsystem | Status | Implementation | Living Spec & Guardrails |
| :--- | :--- | :--- | :--- |
| **Standalone Tool Layer** | Implemented & offline-verified | `hivo/tools/` (15 flat-schema default tools, Hashline `edit_file`, AST/brace `code_intel`, `@scratch/` checkpoints, `ToolProtocolAdapter`, static `ToolBinding` + `spawn_worker_binding()`; opt-in `git_status`, `get_diff`, `manage_process` specs outside the default registry) | [`TOOLS_ARCHITECTURE.md`](TOOLS_ARCHITECTURE.md) · [`../dev_rules/tool_rules.md`](../dev_rules/tool_rules.md) |
| **Provider-Agnostic Clients** | Implemented; offline-verified + live-verified on Groq & Ollama; `chat_stream` live-verified on local Ollama only (`M1`) | `hivo/providers/` (`OpenAICompatClient`, `OllamaClient`, `.env` secret isolation, `<think>`/`reasoning_content` stripping, deadline-clamped `429`/`5xx` backoff, config-only presets, `chat_stream` SSE/NDJSON streaming via `streaming.py`) | [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) · [`HYBRID_MODEL_STRATEGY.md`](HYBRID_MODEL_STRATEGY.md) |
| **Asymmetric Hybrid Runtime** | Implemented; offline-verified + live-verified on single-file & SWE-bench anchor | `hivo/hybrid/` (`HybridAgentRunner`, cloud orchestrator + fenced 3-tool local worker, `think=False`, `O(target_files)` atomic rollback, 2-pass anchor-pinned history compaction, repeated-error abort) | [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) · [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md) |
| **Contract Completeness ($\kappa$) & Obligation Checks** | Implemented as standalone offline-verified modules; **not yet wired into `local_swarm.py` at runtime** | `hivo/hybrid/contract_completeness.py` (5-dimension scorer, `KAPPA_TARGET_FLOOR = 0.90`), `hivo/hybrid/obligations_and_packets.py`, [`DECOMPOSITION_CAPABILITY_PAPER.md`](DECOMPOSITION_CAPABILITY_PAPER.md), [`../evidence/asymmetric-decomposition-scaling/`](../evidence/asymmetric-decomposition-scaling/README.md), [`../configs/hybrid-free.example.json`](../configs/hybrid-free.example.json) | [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) |
| **Stage 0 Sealed Benchmark Harness & Preflight** | Implemented & offline-verified (`7/7` Stage 0 self-tests) | `hivo/benchmarks/` (`decontamination.py`, `audit.py`, `metrics.py`, `preflight.py`) + hardened `scripts/run_swebench_hybrid.py` + `tests/test_benchmark_stage0.py` | [`BENCHMARKING_ARCHITECTURE.md`](BENCHMARKING_ARCHITECTURE.md) · [`../dev_rules/benchmarking_rules.md`](../dev_rules/benchmarking_rules.md) |
| **Governance, CI & Evidence Locker** | Active & enforced | `AGENTS.md`, `CLAUDE.md`, `dev_rules/`, `scripts/check.py`, `scripts/update_worklog_index.py`, `docs/worklogs/` | [`../dev_rules/documentation_rules.md`](../dev_rules/documentation_rules.md) · [`worklogs/INDEX.md`](worklogs/INDEX.md) |
| **Interactive Terminal Shell (TUI)** | Implemented on `refactor/v2-engine-and-tui` (not on `main` yet); offline-verified + live smoke `4/4` on local Ollama `qwen2.5-coder:3b` (single trial) | `hivo/tui/` (`chat` / `single_file` / `hybrid` / `swarm` routes, SQLite sessions, JSONL traces, redacted literal rendering), `scripts/launch_tui.py`, `scripts/run_tui_live_smoke.py`; run with `python -m hivo.tui` | [`TUI_ARCHITECTURE.md`](TUI_ARCHITECTURE.md) |

> *"Implemented"* means the code path and deterministic offline tests exist. It does **not** claim universal live reliability across every repository or benchmark suite.

---

## 2. Current Working Point (`2026-12-03`)

- **Consolidated `main` v2 engine:** `main` is the standalone headless engine (tools, providers with `chat_stream` SSE/NDJSON streaming, hybrid runtime with 5-layer swarm verifiers, benchmark suites); the React 19 + Tauri v2 Desktop & Web Studio GUI lives on `feat/studio-gui`, which builds directly on `main` (see the [README Two-Branch Guide](../README.md#two-branch-repository-guide)).
- **Refactor + TUI branch (`refactor/v2-engine-and-tui`, base `3887c51`, `2026-12-03`):** `compositional_linker.py` and `runner.py` were split into `_linker_*` / `_runner_*` submodules (public symbols unchanged), runner traces gained `seq` / `elapsed_ms` / `reason` / `draft_sha256`, and `run_local_task` / `run_local_swarm` accept `event_callback`. `hivo/tui/` is added on top. Offline gate: `568` tests, `0` failures, `4` skipped. Live (`qwen2.5-coder:3b`, single trial each): TUI smoke `4/4` verified; `M1`–`M6` `5/6` first, then `6/6` after `_extract_single_source_block` fixed the `M3` single-fenced-block rejection. The `6/6` run is not a controlled A/B of that fix and `M3` needed all `8` worker turns. See the [dossier](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md).
- **Offline Gate (`python scripts/check.py`):** `522` offline tests on the `main` consolidation run (`568` on the refactor branch, see above; zero LLM calls) plus worklog/check gates mirror `.github/workflows/ci.yml`. The runner strips inherited `GIT_CONFIG_*` variables from child processes and has a `--tui` scope.
- **Live `main` verification (`2026-12-02`, `N=12`):** [`scripts/run_main_live_verification.py`](../scripts/run_main_live_verification.py) on `qwen2.5-coder:3b` and `qwen3.5:2b-q4_K_M` verified `8/12` in the final run (`7/12` and `9/12` in two earlier runs on earlier runner revisions). `qwen2.5-coder:3b`: `5/6` (only the multi-file DAG `M3` failed); `qwen3.5:2b-q4_K_M`: `3/6` (`M3`, the Python swarm `M5` and the Chromium web swarm `M6` failed). Run-to-run variance is large at this sample size; the open failures are tracked below. See the [dossier](worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md).
- **Direct local v2 CLI:** [`scripts/run_local_hivo.py`](../scripts/run_local_hivo.py) handles one caller-authorized file with a single Ollama model and no cloud planner. [The November 29 local worklog](worklogs/abozena/2026-11-29_local-harness-audit/REPORT.md) records a fresh, untouched CSV CLI that passed 9/9 independent checks. This is measured single-file behavior, not a broad release score.
- **Host-declared local plans:** [`run_local_plan`](../hivo/hybrid/local_plan.py) verifies each declared dependency before moving on. The [hard-case follow-up](worklogs/abozena/2026-11-29_harness-hard-cases/REPORT.md) records a three-file local UI that passed 6/6 independent Chromium checks, and retains the failed Python and partial Breakout results.
- **Stage 0 Benchmarking Gate:** Completed and verified (`7/7` adversarial offline self-tests in `tests/test_benchmark_stage0.py`, live zero-LLM host preflight CLI `python -m hivo.benchmarks.preflight`, and sealed `.git` stripping / `--network none` / pre-solve `INVALID_BASELINE` quarantine / anti-tamper / trace cheat-scanning wired into `scripts/run_swebench_hybrid.py`). See [`worklogs/kareem/2026-11-27_stage0-benchmark-harness-and-preflight/REPORT.md`](worklogs/kareem/2026-11-27_stage0-benchmark-harness-and-preflight/REPORT.md).
- **Live Cloud + Local Baseline Anchor:**
  - Verified live on `GTX 1650` (`4 GB` VRAM) with local Ollama `qwen3.5:2b-q4_K_M` (`100%` GPU resident at `1.60 GB`, `num_ctx=4096`, `think=False`) paired with Groq cloud orchestrators (`qwen/qwen3.8-27b`, `openai/gpt-oss-120b`).
  - Historical pre-Stage-0 Day-0 SWE-bench anchor (Experiment 23, `N=3`, `seed=42`): `1/3` (`33%` raw) / `1/2` (`50%` valid non-blocked; `django__django-16527` resolved on 1st worker dispatch). Small-sample anchor only; sealed Stage 1 benchmarks are queued next. See [`BENCHMARK_SCORECARD.md`](BENCHMARK_SCORECARD.md).

---

## 3. Active v2 Engineering & Benchmark Backlog

| Priority | Milestone | Acceptance Evidence Needed |
| :--- | :--- | :--- |
| **Next** | **Computed `unified_diff` in `dispatch_worker`** (`hivo/hybrid/runner.py`) | Return compact pre/post `unified_diff` directly inside worker results (`dev_rules/orchestration_rules.md §6.2 [TARGET]`) with offline regression tests catching silent worker edit defects immediately. |
| **Next** | **Multi-file local coverage** | Extend the verified host-declared browser case to more task families. Do not equate typed dependencies with a demonstrated autonomous planner or a universal small-model solve rate. The live `M3` multi-file DAG failed on `qwen2.5-coder:3b` in all three recorded `main` runs and on `qwen3.5:2b-q4_K_M` in the final run (`leaf_check_failed`; the failing leaf hit `max_worker_turns`). On the refactor branch its trace showed wasted `TOOL_SCHEMA_ERROR` turns, a single-fenced-block fix was added, and `M3` then verified on `qwen2.5-coder:3b` (one run, on the last of `8` worker turns); `qwen3.5:2b-q4_K_M` was not re-run, so repeat trials and the second model remain open. |
| **Next** | **Wire $\kappa$ / obligation checks into `local_swarm.py`** | `contract_completeness.py` and `obligations_and_packets.py` exist as standalone offline-verified modules; show a runtime caller and a measured effect before claiming decomposition gains in v2. |
| **Stage 1** | **Higher-quota provider + Sealed Stage 1 Benchmarks** | Configure higher-quota cloud endpoint (`NVIDIA_API_KEY` or OpenRouter), install `harbor`, build Stage 1 `Terminal-Bench 4.1` adapter, and run sealed `SWE-bench` calibration + 3-arm Scaffold-Lift control (`Minimal` vs. `Orch-Only` vs. `Hybrid`). |
| **Upcoming** | **Contract-Complete Multi-File Decomposition ($\kappa \ge 0.90$) & DCVG** | Wire the scorer and 5-dimension leaf contracts, `< ~60`-line greenfield atomic rewrite, and declarative per-leaf verification oracles into the `hivo/hybrid/` runtime path (`dev_rules/orchestration_rules.md §3, §6`). |
| **Stage 3–4** | **Repeatability (`pass^k`), Anti-Cheat (`CHEATBENCH`) & Private Gold Gate** | Multi-trial runner (`n=5`), Stage 4A integrity battery, Stage 4B `SWE Atlas` mutation checks, and Stage 4D internal Private Gold regression suite. |

---

## 4. Retired Historical Archive (v1 — Do Not Use)

The earlier **v1 single-local-model baseline** (`mini.py`, `SingleModelPolicy`, `gemma4:e4b`, legacy `scripts/experiment1–22`, `reports/`, `updates/`, and historical v1 charters/notes in `docs/`) is **retired history**. Those artifacts remain preserved read-only for provenance only; all active engineering, testing, prompts, and benchmarks belong strictly to **v2**.
