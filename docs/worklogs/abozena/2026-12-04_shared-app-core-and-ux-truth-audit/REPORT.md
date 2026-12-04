# Shared App Core and UX Truth Audit: `hivo/app_core/` Shared by TUI and Desktop, `979` Python / `315` Vitest / `22` Rust Tests, Live TUI `4/4`, Desktop `7/7` and a `4/4` GUI Run (`23` Screenshots)

## Metadata

- **Date:** 2026-12-04
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** hivo/app_core, hivo/tui, hivo/desktop, apps/studio, docs
- **Branch & Base Commit:** `feat/unified-core-and-ux-polish` (base `55dcfea`, the merge of `main` into the full-component audit branch; all changes uncommitted at test time)
- **Status:** verified
- **Builds On:** [`../2026-12-04_full-component-and-workflow-edge-audit/REPORT.md`](../2026-12-04_full-component-and-workflow-edge-audit/REPORT.md)
- **Next / Open Issue:** Sample `ollama ps` GPU residency in the three live runners so each run records host telemetry, then use it to explain the final GUI run's swarm case (`165.8 s` against `47.2 s` in the previous run) and to separate the first GUI run's Agent-panel overlay failure into a product or spec defect with a retained diff.
- **Rule Proposal:** [APPLIED 2026-12-04] ADD dev_rules/orchestration_rules.md §7 Shared-Core / Cross-Surface Consistency (explicit maintainer instruction)

## TL;DR

The policies the TUI and the Desktop service must apply identically (redaction and streamed `<think>`/credential filtering, loopback-endpoint and credential-scope validation, workspace path fences, session titles and bounded read-only chat history, agent-node normalization) now live once in the standard-library-only `hivo/app_core/`, guarded by a `51`-test parity suite with an AST gate against forked copies, and the UX was made truthful on top of it (auto-titled sessions, multi-turn diff continuity, a swarm dock showing exactly the `7` real agents, 1-click Retry, mid-run clarification answered in the main composer, one OrchCode theme; TUI `/retry` and interactive `ask_user`). Offline: `979` Python tests (`6` skipped), `61` TUI, Vitest `315` in `13` files and `22` Rust tests all pass. Live on local Ollama `qwen2.5-coder:3b`: TUI `4/4`, Desktop `7/7`, and the new `4`-case Chromium GUI spec `4/4` with `23` screenshots on its final run, but across the whole GUI sequence `12` case executions ran with `11` passed and `1` failed (a case-`3` Agent-panel overlay left visible after Escape, with case `4` then not run). Scope: `23` single-trial case executions on one host and one local model, `$0`; GPU residency was not sampled, no `pass^k`, no cloud orchestrator, and the TUI `/retry`, auto-title and `ask_user` paths are verified offline only.

---

## Setup & Environment

