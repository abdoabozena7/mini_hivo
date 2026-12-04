# Branch Guide: `main` vs. `feat/studio-gui` (`docs/BRANCH_GUIDE.md`)

> - **Status:** Living repository-layout and runbook documentation (`2026-12-04`). It describes where code lives and how to run and verify it; measured results are linked, not restated as guarantees.
> - **Related:** [`../README.md`](../README.md) · [`PROJECT_STATUS.md`](PROJECT_STATUS.md) · [`DESKTOP_STUDIO_ARCHITECTURE.md`](DESKTOP_STUDIO_ARCHITECTURE.md) · [`TUI_ARCHITECTURE.md`](TUI_ARCHITECTURE.md) · [`../AGENTS.md`](../AGENTS.md)
> - **Evidence:** [`worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md`](worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md) · [`worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md`](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md) · [`worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md`](worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md) · [`worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md`](worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md) · [`worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md`](worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md) · [`worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md`](worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md)

---

## 1. The Two-Branch Layout

The repository keeps exactly two long-lived lines of work:

| Branch | What it is | What it contains |
| :--- | :--- | :--- |
| **`main`** | The standalone **v2 engine** with its interactive terminal UI | `hivo/tools/` (framework-free tool layer), `hivo/providers/` (OpenAI-compatible and Ollama clients, including `chat_stream` SSE/NDJSON streaming), `hivo/hybrid/` (asymmetric runtime, local runner, the 5-layer local swarm, `contract_completeness` and obligation/packet checks), **`hivo/tui/`** (the interactive v2 TUI: `python -m hivo.tui`, sessions store, trace sink, doctor), `hivo/benchmarks/` and the sealed benchmark suites, the offline gate `scripts/check.py`, the live runners (`scripts/run_local_hivo.py`, `scripts/run_main_live_verification.py`, `scripts/run_tui_live_smoke.py`, `scripts/probe_hybrid_models.py`, `scripts/run_swebench_hybrid.py`) and the worklog tooling. **No Desktop/Studio GUI code.** |
| **`feat/studio-gui`** | `main` **plus** the refactored Desktop service and the first-party OrchCode Studio GUI | Everything on `main`, and in addition: the **React 19 + TypeScript + Vite** `OrchCode_Studio` (`Hivo Studio`) frontend (`apps/studio/`, split into `app/helpers`, `app/cards`, `app/overlays`, `app/swarm` and `app/projection` modules), the **Tauri v2** Windows host (`apps/studio/src-tauri/`), the loopback Desktop service (`hivo/desktop/`, with `runtime_service.py` as a facade over `runtime_common.py`, `workspace_files.py`, `db_schema.py`, `git_ops.py` and `model_discovery.py`), `scripts/launch_studio.py`, `scripts/build_windows_release.py`, the live runners `scripts/run_desktop_live_smoke.py` and `scripts/run_gui_live_playwright.py`, and the Desktop/Studio test suites (`tests/test_desktop_*.py`, `tests/test_acceptance_*.py`, `tests/test_audit_*.py`, `tests/test_redteam_*.py`, `tests/test_installed_release_smoke.py`). |

```text
main  ──●──●──●──●──────────────►   standalone v2 engine + hivo/tui TUI (no GUI)
                  \
feat/studio-gui    ●──●──●──●────►   main + refactored Desktop service + OrchCode Studio GUI
```

`feat/studio-gui` builds directly on `main`. It consumes the engine (`HybridAgentRunner`, `run_local_swarm`, the tool layer and the streaming providers) and does not fork or duplicate it. Retired v1 material (`mini.py`, `reports/`, `updates/`, Experiments 1–22) is historical archive on both branches and is never used for active work.

**Short-lived topic branch `feat/orchcode-ui-port`** (base `fb08e01` on `feat/studio-gui`): replaced the Studio frontend in `apps/studio/` with the first-party `OrchCode_Studio` (`Hivo Studio`) UI, added the read-only Git/check/model-discovery routes to `hivo/desktop/`, and added live swarm node telemetry (`run_local_swarm(..., event_callback=...)`). It then merged the refactored v2 engine and TUI from `main` and applied the SOLID refactor of `hivo/desktop/runtime_service.py` and `apps/studio/src/app/` (see [its dossier](worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md)). It keeps the Python service as the only authority; see [`DESKTOP_STUDIO_ARCHITECTURE.md`](DESKTOP_STUDIO_ARCHITECTURE.md) §2, §4, §5.1, §9 and [the UI-port dossier](worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md). It is not a third long-lived line: it merges into `feat/studio-gui`.

