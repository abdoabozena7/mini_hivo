# Studio GUI Branch (`feat/studio-gui`) Post-Rebase Verification: `7/7` Live Desktop API Journeys + `2/2` Live Chromium Studio GUI Journeys

## Metadata

- **Date:** 2026-12-03
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** hivo/desktop, apps/studio, scripts, verification, docs
- **Branch & Base Commit:** `feat/studio-gui` (base `3887c51`; Studio/Desktop working tree uncommitted at test time)
- **Status:** verified
- **Builds On:** [`../2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md`](../2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md)
- **Next / Open Issue:** Repeat the nine live journeys at `n >= 5` per case (`pass^k`) and qualify a cloud-orchestrator run (`--cloud-provider`) once a provider key is configured; both are untested here.
- **Rule Proposal:** None

## TL;DR

Re-verified the rebased `feat/studio-gui` branch (`main` plus the React 19 / Tauri v2 Studio and the `hivo/desktop/` service) against a local Ollama `qwen2.5-coder:3b` worker: `7/7` live Desktop API journeys (including `Case 5`, `mode="swarm"`, `local_swarm_5layer`) and `2/2` live journeys driven through real Chromium, the Studio GUI, `http_server` and Ollama, each decided by an independent Chromium/Docker oracle and a sidecar-restart or page-reload recovery check. The GUI showed the first visible streamed text after `356.6 ms` / `303.5 ms` and reached a verified run in `2,417.6 ms` / `2,220.1 ms`, with `0` console errors and `0` page errors. The offline gate (`810` tests, `0` failures, `6` skips), `60/60` Vitest, `21/21` Rust, the default Playwright E2E (`1` pass, `2` live specs skipped by design) and the Windows release build with its `3/3` installed-release smoke checks all pass. Scope: `N=7` and `N=2`, one trial per case, local-only (`$0`); this is not a repeatability rate, a cloud-orchestrator result, or a signed-installer claim.

---

## Setup & Environment

