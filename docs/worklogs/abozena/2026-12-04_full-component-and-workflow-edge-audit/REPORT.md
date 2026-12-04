# Full-Component and Workflow Edge-Case Audit: TUI Chat Memory and Cancellation, Desktop/Rust Hardening, `277` Vitest, Live TUI `4/4` + `2/2`, Desktop `7/7` and a `3/3` GUI Showcase after Five Caught Defects

## Metadata

- **Date:** 2026-12-04
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** hivo/tui, hivo/desktop, apps/studio, docs
- **Branch & Base Commit:** `test/full-component-and-edgecase-audit` (base `7f4e305`, the converged `feat/orchcode-ui-port` merge of `main`; audit changes uncommitted at test time)
- **Status:** verified
- **Builds On:** [`../2026-12-03_solid-refactor-and-branch-convergence/REPORT.md`](../2026-12-03_solid-refactor-and-branch-convergence/REPORT.md)
- **Next / Open Issue:** Sample `ollama ps` GPU residency inside `scripts/run_desktop_live_smoke.py`, `scripts/run_tui_live_smoke.py` and `scripts/run_gui_live_playwright.py` so every run records `host_telemetry_valid`; none of the runs in this dossier recorded it.
- **Rule Proposal:** None

## TL;DR

A component-by-component and workflow-edge audit of the interactive TUI, the Desktop service, the Tauri host and the OrchCode Studio UI found and fixed defects that the earlier journey-level runs missed, then re-verified the result live on local Ollama `qwen2.5-coder:3b`. The offline evidence is `897` Python tests on `feat/studio-gui` (`582` on `main`), `37` TUI tests, `277` Vitest tests in `12` files (including the new `56`-test `all_components_matrix.test.tsx` and `11`-test `workflow_edge_cases.test.tsx`) and `22` Rust tests; live, the TUI journeys ended `4/4` plus a `2/2` multi-turn chat-memory check, the Desktop API journeys `7/7`, and the Chromium GUI showcase `3/3` (`11` component screenshots) only on its sixth run, after five failed runs that caught `2` real product defects (`SettingsAndMemoryModal` read `entry.kind` instead of `entry.source_type`; `IntakeRouter` left the colon on the typed parameter `a: int`) and `3` spec defects. Scope: `31` single-trial case executions (`26` passed) on one host and one local model, `$0`; GPU residency was not sampled, no `pass^k`, no cloud orchestrator.

---

## Setup & Environment