**Short-lived topic branch `feat/unified-core-and-ux-polish`** (base `55dcfea`, uncommitted working tree at test time): introduces the standard-library-only shared core [`hivo/app_core/`](../hivo/app_core/) ([`APP_CORE_ARCHITECTURE.md`](APP_CORE_ARCHITECTURE.md)) that both `hivo/tui/` and `hivo/desktop/` import for redaction, endpoint, path, session-title and agent-node policies (guarded by `tests/test_app_core_parity.py`), adds TUI `/retry`, first-prompt auto-titles and interactive mid-run `ask_user`, and gives the Studio auto-titled sessions, multi-turn diff continuity, a truthful `7`-node swarm dock, 1-click Retry, mid-run clarification answered in the main composer and one OrchCode theme. Because it changes both `hivo/tui/` (the `main` line) and `hivo/desktop/` plus `apps/studio/` (the `feat/studio-gui` line), it is not a third long-lived line; how it is split or merged is decided at publication under §2. Evidence: [the shared-core dossier](worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md).

## 2. Where to Work

- **Engine, tools, providers, swarm, benchmarks:** work on a branch based on `main`, verify with the offline gate and the `main` live matrix, and merge to `main` first.
- **Studio GUI, Desktop service, Tauri host, release packaging:** work on `feat/studio-gui` (or a branch based on it).
- **After engine changes land on `main`:** bring `feat/studio-gui` up to date with `main`, then re-run the Desktop and Studio suites of §5. Do not copy engine files into the Studio branch by hand.
- Never develop directly on `main` or push to upstream `main`; follow [`../AGENTS.md`](../AGENTS.md) for the branch, commit and PR workflow, and record meaningful work as a dossier under [`worklogs/`](worklogs/INDEX.md).

```powershell
git switch main                # engine + interactive TUI, no GUI
git switch feat/studio-gui     # engine + TUI + Desktop service + OrchCode Studio GUI
```

## 3. Prerequisites

| Need | For | Notes |
| :--- | :--- | :--- |
| Python `3.13` (the version measured) and the repository's virtual environment | Everything | The Desktop service and engine are stdlib-first; the live Web/Python verifiers additionally use Python Playwright |
| Node.js and npm | Studio (web, tests, build) | Install once: `npm ci --prefix apps/studio` |
| Rust toolchain (`cargo`) and the Windows x64 target | Tauri host tests, desktop mode, release build | Windows x64 only for the release build |
| Playwright Chromium | Browser E2E, live GUI run, Web verifier | `npx --prefix apps/studio playwright install chromium` |
| Ollama with a local model (for example `qwen2.5-coder:3b`) | Live runs and real use | Pull the model first: `ollama pull qwen2.5-coder:3b` |
| Docker with a local Python 3 image | Python behavior verification and the live Desktop API runner | Pass the image with `--docker-image` or `HIVO_DOCKER_SANDBOX_IMAGE`; runs end `verification_unavailable` without it |

No cloud API key is needed for the local-only paths documented here.

## 4. Running Studio

Run these from the repository root on `feat/studio-gui`.

### 4.1 Web Mode

```powershell
npm ci --prefix apps/studio
python scripts/launch_studio.py --web
```

Starts one authenticated loopback Desktop service and the Vite Studio, and opens the browser with a single-use launch ticket. Relaunch to authenticate a fresh page load. `python scripts/launch_studio.py --headless-check` starts only the service, prints readiness JSON (without the token) and exits.

### 4.2 Tauri Desktop Mode

```powershell
python scripts/launch_studio.py --desktop
```

Starts the Desktop service and the native Tauri window. It uses `apps/studio/src-tauri/target/release/mini-hivo-desktop.exe` when it exists (built by §4.3) and otherwise a locally installed Tauri CLI. API keys are held by the Tauri host in a per-user Windows DPAPI vault and never reach the webview.

### 4.3 Windows x64 Executable and Start Menu Installer

```powershell
python scripts/build_windows_release.py --output-dir output/windows-release
```

