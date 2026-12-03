# v2 Engine Refactor, Structured Traces & Live Interactive TUI

## Metadata

- **Date:** 2026-12-03
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** hivo/hybrid, hivo/tui, scripts, docs
- **Branch & Base Commit:** `refactor/v2-engine-and-tui` (base `3887c51` on `main`; changes uncommitted at test time)
- **Status:** verified
- **Builds On:** [`../2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md`](../2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md)
- **Next / Open Issue:** Repeat the `M3` multi-file DAG over several trials and on `qwen3.5:2b-q4_K_M`: the one verifying run accepted its producer draft on the last (`8th`) of `8` worker turns, and one `TOOL_SCHEMA_ERROR` turn remains.
- **Rule Proposal:** None

## TL;DR

Split the linker and runner into SOLID submodules, added structured traces (`seq`, `elapsed_ms`, `reason`, `draft_sha256`) and `event_callback`, added the `hivo/tui/` terminal shell, and measured it all: the offline gate ran `568` tests with `0` failures and `4` skipped (exit `0`), and the live TUI smoke verified `4/4` on `qwen2.5-coder:3b`. The first live `M1`–`M6` run verified `5/6`; the new `worker_trace` showed `M3` losing turns `4`, `6` and `8` to `TOOL_SCHEMA_ERROR` on single fenced blocks with a short preamble, a one-function fix (`_extract_single_source_block`) with a red-first regression test followed, and the next run verified `6/6` (exit `0`). This is single-trial, single-model, single-host evidence (`N=4` and `N=6`): the `6/6` is a post-fix confirmation, not a controlled A/B, and `M3` passed only on its last allowed worker turn.

---

## Setup & Environment