- **Code Revision:** `7f4e3057fb56cd20d44be5688496b5e85eebe1c8` plus the uncommitted audit working tree; per-file SHA-256 values are in [`provenance.json`](provenance.json).
- **Hardware / Runtime:** Windows 11 Pro x64, Python 3.13.7, Node v22.18.0, Cargo 1.95.0, Ollama 0.40.16, Docker 29.2.1 (`hivo-offline-rg-audit:6122da6`), Playwright Chromium 151.0.7922.34, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`).
- **Model(s) / Provider(s):** Ollama `qwen2.5-coder:3b` (`think=False`), local-only route, no cloud planner or key.
- **Protocol:** [`PROTOCOL.md`](PROTOCOL.md) (written after the runs; see its provenance note).

## Problem & Root Cause

The earlier dossiers verified one happy path per screen and per route. That left three classes of gap, each now evidenced:

1. **TUI.** `chat` turns were stateless (each prompt was sent alone), `cancel_event` was honored only by `chat_stream`, and `--doctor` reported `ok` for a `hybrid` or `single_file` configuration that could not run. Control characters in `/model` and `/rename` arguments and a locked SQLite database were also unhandled (`hivo/tui/commands.py`, `session_store.py`).
2. **Desktop service and Tauri host.** Routing missed polite Arabic/English openers with a scoping clause, the Arabic teh marbuta, edit compounds and an attached conjunction before an ASCII file name; a deletion request was waived under `autopilot`; scratch-directory cleanup could mask a verifier result on a read-only file; and the host's open-target allow-list missed `py`/`pyw`/`sh`, NTFS alternate data streams and `.app` bundles.
3. **Studio UI.** Component-level state races existed where only the happy path had been exercised (stale preview or model-discovery responses after a switch, a stream handle reported before it was returned, a draft surviving a terminal run status, a Markdown table/fence parser that mis-split valid input, duplicated Escape handling).

The audit exposed the Studio and routing defects with the new component and state-machine suites and with a deeper live GUI showcase; two of them (the `SettingsAndMemoryModal` field and the `a: int` colon) were first observed only by the live showcase runs `-v2` and `-v3`, as detailed under Experiment Results.

## Exact Changes Made

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`hivo/tui/controller.py`](../../../../hivo/tui/controller.py) `_chat_history`, `_execute_prompt`, `_unquote` | Each `chat` turn sent only the new prompt | Passes up to the last `6` completed `chat` turns (looked up within the last `12`) as `prior_messages`, each message capped at `1,500` characters and the total at `6,000`, keeping newest complete pairs; never passed for `single_file`, `hybrid` or `swarm`, so mutation routes get no history | Turn 2 of a live session recalled turn 1's code word | `37` TUI tests; live multi-turn check `2/2` |
| [`hivo/tui/routes.py`](../../../../hivo/tui/routes.py) `_Run`, `ChatRoute`, `Route.run` | `cancel_event` reached only `chat_stream`; no history input | `prior_messages` is used only in `chat`; engine events raise one `KeyboardInterrupt` once `cancel_event` is set, so `single_file`, `hybrid` and `swarm` stop cooperatively at their next event | Cancellation propagates into all four routes without repeated interrupts aborting engine cleanup | `37` TUI tests |
| [`hivo/tui/doctor.py`](../../../../hivo/tui/doctor.py) `DoctorReport.mode_configured` | `ok` ignored the selected mode | `hybrid` needs `--cloud-provider` or `--local-orchestrator`; `single_file` needs `--target-file`; otherwise `ok=False` with a message | Live `--doctor` on `hybrid` without an orchestrator reported `ok=false`, `mode_configured=false` | `37` TUI tests; live doctor sample |
| [`hivo/tui/commands.py`](../../../../hivo/tui/commands.py), [`config.py`](../../../../hivo/tui/config.py), [`session_store.py`](../../../../hivo/tui/session_store.py) | Control characters and quote-only model tags accepted; locked DB raised at once; turn lock could leak if finishing failed | Argument whitespace preserved for `/model` and `/rename` validation; control characters and quote-only tags rejected; SQLite `timeout=5.0` and `busy_timeout=5000`; `finish_turn` always releases its lock | Invalid input rejected, state intact | `37` TUI tests |
| [`hivo/desktop/intake_router.py`](../../../../hivo/desktop/intake_router.py) | Polite/scoping prefixes, teh marbuta, edit compounds and attached conjunctions misrouted; `a: int` left the token `a:`; `delete` waived under `autopilot` | Shared verb tables, `_action_command` strips polite openers and a scoping clause ahead of an action verb, teh marbuta folded to heh, `_EDIT_COMPOUND`, `_bare_token` strips `.` and `:` and an attached `و`/`ف`/`ب`; an explicit deletion keeps its confirmation under every approval policy | `swarm` prompt with `a: int` routes and verifies | Offline bridge tests; live Desktop `7/7`; showcase `-v6` |
| [`hivo/desktop/http_server.py`](../../../../hivo/desktop/http_server.py), [`model_discovery.py`](../../../../hivo/desktop/model_discovery.py), [`process_supervisor.py`](../../../../hivo/desktop/process_supervisor.py), [`python_verifier.py`](../../../../hivo/desktop/python_verifier.py), [`web_verifier.py`](../../../../hivo/desktop/web_verifier.py), [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py) | A vanished client printed a traceback; `http://localhost:<port>` saved as-is; read-only scratch files could break cleanup; a browser teardown error could replace the verifier outcome | Client disconnects (`ConnectionError`, `TimeoutError`) are silent; `localhost` worker URL saved as `127.0.0.1`; scratch/handshake removal clears read-only bits and tolerates a transient lock; browser close errors cannot replace the outcome and the workspace server is torn down after the browser | Verifier outcomes and service responses preserved | Offline bridge tests; live Desktop `7/7` |
| [`apps/studio/src-tauri/src/lib.rs`](../../../../apps/studio/src-tauri/src/lib.rs), [`vault.rs`](../../../../apps/studio/src-tauri/src/vault.rs) | `open_external_safe` allowed `py`/`pyw`/`sh`, NTFS alternate data streams and `.app` bundles; one rejected provider key aborted `push_all`; keys synced after the connection was published | Those targets are refused; `push_all` continues past a rejected provider and reports only provider names (never keys); keys are synced before the connection is published | `22` cargo tests (new: script/bundle/stream refusals, `push_all_continues_past_a_rejected_provider`) | `cargo test` `22/22` |
| [`apps/studio/src/app/SwarmDock.tsx`](../../../../apps/studio/src/app/SwarmDock.tsx), [`swarm/swarmLayout.ts`](../../../../apps/studio/src/app/swarm/swarmLayout.ts), [`swarm/SwarmMapCanvas.tsx`](../../../../apps/studio/src/app/swarm/SwarmMapCanvas.tsx), [`swarm/SwarmInspectorAndOverview.tsx`](../../../../apps/studio/src/app/swarm/SwarmInspectorAndOverview.tsx), [`projection/swarmGraph.ts`](../../../../apps/studio/src/app/projection/swarmGraph.ts) | Dock stayed open with no swarm; stale fit timers and double control clicks; selection stale across sessions; keyboard handler read stale state; parent/depth repair split across two places | Dock closes when the swarm disappears; one in-flight control; fit timer cleared; selection and collapse reset per session; Escape handled before the input guard; cycle repair and depth inference run once over the full node set; the filter is applied once (`skipFilter` on the map layout) | Orchestrator, decomposer, workers and verifier render in overview, inspector and radial map | Vitest `277`; showcase `-v6` case 3 |
| [`OrchCodeMarkdown.tsx`](../../../../apps/studio/src/app/cards/OrchCodeMarkdown.tsx), [`studioStore.ts`](../../../../apps/studio/src/store/studioStore.ts), [`App.tsx`](../../../../apps/studio/src/app/App.tsx), [`OrchCodeOverlays.tsx`](../../../../apps/studio/src/app/overlays/OrchCodeOverlays.tsx), [`SettingsAndMemoryModal.tsx`](../../../../apps/studio/src/features/settings/SettingsAndMemoryModal.tsx), [`FileAndDiffDrawer.tsx`](../../../../apps/studio/src/features/files/FileAndDiffDrawer.tsx), [`SlashPalette.tsx`](../../../../apps/studio/src/features/chat/SlashPalette.tsx), [`session.ts`](../../../../apps/studio/src/app/projection/session.ts), [`orchcodeUiHelpers.ts`](../../../../apps/studio/src/app/helpers/orchcodeUiHelpers.ts) | Markdown tables/fences mis-parsed (escaped `\|`, ragged rows, fence length); drafts survived a terminal run; stream handle raced the client's synchronous status; stale preview and model-list responses applied after a switch; memory badge read `entry.kind`; palette search was not Arabic-normalized; Escape had no overlay focus handling | Spec-conformant table/fence parsing; terminal run statuses clear the draft; stream handle held in a per-connection record; request-sequence guards for preview and model discovery; the badge reads `entry.source_type`; Arabic search normalization; `useOverlayDismiss` focus and Escape; an in-flight guard for approvals/clarifications; recent-turn idempotency map and force-scroll on a new turn | Component and race scenarios pass; the badge renders `user_decision` | `all_components_matrix.test.tsx` `56`, `workflow_edge_cases.test.tsx` `11`; showcase `-v6` |
| [`tests/test_tui_unit_and_routes.py`](../../../../tests/test_tui_unit_and_routes.py), [`tests/test_desktop_orchcode_bridge.py`](../../../../tests/test_desktop_orchcode_bridge.py), [`apps/studio/src/__tests__/`](../../../../apps/studio/src/__tests__/all_components_matrix.test.tsx), [`apps/studio/e2e/live_ollama.spec.ts`](../../../../apps/studio/e2e/live_ollama.spec.ts), [`scripts/run_gui_live_playwright.py`](../../../../scripts/run_gui_live_playwright.py) | Journey-level coverage; the live GUI spec covered `2` cases | New offline negative/boundary cases (chat-history caps and isolation, cancellation rollback per route, route-specific doctor failures, control-character and quote-only rejection, Arabic/polite/scoped routing prefixes, a `def add(a: int, b: int)` swarm prompt, verifier/supervisor cleanup, client-disconnect handling); new Vitest suites; the live spec gained `case3_full_orchcode_component_and_swarm_showcase` | `37` TUI tests; `277` Vitest tests in `12` files; `3` live GUI cases | Offline gate; Vitest; live GUI |

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Interactive TUI offline tests | unit / controlled functional | Scripted routes and fake clients; real controller, SQLite store, redaction | `python scripts/check.py --tui` | `37` tests OK | `0` |
| Full offline gate | unit / integration / controlled functional / regression | Scripted streams and fake providers; real service, SQLite, HTTP | `python scripts/check.py` | `897` tests on `feat/studio-gui` and `582` on `main`, `0` failures (`6` skips on `feat/studio-gui`); worklog check included. See Limitations for the count reproduced during documentation | `0` |
| Studio Vitest | unit | jsdom, scripted store and events | `npx vitest run` (in `apps/studio`) | `277` passed in `12` files, including `all_components_matrix.test.tsx` (`56`) and `workflow_edge_cases.test.tsx` (`11`) | `0` |
| Tauri host Rust tests | unit | Real Rust code, loopback test server, no webview | `cargo test --manifest-path apps/studio/src-tauri/Cargo.toml` | `22` passed, `0` failed | `0` |
| Live TUI journeys `T1`–`T4` | live E2E | Real `python -m hivo.tui` subprocesses, Ollama; host-owned oracles | `python scripts/run_tui_live_smoke.py --model qwen2.5-coder:3b --output-dir output/tui-live-edgecase-audit` | `4/4` verified | recorded `0` |
| Live TUI multi-turn chat memory | live E2E | Real CLI, Ollama; two headless chat turns in one session | Two headless `python -m hivo.tui` `chat` turns on a shared session; the exact command lines were not retained, only the reports `output/tui-live-multiturn-check/r1.json` and `r2.json` | `2/2` completed; turn 2 returned the turn-1 code word in the same session | `0` |
| Live Desktop API journeys | live E2E | Real service, Ollama, Docker, Chromium | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image hivo-offline-rg-audit:6122da6 --output-dir output/desktop-live-7cases-edgeaudit --timeout-seconds 360` | `7/7` passed | recorded `passed` |
| Live Chromium GUI showcase (final run) | live E2E | Real Chromium, `http_server`, Ollama | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-3cases-showcase-v6` | `3/3` passed, `11` case-3 screenshots, `0` console and page errors | recorded `passed` |
| Worklog and privacy hygiene | structural | Static | `python scripts/update_worklog_index.py --check` | `INDEX.md` current, no private paths | `0` |