Builds the Studio frontend, compiles `mini-hivo-desktop.exe` in release mode and assembles `output/windows-release/MiniHivoDesktop/` with `release-manifest.json` (per-file SHA-256), `Install-MiniHivoDesktop.ps1` and `Uninstall-MiniHivoDesktop.ps1`. To install for the current user (no administrator rights) and create the Start Menu shortcut:

```powershell
powershell -ExecutionPolicy Bypass -File output/windows-release/MiniHivoDesktop/Install-MiniHivoDesktop.ps1
```

The installer verifies the bundle against the manifest, copies it to `%LOCALAPPDATA%\Programs\MiniHivoDesktop` and creates `Mini Hivo\Mini Hivo Desktop.lnk` in the Start Menu. Optional flags: `--python-runtime <dir>` to bundle an embedded Python, `--tauri-installers` for NSIS/MSI. The build is unsigned and, without `--python-runtime`, relies on a system Python.

## 5. Verification Suites

Label each result with its class when you report it (`dev_rules/documentation_rules.md §4`). Commands run from the repository root; use a new `output/` directory for every live run.

**Offline (no API keys, no Ollama, no model calls)**

| Suite | Command | Class |
| :--- | :--- | :--- |
| Full gate: engine + Desktop suites + worklog check | `python scripts/check.py` | unit / integration / controlled functional / regression |
| Engine scopes | `python scripts/check.py --tools` · `--orchestration` (providers, hybrid, TUI and `hivo/app_core/` tests) · `--benchmarks` · `--worklogs` | unit |
| Interactive v2 TUI only (`hivo/tui/`; `61` tests; no model calls) | `python scripts/check.py --tui` | unit / controlled functional |
| Desktop service and verifiers only | `python scripts/check.py --desktop` | unit / controlled functional |
| Swarm route through the Desktop service (scripted worker) | `python -m unittest tests.test_desktop_swarm_mode` | controlled functional |
| Studio typecheck, Vitest and Rust tests (`315` Vitest tests in `13` files, `22` cargo tests) | `python scripts/check.py --studio` | unit |
| Browser E2E (real Chromium and service, scripted streaming; the live specs skip) | `npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts` | controlled functional |
| Release bundle and installed-release smoke (skips if no release was built) | `python scripts/build_windows_release.py --output-dir output/windows-release` then `python -m unittest tests.test_installed_release_smoke -v` | integration |
| Worklog and privacy hygiene | `python scripts/update_worklog_index.py --check` | structural |

**Live (local Ollama; run only on a host that meets §3)**

| Suite | Command | Class |
| :--- | :--- | :--- |
| `main` engine matrix (`M1`–`M6`; works on either branch) | `python scripts/run_main_live_verification.py --model qwen2.5-coder:3b --output-dir output/<new-dir>` | live E2E |
| Interactive TUI journeys (`T1`–`T4`: `--doctor`/`--sessions`, streaming chat, `--mode single_file`, `--mode swarm` with session resume; real `python -m hivo.tui` subprocess; works on either branch; `--dry-run` makes no model calls) | `python scripts/run_tui_live_smoke.py --model qwen2.5-coder:3b --output-dir output/<new-dir>` | live E2E |
| Desktop API journeys (`7` cases: Web, Python CLI, brownfield and `mode="swarm"`, with sidecar restart recovery) | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/<new-dir> --timeout-seconds 360` | live E2E |
| Studio GUI journeys (`4` cases through real Chromium, `http_server` and Ollama: English hello, Arabic hello, the full-component swarm showcase with `11` screenshots, and mid-run clarification / cancel with 1-click Retry / brownfield approval with `6`; `23` screenshots) | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/<new-dir>` | live E2E |

Both Desktop live runners and the TUI runner accept `--dry-run` to check syntax and imports without probes, files, builds or model calls. The Desktop API runner also takes `--case <id>` to repeat chosen cases; the TUI runner takes `--case` too. `--tui` is a scope of the offline gate only (`hivo/tui/` tests); it never calls a model.

## 6. What Has Been Measured

