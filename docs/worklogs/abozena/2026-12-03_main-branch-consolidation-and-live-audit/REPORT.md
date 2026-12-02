# `main` Branch Consolidation & Live Verification Audit

## Metadata

- **Date:** 2026-12-03
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** hivo/providers, hivo/tools, hivo/hybrid, verification, docs
- **Branch & Base Commit:** `main` (base `4a3dc39`; consolidation changes uncommitted at test time)
- **Status:** partial
- **Builds On:** [`../2026-11-29_local-harness-audit/REPORT.md`](../2026-11-29_local-harness-audit/REPORT.md)
- **Next / Open Issue:** `M3` (multi-file dependency DAG) fails with `max_worker_turns` on `qwen2.5-coder:3b` in all three runs and on `qwen3.5:2b-q4_K_M` in the final run; trace the earliest failing turn and add an offline regression test.
- **Rule Proposal:** None

## TL;DR

Documented the consolidated standalone v2 engine on `main` and measured it with a live six-case matrix (`M1`–`M6`) on two local Ollama models against sealed Docker/Chromium oracles. The offline gate passes (`522` tests, `OK`, `4` skipped), and the final live run verified `8/12` case runs (`qwen2.5-coder:3b` `5/6`, `qwen3.5:2b-q4_K_M` `3/6`); two earlier runs verified `7/12` and `9/12`. This is a single-trial, `N=12`, single-host measurement: it shows that streaming, direct synthesis and brownfield repair work on both models and that multi-file orchestration is the failure boundary, not a benchmark score or a generalization claim. Live GPU residency was not measured and the `M3` failure is not root-caused.

---

## Setup & Environment

- **Code Revision:** `4a3dc391736fffdb1f4bf42f4fa220427403c243` plus uncommitted consolidation changes (`engine_worktree_dirty=true`); SHA-256 of the key tested files are in [`provenance.json`](provenance.json).
- **Hardware / Runtime:** Windows 11 Pro, Python 3.13.7, Ollama 0.40.16, Docker 29.2.1, NVIDIA GeForce RTX 3060 Laptop GPU (`2373 / 6144 MiB` via `nvidia-smi`; `ollama ps` verified `100% GPU` residency at `1.7 GB` for `qwen3.5:2b-q4_K_M`, `num_ctx=8192`).
- **Model(s) / Provider(s):** Loopback Ollama `qwen2.5-coder:3b` and `qwen3.5:2b-q4_K_M` (separate cohorts, no fallback, no cloud endpoint, `0` USD).
- **Protocol:** [`PROTOCOL.md`](PROTOCOL.md) (written after the runs; see its provenance note).

---

## Problem & Root Cause

`main` had to be consolidated into one documented, verifiable standalone v2 engine before the Studio GUI branch builds on it. The proven state at base commit `4a3dc39` is that the files below were absent from the committed tree (untracked or modified in the working tree); the live behavior of the combined engine had not been measured.

## Exact Changes Made

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`hivo/providers/streaming.py`](../../../../hivo/providers/streaming.py) | Absent | `Utf8ChunkDecoder`, `ThinkTagStreamFilter`, `ToolCallStreamAssembler`, `ProviderStreamInterruptedError` | Split-UTF-8-safe, `<think>`-free incremental framing; atomic tool calls | Unit: `tests/test_providers_streaming.py`, `tests/test_providers_streaming_backpressure.py`; live: `M1` |
| [`hivo/providers/clients.py`](../../../../hivo/providers/clients.py) | No streaming | `chat_stream` on `OpenAICompatClient` (SSE) and `OllamaClient` (NDJSON), `probe_endpoint_health` | Visible text via `on_text_delta`; tool calls after the terminal event | Unit (above); live `M1` on Ollama NDJSON only |
| [`hivo/tools/vcs_tool.py`](../../../../hivo/tools/vcs_tool.py) | Absent | Opt-in `git_status`, `get_diff` specs with sanitized Git environment | Read-only Git inspection outside the default 15-tool registry | Unit: `tests/test_tools_vcs_and_process.py`; not used live |
| [`hivo/tools/process_tool.py`](../../../../hivo/tools/process_tool.py) | Absent | Opt-in `manage_process` (`start`/`status`/`logs`/`stop`/`list`), `ProcessManager` | Owned background-process management with external logs | Unit (above); not used live |
| [`hivo/hybrid/contract_completeness.py`](../../../../hivo/hybrid/contract_completeness.py) | Absent | 5-dimension $\kappa$ scorer (`KAPPA_TARGET_FLOOR = 0.90`), leakage and single-leaf checks | Standalone deterministic scorer (not called by `local_swarm.py`) | Unit: `tests/test_hybrid_contract_completeness.py` |
| [`hivo/hybrid/obligations_and_packets.py`](../../../../hivo/hybrid/obligations_and_packets.py) | Absent | Prompt obligation extraction, coverage/ownership validation, packet bounding | Standalone deterministic planning checks (not called by `local_swarm.py`) | Unit: `tests/test_hybrid_obligations_and_packets.py` |
| [`scripts/check.py`](../../../../scripts/check.py) `_run_cmd` | Inherited all `GIT_CONFIG_*` variables | Strips `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*` for child processes | Tests that create Git repositories use their own settings | Unit: `tests/test_check_runner.py` |
| [`scripts/run_main_live_verification.py`](../../../../scripts/run_main_live_verification.py) | Absent | `M1`–`M6` live matrix with host-owned oracles | Exclusive-create `results.json` per run | Live runs below |
| Docs and examples | — | [`DECOMPOSITION_CAPABILITY_PAPER.md`](../../../DECOMPOSITION_CAPABILITY_PAPER.md), [`evidence/asymmetric-decomposition-scaling/`](../../../../evidence/asymmetric-decomposition-scaling/README.md), [`configs/hybrid-free.example.json`](../../../../configs/hybrid-free.example.json) | Research baseline (historical v1 evidence) and a free-tier endpoint example | Link/hygiene checks via `scripts/update_worklog_index.py --check` |