- **Code Revision:** `3887c51fa62609451e35c2bb3bf2c0ae4d9c7ccd` (`main`) plus the uncommitted Studio/Desktop working tree on `feat/studio-gui` (the only tracked files modified are `.gitignore` and `scripts/check.py`; the engine packages are unchanged from base); SHA-256 of the key tested files, including every `hivo/desktop/*.py`, are in [`provenance.json`](provenance.json).
- **Hardware / Runtime:** Windows 11 Pro x64, Python `3.13.7`, Node `v22.18.0`, Rust/Cargo `1.95.0`, Ollama `0.40.16`, Docker `29.2.1` (networkless `hivo-offline-rg-audit:6122da6`), Playwright Chromium `151.0.7922.34`, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`).
- **Local GPU Residency:** `ollama ps` reported `qwen2.5-coder:3b` at `2.2 GB`, `100% GPU`, context `4096` (checked after the runs, while the model was resident).
- **Model(s) / Provider(s):** Local Ollama `qwen2.5-coder:3b` (`think=False`), `local_only` route, no cloud planner, no cloud key, no fallback model, `$0.00`. Offline suites use scripted/stubbed model streams (`0` live calls).
- **Protocol:** [`PROTOCOL.md`](PROTOCOL.md) (written after the live runs from the fixed case lists in the scripts; see its provenance note).

---

## Problem & Root Cause

The earlier Studio integration had been verified on a pre-rebase base (`8325b67`) with a `6`-case live cohort and no swarm journey. After the repository was consolidated to the clean two-branch layout (`main` = headless v2 engine; `feat/studio-gui` = `main` + Studio), the branch needed one authoritative post-rebase proof, including the `swarm` route and a real-browser GUI run, plus living documentation of the branch layout.

Proven by this session's own gates: the first full offline run on the rebased tree ran `810` tests with `2` failures, both in [`tests/test_desktop_swarm_mode.py`](../../../../tests/test_desktop_swarm_mode.py) (`IndexError` inside the run). Tracing the scripted worker showed the real swarm makes an eighth model call, the Layer 4.5 cross-module integration probe (`generate_integration_probe` in [`hivo/hybrid/subagents.py`](../../../../hivo/hybrid/subagents.py), called unconditionally from `hivo/hybrid/local_swarm.py`), while the test scripted only seven replies. This was a test-script gap, not a runtime defect: the live `Case 5` supplies real replies for that call.

## Exact Changes Made

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`tests/test_desktop_swarm_mode.py`](../../../../tests/test_desktop_swarm_mode.py) `_COMPLETE`, token-usage assertion | `7` scripted worker replies; `2/3` tests failed with `IndexError` on the integration probe call | Appended one scripted integration-probe reply (`combined(2, 3) == twice(5)`); total-token assertion `70` → `80` (`8` calls x `10`) | `3/3` pass; all scripted replies consumed (`assertFalse(worker.replies)`) | `python -m unittest tests.test_desktop_swarm_mode` |
| [`.gitignore`](../../../../.gitignore) | Studio `node-compile-cache/` and `playwright-transform-cache/` appeared as untracked files | Added both directories to the Studio ignore block | Caches no longer listed by `git status` | `git status --short` |
| [`docs/BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md), [`README.md`](../../../../README.md), [`docs/PROJECT_STATUS.md`](../../../PROJECT_STATUS.md), [`docs/DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) | Branch guide absent; Studio launch/build/verification commands and the post-rebase evidence undocumented or stale | Documented the two-branch layout, Web/Desktop launch, Windows release build and every offline/live suite; refreshed the Studio architecture doc to the post-rebase state | Living docs match the measured results | `python scripts/update_worklog_index.py --check`; link check |

The superseded uncommitted pre-rebase draft dossier `2026-12-02_mini-hivo-desktop-integration` was removed (it was never committed; its pre-rebase counts and `6`-case cohort are replaced by this dossier).

---

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome (Pass / Fail / Skip) | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Full offline gate (first run) | `unit` + `integration` + `regression` | Scripted model streams; real SQLite, subprocesses, Chromium | `python scripts/check.py` | `810` ran, `2` failures (`test_desktop_swarm_mode`, see Problem), `6` skipped | `1` |
| Swarm-mode controlled functional | `controlled functional` | Scripted worker replies; real service, real swarm, real SQLite, journal, sandbox executor | `python -m unittest tests.test_desktop_swarm_mode` | `3/3` pass after the test fix | `0` |
| Full offline gate (final) | `unit` + `integration` + `controlled functional` + `regression` | Scripted model streams; real SQLite, subprocesses, Chromium, staged release | `python scripts/check.py` | `810` ran, `0` failures, `0` errors, `6` skipped; worklog check passes after index regeneration | `0` |
| Studio TypeScript + Vitest + Rust | `unit` | JSDOM components; real Rust (Job Object, DPAPI vault) with a stub service | `python scripts/check.py --studio` | `tsc` clean; Vitest `60/60` (`4` files); `cargo test` `21/21` | `0` |
| Studio browser E2E (default) | `controlled functional` | Real Chromium, real `http_server`, gated streaming fixture (no live model) | `npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts` | `1` pass, `2` skipped (the live-Ollama specs run only via the live runner) | `0` |
| Windows x64 release build | `integration` | Real `cargo build --release`, real bundle | `python scripts/build_windows_release.py --output-dir output/windows-release` | Built `mini-hivo-desktop.exe` (`4,200,448` bytes) + `Install-MiniHivoDesktop.ps1` + manifest | `0` |
| Installed-release smoke | `integration` + `controlled functional` | Real built bundle, real staged service | `python -m unittest tests.test_installed_release_smoke -v` | `3/3` pass (digests, staged runtime persistence, staged shell) | `0` |
| **Live Desktop API journeys** (`N=7`) | `live E2E` | Real: Ollama `qwen2.5-coder:3b`, HTTP/SSE sidecar, Chromium, `--network none` Docker, sidecar restart | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image hivo-offline-rg-audit:6122da6 --output-dir output/desktop-live-7cases-green --timeout-seconds 360` | `7/7` passed, `0` failed/blocked/interrupted | `0` |
| **Live Chromium Studio GUI journeys** (`N=2`) | `live E2E` | Real: Chromium GUI, `http_server`, Ollama `qwen2.5-coder:3b` (no scripted stream) | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-playwright-green` | `2/2` passed; `0` console errors, `0` page errors | `0` |

The two `live E2E` rows are the functional proof; the offline, Vitest, Rust, default Playwright and release rows are separate regression/controlled evidence and are not summed with them.

---

## Experiment Results & Intermediate Defects Caught

- **8-Point Anti-False-Result Truth Check (`dev_rules/benchmarking_rules.md §4`):** Not applicable as written (the eight checks target sealed SWE-bench-style cohorts with hidden `F2P`/`P2P` tests). The task-specific oracle criteria locked in [`PROTOCOL.md`](PROTOCOL.md) §5 were applied instead; every case was decided by an independent Chromium/Docker oracle, never by completion text.
- **Human Audit Tier *(Optional)*:** None (Automated). Screenshots from the GUI run are retained locally in gitignored `output/gui-live-playwright-green/`.
- **Headline Summary *(computed from [`results.json`](results.json))*:** Raw `9/9` live journeys (`7/7` Desktop API + `2/2` GUI; `N=7` and `N=2`, single trial each); Valid Non-Blocked `9/9`; post-restart/reload recovery `9/9`; protected brownfield user files byte-identical `2/2`; cloud spend `$0.00`; GUI first visible streamed text `356.6 ms` / `303.5 ms`, verified completion `2,417.6 ms` / `2,220.1 ms`.

| Case / Instance | Baseline Oracle | Candidate Oracle | Outcome | Bucket (`1–6`) | Key Metrics (Deltas / First Token / Elapsed) | Earliest Failure Turn & Factual Cause |
| :--- | :--- | :--- | :---: | :---: | :--- | :--- |
| API `0A` English `hello.html`, empty folder | No file | `4/4` Chromium checks + restart recovery | `PASS` | — | `70` deltas, `451.5 ms`, `7.13 s` | — |
| API `0B` Arabic `hello.html`, empty folder | No file | `4/4` Chromium checks + restart recovery | `PASS` | — | `74` deltas, `351.9 ms`, `6.76 s` | — |
| API `1` Arabic 3-file Todo app | No files | `7/7` Chromium checks (task creation, reload, reopen) + restart | `PASS` | — | `815` deltas, `493.8 ms`, `17.63 s` | — |
| API `2` brownfield All/Completed filter | No `select#filter`; `2` dirty user files | `4/4` Chromium filter checks; user files byte-identical | `PASS` | — | `191` deltas, `2,490.6 ms`, `10.24 s`, `1` scoped approval | — |
| API `3` greenfield JSON-reading `cli.py` | No file | `3/3` Docker `--network none` CLI checks (`3`, `1` entries, corrupt input) | `PASS` | — | `260` deltas, `406.4 ms`, `17.57 s` | — |
| API `4` brownfield `cli.py` `--json` | Legacy output only; `2` dirty user files | Legacy + `--json` Docker checks; user files byte-identical | `PASS` | — | `60` deltas, `7,812.9 ms`, `25.15 s`, `1` scoped approval | — |
| API `5` `mode="swarm"` `math_core.py` + `cli.py` | No files | `local_swarm_5layer` `verified_passed`; `4/4` Docker CLI checks (`3 4`, `2 2`, non-integer, missing arguments) + restart | `PASS` | — | `3,474` deltas, `358.9 ms`, `57.34 s` | — |
| GUI `case1_english_hello` | No file | Chromium GUI: `/` palette, streamed turn, `verified`, preview `Hello, World!`, reload restores run with no new writes; disk SHA-256 matches GUI | `PASS` | — | first visible `356.6 ms`, verified `2,417.6 ms` | — |
| GUI `case2_arabic_hello` | No file | Chromium GUI: Arabic prompt, `verified`, Arabic preview, disk SHA-256 matches GUI | `PASS` | — | first visible `303.5 ms`, verified `2,220.1 ms` | — |

Case `4` first token took `7.8 s` (versus `0.3`–`2.5 s` elsewhere); the cause was not isolated (not diagnosed: a cold or re-loaded model is plausible but unproven).

### Failure Triage: Proven Fix Proposals vs. Open Hypotheses
- **Proven Fix Proposals (`PROVEN CAUSE`):** `None` open. The two offline failures were fixed (see Exact Changes Made).
- **Open Hypotheses (`HYPOTHESIS — UNPROVEN` — do not blindly patch):**
  1. `Case 5` (`swarm`) is the least stable journey: it failed in three earlier attempts before passing once. Whether the final pass is repeatable at `n >= 5` is unmeasured; the cheapest probe is `python scripts/run_desktop_live_smoke.py ... --case 5` repeated into fresh output directories.
  2. `Case 4`'s `7.8 s` first-token latency may be model load/eviction rather than service latency; probe with `ollama ps` before and after a warm-up turn.

### Intermediate Harness / Environment Defects Caught During Runs
1. **Offline swarm test script gap (this session):** the first offline run failed `2/810` because the scripted worker lacked the Layer 4.5 integration-probe reply; fixed in the test (see above). Denominator retained: first run `810` ran / `2` failed; final run `810` ran / `0` failed.
2. **Earlier live attempts retained in `output/` (not dropped):** `gui-live-playwright-attempt1` `0/2` (case 1 failed an over-strict final-message text assertion: the rendered message had no newline before the token footer; case 2 not run; also an unusually slow first token of `7,415 ms`); `desktop-live-7cases-final` and `desktop-live-7cases-v2` `6/7` each (`Case 5` failed the independent check `valid_3_4`, exit `1`); `desktop-live-7cases-final2` `6/7` (`Case 5` run did not reach a verified boundary although its independent checks passed); a one-case `desktop-live-case5-v1` `1/1` pass preceded these. The final green runs are the only complete `7/7` and `2/2` cohorts; the per-attempt fixes inside `hivo/desktop/` were not isolated in this dossier, so no per-fix attribution is claimed.
3. **Pre-rebase defects already fixed in the integration** (from the earlier six-case cohort, not re-measured here): Docker image/`python3` selection, Arabic-script prompt priming, brownfield writes bypassing the worker binding, JSON-fixture detection (`json object file`), and NTFS junction traversal in Docker staging.
4. **Encoding artifact in raw results:** the Arabic prompt and streamed-text fields in both raw `results.json` files are garbled; the Arabic `hello.html` written to disk is correct UTF-8. The sanitized [`results.json`](results.json) replaces free text with prompt SHA-256 digests and file-byte digests.
5. **Release bundle observation:** the staged Tauri service resource copies the whole `hivo/` tree, including retired v1 top-level modules; this is functional but oversized (not changed here).

---

## Limitations & Known Gaps

- **Sample size:** `N=7` (Desktop API) and `N=2` (GUI), one trial per case, one local model on one GPU host; no `pass^k`, no confidence interval, and no comparison against another model.
- **Local-only:** no cloud-orchestrator run; cloud providers (`groq`/`nvidia`/`openrouter`) are untested through Studio.
- **Release:** the Windows build is unsigned and relies on a system Python (`--python-runtime` was not supplied); the NSIS/MSI path (`--tauri-installers`) and a clean second machine were not exercised.
- **Offline gate skips:** `6` tests skip on opt-in or host-capability conditions (for example the opt-in synthetic browser smoke, a trusted grader image that is not cached, and Windows symlink creation privilege); they are counted, not passed.
- **Uncommitted:** all results describe the uncommitted working tree on top of `3887c51`; no commit or PR exists yet.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** [`PROTOCOL.md`](PROTOCOL.md) · [`results.json`](results.json) · [`provenance.json`](provenance.json). Raw outputs, screenshots and logs stay in gitignored `output/`.
- **Living Docs Updated (`docs/`):** [`../../../BRANCH_GUIDE.md`](../../../BRANCH_GUIDE.md) · [`../../../DESKTOP_STUDIO_ARCHITECTURE.md`](../../../DESKTOP_STUDIO_ARCHITECTURE.md) · [`../../../PROJECT_STATUS.md`](../../../PROJECT_STATUS.md) · [`../../../../README.md`](../../../../README.md)
- **Proposed Rule Updates (NOT APPLIED — Pending Maintainer Review):** None.
- **Containing PR / Commit:** pending (no commit or PR authorized).

```powershell
python scripts/check.py
python scripts/check.py --studio
npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts
python scripts/build_windows_release.py --output-dir output/windows-release
python -m unittest tests.test_installed_release_smoke -v
python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image hivo-offline-rg-audit:6122da6 --output-dir output/desktop-live-7cases-next --timeout-seconds 360
python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/gui-live-playwright-next
python scripts/update_worklog_index.py --check
```
