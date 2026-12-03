# First-Party `OrchCode_Studio` (`Hivo Studio`) UI Port into `apps/studio/`: `823` Offline Tests, `210` Vitest Tests, `21` Rust Tests and `2/2` Live Chromium GUI Journeys (with `6` Review Fixes)

## Metadata

- **Date:** 2026-12-03
- **Author:** abozena
- **Type:** change
- **Subsystem:** apps/studio, hivo/desktop, hivo/hybrid, docs
- **Branch & Base Commit:** `feat/orchcode-ui-port` (base `fb08e01` on `feat/studio-gui`; working tree uncommitted at test time)
- **Status:** verified
- **Builds On:** [`../2026-12-03_studio-gui-branch-and-live-verification/REPORT.md`](../2026-12-03_studio-gui-branch-and-live-verification/REPORT.md)
- **Next / Open Issue:** Re-run the `7` live Desktop API journeys (`scripts/run_desktop_live_smoke.py`) on this tree, and point the installed-release smoke at the rebuilt `output/windows-release-orchcode` bundle (the test only reads `output/windows-release`).
- **Rule Proposal:** None

## TL;DR

Ported the repository owner's first-party `OrchCode_Studio` desktop UI (`Hivo Studio`) directly into `apps/studio/` instead of keeping a reimplemented lookalike, and wired it to Mini Hivo v2's unchanged single-authority Python service (SQLite WAL AppData, workspace write leases, independent verification). The service gained read-only `git-status`, `git-diff`, `command` (allow-listed check runner), `POST /api/settings/models` and static `/hivo-icon.png` endpoints, and `run_local_swarm(..., event_callback=...)` now reports live 5-layer swarm node telemetry. A review pass then fixed six defects in the port (protected Git paths, cloud model discovery, run-scoped agents, HTML preview eligibility, terminal-status event mapping, and the workspace example/model picker; see "Review Fixes"). On the final post-review-fix tree the offline gate ran `823` tests (`0` failures, `0` errors, `6` skips), Vitest passed `210` tests in `10` files, `cargo test` passed `21`, the default Playwright E2E passed `1` (`2` live specs skipped by design), and `2/2` live Chromium GUI journeys passed against local Ollama `qwen2.5-coder:3b` (first visible text `4,233.8 ms` / `183.6 ms`, verified `6,267.7 ms` / `2,343.8 ms`, `0` console and page errors). The Windows bundle was rebuilt from this tree (`164` manifest artifacts, `0` digest mismatches). Scope: `N=2`, one trial per case, local-only (`$0`); the `7` live Desktop API journeys were not re-run on this tree.

---

## Problem & Root Cause

The `feat/studio-gui` Studio at `fb08e01` was a Mini Hivo-specific React client whose design only drew on the owner's `OrchCode_Studio` product (the earlier [`THIRD_PARTY_NOTICES.md`](../../../../THIRD_PARTY_NOTICES.md) text said it did "not redistribute OrchCode source or assets"). The copyright holder wanted the authentic first-party UI, not a lookalike, as the Studio. The authentic UI expects capabilities the Mini Hivo service did not expose: source-control status and diff, a terminal-style check runner, model discovery, a brand icon served by the loopback server, and nested live swarm nodes. It also carries its own view-model vocabulary (`@hivo/protocol` types) that differs from the service wire protocol.

The constraint was to port the UI without creating a second authority: the Python service must remain the only writer of AppData SQLite (WAL) and of workspaces, approvals must stay bound to plan and workspace-state hashes, and completion text must never promote a run. Proven earliest gaps (by reading the base routes in [`hivo/desktop/http_server.py`](../../../../hivo/desktop/http_server.py)): no `git-status`, `git-diff`, `command` or `settings/models` route existed, root assets other than `favicon*` were refused, and `run_local_swarm` had no observer, so the swarm was one opaque `Local swarm` agent until it finished.

## Exact Changes Made