- **Code Revision:** `55dcfeac16715c1ca8cb248c08a80ced48451a52` plus the uncommitted working tree (`hivo/app_core/`, `tests/test_app_core_parity.py` and the new Vitest file are untracked; the rest are modifications). Per-file SHA-256 values are in [`provenance.json`](provenance.json).
- **Hardware / Runtime:** Windows 11 Pro x64, Python 3.13.7, Node v22.18.0, Cargo 1.95.0, Ollama 0.40.16, Docker 29.2.1 (Desktop runner image `hivo-offline-rg-audit:6122da6`, GUI runner image `python:3.12-slim`), Playwright Chromium 151.0.7922.34, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`).
- **Model(s) / Provider(s):** Ollama `qwen2.5-coder:3b` (`think=False`), local-only route, no cloud planner or key.
- **Protocol:** [`PROTOCOL.md`](PROTOCOL.md) (written after the runs; see its provenance note).

## Problem & Root Cause

1. **Duplicated policies.** At `HEAD` the TUI and the Desktop service each carried their own copy of the shared policies: `hivo/tui/safety.py` had its own redaction regexes and `StreamRedactor`, `hivo/tui/config.py` its own cloud presets, device-name and private-path rules, `hivo/desktop/runtime_service.py` its own `<think>`-stripping and stream-filter regexes, and `hivo/desktop/model_discovery.py` and `workspace_files.py` their own URL and path rules. Two copies of one security policy can drift; the cause here is the structure (no single owner), not an observed leak, and no drift defect was measured in this dossier.
2. **UX that claimed more than the service reported.** The Studio swarm dock could draw a swarm for a plain chat that reported only the orchestrator placeholder, a worker could be shown as having changed files it only targeted, a new chat kept `New chat` after its first prompt, a read-only follow-up could drop the earlier verified diff, an agent's mid-run question could only be answered in a side card, and a cancelled or failed run had no one-step recovery. The TUI lacked a retry command, session titles and a way to answer an `ask_user` question in a terminal.

## Exact Changes Made

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`hivo/app_core/`](../../../../hivo/app_core/) (`redaction.py`, `endpoints.py`, `paths.py`, `sessions.py`, `telemetry.py`) | No shared package; each surface owned its policy | New standard-library-only package: redaction and `StreamVisibleFilter`, loopback/preset/credential-scope validation, path fences and disjoint-directory check, title and bounded chat-history policies, agent-node normalizers | One implementation per policy; the package imports nothing outside the standard library | [`tests/test_app_core_parity.py`](../../../../tests/test_app_core_parity.py) `51` tests |
| [`hivo/tui/safety.py`](../../../../hivo/tui/safety.py), [`config.py`](../../../../hivo/tui/config.py), [`routes.py`](../../../../hivo/tui/routes.py), [`session_store.py`](../../../../hivo/tui/session_store.py) | Own redaction regexes and `StreamRedactor`, own `_CLOUD_PRESETS`, device-name and private-path rules, own chat-history shaping | Import `hivo.app_core` redaction, endpoints, paths and sessions; keep only terminal escaping, line compaction and TUI-specific wiring | `safety.py` shrank by about `50` lines (`17` added, `67` removed per `git diff --numstat`); no private copy remains | `TuiDelegationTests`, AST gate, `61` TUI tests |
| [`hivo/desktop/protocol.py`](../../../../hivo/desktop/protocol.py), [`model_discovery.py`](../../../../hivo/desktop/model_discovery.py), [`workspace_files.py`](../../../../hivo/desktop/workspace_files.py), [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py) | Own `<think>` and credential regexes, URL/model-list helpers and path checks inside the service | Import `hivo.app_core` for redaction, endpoints, paths, sessions and telemetry; `_VisibleText` is a thin subclass of `StreamVisibleFilter` | One policy owner; the AST gate fails on a forked policy | `DesktopDelegationTests`, `SurfaceDelegationMatrixTests` |
| [`hivo/tui/commands.py`](../../../../hivo/tui/commands.py), [`controller.py`](../../../../hivo/tui/controller.py) `retry_last_turn` | No retry command | `/retry` re-runs the latest turn's saved prompt as a new turn under the current settings | A blocked or interrupted prompt can be re-run after fixing the setup | `test_retry_*` (`2` tests) |
| [`controller.py`](../../../../hivo/tui/controller.py) `_route_kwargs`, [`routes.py`](../../../../hivo/tui/routes.py), [`view.py`](../../../../hivo/tui/view.py) `ask_user` | No way to ask the user mid-run | `user_prompter` attached only to `single_file`/`hybrid` and only when the view can ask; literal, bounded question display; option-number or text answers; an unanswered hybrid question blocks with the exact question | Headless and piped runs never wait | `test_hybrid_agent_question_*`, `test_plain_view_*`, `test_rich_view_*` |
| [`session_store.py`](../../../../hivo/tui/session_store.py) `_first_turn_title` | New sessions kept a generated name | First prompt titles an unnamed session; chosen names are never replaced | Auto-title in interactive and headless runs | `test_first_prompt_titles_*`, `test_headless_runs_title_*` |
| [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py) `submit_turn`, `_chat_pairs`; [`studioStore.ts`](../../../../apps/studio/src/store/studioStore.ts) | New chat stayed `New chat`; a read-only follow-up lacked verified-diff continuity and structured history | Auto-title with a `session.snapshot` broadcast before completion; a read-only follow-up keeps the earlier verified diffs, reports `0` file changes, does not touch the file and gets structured history from the last `6` completed runs | Title visible at once; diff list identical across turns | `test_submit_auto_titles_and_broadcasts_before_completion`, `test_readonly_followup_keeps_verified_diff_and_structured_chat_history`, store-truth Vitest tests |
| [`swarmGraph.ts`](../../../../apps/studio/src/app/projection/swarmGraph.ts), `SwarmInspectorAndOverview.tsx`, [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py) via `telemetry` | Dock could draw a swarm from a chat placeholder; targeted files shown as changed | Draw only reporting agents (`involvesSwarm`); drop the `Local swarm` wrapper once stages report; credit a worker with a file only after it landed; stable stage objectives | Exactly `7` real agents for the `2`-file swarm | [`gui_truth_projection_and_cache.test.tsx`](../../../../apps/studio/src/__tests__/gui_truth_projection_and_cache.test.tsx), `TelemetryTests`, GUI case `3` |
| [`App.tsx`](../../../../apps/studio/src/app/App.tsx), [`ApprovalAndClarificationCards.tsx`](../../../../apps/studio/src/features/activity/ApprovalAndClarificationCards.tsx), [`OrchCodeRunCards.tsx`](../../../../apps/studio/src/app/cards/OrchCodeRunCards.tsx), [`styles.css`](../../../../apps/studio/src/app/styles.css), `appCompatCss.ts` | Side-card-only answers; no recovery button; mixed surface styling | `Retry last request` for `failed`/`failed_provider`/`cancelled`; the composer answers a single pending question; one OrchCode token set across toolbar, drawer, dialogs and cards | Same run continues after a composer answer; retry is a new run with a new client message id | Live GUI case `4`; Vitest |
| [`tests/`](../../../../tests/), [`apps/studio/e2e/live_ollama.spec.ts`](../../../../apps/studio/e2e/live_ollama.spec.ts), [`scripts/run_gui_live_playwright.py`](../../../../scripts/run_gui_live_playwright.py), [`scripts/check.py`](../../../../scripts/check.py) | `3`-case GUI spec; `check.py --orchestration` did not collect app-core tests | New parity suite, extended TUI and Desktop bridge suites, `4`th live case and its runner contract tests; `test_app_core_*.py` joins the `--orchestration` and full scopes | `4`-case spec with `23` screenshots | Offline gate; live GUI |

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Full offline gate | unit / integration / controlled functional / regression | Scripted streams and fake providers; real service, SQLite, HTTP | `python scripts/check.py` | `979` tests, `OK`, `6` skipped; worklog check passed (run before this dossier existed; re-checked below) | gate reported `[OK] All selected Mini Hivo offline checks passed` |
| Interactive TUI offline tests | unit / controlled functional | Scripted routes, fake clients and views; real controller and SQLite store | `python scripts/check.py --tui` | `61` tests `OK` | `0` |
| App-core parity suite | unit / static analysis | Real core and AST of the real surface modules | `python -m unittest tests.test_app_core_parity` | `51` tests `OK` | `0` |
| Studio Vitest | unit | jsdom, scripted store and events | `python scripts/check.py --studio` | `315` passed in `13` files | `0` |
| Tauri host Rust tests | unit | Real Rust code, loopback test server, no webview | `cargo test --manifest-path apps/studio/src-tauri/Cargo.toml` | `22` passed, `0` failed | `0` |
| Live TUI journeys `T1`–`T4` | live E2E | Real `python -m hivo.tui` subprocesses, Ollama; host-owned oracles | `python scripts/run_tui_live_smoke.py --model qwen2.5-coder:3b --output-dir output/tui-live-appcore-verified` (command reconstructed from the runner's documented usage; the executed command line was not retained) | `4/4` verified | recorded `0` per case |
| Live Desktop API journeys | live E2E | Real service, Ollama, Docker, Chromium | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image hivo-offline-rg-audit:6122da6 --output-dir output/desktop-live-appcore-7cases --timeout-seconds 360` (reconstructed; timeout from the recorded meta) | `7/7` passed | recorded `passed` |
| Live Chromium GUI, full spec, final run | live E2E | Real Chromium, `http_server`, Ollama | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-4cases-polished` (reconstructed) | `4/4` passed, `23` screenshots, `0` console and page errors | recorded `passed` |
| Worklog and privacy hygiene | structural | Static | `python scripts/update_worklog_index.py --check` | `INDEX.md` current, no private paths | `0` |

The offline figures (`979`, `61`, `51`, `315`, `22`) were re-run in the documentation turn on this working tree and match the counts supplied for this update. The live runs were executed earlier in the same session; this dossier re-derived every figure from the retained raw result files and re-hashed the source files. **Red-first:** this documentation turn did not re-create the pre-change behavior, so it does not independently demonstrate that each new test fails against the old code; the tests were authored with the implementation and were observed here only to pass. Negative and boundary cases exist inside the suites (invalid ports and URLs, traversal and device-name paths, credentials split at every cut, tampered case-`4` results, a pipe that must not be read, a forked policy that the AST gate must report).

## Experiment Results & Intermediate Defects Caught

- **8-Point Anti-False-Result Truth Check (`dev_rules/benchmarking_rules.md` §4):** not a patch-based benchmark, so checks `1`–`5` (orphan-commit decontamination, `F2P`/`P2P` baselines, patch integrity, phantom-pass parsing, trace cheat-audit) are **not applicable**; their equivalents are the host-owned subprocess, sealed-Docker and Chromium oracles. Check `6` (full denominators) **PASS**: all `23` case executions are reported including the failed one, and the never-run case is stated beside them. Check `7` (host telemetry) **not satisfied**: GPU residency was not sampled, so latencies are not a KPI. Check `8` (compute, then narrate) **PASS**: figures were derived programmatically from the raw files. Verdict: no `INVALID_HARNESS` finding; the one failure is kept as a failure.
- **Human Audit Tier:** None (Automated).
- **Headline Summary:** `22/23` case executions passed (TUI `4/4`, Desktop `7/7`, GUI `11/12`); `1` further GUI case was never run. Of the `3` full GUI runs, `2` passed `4/4` and `1` stopped at case `3`. All single-trial, `N < 30`; no `pass^k`; local-only `$0`, no cache metric.

| Case / Instance | Baseline Oracle | Candidate Oracle | Outcome | Bucket (`1–6`) | Key Metrics | Earliest Failure Turn & Factual Cause |
| :--- | :--- | :--- | :---: | :---: | :--- | :--- |
| TUI `T1` doctor and sessions | n/a | exit `0` for both, `ok=True`, empty workspace | `PASS` | — | `0.96 s` | — |
| TUI `T2` streaming chat | n/a | `8` chunks, no `<think>` leak, SQLite and JSONL persisted | `PASS` | — | `7.1 s`; response `15` chars (language content not asserted) | — |
| TUI `T3` single-file synthesis | n/a | host `cube(3)==27`, `cube(-2)==-8`, `cube(0)==0`; only `math_tool.py` | `PASS` | — | `1.0 s` | — |
| TUI `T4` swarm build and resume | n/a | `13` progress events, valid and invalid CLI checks, `--sessions`/`--session` resume | `PASS` | — | `55.3 s`; `2` completed turns | — |
| Desktop `0A`, `0B` | n/a | `entry_html`, `initial_load`, `expected_text`, `browser_health` | `PASS` ×2 | — | first token `438.9` / `329.3 ms`; `5.6` / `4.8 s` | — |
| Desktop `1` | n/a | web checks + `task_creation`, `reload`, `reopen` | `PASS` | — | `811` deltas, `371.1 ms`, `14.9 s` | — |
| Desktop `2` | protected files hashed | `existing_rows`, `completed_hides_unread`, `all_restores_unread` | `PASS` | — | `189` deltas, `2,380.2 ms`, `8.4 s`, `1` approval | — |
| Desktop `3` | n/a | CLI checks incl. missing/malformed input | `PASS` | — | `251` deltas, `379.7 ms`, `12.7 s` | — |
| Desktop `4` | protected files hashed | `legacy` and `json` outputs exit `0`; protected files unchanged | `PASS` | — | `58` deltas, `5,121.1 ms`, `20.5 s`, `1` approval | — |
| Desktop `5` (`swarm`) | n/a | CLI checks | `PASS` | — | `5,459` deltas, `493.1 ms`, `75.2 s` | — |
| GUI run 1 (`output/gui-live-4cases-it3-c1-v1`) cases `1`, `2` | n/a | hello checks | `PASS` ×2 | — | case 1 first stream `3,962.8 ms` (about `10x` the later runs; not investigated), case 2 `190.9 ms` | — |
| GUI run 1 case `3` | n/a | swarm showcase | `FAIL` | not classified | `9` screenshots; swarm verified in `55.5 s` with `7` agents | `expect(Agent panel).toBeHidden()` timed out after `20 s` with `<aside aria-label="Agent panel" class="agent-panel-overlay">` still visible. Product overlay or spec sequencing was not separated: the spec hash changed before the next run and no diff of that change was retained. Run `-v4` of the previous audit failed on a related Escape/overlay sequence |
| GUI run 1 case `4` | n/a | mid-run clarification, Retry, brownfield | `NOT RUN` | — | — | Run stopped at the case `3` failure |
| GUI case-`4` debug run (`output/gui-live-case4-debug-1`) | n/a | case `4` oracle | `PASS` (`1/1`) | — | `6` screenshots; retry run `verified`; title `New chat` → `Create a tripling helper module that` | — |
| GUI run 2 (`output/gui-live-4cases-it3-c1-v2`) | n/a | all `4` cases | `PASS` (`4/4`) | — | `23` screenshots; case 1 `401.3` / `2,406.9 ms`; case 2 `303.8` / `2,236.8 ms`; case 3 verified in `47.2 s` | — |
| GUI run 3 (`output/gui-live-4cases-polished`, after UI polish) | n/a | all `4` cases | `PASS` (`4/4`) | — | `23` screenshots, `0` console/page errors; case 1 `472.4` / `2,513.5 ms`; case 2 `304.5` / `2,516.3 ms`; case 3 verified in `165.8 s` (`3.5x` run 2, cause not investigated); case 4 composer answer in the main composer, cancel then Retry `verified`, brownfield reject then approve, `triple_mod.py` `modified/verified` | — |

### Failure Triage: Proven Fix Proposals vs. Open Hypotheses
- **Proven Fix Proposals (`PROVEN CAUSE` — directly observed in trace/diff/code):** none from the live runs. The one live failure was not root-caused.
- **Open Hypotheses (`HYPOTHESIS — UNPROVEN` — do not blindly patch):**
  1. The first GUI run's Agent-panel overlay stayed visible after Escape because of the spec's dismissal order rather than a product defect | missing evidence: the spec diff between `120b8ceb…` and `532e810e…` and a run of the old order against the final product | cheapest probe: re-run only case `3`'s Escape sequence with the old spec against the current tree, one variable changed.
  2. The `165.8 s` swarm case in the final run reflects model or host variance (the same model took `47.2 s` and `55.5 s` in the two earlier runs) rather than the UI polish | missing evidence: `ollama ps` residency and per-stage timings for that run | cheapest probe: repeat case `3` with GPU sampling on.

### Intermediate Harness / Environment Defects Caught During Runs
1. GUI run `1` failure above (kept as a failure; case `4` of that run is a never-run, not a pass).
2. The case-`4` debug run was made to iterate on the new case alone; it is included in the GUI executions (`1` extra pass) and carries no spec or runner hash because its run directory has only metrics and a Playwright report.
3. The raw GUI metrics files carry a text-encoding artifact in the Arabic prompt; cases are identified by language and verified output bytes. The runner SHA-256 was identical across all GUI runs (`a2886870…88c8`).
4. The earlier `gui-live-3cases-showcase*` runs belong to the previous dossier and are not counted here.

## Limitations & Known Gaps

- Single-trial samples (`N=4`, `N=7`, `N=12` GUI case executions) on one host and one `3B` local model; no `pass^k`, no repeatability rate, no cloud-orchestrator run, no signed-release claim. The final `4/4` GUI run followed a failed run and a changed spec, so GUI stability is unproven.
- GPU residency (`ollama ps`) was not sampled during any run; latencies (for example Desktop case `4` first token `5,121.1 ms` and the final swarm case `165.8 s`) must not be quoted as product latency. `T2` did not assert language content.
- The live TUI smoke names its sessions and drives the headless CLI, so TUI `/retry`, auto-titles and interactive `ask_user` were **not** exercised live; they are covered by offline tests only. The Windows release bundle was not rebuilt or re-smoked, and the default Playwright E2E and `python scripts/check.py --studio` (including `tsc`) were not re-run; Vitest and `cargo test` were run directly.
- The executed live command lines were not retained by the earlier session; the commands in the Verification table are reconstructed from the runners' documented usage and the recorded run metadata.
- The unified theme is evidenced by screenshots of the live runs only; there is no visual-regression suite, and the screenshots were not pixel-compared.
- `apps/studio/src-tauri/permissions/autogenerated/*.toml` appear as working-tree modifications (LF to CRLF warnings); they are not part of this update's claims.
- Hashes are SHA-256 of working-tree bytes taken after the runs; the changes are uncommitted and the containing commit is pending. Product files may have changed between the early GUI runs and the final one, so only the final GUI run, the TUI run and the Desktop run are expected to match the recorded hashes.
- A pre-existing example line in `docs/TERMINAL_SESSIONS.md` (a retired v1 document) shows a sample Windows drive path for a retired v1 command; it is outside this update, was not touched, and is not a personal path.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`PROTOCOL.md`](PROTOCOL.md) · [`results.json`](results.json) (3-key envelope, `23` case executions plus the never-run case) · [`provenance.json`](provenance.json) (SHA-256 of the audited files and raw results). Raw runs (gitignored): `output/tui-live-appcore-verified`, `output/desktop-live-appcore-7cases`, `output/gui-live-4cases-it3-c1-v1`, `output/gui-live-case4-debug-1`, `output/gui-live-4cases-it3-c1-v2` and `output/gui-live-4cases-polished`.
- **Living Docs Updated (`docs/`):** [`../../../APP_CORE_ARCHITECTURE.md`](../../../APP_CORE_ARCHITECTURE.md) (new) · [`../../../TUI_ARCHITECTURE.md`](../../../TUI_ARCHITECTURE.md) · [`../../../DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) · [`../../../BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md) · [`../../../PROJECT_STATUS.md`](../../../PROJECT_STATUS.md) · [`../../INDEX.md`](../../INDEX.md) · the root `README.md`.
- **Rule Update (APPLIED separately on explicit maintainer instruction):** `ADD` `dev_rules/orchestration_rules.md §7 Shared-Core / Cross-Surface Consistency`, evidenced by [`APP_CORE_ARCHITECTURE.md`](../../../APP_CORE_ARCHITECTURE.md) and the parity suite [`tests/test_app_core_parity.py`](../../../../tests/test_app_core_parity.py). This dossier and its branch changes did not edit `dev_rules/`, `AGENTS.md` or `CLAUDE.md`; the maintainer-authorized rule commit is made separately, in a clean two-commit sequence, per `dev_rules/how_to_make_rules.md §6.2`. The exact rule wording lives in that commit, not here.
- **Containing PR / Commit:** pending (no commit or push has been authorized for this update).

```powershell
python scripts/check.py
python scripts/check.py --tui
python -m unittest tests.test_app_core_parity
npx vitest run                                                       # in apps/studio
cargo test --manifest-path apps/studio/src-tauri/Cargo.toml
python scripts/run_tui_live_smoke.py --model qwen2.5-coder:3b --output-dir output/<new-dir>
python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/<new-dir> --timeout-seconds 360
python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/<new-dir>
python scripts/update_worklog_index.py
python scripts/update_worklog_index.py --check
```