The TUI, Vitest and Rust counts were re-run in the documentation turn on this working tree and match the audit session's figures. The live runs were executed by the audit session; this dossier re-derived every `results.json` figure from the retained raw result files and re-hashed the source files. The multi-turn raw reports do not retain the turn-1 prompt text; the code-word recall is read from turn 2's retained response.

## Experiment Results & Intermediate Defects Caught

- **8-Point Anti-False-Result Truth Check (`dev_rules/benchmarking_rules.md` §4):** not a patch-based benchmark, so checks `1`–`5` (orphan-commit decontamination, `F2P`/`P2P` baselines, patch integrity, phantom-pass parsing, trace cheat-audit) are **not applicable**; their equivalents are the host-owned subprocess, sealed-Docker and Chromium oracles. Check `6` (full denominators) **PASS**: all `31` case executions, including the `5` failed showcase runs, are reported. Check `7` (host telemetry) **not satisfied**: GPU residency was not sampled, so latencies are not a KPI. Check `8` (compute, then narrate) **PASS**: figures were derived programmatically from the raw files. Verdict: no `INVALID_HARNESS`; the harness defects found were fixed in the spec and each affected run was kept as a failure.
- **Human Audit Tier:** None (Automated).
- **Headline Summary:** `26/31` case executions passed. TUI `4/4`; multi-turn `2/2`; Desktop `7/7`; GUI showcase `13/18` over six runs (runs `-v1` to `-v5` each `2/3`, run `-v6` `3/3`). All single-trial, `N < 30`; no `pass^k`; local-only `$0`, no cache metric.