Tracked-file diff against `fb08e01`: `15` files, `5,713` insertions, `565` deletions (excluding the new untracked files below). Class labels are in Verification & Checks.

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`apps/studio/src/app/App.tsx`](../../../../apps/studio/src/app/App.tsx), [`app/styles.css`](../../../../apps/studio/src/app/styles.css), [`src/main.tsx`](../../../../apps/studio/src/main.tsx), [`index.html`](../../../../apps/studio/index.html) | Mini Hivo-specific shell and styles | Replaced with the first-party `Hivo Studio` shell and theme; `App.tsx` still composes the retained `features/*` components (slash palette, plan/trace views, approval cards, file/diff drawer, settings) | Ported UI renders and drives real runs | Vitest `orchcode_ui_integration`, `button_slash_parity`, `components_integration`; live GUI journeys |
| [`app/SwarmDock.tsx`](../../../../apps/studio/src/app/SwarmDock.tsx) | Absent | Added the swarm dock: overview, node graph, read-only worker inspection, pause/resume via the service `control` route | Live nested swarm nodes visible; pause rejection keeps the run active | Vitest `orchcode_ui_integration` (`Swarm dock modal`) |
| [`app/reasoningTimeline.ts`](../../../../apps/studio/src/app/reasoningTimeline.ts), [`app/activityStream.ts`](../../../../apps/studio/src/app/activityStream.ts), [`app/orchcodeProjection.ts`](../../../../apps/studio/src/app/orchcodeProjection.ts) | Absent | Added pure projections from `StudioState` and server events to the OrchCode session shape, reasoning timeline and activity stream | The UI reads recorded service state and decides no outcomes | Vitest `adapter_orchcode_projection`, `orchcode_ui_integration` |
| [`src/protocol/orchcode/`](../../../../apps/studio/src/protocol/orchcode/index.ts) (`13` files), [`src/types/tauri.ts`](../../../../apps/studio/src/types/tauri.ts) | Absent | Added the type-only `@hivo/protocol` vocabulary of the ported UI (aliased in [`vite.config.ts`](../../../../apps/studio/vite.config.ts), [`vitest.config.ts`](../../../../apps/studio/vitest.config.ts), [`tsconfig.json`](../../../../apps/studio/tsconfig.json)) | Second vocabulary for the view only; `protocol/types.ts` stays the sole wire contract | `tsc --noEmit` (inside `check.py --studio`) |
| [`src/lib/agentRuntime.ts`](../../../../apps/studio/src/lib/agentRuntime.ts), [`lib/terminalOrchestrator.ts`](../../../../apps/studio/src/lib/terminalOrchestrator.ts), [`lib/tauri.ts`](../../../../apps/studio/src/lib/tauri.ts) | Absent | Added adapters mapping the ported UI's runtime/terminal/Tauri calls onto `HivoApiClient`; approve/reject goes through `resolveApproval`; per-agent messaging reports unsupported | No second authority: the service applies or discards every change | Vitest `adapter_runtime`, `orchcode_ui_integration` |
| [`src/api/client.ts`](../../../../apps/studio/src/api/client.ts), [`api/tauriBridge.ts`](../../../../apps/studio/src/api/tauriBridge.ts), [`store/studioStore.ts`](../../../../apps/studio/src/store/studioStore.ts) | No git, command or model-discovery calls | Added `getGitStatus`, `getGitDiff`, `runWorkspaceCommand`, model discovery with a doctor-report fallback, normalizers for untrusted responses, and store state for terminal/git results | Results from a previous workspace are discarded, including late ones | Vitest `adapter_client_endpoints`, `adapter_store_workspace`, `adapter_bootstrap` |
| [`hivo/desktop/http_server.py`](../../../../hivo/desktop/http_server.py), [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py) `get_git_status`, `get_git_diff`, `run_workspace_command`, `discover_models` | Routes absent (`404`); only `favicon*` root assets served | Added `GET /api/workspaces/{id}/git-status`, `GET .../git-diff`, `POST .../command` (allow-listed read-only checks: `git status/diff/log/show/branch`, `python --version`, in-memory `py_compile`, `unittest` only with `allowTestRuns` in the networkless Docker stage), `POST /api/settings/models`, and exact root assets `hivo-icon.png`/`hivo-icon.ico` | Bounded (`15 s`/`8 s`) and redacted; shell operators, other binaries, escaping paths and writes return `blocked`; repository filters disabled; redirects and credentialed URLs refused | `python -m unittest tests.test_desktop_orchcode_bridge` (`10` tests, real HTTP server, real service and real `git`) |
| [`hivo/hybrid/local_swarm.py`](../../../../hivo/hybrid/local_swarm.py) `run_local_swarm(..., event_callback=...)`, `_SwarmTelemetry`; [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py) `_swarm_event` | One opaque `Local swarm` agent until completion | Optional observer emits `stage_started`, `stage_completed`, `layer_catch` nodes (Decomposer, per-module Worker, Falsifier, Layer 4.5 Integration, Verifier); the service forwards them as redacted `agent.status` events | Live nested nodes; with no callback the swarm result is unchanged; observer exceptions are swallowed | `test_swarm_emits_live_nested_nodes_and_recovers_from_a_catch`; existing `tests.test_hybrid_local_swarm`, `tests.test_desktop_swarm_mode` |
| [`apps/studio/public/hivo-icon.png`](../../../../apps/studio/public/hivo-icon.png), `src-tauri/icons/32x32.png`, `128x128.png` | Previous icon | Replaced with the first-party `hivo-icon` assets | Served at `/hivo-icon.png` | `test_static_icons_are_exact_root_assets` |
| [`THIRD_PARTY_NOTICES.md`](../../../../THIRD_PARTY_NOTICES.md) | `OrchCode_Studio` described as a design influence, "no OrchCode source or assets" redistributed | Records `OrchCode_Studio` as first-party software owned by its copyright holder, integrated directly | Provenance statement matches the code | `tests.test_third_party_and_privacy_hygiene` (in the offline gate) |
| `tests/test_desktop_orchcode_bridge.py`; Vitest `adapter_bootstrap`, `adapter_client_endpoints`, `adapter_orchcode_projection`, `adapter_runtime`, `adapter_store_workspace`, `orchcode_ui_integration` | `810` offline Python tests; `60` Vitest tests in `4` files | Added `1` Python test file and `6` Vitest files, then red-first review-fix cases | `823` Python tests; `210` Vitest tests in `10` files | Counts in the next section |
| [`docs/DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) §4, §5.1, §9, §11; [`docs/BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md) | Documented the pre-port Studio, `810`/`60` counts | Documented the new routes, swarm telemetry, ported frontend map, topic branch and current counts | Living docs match the measured tree | `python scripts/update_worklog_index.py --check` |