---

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Active v2 offline suite (`522` tests) | `unit` + `regression` | Fully offline, no LLM calls; the zero-LLM stage 0 benchmark self-tests are included | `python scripts/check.py` | `522` run, `OK`, `0` failures, `4` skipped (`49.3 s`) in the unit-test stage | `0` (after index refresh; see below) |
| Worklog hygiene and `INDEX.md` freshness | `regression` | Offline | `python scripts/update_worklog_index.py --check` | Pass after `python scripts/update_worklog_index.py` | `0` |
| Live `M1`–`M6` matrix, `final` | `live E2E` | Real local Ollama models, sealed Docker and Chromium, host-owned oracles; no scripted model output | `python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --secondary-model qwen3.5:2b-q4_K_M --output-dir <fresh dir>` | `8/12` verified, `4/12` failed, `0` blocked/skipped/interrupted | `1` (any failure) |
| Live matrix, development runs `v1`, `v2` | `live E2E` (earlier runner revisions) | As above | Same runner (earlier revisions not retained) | `7/12` and `9/12` verified | n/a |

The first `python scripts/check.py` invocation before this dossier had a `REPORT.md` returned exit `1` solely from the worklog check (`missing required REPORT.md`); the unit stage itself already reported `522` tests `OK`. Its console output also prints expected diagnostics from fixture tests (for example a deliberately invalid sample `LOG.md`); those are assertions about the linter, not repository errors.

---

## Experiment Results & Intermediate Defects Caught

- **8-Point Anti-False-Result Truth Check (`dev_rules/benchmarking_rules.md §4`):** Not fully applicable: this is a custom functional audit with no patch/`FAIL_TO_PASS`/`PASS_TO_PASS` or `.git`-decontamination surface (checks 1–5 N/A). Check 6 (full denominators) `PASS`: all `12` runs and all failures are retained. Check 7 (host telemetry) `FAIL`: GPU residency was not measured, so latency/throughput are observations only. Check 8 (compute, then narrate) `PASS`: every number below comes from the three `results.json` files. No benchmark score is published from this run.
- **Human Audit Tier *(Optional)*:** None (Automated).
- **Headline Summary *(computed from [`results.json`](results.json))*:** Final run `8/12` verified (`66.7%`, `N=12`, single trial, no `pass^k`). `qwen2.5-coder:3b` `5/6` (`M1`, `M2`, `M4`, `M5`, `M6`); `qwen3.5:2b-q4_K_M` `3/6` (`M1`, `M2`, `M4`). Cost `0` USD (local).

### Final run, per case

Latency is the engine-reported `elapsed_ms` (case wall time including oracle in `wall_elapsed_ms` is slightly higher). Tokens are `prompt/completion`.