| Case / Instance | Baseline Oracle | Candidate Oracle | Outcome | Bucket (`1–6`) | Key Metrics | Earliest Failure Turn & Factual Cause |
| :--- | :--- | :--- | :---: | :---: | :--- | :--- |
| TUI `T1` doctor and sessions | n/a | exit `0` for both, `ok=True`, empty workspace | `PASS` | — | `0.76 s` | — |
| TUI `T2` streaming chat | n/a | `8` chunks, no `<think>` leak, SQLite and JSONL persisted | `PASS` | — | `0.72 s`; response `15` chars (language content not asserted) | — |
| TUI `T3` single-file synthesis | n/a | host `cube(3)==27`, `cube(-2)==-8`, `cube(0)==0`; only `math_tool.py` | `PASS` | — | `0.70 s` | — |
| TUI `T4` swarm build and resume | n/a | `22` progress events, valid and invalid CLI checks, `--sessions` and `--session` resume | `PASS` | — | `65.8 s`; `2` completed turns | — |
| TUI multi-turn `r1`, `r2` | n/a | same session; turn 2 contains the turn-1 code word | `PASS` ×2 | — | `r1` `0.38 s`, `r2` `0.26 s` | — |
| Desktop `0A`, `0B` | n/a | `entry_html`, `initial_load`, `expected_text`, `browser_health` | `PASS` ×2 | — | first token `297.8` / `312.5 ms`; `4.6 s` each | — |
| Desktop `1` | n/a | web checks + `task_creation`, `reload`, `reopen` | `PASS` | — | `811` deltas, `393.4 ms`, `13.6 s` | — |
| Desktop `2` | protected files hashed | `existing_rows`, `completed_hides_unread`, `all_restores_unread` | `PASS` | — | `189` deltas, `1,578.8 ms`, `6.6 s`, `1` approval | — |
| Desktop `3` | n/a | CLI exits `0`, `0`, `1` | `PASS` | — | `251` deltas, `411.1 ms`, `10.5 s` | — |
| Desktop `4` | protected files hashed | `legacy` and `json` outputs exit `0`; protected files unchanged | `PASS` | — | `58` deltas, `4,474.3 ms`, `13.7 s`, `1` approval | — |
| Desktop `5` (`swarm`) | n/a | CLI exits `0`, `0`, `2`, `2` | `PASS` | — | `3,710` deltas, `489.6 ms`, `56.4 s` | — |
| GUI `-v1` (`output/gui-live-3cases-showcase`) | n/a | cases `1`, `2` `PASS`; case `3` `FAIL` | `FAIL` (`2/3`) | — (harness) | case 3 reached `3` screenshots | Project-memory step: the rule text matched both the entry title and body, a Playwright strict-mode violation (`2` elements); spec locator defect |
| GUI `-v2` | n/a | cases `1`, `2` `PASS`; case `3` `FAIL` | `FAIL` (`2/3`) | — (product UI) | `3` screenshots | **Product bug:** `SettingsAndMemoryModal.tsx` tested `entry.kind === "user_decision"` but the service reports `entry.source_type === "user_decision"`, so the `user_decision` badge never rendered (`element(s) not found`, `20 s`). Fixed to accept `source_type`. The spec hash was unchanged between `-v2` and `-v3`, so `-v3` ran against the product fix |
| GUI `-v3` | n/a | cases `1`, `2` `PASS`; case `3` `FAIL` | `FAIL` (`2/3`) | `2` | `6` screenshots (memory, explorer and terminal steps passed) | **Product bug:** the `2`-file `swarm` run ended `failed`, not `verified`. In `IntakeRouter` the prompt token for `a: int` kept its colon (`a:`) so it was not recognised as a bare name; `_bare_token` now strips `.` and `:` before the file-name match. The diagnosis rests on the diff and the post-fix result; the failed run's service trace was not retained |
| GUI `-v4` | n/a | cases `1`, `2` `PASS`; case `3` `FAIL` | `FAIL` (`2/3`) | — (harness) | swarm verified in `48.3 s`; `9` screenshots | Swarm dock still `visible` after one Escape; the spec now dismisses the Agent panel overlay with its own Escape first, then the dock (spec sequencing; whether the overlay or the spec ordering was at fault was not separated by a retained diff) |
| GUI `-v5` | n/a | cases `1`, `2` `PASS`; case `3` `FAIL` | `FAIL` (`2/3`) | — (harness) | swarm verified in `48.4 s`; `9` screenshots | `getByText('calc_core.py')` resolved first to the hidden `plan-edit-target-files` textarea; the spec now asserts on the `task-target-file` test id |
| GUI `-v6` | n/a | all `3` cases | `PASS` (`3/3`) | — | case 1 first stream `381.5 ms`, verified `2,418 ms`; case 2 `332.4 ms`, `2,404.9 ms`; case 3 `244.5 ms`, verified `51,759 ms`, `11` screenshots, `0` console/page errors; swarm artifacts `calc_core.py` (`1,070` bytes) and `cli.py` (`651` bytes) | — |