### Review Fixes (`6` items, folded from the former review-fixes dossier)

Root cause: the Git inspection routes applied text redaction but never checked the paths of tracked changes. Cloud model discovery had its own vault-only credential lookup and treated every API path other than one ending in `/v1` as unversioned. Studio retained agents when the run changed, selected deleted index pages, inferred event finality from the batched session summary, and substituted display names for model IDs. The sidebar and browser fallback workspace inputs also used a contributor-specific sample path.

| # | File / Symbol | Before | Change | After | Verification |
| :-: | :--- | :--- | :--- | :--- | :--- |
| 1 | [`runtime_service.py`](../../../../hivo/desktop/runtime_service.py), Git status/diff and commands | Redacted string patterns without checking file paths | Apply the file-browser path policy to status records and both sides of Git patch headers, including renames and historical patches | Protected records and patch bodies are omitted; explicit protected paths are blocked | Mixed public/protected files and a staged rename in a real Git repository |
| 2 | `runtime_service.py`, `discover_models` | Vault-only lookup; a version segment was inserted for custom paths | Share the endpoint key resolver and append `/models` to explicit API paths | Preset environment credentials work only at the matching discovery endpoint | Mocked Gemini probe through the real settings route; custom path and wrong-preset negative cases |
| 3 | [`studioStore.ts`](../../../../apps/studio/src/store/studioStore.ts), [`orchcodeProjection.ts`](../../../../apps/studio/src/app/orchcodeProjection.ts) | Old agents survived a new run | Clear run state on transition; reject late scoped updates and filter projected agents by run | A new run cannot inherit the prior run's workers or trace records | Store events and a mixed snapshot with current, previous and unscoped agents |
| 4 | `orchcodeProjection.ts`, preview | A verified deletion counted as a landed HTML candidate | Exclude deletions from written/verified HTML selection | Deleted or conflicting records never become preview candidates | Deleted/conflicting index pages, with and without a safe fallback |
| 5 | [`agentRuntime.ts`](../../../../apps/studio/src/lib/agentRuntime.ts), event mapping | Waiting or paused frames could emit completion notifications | Gate completion on the incoming terminal status, not the coalesced summary | Waits and pauses never emit completion; the six terminal statuses remain supported | Runtime event stream with batched status transitions |
| 6 | [`App.tsx`](../../../../apps/studio/src/app/App.tsx), [`tauriBridge.ts`](../../../../apps/studio/src/api/tauriBridge.ts), workspace and model picker | Personal-style sample path; display labels served as option values | Share a neutral placeholder and keep model IDs for option values and persistence | The selected path is preserved in both pickers; same-label models stay distinct by ID | Rendered App settings against an offline API double |

