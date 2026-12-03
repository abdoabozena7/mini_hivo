# Experiment Protocol — Studio GUI Branch (`feat/studio-gui`) Live Verification

> **Provenance note:** this protocol was written down after the live runs, from the fixed case lists, oracles and settings in [`scripts/run_desktop_live_smoke.py`](../../../../scripts/run_desktop_live_smoke.py), [`scripts/run_gui_live_playwright.py`](../../../../scripts/run_gui_live_playwright.py) and [`apps/studio/e2e/live_ollama.spec.ts`](../../../../apps/studio/e2e/live_ollama.spec.ts). The cases, oracles and acceptance rules below are the ones those scripts enforced at run time; no case was added, dropped or re-scored after seeing results.

- **Date:** 2026-12-03
- **Author:** abozena
- **Branch & Base Commit:** `feat/studio-gui` (`3887c51fa62609451e35c2bb3bf2c0ae4d9c7ccd`, uncommitted Studio/Desktop working tree applied)

## 1. Research / Engineering Question

On the rebased branch (`main` plus the React 19 / Tauri v2 Studio and the `hivo/desktop/` service), does a local-only Ollama `qwen2.5-coder:3b` worker complete (a) the seven fixed Desktop API journeys, including the `swarm` route, and (b) the two fixed English/Arabic journeys driven through the real Studio GUI in Chromium, with every success decided by an independent behavioral oracle rather than by the assistant's own completion text?

## 2. Fixed Inputs & Controlled Variables

- **Benchmark Stage, Suite & Exact Version:** Not a Stage 0/1 benchmark. Two small, fixed, single-trial live smoke suites; not promoted to `docs/BENCHMARK_SCORECARD.md`.
- **Dataset / Task Set (fixed case lists, no sampling seed):**
  - `desktop_api_live` (`N=7`): `0A` English `hello.html`; `0B` Arabic `hello.html`; `1` Arabic 3-file Todo web app; `2` brownfield `index.html` All/Completed filter with two dirty/untracked user files; `3` greenfield JSON-reading `cli.py`; `4` brownfield `cli.py` `--json` flag with two dirty/untracked user files; `5` `mode="swarm"` `math_core.py` + `cli.py` (`local_swarm_5layer`).
  - `studio_gui_live` (`N=2`): `case1_english_hello` and `case2_arabic_hello` through Chromium keyboard/UI input only (workspace open, `/` palette, streamed turn, preview, reload).
- **Model(s) & Endpoint Config:** Local Ollama `qwen2.5-coder:3b`, `think=False`, `num_ctx=4096`, loopback endpoint, `local_only` provider mode, no cloud planner, no cloud key configured, no fallback model.
- **Hardware & Runtime:** Windows 11 Pro x64, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`); `ollama ps` reported `qwen2.5-coder:3b` at `2.2 GB`, `100% GPU`, context `4096`. Python `3.13.7`, Node `v22.18.0`, Rust/Cargo `1.95.0`, Ollama `0.40.16`, Docker `29.2.1` (networkless image `hivo-offline-rg-audit:6122da6`), Playwright Chromium `151.0.7922.34`.
- **Run Budgets & Pre-Run Cost Estimate:** Per-case timeout `360 s` (Desktop API) and `900 s` per turn (GUI); `0` cloud calls, `$0.00`. Human sign-off: none required (local-only).
- **Decontamination, Isolation & Zero-Leakage Controls:** Each case runs in a fresh workspace under a new `output/` run directory (never overwritten). The service owns the only AppData SQLite store; no database file may appear in a user workspace. Python behavior is verified in a `--network none` Docker staging copy; Web behavior in a separate Chromium. Oracle inputs and expected outputs never enter the model prompt. Brownfield user files are SHA-256 compared before and after.

## 3. Hypothesis

`qwen2.5-coder:3b` completes all nine journeys when the harness (routing, approvals, journaling, verifiers, restart recovery, GUI streaming) is correct; any failure should be attributable to the Studio/Desktop layer or its verifiers, not to silent oracle weakening. Failure boundary under test: the `swarm` route (`Case 5`), which had failed in three earlier attempts.

## 4. Procedure

1. Pre-flight: the scripts probe Ollama (model installed), Docker (image present, daemon reachable), Chromium (launchable), Node and `npm run build` (GUI suite) before any model call. Run the offline gate (`python scripts/check.py`) first.
2. Desktop API suite: start a real `hivo.desktop.http_server` sidecar, submit each prompt over authenticated loopback HTTP, stream SSE, grant only scoped approvals (`Case 2`, `Case 4`), wait for a terminal state, then run the independent verifier, then kill and restart the sidecar and confirm the run is restored as `verified`.
3. GUI suite: Playwright Chromium drives the real Studio against a real `http_server` and real Ollama; metrics are read on the browser clock (first nonempty streaming assistant bubble; toolbar status `verified`), then the page is reloaded and the restored state is compared.
4. Independent oracle evaluation, then artifact capture. Preservation rule: every aborted/failed earlier attempt stays in raw `output/` and is counted in [`REPORT.md`](REPORT.md) and [`results.json`](results.json).

## 5. Acceptance Criteria

- Per case: the run reaches `verified`; the independent verifier passes (Web: entry file, initial load, expected text, task creation/reload/reopen where applicable, browser health; Python: documented valid/corrupt/legacy/`--json`/argument-error CLI behaviors in Docker; swarm: `local_swarm_5layer` plus the same CLI checks); protected brownfield files are byte-identical; the run is restored as `verified` after a sidecar restart (Desktop API) or page reload without new writes (GUI).
- GUI additionally: `0` browser console errors and `0` page errors; the file on disk hashes to the value the GUI reported.
- Reporting honesty: live evidence is separate from offline/controlled evidence; `N=7` and `N=2` are single-trial counts, not rates; earlier failed attempts and intermediate defects are reported with their denominators; completion text alone never counts.
