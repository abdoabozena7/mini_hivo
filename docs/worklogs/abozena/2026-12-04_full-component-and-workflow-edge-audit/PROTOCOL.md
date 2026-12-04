# Experiment Protocol — Full-Component and Workflow Edge-Case Audit of the TUI, Desktop Service and OrchCode Studio

> **Provenance note:** this protocol was written down after the runs, from the fixed case lists, oracles and settings in [`scripts/run_tui_live_smoke.py`](../../../../scripts/run_tui_live_smoke.py), [`scripts/run_desktop_live_smoke.py`](../../../../scripts/run_desktop_live_smoke.py), [`scripts/run_gui_live_playwright.py`](../../../../scripts/run_gui_live_playwright.py), [`apps/studio/e2e/live_ollama.spec.ts`](../../../../apps/studio/e2e/live_ollama.spec.ts) and the retained raw result files. It is not a pre-registration. The runner SHA-256 values are pinned in [`provenance.json`](provenance.json) and the per-run spec hashes in `results.json` (`meta.runs`).

- **Date:** 2026-12-04
- **Author:** abozena
- **Branch & Base Commit:** `test/full-component-and-edgecase-audit` (`7f4e3057fb56cd20d44be5688496b5e85eebe1c8`, uncommitted audit changes applied)

## 1. Research / Engineering Question

After the SOLID refactor and branch convergence, does a component-by-component and workflow-edge audit of the interactive TUI (`hivo/tui/`), the Desktop service (`hivo/desktop/`), the Tauri host and the OrchCode Studio UI (`apps/studio/`) find defects that the earlier journey-level runs missed, and once those are fixed do (a) the `4` TUI journeys, (b) a `2`-turn chat-memory check, (c) the `7` Desktop API journeys and (d) a `3`-case Chromium GUI showcase that visits every major Studio component all end `verified` against a real local Ollama worker, judged by independent host-owned oracles?

## 2. Fixed Inputs & Controlled Variables

- **Benchmark Stage, Suite & Exact Version:** Not a Stage 1+ benchmark. Fixed case lists of the runners above (TUI runner SHA-256 `19895964f85a00ed87c570f7c6a810fd1162c1212dd74d6d974c451237b93f26`; Desktop runner `c901ff5bfcee9ef5f3b785368da6193d58d3cb3ddf00a3116bb49f9d0cd69d46`; GUI runner `cb400403abab3cdf1599a64cfa3491f44cf22948042c3d6e77717e3a065e33a3`). The GUI spec was edited between showcase runs (its hash per run is recorded in `results.json`); the final spec is `2aae2bdbe81abd6032a57e6544db3234fb6f8b263063f8b41aa57db2fb7f8aba`.
- **Dataset / Task Set:** No sampling seed and no Dev/Held-Out split; fixed case lists.
  - TUI: `T1` `--doctor` and `--sessions`, `T2` streaming chat persisted to SQLite and JSONL, `T3` `single_file` synthesis of `cube()` checked by a host subprocess, `T4` `swarm` two-file CLI build with progress events, independent CLI oracle and `--session` resume. Multi-turn check: two `chat` turns in one session, the second asking for a code word given in the first.
  - Desktop API: `0A` English hello-world HTML, `0B` Arabic hello-world HTML, `1` Arabic three-file to-do app, `2` brownfield `select` filter edit, `3` Python CLI item counter, `4` brownfield `--json` flag, `5` `mode="swarm"` two-file Python project (the same prompts as the [SOLID-refactor dossier](../2026-12-03_solid-refactor-and-branch-convergence/PROTOCOL.md)).
  - GUI showcase: `case1_english_hello` (workspace open, slash palette, verified run, live preview, restore after reload), `case2_arabic_hello` (Arabic prompt, full-page verified state) and `case3_full_orchcode_component_and_swarm_showcase` (hero shell, doctor diagnostics, models/settings, project memory, file explorer and reference, read-only terminal guard, `swarm` run with `calc_core.py` and `cli.py`, Swarm dock overview/inspector/radial map, activity Plan/Todo and Advanced Trace tabs; `11` screenshots when complete).