| Case / Instance | Baseline Oracle | Candidate Oracle | Outcome | Bucket (`1–6`) | Key Metrics (Tokens / Cache / `$` / Latency) | Earliest Failure Turn & Factual Cause |
| :--- | :--- | :--- | :---: | :---: | :--- | :--- |
| `M1` / `qwen2.5-coder:3b` | n/a | English + Arabic present, no `<think>` leak | `PASS` | — | first token `7416.9 ms`, total `7779.8 ms`, `41` deltas, `92/42` tokens, `5.40` tok/s | — |
| `M1` / `qwen3.5:2b-q4_K_M` | n/a | English + Arabic present, no `<think>` leak | `PASS` | — | first token `7731.7 ms`, total `7956.5 ms`, `30` deltas, `67/32` tokens, `4.02` tok/s | — |
| `M2` / `qwen2.5-coder:3b` | n/a | Valid/invalid CLI args in sealed Docker | `PASS` | — | `2580.2 ms`, `183/201` tokens, `candidate_verified` | — |
| `M2` / `qwen3.5:2b-q4_K_M` | n/a | Valid/invalid CLI args in sealed Docker | `PASS` | — | `9670.8 ms`, `1165/1174` tokens, `candidate_verified` | — |
| `M3` / `qwen2.5-coder:3b` | n/a | Leaf, integration and substitution checks | `FAIL` | `5` (provisional) | `8484.9 ms`, producer leaf `2237/790` tokens | Producer leaf `max_turns`: "Worker reached max_worker_turns (6) without finishing."; per-turn trace not retained |
| `M3` / `qwen3.5:2b-q4_K_M` | n/a | Leaf, integration and substitution checks | `FAIL` | `5` (provisional) | `10792.7 ms`; producer verified (`2260.7 ms`, `274/211`), consumer `4418/484` | Consumer leaf `max_turns` after the producer verified; staged `slug_utils.py` rolled back, `0` rollback conflicts |
| `M4` / `qwen2.5-coder:3b` | n/a | Byte-exact outside lines 6–7, Docker behavior | `PASS` | — | `944.0 ms`, `1` attempt, accepted | — |
| `M4` / `qwen3.5:2b-q4_K_M` | n/a | Byte-exact outside lines 6–7, Docker behavior | `PASS` | — | `963.0 ms`, `1` attempt, accepted | — |
| `M5` / `qwen2.5-coder:3b` | n/a | Independent CLI scenarios in Docker | `PASS` | — | `52255.8 ms`, `20441/3605` (`24046`) tokens | — (repaired in-run; catches below) |
| `M5` / `qwen3.5:2b-q4_K_M` | n/a | Independent CLI scenarios in Docker | `FAIL` | `4` (provisional) | `39795.7 ms`, `17258/3923` (`21181`) tokens | `cli_squares.py` redefined/mocked `validate_int`, `square_sum`, `print_result` already exported by `square_core.py` (Layer 2 `leaf_verification_failed`) |
| `M6` / `qwen2.5-coder:3b` | n/a | Sealed Chromium + counter/task smoke on installed bytes | `PASS` | — | `20362.5 ms`, `10322/1868` (`12190`) tokens | — |
| `M6` / `qwen3.5:2b-q4_K_M` | n/a | Sealed Chromium + counter/task smoke on installed bytes | `FAIL` | `4` (provisional) | `30432.6 ms`, `6718/4353` (`11071`) tokens | `index.html`: external `app.js` lacks `defer`; duplicate `id="task-input"` (Layer 1 `leaf_verification_failed`) |

Throughput note: `M1` tokens/sec is Ollama completion tokens divided by end-to-end wall seconds, so it includes the `~7.4–7.7 s` time to the first visible token (a cold-start cause is a hypothesis, not measured). It is not decode throughput.

### Layer catches (final run, swarm cases)

Catches are defects the deterministic layers rejected during the run; they are not additional failures when the case ended `verified`.