### Failure Triage: Proven Fix Proposals vs. Open Hypotheses
- **Proven Fix Proposals (`PROVEN CAUSE` — directly observed in trace/diff/code):**
  1. `SettingsAndMemoryModal.tsx` memory badge: raw `-v2` error (`user_decision` not found in `.smm-memory`), the one-line `source_type` fix in the working-tree diff, and an unchanged spec hash between `-v2` (fail) and `-v3` (memory step passed). Covered by the new component matrix (project-memory scope/add/delete test).
  2. `IntakeRouter._bare_token` (`hivo/desktop/intake_router.py`): the `a: int` prompt failed in `-v3` and verified in `-v6` with the `rstrip(".:")` change in the diff; the added `_DRIVE_ONLY` and `_ATTACHED_ASCII_FILE` handling is in the same diff. Offline regression: the `def add(a: int, b: int)` swarm-prompt case in `tests/test_desktop_orchcode_bridge.py`.
- **Open Hypotheses (`HYPOTHESIS — UNPROVEN` — do not blindly patch):**
  1. The `-v4` dock-visibility failure may have been the overlay's Escape interplay rather than only the spec's step order | missing evidence: the `-v4` and `-v6` spec diff and a run with the old order against the final product | cheapest probe: re-run only that Escape sequence with the `-v4` order against the current tree, one variable changed.