- **Model(s) & Endpoint Config:** Loopback Ollama (`http://127.0.0.1:11434`) `qwen2.5-coder:3b`, `think=False`, local-only route; no cloud planner, no cloud key, no fallback model.
- **Hardware & Runtime:** Windows 11 Pro x64, Python 3.13.7, Node v22.18.0, Cargo 1.95.0, Ollama 0.40.16, Docker 29.2.1 (image `hivo-offline-rg-audit:6122da6`), Playwright Chromium 151.0.7922.34, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`). GPU residency was **not** sampled during these runs (see the dossier's Limitations); latencies are reported but are not a product KPI.
- **Run Budgets & Pre-Run Cost Estimate:** Local-only, `0` USD. Desktop runner `--timeout-seconds 360` per case; GUI turn timeout `900 s`. No cloud calls.
- **Decontamination, Isolation & Zero-Leakage Controls:** Disposable workspaces and fresh state/AppData directories under a new `output/` directory per run; Python behavior is verified in the networkless Docker sandbox, web behavior in headless Chromium; checkers and expected outputs are host-owned and never enter prompts. No hidden-test or `.git` surface exists in these cases.

## 3. Hypothesis

The earlier journey-level runs exercised only the happy path of each screen, so a component-level audit will surface defects (stale-state races, filter/normalization gaps, locator/overlay interplay) that were invisible there. After they are fixed, every journey and the full-component showcase should end `verified`. Expected risk boundaries: the longest generation (`swarm`) and prompt routing on typed-parameter prompts.

## 4. Procedure

1. Pre-flight: offline checks (`python scripts/check.py`, `python scripts/check.py --studio` scopes, Vitest, `cargo test`) and each runner's own preflight (Ollama model present, Docker image present, Chromium launchable).
2. Run the TUI journeys once into `output/tui-live-edgecase-audit`, then the `2`-turn chat-memory check into `output/tui-live-multiturn-check`.
3. Run the Desktop API journeys once into `output/desktop-live-7cases-edgeaudit`.
4. Run the GUI showcase, and **after every failure trace the earliest failing boundary, classify it as product defect or harness (spec) defect, fix the cause, and re-run all `3` cases into a new directory** (`output/gui-live-3cases-showcase`, then `-v2` to `-v6`) rather than re-running only the failing case.
5. Preservation rule: every showcase run, including the five failed ones, stays in the reported denominators; raw outputs and screenshots stay in gitignored `output/` and `results.json` is a sanitized derivative.

## 5. Acceptance Criteria

- **TUI per-case oracle:** CLI exit `0`; `T1` doctor `ok=True` and an empty workspace; `T2` streamed chunks `>= 2`, no `<think>` leak, SQLite and JSONL persistence, empty workspace; `T3` host subprocess confirms `cube(3)==27`, `cube(-2)==-8`, `cube(0)==0` and only `math_tool.py` changed; `T4` live progress events, valid and invalid CLI subprocess checks, and `--sessions`/`--session` resume against SQLite. Multi-turn check: the second chat turn in the same session returns the code word from the first.
- **Desktop per-case oracle:** terminal `verified` with `runtime_verification_status = verified_passed`, the independent host verifier passed, protected files byte-identical for brownfield cases, and the post-restart check reports the same run status.
- **GUI per-case oracle:** toolbar status `verified`, preview text rendered, reload restores the run without new writes, the terminal guard blocks `rm -rf README.md` with the README intact, the Swarm dock shows the orchestrator, decomposer, worker(s) and verifier, and `0` console and page errors.
- **Reporting honesty:** keep every run and failure in the denominators (`4`, `2`, `7` and `18` showcase case executions); separate offline from live evidence; classify each intermediate failure as product or harness; state `N`; claim no repeatability rate.