Red-first evidence (recorded in the review pass; not re-run in this consolidation):

- **Python (integration):** `python -m unittest tests.test_desktop_orchcode_bridge.OrchCodeBridgeTests.test_git_status_diff_and_terminal_omit_protected_file_changes tests.test_desktop_orchcode_bridge.OrchCodeBridgeTests.test_git_status_and_staged_diff_omit_both_sides_of_protected_rename tests.test_desktop_orchcode_bridge.OrchCodeBridgeTests.test_cloud_model_discovery_resolves_versioned_paths_and_preset_environment_key` gave `3` expected failures, exit `1` (protected files or the rename destination listed; wrong cloud path, no authorization).
- **Vitest (unit and rendered integration):** `npx --prefix apps/studio vitest run --config apps/studio/vitest.config.ts adapter_orchcode_projection.test.ts adapter_runtime.test.ts orchcode_ui_integration.test.tsx --reporter=dot` gave `11` expected failures and `94` passes, exit `1` (stale agents, deleted preview targets, spurious completion events, the placeholder, collapsed model identities); a further `-t "uses a generic workspace example"` run gave `1` expected failure, exit `1` (the browser dialog kept its old placeholder).
- **Boundary:** Git filtering covers Studio status records and Git patch file blocks; it is not a scanner for arbitrary commit-message prose.

---

## Verification & Checks

All commands ran from the repository root on `2026-12-03` against the post-review-fix working tree whose key-file SHA-256 values are in [`provenance.json`](provenance.json). The gates below were re-run after the six review fixes; the earlier pre-review-fix counts (`820` Python, `200` Vitest) are superseded.

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Full offline gate | `unit` + `integration` + `controlled functional` + `regression` | Scripted model streams and a stubbed sandbox executor; real SQLite, subprocesses, real HTTP server, real `git`, Chromium | `python scripts/check.py` | `823` ran, `0` failures, `0` errors, `6` skipped; worklog check and `INDEX.md` freshness pass | `0` |
| Desktop bridge (new routes, swarm telemetry, review fixes) | `integration` + `controlled functional` | Real `create_server`, real `MiniHivoDesktopService`, real `git`; scripted local provider; mocked Gemini transport; stubbed Docker executor | `python scripts/check.py` (file `tests/test_desktop_orchcode_bridge.py`, included in the `823`) | Pass, including blocked-command, workspace-boundary, bounded-output, redirect-refusal, icon-exactness, protected-path and wrong-preset negatives | `0` |
| Installed-release smoke | `integration` | Real staged runtime and Studio shell in an out-of-checkout scratch directory; targets the older `output/windows-release` bundle, not the rebuilt one | `python -m unittest tests.test_installed_release_smoke -v` (also inside the offline gate) | `3` passed | `0` |
| Rebuilt bundle manifest | `integration` (structural) | Real files of the bundle built from this tree (`source.dirty: true`) | `python scripts/build_windows_release.py --output-dir output/windows-release-orchcode`, then a per-file size and SHA-256 comparison against `release-manifest.json` | Build exit `0`; `164` artifacts, `0` mismatches; staged `runtime_service.py` hash equals the source hash in `provenance.json` | `0` |
| Studio typecheck + Vitest + Rust | `unit` | JSDOM components with a stubbed client; real Rust (Job Object, DPAPI vault) with a stub service | `python scripts/check.py --studio` | `tsc` clean; Vitest `210` tests in `10` files, `0` failed; `cargo test` `21` passed, `0` failed | `0` |
| Studio browser E2E (default) | `controlled functional` | Real Chromium and `http_server`; gated streaming fixture (no live model) | `npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts` | `1` passed, `2` skipped (live-Ollama specs, run only by the live runner) | `0` |
| **Live Chromium Studio GUI journeys** (`N=2`, post-review-fix tree) | `live E2E` | Real: Chromium GUI, ported `Hivo Studio` build, `http_server`, local Ollama `qwen2.5-coder:3b`; no scripted stream | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-orchcode-verified` | `2/2` passed; `0` console errors, `0` page errors | `0` |
| Live Chromium Studio GUI journeys (`N=2`, pre-review-fix tree) | `live E2E` | Same as above, run before the six review fixes | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-orchcode-ui-final` | `2/2` passed; `0` console errors, `0` page errors | `0` |