| Case / Model | L1 syntax | L2 linker | L3 sandbox | L4 falsifier | L4.5 integration | L5 browser | Role calls (`failure_arbitrator` / `diagnostic_repair`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `M5` / `qwen2.5-coder:3b` | `2` | `0` | `0` | `8` | `2` | `0` | `4` / `10` |
| `M5` / `qwen3.5:2b-q4_K_M` | `5` | `3` | `0` | `2` | `0` | `0` | `1` / `8` |
| `M6` / `qwen2.5-coder:3b` | `0` | `1` | `0` | `0` | `0` | `0` | `0` / `1` |
| `M6` / `qwen3.5:2b-q4_K_M` | `5` | `0` | `0` | `0` | `0` | `0` | `0` / `4` |

### Run-to-run comparison (same case list, earlier runner revisions for `v1`/`v2`)

| Run | Runner SHA-256 (prefix) | `qwen2.5-coder:3b` verified | `qwen3.5:2b-q4_K_M` verified | Total |
| :--- | :--- | :---: | :---: | :---: |
| `v1` | `339f5ee2` | `4/6` (`M3`, `M5` failed) | `3/6` (`M2`, `M5`, `M6` failed) | `7/12` |
| `v2` | `c8bd9304` | `5/6` (`M3` failed) | `4/6` (`M5`, `M6` failed) | `9/12` |
| `final` | `c5efe50b` | `5/6` (`M3` failed) | `3/6` (`M3`, `M5`, `M6` failed) | `8/12` |

Because the runner revisions differ and each case ran once with sampling, these rows are not a controlled A/B; differences such as `qwen3.5` `M3` (verified in `v1`/`v2`, failed in `final`) and `M2` (failed in `v1`, verified later) are unexplained variance or revision effects.

### Failure Triage: Proven Fix Proposals vs. Open Hypotheses
- **Proven Fix Proposals (`PROVEN CAUSE` — directly observed in trace/diff/code):**
  1. None beyond the documented grader fix below. The `M5`/`M6` `qwen3.5` failures were caught by the intended deterministic layers with explicit diagnostics (upstream-function redefinition; missing `defer`; duplicate id), i.e. the verifiers behaved as designed rather than exposing an engine defect.
- **Open Hypotheses (`HYPOTHESIS — UNPROVEN` — do not blindly patch):**
  1. `M3` fails because the `max_worker_turns = 6` budget is exhausted on a leaf the small model cannot finish (retry/repair loop, not a verifier defect) | missing: per-turn trace of the failing leaf | cheapest probe: rerun only `M3` with a fresh `--output-dir` and a retained trace, then try one larger `max_worker_turns`.
  2. The `~7.5 s` first-token latency is model load rather than steady-state | missing: GPU residency and a warm-run measurement | probe: repeat `M1` back to back after a warm-up request.

### Intermediate Harness / Environment Defects Caught During Runs
1. **`M5` oracle and the `-3` argparse input (maintainer-reported grader defect, fixed before the final run).** In `v1` both models ended `M5` with engine stop reason `completed` but the independent oracle returned "Independent Python oracle rejected the artifact (exit 1)", i.e. engine success and oracle disagreed. The maintainer attributes this to the grader's handling of a negative-integer argument `-3`: `argparse` parses `-3` as a valid negative-number positional (confirmed with a one-line check: `parse_args(['-3'])` yields `v=[-3]`), so treating it as a rejected input is a grader error, not a CLI defect. The final oracle contains no `-3` rejection scenario (it checks `3 4 0 -> 25`, `2 2 -> 8`, `5 bad -> nonzero`, no arguments -> nonzero). **Limit:** the `v1`/`v2` runner source was not retained, so the exact old scenario and the diff cannot be re-derived here; the `v1` outcome and the `-3` rationale are the only evidence kept. The fix is credited with removing a false failure, but `v2` also differs from `v1` in other ways (runner SHA-256 changed), so the `M5` improvement for `qwen2.5-coder:3b` (`v1` failed, `v2`/`final` verified) is not attributed to this fix alone.
2. Three runs were made, not one; every run is retained in [`results.json`](results.json) (`summary.runs`) and none was dropped from the denominators.
3. The offline gate printed expected fixture diagnostics (for example an invalid-date sample `LOG.md`) while still reporting `OK`; these were reviewed and are not defects.

---

## Limitations & Known Gaps

- Small sample: `N=12` case runs per run, one trial per case-model pair, sampled generation; no `pass^k`, confidence interval or significance claim. Run-to-run swings of `7/12`–`9/12` show the variance.
- `chat_stream` SSE (OpenAI-compatible) was exercised offline only; live verification covered Ollama NDJSON on loopback. The opt-in `git_status`, `get_diff`, `manage_process` tools and the $\kappa$ / obligation modules were verified offline only and were not exercised by the live matrix; `local_swarm.py` does not call the $\kappa$ / obligation modules.
- No cloud orchestrator, no SWE-bench or Terminal-Bench run, no GPU-residency measurement, and no per-turn traces: failure buckets are provisional.
- The reported tested tree was uncommitted (`engine_worktree_dirty=true`); hashes are of working-tree bytes. Runner revisions for `v1`/`v2` were not retained.
- `feat/studio-gui` and its React 19 + Tauri v2 Studio were not part of this audit and were not tested here.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`PROTOCOL.md`](PROTOCOL.md) · [`results.json`](results.json) · [`provenance.json`](provenance.json). Raw per-run `results.json` files remain in gitignored `output/main-live-verification-{v1,v2,final}/`.
- **Living Docs Updated (`docs/`):** [`README.md`](../../../../README.md) (Two-Branch Repository Guide) · [`TOOLS_ARCHITECTURE.md`](../../../TOOLS_ARCHITECTURE.md) · [`ORCHESTRATION_ARCHITECTURE.md`](../../../ORCHESTRATION_ARCHITECTURE.md) · [`PROJECT_STATUS.md`](../../../PROJECT_STATUS.md)
- **Proposed Rule Updates (NOT APPLIED — Pending Maintainer Review):** None
- **Containing PR / Commit:** pending (nothing committed or pushed by this update)

```powershell
# Exact root-relative reproduction commands (no personal absolute paths or secrets)
python scripts/check.py
python scripts/run_main_live_verification.py --dry-run
python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --secondary-model qwen3.5:2b-q4_K_M --output-dir output/main-live-verification-repro
python scripts/update_worklog_index.py --check
```
