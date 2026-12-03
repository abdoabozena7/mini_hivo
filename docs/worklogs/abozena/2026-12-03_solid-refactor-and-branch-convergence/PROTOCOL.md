# Experiment Protocol — SOLID Refactor of the Desktop Service and Studio Frontend, and Live Re-Verification

> **Provenance note:** this protocol was written down after the three live runs, from the fixed case lists, oracles and settings in [`scripts/run_desktop_live_smoke.py`](../../../../scripts/run_desktop_live_smoke.py), [`scripts/run_gui_live_playwright.py`](../../../../scripts/run_gui_live_playwright.py) and [`apps/studio/e2e/live_ollama.spec.ts`](../../../../apps/studio/e2e/live_ollama.spec.ts) and the three retained raw result files. It is not a pre-registration. The runner and spec SHA-256 values are pinned in [`provenance.json`](provenance.json) and in `results.json` (`meta.runs`).

- **Date:** 2026-12-03
- **Author:** abozena
- **Branch & Base Commit:** `feat/orchcode-ui-port` (`a08ce6496d3f92986459eebfb90492522b802ecb`, uncommitted refactor changes applied)

## 1. Research / Engineering Question

After splitting `hivo/desktop/runtime_service.py` into five single-responsibility modules and `apps/studio/src/app/` into helper, card, overlay, swarm and projection modules, do the unchanged Desktop API journeys (`7` cases, `0A`–`5` including the `swarm` route and sidecar-restart recovery) and the unchanged Chromium GUI journeys (`2` cases) still end `verified` against a real local Ollama worker, judged by independent host-owned oracles?

## 2. Fixed Inputs & Controlled Variables

- **Benchmark Stage, Suite & Exact Version:** Not a Stage 1+ benchmark. Fixed case lists of the two runners above (Desktop runner SHA-256 `6bb0a78a8eef0e501823c601da801efd5edba565069358aa8ac0cce447190fb8`; GUI runner SHA-256 `834d06a8558ca8c438aa79d9b51bfe97626a9005f963e77e19487f33c997860b`; GUI spec SHA-256 `6b717346fa8f99426634f3e023784f3265eec93081c47fe3cfea7dcc080a72ce`).
- **Dataset / Task Set:** No sampling seed and no Dev/Held-Out split. The case prompts are listed verbatim in `results.json` (`meta.prompts`):
  - `0A` English hello-world HTML; `0B` Arabic hello-world HTML; `1` Arabic three-file to-do web app (task creation, reload, reopen); `2` brownfield `select` filter edit with two protected files and one approval; `3` Python CLI counting `items` (`valid_three`, `valid_one`, `corrupt_input` oracles); `4` brownfield `--json` flag with two protected files and one approval; `5` `mode="swarm"` two-file Python project (`valid_3_4`, `valid_2_2`, `non_integer`, `missing_arguments` oracles).
  - GUI: `case1_english_hello` and `case2_arabic_hello` through real Chromium, the real `http_server` and Ollama.
- **Model(s) & Endpoint Config:** Loopback Ollama (`http://127.0.0.1:11434`) `qwen2.5-coder:3b`, `think=False`, local-only route; no cloud planner, no cloud key, no fallback model.
- **Hardware & Runtime:** Windows 11 Pro x64, Python 3.13.7, Node v22.18.0, Ollama 0.40.16, Docker 29.2.1 (image `hivo-offline-rg-audit:6122da6`), Playwright Chromium 151.0.7922.34, NVIDIA GeForce RTX 3060 Laptop GPU (`6144 MiB`). Local GPU residency is a **controlled variable**: a run is valid for latency/timeout interpretation only if the worker is verified `100%` GPU (see §5).
- **Run Budgets & Pre-Run Cost Estimate:** Local-only, `0` USD. Desktop runner `--timeout-seconds 360` per case; GUI turn timeout `900 s`. No cloud calls.
- **Decontamination, Isolation & Zero-Leakage Controls:** Each case uses a disposable workspace and a fresh AppData directory under a new `output/` run directory; Python behavior is verified in the networkless Docker sandbox, web behavior in headless Chromium; checkers and expected outputs are host-owned and never enter prompts. There is no hidden-test or `.git` surface in these cases.

## 3. Hypothesis

The refactor moves code without changing behavior, so all `7` Desktop journeys and both GUI journeys end `verified`. Any failure should be attributable to host or model conditions rather than the moved code; the earliest failure boundary is expected to be the longest generation, the `swarm` case (`5`).

## 4. Procedure

1. Pre-flight: offline checks (`python scripts/check.py`, Vitest, `cargo test`) and the runners' own preflight (Ollama model present, Docker image present, Chromium launchable).
2. Run the Desktop API journeys once into a fresh output directory (`output/desktop-live-solid-7cases`, the **cold** run).
3. If a case fails, trace it to its earliest failing boundary and check host telemetry before attributing a cause. After an infrastructure cause is found and removed, re-run **all** `7` cases into a new directory (`output/desktop-live-solid-7cases-warm`, the **warm** run) rather than only the failed case.
4. Run the GUI journeys once into a fresh output directory (`output/gui-live-solid-2cases`).
5. Preservation rule: the cold run, including its failure, stays in the reported denominators; raw outputs stay in gitignored `output/` and `results.json` is a sanitized derivative.

## 5. Acceptance Criteria

- **Per-case oracle:** the service must reach terminal `verified` with `runtime_verification_status = verified_passed`; the independent host verifier must pass (`entry_html`, `initial_load`, `expected_text`, `browser_health`, and for case `1` also `task_creation`, `reload`, `reopen`; for cases `3`–`5` the sealed-Docker CLI oracle exit codes; for cases `2` and `4` the protected files must be byte-identical); the post-restart check must report the same run status. GUI: toolbar status `verified`, preview text rendered, reload restores the run without new writes, `0` console and page errors.
- **Host validity:** the worker must be verified resident on `100%` GPU before a run is interpreted for latency or timeouts; a run with a VRAM/CPU spill is reported with its result but not used as a latency or product-quality KPI.
- **Reporting honesty:** report offline vs. live evidence separately; keep every run and failure in the denominators; state `N` (`7`, `7`, `2`); classify failures with the six-bucket triage of `dev_rules/benchmarking_rules.md` §5; claim no repeatability rate.