- **Code Revision:** `3887c51fa62609451e35c2bb3bf2c0ae4d9c7ccd` plus uncommitted refactor and TUI changes (`engine_worktree_dirty=true`); SHA-256 of the key tested files are in [`provenance.json`](provenance.json). The two live runners match the `runner_sha256` recorded by the retained runs.
- **Hardware / Runtime:** Windows 11 Pro, Python 3.13.7, Ollama 0.40.16, Docker 29.2.1, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`). `100% GPU` residency was observed by the maintainer with `ollama ps`; it is not recorded in the raw `results.json` files.
- **Model(s) / Provider(s):** Loopback Ollama `qwen2.5-coder:3b` only (no fallback, no cloud endpoint, `0` USD). `qwen3.5:2b-q4_K_M` was not run.
- **Protocol:** [`PROTOCOL.md`](PROTOCOL.md) (written after the runs; see its provenance note).

---

## Problem & Root Cause

The earlier [`main` audit](../2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md) left two open items: the `9301`-line `compositional_linker.py` and the `1668`-line `runner.py` were hard to change and review, and the `M3` multi-file DAG failed with `max_worker_turns` on `qwen2.5-coder:3b` without a per-turn trace, so its earliest failing turn was unknown. A terminal front end for the engine also did not exist.

**Proven cause of the `M3` turn loss.** Run 1 retains a per-turn `worker_trace` for the failed producer leaf: turns `1`, `3`, `5`, `7` ended with `worker_candidate_checked reason=rejected` (turn `2` with `worker_draft_no_progress`), and turns `4`, `6`, `8` ended with `error_code=TOOL_SCHEMA_ERROR` and no candidate check, so the leaf exhausted its `8` turns. The maintainer attributed those three turns to replies containing exactly one fenced code block with a short preamble, which the source-draft decoder rejected. That attribution is proven by the offline reproduction below, not by the trace alone (the trace holds codes, not reply text): the new regression test fails against the engine at base `3887c51` (`2` failing subtests) and passes on the fixed tree, so the old decoder demonstrably rejected that reply shape. Whether those three live replies had exactly that shape was not retained and is not independently proven.

## Exact Changes Made

Line counts are of the working-tree files at documentation time.

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`hivo/hybrid/compositional_linker.py`](../../../../hivo/hybrid/compositional_linker.py) | `9301` lines, all analysis inline | Public facade over `_linker_common.py` (`171`), `_linker_python.py` (`1774`), `_linker_web.py` (`4242`), `_linker_cross_module.py` (`2304`); keeps `extract_artifact_certificate`, `format_certificate_summary`, `verify_compositional_links`, `verify_declared_module_dependencies`, `verify_spec_certificate_alignment` | `999` lines; unchanged public import surface | Updated `tests/test_hybrid_compositional_linker.py` and the offline gate; live `M5`/`M6` (linker layer catches) |
| [`hivo/hybrid/runner.py`](../../../../hivo/hybrid/runner.py) | `1668` lines | History, target snapshots and source drafting moved to `_runner_history.py` (`154`), `_runner_targets.py` (`70`), `_runner_source_draft.py` (`296`) | `1265` lines | `tests/test_hybrid_runner.py`, `tests/test_hybrid_local_runner.py`; live `M2`–`M4` |
| `HybridAgentRunner` trace (`_stamped`, `_emit`), `run_local_task`, `run_local_swarm` | Unstamped trace entries; no live observer | Entries carry `seq` and `elapsed_ms`; `worker_candidate_checked` carries `reason` and `draft_sha256`; optional `event_callback` on `run_local_task`, `HybridAgentRunner` and `run_local_swarm` (callback exceptions never change the run) | Per-turn, time-ordered traces observable live | Offline tests for stamping, callback delivery and callback-error isolation; live `M3` trace, TUI `T4` (`13` events) |
| [`hivo/hybrid/_runner_source_draft.py`](../../../../hivo/hybrid/_runner_source_draft.py) `_extract_single_source_block` | Only a reply that was exactly one fenced block was accepted as a draft | Also accepts one unambiguous fenced block with surrounding prose; rejects several blocks, unclosed or nested fences, and fence markers outside the block | Single-fenced-block-with-preamble draft recovers | Red-first: `tests/test_hybrid_local_runner.py::LocalRunnerTests::test_single_fenced_block_with_preamble_recovers_while_ambiguous_fences_fail` |
| [`hivo/tui/`](../../../../hivo/tui/), [`scripts/launch_tui.py`](../../../../scripts/launch_tui.py) | Absent | Interactive shell (`chat`, `single_file`, `hybrid`, `swarm`), SQLite sessions, JSONL traces, redaction | `python -m hivo.tui` and launcher | [`tests/test_tui_unit_and_routes.py`](../../../../tests/test_tui_unit_and_routes.py); live smoke `T1`–`T4` |
| [`scripts/run_tui_live_smoke.py`](../../../../scripts/run_tui_live_smoke.py) | Absent | Live `T1`–`T4` smoke with host-owned oracles; exclusive fresh output directory; `--dry-run` | `4/4` verified | Live run below |
| [`scripts/check.py`](../../../../scripts/check.py) | No TUI scope | `--tui` scope; `test_tui_*.py` added to the default and `--orchestration` selection | TUI tests run in the full gate | `tests/test_check_runner.py` |
| [`scripts/run_main_live_verification.py`](../../../../scripts/run_main_live_verification.py) (working-tree change, same file hash in both runs) | `M3` budget `6` turns per leaf, no per-turn trace, shorter public slug/CLI contract | `_worker_trace_summary` records `event`/`turn`/`reason`/`error_code` per worker turn; `M3` budget `8`; the public slug rule states existing hyphens and the empty-string result, and the CLI rule states the empty-result newline | Failed leaves carry a diagnosable trace | Offline `MainLiveVerificationM3Tests`; Runs 1 and 2 |

---

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Active v2 offline suite | `unit` + `integration` + `regression` | Fully offline, no LLM calls, scripted clients and fake endpoints | `python scripts/check.py` | `568` tests run, `0` failures, `4` skipped; worklog check run after the unit stage | `0` |
| Regression for single fenced block, against base engine | `unit` (red) | Scripted draft client, real engine at base `3887c51` extracted to a scratch directory with the new test file | `python -m unittest tests.test_hybrid_local_runner.LocalRunnerTests.test_single_fenced_block_with_preamble_recovers_while_ambiguous_fences_fail` | `FAIL` (`2` failing subtests: `failed != verified`) | `1` |
| Same regression, fixed tree | `unit` (green) | As above, current tree | same command | `1` test `OK` | `0` |
| TUI live smoke `T1`–`T4` | `live E2E` + `controlled functional` | Real CLI subprocesses, real loopback Ollama, independent host oracles; no scripted model output | `python scripts/run_tui_live_smoke.py --output-dir output/tui-live-smoke-v1 --model qwen2.5-coder:3b` | `4/4` verified, `0` failed/blocked/skipped/interrupted | `0` |
| Live matrix Run 1 | `live E2E` | Real Ollama, sealed Docker/Chromium, host oracles | `python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --output-dir output/main-live-refactored-3b` | `5/6` verified, `M3` failed | `1` |
| Live matrix Run 2 (post-fix) | `live E2E` | As Run 1 | `python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --output-dir output/main-live-refactored-3b-v2` | `6/6` verified | `0` |
| Worklog hygiene and `INDEX.md` freshness | `regression` | Offline | `python scripts/update_worklog_index.py --check` | Pass after `python scripts/update_worklog_index.py` | `0` |

The exit codes `1` for the red test and for matrix Run 1 follow the runners' documented convention that any failure exits non-zero; the Run 1 exit code is inferred from that convention and the `failed=1` summary, because only `results.json` was retained.

---

## Experiment Results & Intermediate Defects Caught

- **8-Point Anti-False-Result Truth Check (`dev_rules/benchmarking_rules.md §4`):** Not fully applicable: custom functional suites with no patch, `FAIL_TO_PASS`/`PASS_TO_PASS` or `.git` decontamination surface (checks 1–5 N/A). Check 6 (full denominators) `PASS`: both matrix runs, the failure, and all `4` smoke cases are retained. Check 7 (host telemetry) partial: `100% GPU` residency is maintainer-observed and not stored in the result files, so latencies are observations only. Check 8 (compute, then narrate) `PASS`: figures come from [`results.json`](results.json), which is derived from the three raw files. No benchmark score is published.
- **Human Audit Tier *(Optional)*:** None (Automated).
- **Headline Summary *(computed from [`results.json`](results.json))*:** offline `568` run, `0` failures, `4` skipped; TUI smoke `4/4` (`N=4`); matrix Run 1 `5/6`, Run 2 `6/6` (`N=6` each, single trial, no `pass^k`); cost `0` USD (local).

### TUI live smoke (`output/tui-live-smoke-v1`)

| Case | Candidate Oracle | Outcome | Key Metrics |
| :--- | :--- | :---: | :--- |
| `T1` doctor + sessions | Both CLI calls exit `0`, doctor `ok=true`, empty workspace | `PASS` | `861.6 ms` wall |
| `T2` streaming chat | Exit `0`, `>= 2` chunks, no `<think>` leak, SQLite + JSONL persisted, empty workspace | `PASS` | `8` chunks, `15`-character response, `8369.5 ms` wall. The oracle did not assert language; the recorded response had neither English nor Arabic (`has_english=false`, `has_arabic=false`), so this case proves streaming and persistence, not bilingual output (`M1` covers bilingual output). |
| `T3` single-file synthesis | Independent host subprocess: `cube(3)==27`, `cube(-2)==-8`, `cube(0)==0`; only `math_tool.py` written | `PASS` | `785.3 ms` wall |
| `T4` 5-layer swarm + resume | Independent valid/invalid CLI runs of `app_cli.py`; `--sessions` and `--session` resume; `2` completed turns in SQLite | `PASS` | `core_ops.py` + `app_cli.py`, `13` live progress events (`stage_started`, `stage_completed`, `layer_catch`), `50492.4 ms` wall |

### Live matrix on `qwen2.5-coder:3b` (`output/main-live-refactored-3b`, `-v2`)

Latency is the case wall time. Tokens are `prompt/completion`.

| Case | Run 1 | Run 2 | Notes |
| :--- | :---: | :---: | :--- |
| `M1` bilingual streaming | `PASS` (`850.9 ms`, first token `401.7 ms`, `41` deltas, `92/42`) | `PASS` (`4697.9 ms`, first token `4300.6 ms`, `41` deltas, `92/42`) | First-token difference of about `4 s` between runs is unexplained (a cold model load is a hypothesis, not measured). |
| `M2` single-file CLI | `PASS` (`7062.9 ms`, `183/201`) | `PASS` (`3490.7 ms`, `183/201`) | — |
| `M3` multi-file DAG | `FAIL` (`20993.2 ms`; producer `max_turns` at `8`; `3643/1494`) | `PASS` (`134220.3 ms`; producer accepted on turn `8`, `3651/1231`; consumer `1412.8 ms`, `537/69`) | See triage below. |
| `M4` brownfield repair | `PASS` (`3183.4 ms`, `1` attempt) | `PASS` (`1974.1 ms`, `1` attempt) | — |
| `M5` Python swarm | `PASS` (`75636.3 ms`, `21300/3625`; `L4` `10`, `L4.5` `2`) | `PASS` (`57849.2 ms`, `21717/4027`; `L4` `10`, `L4.5` `2`) | In-run repairs by the falsifier and integration layers; not additional failures. |
| `M6` Chromium web swarm | `PASS` (`23837.4 ms`, `10322/1748`; `L2` `1`) | `PASS` (`23121.1 ms`, `10322/1749`; `L2` `1`) | Same `index.html`, `styles.css`, `app.js` digests in both runs. |

Run 2 `M3` producer trace: turn `1` rejected, `2` no progress, `3` rejected, `4` rejected, `5` `TOOL_SCHEMA_ERROR`, `6` rejected, `7` no progress, `8` accepted. Run 1 had `TOOL_SCHEMA_ERROR` on turns `4`, `6`, `8` (three of eight turns); Run 2 had it once (one of eight).

### Failure Triage: Proven Fix Proposals vs. Open Hypotheses
- **Proven Fix Proposals (`PROVEN CAUSE` — directly observed in trace/diff/code):**
  1. [`hivo/hybrid/_runner_source_draft.py::_extract_single_source_block`](../../../../hivo/hybrid/_runner_source_draft.py): the base decoder rejects a reply with one fenced block plus a short preamble | red-first test fails at base `3887c51` and passes on the fixed tree; Run 1 trace shows `3` `TOOL_SCHEMA_ERROR` turns | frees turns for real drafts (Run 2: `1` such turn) | applied, regression test in `tests/test_hybrid_local_runner.py`.
- **Open Hypotheses (`HYPOTHESIS — UNPROVEN` — do not blindly patch):**
  1. The Run 1 → Run 2 `M3` improvement is caused by the fix rather than sampling variance | missing: repeated trials of each engine state | probe: rerun `M3` alone `>= 5` times per engine state with fresh output directories.
  2. The remaining Run 2 `TOOL_SCHEMA_ERROR` turn (turn `5`) has another cause (for example a non-fenced or multi-block reply) | missing: retained reply text for that turn | probe: add a bounded, redacted reply-shape field (for example fence count) to the trace summary and rerun `M3`.
  3. The `M3` producer needs `8` turns because a `3b` model repeatedly fails the public slug rule | missing: draft content per turn (only digests exist) | probe: compare per-turn `draft_sha256` values for repeats across several runs.

### Intermediate Harness / Environment Defects Caught During Runs
1. **Run 1 `M3` `TOOL_SCHEMA_ERROR` turns** (above): found because the new per-turn trace existed; fixed and re-run. Run 1 remains in the denominators.
2. **Harness changes between the earlier dossier and this one** (`M3` budget `6` → `8`, a stricter public slug/CLI contract, per-turn trace summary). They are identical in Run 1 and Run 2, so they do not confound the Run 1 → Run 2 comparison, but they do mean this `M3` is not the same test as the `M3` that failed in the earlier dossier, so the earlier `5/6` and this `6/6` are not comparable as a refactor effect.
3. A first attempt to extract a scratch copy of the base engine for the red check failed at the archive step (a corrupted stream when piping `tar` through PowerShell); it was redone with a zip archive. No result was affected.

---

## Limitations & Known Gaps

- Single trial per case, one model (`qwen2.5-coder:3b`), one host: `N=4` and `N=6`. No `pass^k`, interval or significance claim. Run 2 is a post-fix confirmation chosen after seeing Run 1, not a controlled A/B.
- `M3` verified in one run only, on the final allowed worker turn (`8` of `8`), with one `TOOL_SCHEMA_ERROR` turn still present; it took `134 s` against `21 s` for the failed run. `qwen3.5:2b-q4_K_M` was not re-run, so the earlier `qwen3.5` `M3`/`M5`/`M6` failures are unchanged and unretested.
- `T2` does not test bilingual output (see above). The interactive Rich/keyboard view, `hybrid` mode with a cloud orchestrator, and `cancel` of non-chat routes were not exercised live; the smoke drives the headless CLI.
- `100% GPU` residency is maintainer-observed, not recorded in artifacts; the Run 1 exit code is inferred, not retained.
- The raw `results.json` files and run workspaces remain in gitignored `output/`; this dossier holds a sanitized summary. Source digests are of uncommitted working-tree bytes at documentation time; the containing commit is pending.
- The offline gate prints expected diagnostics from fixture tests (for example a deliberately invalid sample `LOG.md`); these are assertions about the linter, not repository errors.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`PROTOCOL.md`](PROTOCOL.md) · [`results.json`](results.json) · [`provenance.json`](provenance.json). Raw per-run files: `output/tui-live-smoke-v1/`, `output/main-live-refactored-3b/`, `output/main-live-refactored-3b-v2/` (gitignored).
- **Living Docs Updated (`docs/`):** [`TUI_ARCHITECTURE.md`](../../../TUI_ARCHITECTURE.md) (new) · [`ORCHESTRATION_ARCHITECTURE.md`](../../../ORCHESTRATION_ARCHITECTURE.md) · [`PROJECT_STATUS.md`](../../../PROJECT_STATUS.md) · [`README.md`](../../../../README.md). Also added the contributor dossier [`../../codex/`](../../codex/LOG.md) from the offline-check branch.
- **Proposed Rule Updates (NOT APPLIED — Pending Maintainer Review):** None
- **Containing PR / Commit:** pending (nothing committed or pushed by this update)

```powershell
# Exact root-relative reproduction commands (no personal absolute paths or secrets)
python scripts/check.py
python scripts/run_tui_live_smoke.py --dry-run --output-dir output/tui-live-smoke-repro
python scripts/run_tui_live_smoke.py --output-dir output/tui-live-smoke-repro --model qwen2.5-coder:3b
python scripts/run_main_live_verification.py --dry-run
python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --output-dir output/main-live-refactored-3b-repro
python -m unittest tests.test_hybrid_local_runner.LocalRunnerTests.test_single_fenced_block_with_preamble_recovers_while_ambiguous_fences_fail
python scripts/update_worklog_index.py --check
```