The `live E2E` rows are the functional proof of the ported UI driving the unchanged authority; the offline, Vitest, Rust and default Playwright rows are separate regression/controlled evidence and are not summed with them. The pre-review-fix run is kept for denominators and is superseded by the post-review-fix run. Both runs printed a `ConnectionResetError` traceback from the Python `http.server` while the service was torn down (a closed browser connection); the runner still reported `2 passed` and exited `0`.

### Live GUI Journeys (post-review-fix tree, `N=2`)

Oracle (independent of completion text): the Chromium GUI shows the toolbar run status `verified`, the rendered preview text, and, for case 1, a reload that restores the run with a verified diff and no new writes. The written `hello.html` bytes were hashed from disk independently of the GUI metrics (hashes matched).

| Case | Outcome | First visible text | Verified | `hello.html` bytes / SHA-256 |
| :--- | :---: | :---: | :---: | :--- |
| `case1_english_hello` (slash palette, streamed turn, preview `Hello, World!`, reload restore) | `PASS` | `4,233.8 ms` | `6,267.7 ms` | `231` / `74c003923a63852b7c27b2be28cc0e2b0d05cd007b37e69708c27dd633baba30` |
| `case2_arabic_hello` (Arabic prompt, RTL preview) | `PASS` | `183.6 ms` | `2,343.8 ms` | `253` / `71a18a0f8100a93d786ae9c05ea47ded8a46b37e8f66dd7210becc6ccc6d9f1d` |

Output bytes are identical to the pre-review-fix run (`326.3 ms` / `2,469.9 ms` and `186.6 ms` / `2,228.4 ms`; an earlier pre-review-fix run showed `6,705 ms` for case 1's first visible text). Case 1's first-text latency varies by an order of magnitude between runs of the same code; the cause was not isolated (a cold model load is plausible but unproven), so the latencies are not a performance claim. Machine-readable values: [`results.json`](results.json).

---

## Limitations & Known Gaps

- **Sample size:** the live proof is `N=2` (one English, one Arabic `hello.html` journey), one trial each, one local model on one GPU host. It does not exercise the `swarm` route, brownfield edits, Python CLI verification or approvals through the live model; those depend on the service paths covered only by the offline tests here. No `pass^k`, no cloud-orchestrator run.
- **Not re-run on this tree:** the `7` live Desktop API journeys. The Windows bundle was rebuilt from this tree (`output/windows-release-orchcode/`, manifest `source.dirty: true`, per-file digests verified), but the installed-release smoke (`tests.test_installed_release_smoke`) reads `output/windows-release`, an older bundle; no installed-executable or GUI-packaging run was made on the rebuilt bundle. The `HIVO_RELEASE_BUNDLE_DIR` variable is not read by any test or script. No release-readiness claim.
- **New-route boundaries:** `unittest` through `/command` needs the `allowTestRuns` setting and a locally cached Docker image; the offline test stubs the Docker executor, so the real container path for this route was not exercised here. Model discovery was tested against local fake providers and a mocked Gemini transport, not a real cloud provider. Git filtering covers status records and patch file blocks, not arbitrary commit-message prose.
- **Red-first partially recorded:** the six review fixes have recorded failing-first runs (see Review Fixes); the original port's tests were written before this documentation pass and have no recorded failing-first run, so they are evidence of current behavior, not a before/after reproduction.
- **Uncommitted:** all results describe the uncommitted working tree on top of `fb08e01`; the source hashes in [`provenance.json`](provenance.json) are of that tree. No commit or PR exists. Other retained local `output/` directories from the same day were not examined and no claim is made from them.
- **Offline gate skips:** `6` tests skip on opt-in or host-capability conditions; they are counted, not passed.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`provenance.json`](provenance.json) · [`results.json`](results.json). Raw outputs, screenshots and SQLite state stay in gitignored `output/`.
- **Living Docs Updated (`docs/`):** [`../../../DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) · [`../../../BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md)
- **Proposed Rule Updates (NOT APPLIED — Pending Maintainer Review):** None.
- **Containing PR / Commit:** pending (no commit or PR authorized).

```powershell
python scripts/build_windows_release.py --output-dir output/windows-release-orchcode
python scripts/check.py
python scripts/check.py --studio
npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts
python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-orchcode-next
python scripts/update_worklog_index.py
python scripts/update_worklog_index.py --check
```