**Latest (shared app core and UX truth audit, `2026-12-04`, working tree of `feat/unified-core-and-ux-polish`, base `55dcfea`):** `979` offline Python tests (`OK`, `6` skipped; `61` the TUI suite, `51` the new `tests/test_app_core_parity.py`); Vitest `315` tests across `13` files; `22` Rust cargo tests. Live, with local Ollama `qwen2.5-coder:3b` (single trial each): TUI smoke `4/4`, Desktop API journeys `7/7`, and the Chromium OrchCode GUI `4/4` on its final run with `23` screenshots. Over the whole GUI sequence `12` case executions ran: `11` passed, `1` failed (a first run whose case `3` left the Agent panel overlay visible after Escape; its case `4` was then not run) and a case-`4`-only debug run passed. The final run's swarm case took `165.8 s` against `47.2 s` in the previous run; GPU residency was not sampled and the spread was not investigated. These are single-trial samples on one host and one local model, not a repeatability rate. Details, full denominators and limits: [the shared-core dossier](worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md).

**Earlier (full-component and workflow edge-case audit, `2026-12-04`):** `897` offline Python tests on `feat/studio-gui` (`582` on `main`), `37` of them the TUI suite; Vitest `277` tests across `12` files (including `all_components_matrix.test.tsx` with `56` per-component tests and `workflow_edge_cases.test.tsx` with `11` state-machine race tests); `22` Rust cargo tests. Live, with local Ollama `qwen2.5-coder:3b` (single trial each): TUI smoke `4/4` plus a `2/2` multi-turn chat-memory check, Desktop API journeys `7/7`, and Chromium OrchCode GUI journeys `3/3`, including `case3_full_orchcode_component_and_swarm_showcase` with `11` component screenshots. The GUI showcase passed only on its sixth run (`13/18` case executions over six runs); the five failed runs caught `2` product defects (`SettingsAndMemoryModal.tsx` tested `entry.kind` instead of `entry.source_type` for `user_decision`; `IntakeRouter` left the colon on the typed parameter `a: int`) and `3` spec defects. GPU residency was not sampled; these are single-trial samples on one host and one local model, not a repeatability rate. Details, full denominators and limits: [the audit dossier](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md).

**Earlier (SOLID refactor and branch convergence, `2026-12-03`):** offline gate `873` tests with `6` skips (converged `feat/orchcode-ui-port` tree, which merges into `feat/studio-gui`), Vitest `210` tests, Rust `21` cargo tests, `7/7` live Desktop API journeys and `2/2` live Chromium GUI journeys against the refactored service and frontend, with local Ollama `qwen2.5-coder:3b`. The first cold Desktop run was `6/7`: Case 5 timed out (`Ollama: Run deadline exceeded while streaming. Connection timed out.` after `241.2 s`, first token `73.6 s`) while an unrelated resident `gemma4:e4b` model had spilled `73%/27%` CPU/GPU in Ollama (infrastructure, not a product verdict); after unloading it, the warm re-run passed `7/7` with the worker at `100%` GPU. GUI first visible streamed text came after `454.5 ms` and `419.0 ms` with `0` console and page errors. These are single-trial samples (`N=7`, `N=2`) on one host and one local model, not a repeatability rate; the TUI live journeys were not re-run in that update (they were re-run on `2026-12-04`, above). Details, full denominators and limits: [the SOLID-refactor dossier](worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md).

**Earlier, pre-refactor measurements:**

On `3887c51` plus the Studio working tree, with local Ollama `qwen2.5-coder:3b` (`100% GPU`) on an RTX 3060 Laptop GPU: `7/7` live Desktop API journeys (including the `swarm` route) and `2/2` live Chromium Studio GUI journeys, with first visible streamed text after `356.6 ms` and `303.5 ms` and verified completion in `2,417.6 ms` and `2,220.1 ms` (`0` console and page errors); the release build and `3/3` installed-release smoke checks passed. These are single-trial samples (`N=7`, `N=2`) on one host and one local model; they are not a repeatability rate, a cloud-orchestrator result, or a signed-release claim. Details, failed earlier attempts and limits: [the dossier](worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md).

After the `OrchCode_Studio` UI port and its `6` review fixes, on `feat/orchcode-ui-port` (base `fb08e01`, uncommitted working tree): the offline gate ran `823` tests with `0` failures and `6` skips, Vitest passed `210` tests in `10` files, Rust passed `21` cargo tests, the default Playwright E2E passed `1` with `2` live specs skipped by design, and the `2` live Chromium GUI journeys passed again against the ported UI (`N=2`, single trial, `0` console and page errors). The Windows bundle was rebuilt from this tree (`output/windows-release-orchcode`, per-file digests verified); the `7` live Desktop API journeys were not re-run on the ported build, and the installed-release smoke reads the older `output/windows-release` bundle. Details and limits: [the UI-port dossier](worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md).
