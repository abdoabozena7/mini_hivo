# SOLID Refactor of the Desktop Service and Studio Frontend: `873` Offline Tests, `210` Vitest, `21` Rust, Live `7/7` Desktop API (after a Bucket-1 VRAM-Spill `6/7`) and `2/2` GUI Journeys

## Metadata

- **Date:** 2026-12-03
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** hivo/desktop, apps/studio, docs
- **Branch & Base Commit:** `feat/orchcode-ui-port` (base `a08ce64`, which merges the refactored v2 engine and TUI from `main`; refactor uncommitted at test time)
- **Status:** verified
- **Builds On:** [`../2026-12-03_orchcode-studio-ui-port/REPORT.md`](../2026-12-03_orchcode-studio-ui-port/REPORT.md)
- **Next / Open Issue:** Add GPU-residency sampling (`ollama ps`) to `scripts/run_desktop_live_smoke.py` so a VRAM/CPU spill is recorded in `results.json` and flagged before the run is interpreted; the spill evidence in this dossier is operator-recorded and was not retained as a raw file.
- **Rule Proposal:** None

## TL;DR

Split `hivo/desktop/runtime_service.py` (`3,322` → `2,441` lines) into five extracted modules (`runtime_common.py`, `workspace_files.py`, `db_schema.py`, `git_ops.py`, `model_discovery.py`) and the Studio frontend into helper, card, overlay, swarm and projection modules (`App.tsx` `4,495` → `1,189` lines, `SwarmDock.tsx` `1,483` → `413`, `orchcodeProjection.ts` `1,338` → a `7`-line re-export barrel), removing the dead, unreferenced `ProjectSidebar.tsx` / `studio.css` pair, with no route or protocol change. On the refactored tree the offline gate ran `873` tests (`0` failures, `6` skips), Vitest `210` tests in `10` files, `cargo test` `21`, and `tsc --noEmit` was clean. The live Desktop API journeys ended `6/7` on the first (cold) run because Case 5 timed out while an unrelated resident `gemma4:e4b` (`10 GB`, `73%/27%` CPU/GPU) spilled the GPU (Bucket 1, infrastructure), then `7/7` on a full warm re-run with the worker verified `100%` GPU (`2.2 GB`, `30` samples), and the `2/2` live Chromium GUI journeys passed (first visible stream `454.5 ms` / `419.0 ms`, `0` console and page errors). Scope: `N=7` + `N=7` + `N=2` single-trial case executions (`15/16` passed in total) on one host and one local model, `$0`; no repeatability rate, no cloud orchestrator, and the TUI live journeys were not re-run.

---

## Setup & Environment