### Intermediate Harness / Environment Defects Caught During Runs
1. `-v1` and `-v5`: Playwright locator defects (strict-mode on duplicated text; first match on a hidden textarea). Fixed in `apps/studio/e2e/live_ollama.spec.ts`; both runs kept as failures.
2. `-v4`: dock/overlay Escape sequencing in the spec; kept as a failure.
3. Every showcase re-run used a new output directory and re-ran all `3` cases; the runner SHA-256 was identical across all six runs (`cb400403…33a3`) while the spec hash changed in `-v2`, `-v4`, `-v5` and `-v6` (see `results.json`, `meta.runs`).
4. The raw GUI metrics files carry a text-encoding artifact in the Arabic prompt; cases are identified by language and by verified output bytes.
5. The `tui-live-smoke-v1` run from `2026-12-03` (at an earlier commit) is a historical baseline only and is not counted here.

## Limitations & Known Gaps

- Single-trial samples (`N=4`, `N=2`, `N=7`, `N=18` showcase executions) on one host and one `3B` local model; no `pass^k`, no repeatability rate, no cloud-orchestrator run, no signed-release claim. The GUI showcase passed only on its sixth run, so showcase stability is unproven.
- GPU residency (`ollama ps`) was not sampled during any of these runs; latencies (for example Desktop case `4` first token `4,474.3 ms`) must not be quoted as product latency. `T2` did not assert language content (`response_chars` `15`, no English/Arabic marker).
- The `-v3` root cause is read from the diff and the post-fix result; the failed run's service trace was not retained. The `-v4` cause is an open hypothesis (above).
- Offline counts: the TUI (`37`), Vitest (`277` in `12` files, `56` + `11` in the new suites) and Rust (`22`) counts were re-run in the documentation turn. A full `python scripts/check.py` run in the same turn reported `897` tests with `6` skips (`OK`), one fewer than the `897` the audit session reported for `feat/studio-gui`; the difference is unexplained and is recorded here rather than reconciled. The `582` count on `main` was not re-run (the `main` branch was not checked out).
- Interactive `RichTuiView` input handling and the Windows release bundle were not re-run live; the TUI multi-turn check ran headless.
- Hashes are SHA-256 of working-tree bytes taken after the runs; the audit changes are uncommitted and the containing commit is pending.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`PROTOCOL.md`](PROTOCOL.md) · [`results.json`](results.json) (3-key envelope, `31` case executions) · [`provenance.json`](provenance.json) (SHA-256 of the audited files). Raw runs (gitignored): `output/tui-live-edgecase-audit`, `output/tui-live-multiturn-check`, `output/desktop-live-7cases-edgeaudit`, `output/gui-live-3cases-showcase` and `-v2` to `-v6`.
- **Living Docs Updated (`docs/`):** [`../../../TUI_ARCHITECTURE.md`](../../../TUI_ARCHITECTURE.md) · [`../../../DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) · [`../../../BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md) · [`../../../PROJECT_STATUS.md`](../../../PROJECT_STATUS.md) · [`../../INDEX.md`](../../INDEX.md).
- **Proposed Rule Updates (NOT APPLIED — Pending Maintainer Review):** None.
- **Containing PR / Commit:** pending (no commit or push has been authorized for this update).

```powershell
python scripts/check.py
python scripts/check.py --tui
python scripts/check.py --studio
python scripts/run_tui_live_smoke.py --model qwen2.5-coder:3b --output-dir output/<new-dir>
python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/<new-dir> --timeout-seconds 360
python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/<new-dir>
python scripts/update_worklog_index.py
python scripts/update_worklog_index.py --check
```