- **Code Revision:** `a08ce6496d3f92986459eebfb90492522b802ecb` plus the uncommitted refactor working tree; every hashed source file was last modified before the first live run started (see [`provenance.json`](provenance.json)).
- **Hardware / Runtime:** Windows 11 Pro x64, Python 3.13.7, Node v22.18.0, Cargo 1.95.0, Ollama 0.40.16, Docker 29.2.1 (`hivo-offline-rg-audit:6122da6`), Playwright Chromium 151.0.7922.34, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`).
- **Model(s) / Provider(s):** Ollama `qwen2.5-coder:3b` (`think=False`), local-only route, no cloud planner or key.
- **Protocol:** [`PROTOCOL.md`](PROTOCOL.md) (written after the runs; see its provenance note).

## Problem & Root Cause

`hivo/desktop/runtime_service.py` (`3,322` lines) mixed the service facade with path policy, SQLite schema, Git/terminal inspection and provider discovery, and the Studio `App.tsx` (`4,495` lines), `SwarmDock.tsx` and `orchcodeProjection.ts` were single large files, which made each change risky to review and test in isolation. `apps/studio/src/features/workspace/ProjectSidebar.tsx` and `apps/studio/src/styles/studio.css` were left over from before the UI port and no source file referenced either (a search of `apps/studio/src` for `ProjectSidebar` and `studio.css` returns no match).

## Exact Changes Made

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`hivo/desktop/runtime_service.py`](../../../../hivo/desktop/runtime_service.py) | `3,322` lines; owned all helpers inline | Became a facade composing the five modules below; still re-exports `ServiceError` | `2,441` lines, same routes and DTOs | Offline gate `873` tests; live Desktop journeys `7/7` (warm) |
| [`hivo/desktop/runtime_common.py`](../../../../hivo/desktop/runtime_common.py) | Absent | `ServiceError`, `utc_now`, ID/JSON/hash/bounded-text helpers, terminal run-status set | `64` lines | Import-isolation test |
| [`hivo/desktop/workspace_files.py`](../../../../hivo/desktop/workspace_files.py) | Inline | Workspace path policy, bounded reads, file-tree walk, preview types | `92` lines | Import-isolation test; existing path-policy tests |
| [`hivo/desktop/db_schema.py`](../../../../hivo/desktop/db_schema.py) | Inline DDL | `studio_*` schema, `open_database`, row converters | `96` lines | Import-isolation test; live restart-recovery checks |
| [`hivo/desktop/git_ops.py`](../../../../hivo/desktop/git_ops.py) | Inline | Read-only Git status/diff and allow-listed terminal runner incl. Docker-isolated `unittest` | `540` lines | New patch-target and timeout-cleanup tests |
| [`hivo/desktop/model_discovery.py`](../../../../hivo/desktop/model_discovery.py) | Inline | Provider settings, endpoint-scoped keys, discovery and health with injectable probe | `333` lines | New probe-patch test |
| [`tests/test_desktop_orchcode_bridge.py`](../../../../tests/test_desktop_orchcode_bridge.py) | `564` lines | Added `test_runtime_modules_import_without_facade_dependencies_or_cycles`, `test_inspection_patch_targets_cover_git_routes_and_python_terminal`, `test_isolated_terminal_timeout_uses_patched_capture_for_cleanup`, `test_provider_probe_patch_covers_discovery_and_health` | `695` lines | Offline gate |
| [`apps/studio/src/app/App.tsx`](../../../../apps/studio/src/app/App.tsx) | `4,495` lines | Composition root over `helpers/orchcodeUiHelpers.ts`, `hooks.ts`, `appCompatCss.ts`, `cards/OrchCodeMarkdown.tsx`, `cards/OrchCodeRunCards.tsx`, `overlays/OrchCodeOverlays.tsx` | `1,189` lines | Vitest `210`; live GUI `2/2` |
| [`apps/studio/src/app/SwarmDock.tsx`](../../../../apps/studio/src/app/SwarmDock.tsx) | `1,483` lines | Dock container over `swarm/swarmLayout.ts`, `swarm/SwarmInspectorAndOverview.tsx`, `swarm/SwarmMapCanvas.tsx` | `413` lines | Vitest `210` (hydrated-swarm shell test) |
| [`apps/studio/src/app/orchcodeProjection.ts`](../../../../apps/studio/src/app/orchcodeProjection.ts) | `1,338` lines | Re-export barrel over `projection/{types,core,timelineAndPipeline,swarmGraph,session}.ts` | `7` lines, same public imports | Vitest projection suites |
| [`apps/studio/src/store/studioStore.ts`](../../../../apps/studio/src/store/studioStore.ts) | No doc comments on run-scoping, state authority, generation guards | Added three doc comments, no code change | `+13` lines | `tsc --noEmit`, Vitest |
| `apps/studio/src/features/workspace/ProjectSidebar.tsx`, `apps/studio/src/styles/studio.css` | `253` and `679` lines, unreferenced | Deleted | Absent | `tsc --noEmit`, Vitest, build-free grep |

The four new Python tests are behavior-preserving characterization and boundary checks (import cycles, patch targets, timeout cleanup), not red-first bugfix tests: no defect was fixed by this refactor.

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Full offline gate | unit / integration / controlled functional / regression | Scripted streams, fake providers; real service, SQLite and HTTP | `python scripts/check.py` | `873` tests OK, `0` failures, `6` skips; worklog check included | `0` |
| Studio TypeScript | unit | Static | `npx tsc --noEmit -p .` (in `apps/studio`) | clean | `0` |
| Studio Vitest | unit | jsdom, scripted store/events | `npx vitest run` (in `apps/studio`) | `210` passed in `10` files | `0` |
| Tauri host Rust tests | unit | Real Rust code, no webview | `cargo test --manifest-path apps/studio/src-tauri/Cargo.toml` | `21` passed, `0` failed | `0` |
| Live Desktop API journeys, cold | live E2E | Real service, Ollama, Docker, Chromium | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image hivo-offline-rg-audit:6122da6 --output-dir output/desktop-live-solid-7cases --timeout-seconds 360` | `6/7` passed, `1` failed (Case 5) | recorded `failed` |
| Live Desktop API journeys, warm | live E2E | same | same command, `--output-dir output/desktop-live-solid-7cases-warm` | `7/7` passed | recorded `passed` |
| Live Chromium GUI journeys | live E2E | Real Chromium, `http_server`, Ollama | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-solid-2cases` | `2/2` passed, `0` console and page errors | `0` |
| Worklog and privacy hygiene | structural | Static | `python scripts/update_worklog_index.py --check` | `INDEX.md` current, no private paths | `0` |

The offline, TypeScript, Vitest and Rust results above were re-run in the documentation turn on this working tree and match the counts reported by the refactor session. The live runs were executed by the refactor session; this dossier re-derived every `results.json` figure from the three retained raw result files and re-hashed every source file.

## Experiment Results & Intermediate Defects Caught

- **8-Point Anti-False-Result Truth Check (`dev_rules/benchmarking_rules.md` §4):** this is not a patch-based benchmark, so checks `1`–`5` (orphan-commit decontamination, `F2P`/`P2P` baselines, patch integrity, phantom-pass parsing, trace cheat-audit) are **not applicable**; their equivalents here are the sealed-Docker/Chromium host oracles and byte-identical protected files, which all passed for every non-failed case. Check `6` (full denominators) **PASS**: all `16` case executions are reported. Check `7` (host telemetry) **FAIL for the cold run** (VRAM/CPU spill) and **PASS for the warm and GUI runs**. Check `8` (compute, then narrate) **PASS**: figures derived programmatically from the raw files. Verdict: no harness defect (`INVALID_HARNESS` not triggered); the cold run is reported with its result but is not a latency or product-quality KPI.
- **Human Audit Tier:** None (Automated).
- **Headline Summary:** Raw `15/16` case executions. Cold Desktop `6/7`; warm Desktop `7/7`; GUI `2/2`. Valid-host runs (warm + GUI): `9/9`. All single-trial, `N < 30`; no `pass^k`; local-only `$0` and no cache metric.

| Case / Instance | Baseline Oracle | Candidate Oracle | Outcome | Bucket (`1–6`) | Key Metrics (Deltas / First token / Elapsed) | Earliest Failure Turn & Factual Cause |
| :--- | :--- | :--- | :---: | :---: | :--- | :--- |
| cold `0A` | n/a (greenfield) | `entry_html`, `initial_load`, `expected_text`, `browser_health` | `PASS` | — | `70` / `10,475.4 ms` / `15.1 s` | — |
| cold `0B` | n/a | same | `PASS` | — | `74` / `21,693.5 ms` / `26.0 s` | — |
| cold `1` | n/a | web checks + `task_creation`, `reload`, `reopen` | `PASS` | — | `815` / `24,925.6 ms` / `112.1 s` | — |
| cold `2` | protected files hashed | `existing_rows`, `completed_hides_unread`, `all_restores_unread`; protected files unchanged | `PASS` | — | `191` / `26,213.0 ms` / `31.7 s`, `1` approval | — |
| cold `3` | n/a | CLI exit codes `0`, `0`, `1` | `PASS` | — | `260` / `34,543.9 ms` / `45.3 s` | — |
| cold `4` | protected files hashed | CLI exit codes `0`, `0`; protected files unchanged | `PASS` | — | `60` / `13,653.0 ms` / `24.1 s`, `1` approval | — |
| cold `5` | n/a | none (no target artifact written) | `FAIL` | `1` | `2,556` / `73,628.6 ms` / `241.2 s` | `Ollama: Run deadline exceeded while streaming. Connection timed out.`; first token already `73.6 s` after submission versus `525.9 ms` in the warm run |
| warm `0A`–`4` | as cold | as cold | `PASS` ×6 (`0A`, `0B`, `1`, `2`, `3`, `4`) | — | first token `237.2`–`4,465.6 ms`, elapsed `4.4`–`15.0 s` | — |
| warm `5` | n/a | CLI exit codes `0`, `0`, `2`, `2` | `PASS` | — | `5,038` / `525.9 ms` / `67.7 s` | — |
| GUI `case1_english_hello` | n/a | verified status, preview `Hello, World!`, reload restores run, no new writes | `PASS` | — | first stream `454.5 ms`, verified `2,490.2 ms` | — |
| GUI `case2_arabic_hello` | n/a | verified status, Arabic preview, `0` errors | `PASS` | — | first stream `419.0 ms`, verified `2,315.6 ms` | — |

### Failure Triage: Proven Fix Proposals vs. Open Hypotheses
- **Proven Fix Proposals (`PROVEN CAUSE` — directly observed in trace/diff/code):**
  1. Cold Case 5 failed on a provider deadline while the host was not GPU-resident: the raw result records `Ollama: Run deadline exceeded while streaming. Connection timed out.` with no `math_core.py` / `cli.py` written; the operator observed the unrelated `gemma4:e4b` model resident at `10 GB`, `73%/27%` CPU/GPU, and after unloading it the identical case passed in `67.7 s`. Generation throughput supports the same reading: cold Case 5 streamed `2,556` deltas in `241.2 s` (about `10.6` deltas/s) versus `5,038` in `67.7 s` (about `74.4`) warm, and cold Case 1 `815` in `112.1 s` (about `7.3`) versus `13.8 s` (about `59.1`) warm. Proposed fix (Bucket 1, runner side, not agent prompts): sample `ollama ps` before and during each run and flag `<100%` GPU residency in `results.json` — Stage 0 offline test: a fake `ollama ps` payload with a CPU split must set `host_telemetry_valid=false`.
- **Open Hypotheses (`HYPOTHESIS — UNPROVEN` — do not blindly patch):**
  1. The deadline itself, not only the slowdown, may need a longer bound for the `swarm` route on slower hosts | missing evidence: a case-5 run with the spill present but a longer provider deadline | cheapest probe: `--case 5` with the spill reproduced and a larger run deadline, one variable changed.

### Intermediate Harness / Environment Defects Caught During Runs
1. Cold Desktop run (`output/desktop-live-solid-7cases`): Case 5 failed because of the host VRAM spill described above; it was kept in the denominators and the whole matrix was re-run warm into a new directory instead of re-running only Case 5.
2. The raw GUI metrics file carries a text-encoding artifact in the Arabic prompt of `case2_arabic_hello` (the same effect noted in the UI-port dossier); the case is identified by language and by the verified output bytes; the spec's `ARABIC_PROMPT` and `ENGLISH_PROMPT` constants are identical to the Desktop `0B` and `0A` prompts.
3. No harness code was changed during these runs (`script_sha256` is identical across the cold and warm runs).

## Limitations & Known Gaps

- Single-trial samples (`N=7`, `N=7`, `N=2`) on one host and one `3B` local model; no `pass^k`, no repeatability rate, no cloud-orchestrator Studio run, no signed-release claim.
- The residency evidence (`gemma4:e4b` `10 GB` `73%/27%` CPU/GPU; `qwen2.5-coder:3b` `100%` GPU, `2.2 GB`, `30` samples) is operator-recorded from `ollama ps`; the raw samples were not saved under `output/`, so this dossier cannot re-derive it. The GUI run ran right after the warm run on the same model but has no sampling of its own.
- The cold run's other six cases passed despite the spill, so the spill degraded latency (first token `10.5`–`34.5 s` versus `0.24`–`4.5 s` warm) and broke only the longest generation; cold latencies must not be quoted as product latency.
- The TUI live journeys (`scripts/run_tui_live_smoke.py`) and the Windows release bundle / installed-release smoke were not re-run on the refactored tree. The `7` Desktop journeys exercise the service routes, not every Studio screen.
- Hashes are SHA-256 of working-tree bytes (Git may normalize line endings on commit); the refactor is uncommitted at this point and the containing commit is pending.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`PROTOCOL.md`](PROTOCOL.md) · [`results.json`](results.json) (3-key envelope, `16` case executions) · [`provenance.json`](provenance.json) (SHA-256 of every refactored file). Raw runs: `output/desktop-live-solid-7cases`, `output/desktop-live-solid-7cases-warm`, `output/gui-live-solid-2cases` (gitignored).
- **Living Docs Updated (`docs/`):** [`../../../DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) (§2 module inventory, §9 frontend inventory, §11 counts and limits) · [`../../../BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md) (§1 layout, §5 `--tui` and TUI live runner, §6 measured counts) · [`../../INDEX.md`](../../INDEX.md).
- **Proposed Rule Updates (NOT APPLIED — Pending Maintainer Review):** None.
- **Containing PR / Commit:** pending (no commit or push has been authorized for this update).

```powershell
python scripts/check.py
python scripts/check.py --studio
python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/<new-dir> --timeout-seconds 360
python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/<new-dir>
python scripts/update_worklog_index.py
python scripts/update_worklog_index.py --check
```
