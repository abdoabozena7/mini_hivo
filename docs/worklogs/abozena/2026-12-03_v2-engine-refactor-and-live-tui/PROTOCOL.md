# Experiment Protocol — v2 Engine Refactor Regression & Live TUI Verification

> **Provenance note:** this protocol was written after the live runs, from the fixed case lists and oracles in [`scripts/run_tui_live_smoke.py`](../../../../scripts/run_tui_live_smoke.py) and [`scripts/run_main_live_verification.py`](../../../../scripts/run_main_live_verification.py) and from the three retained `results.json` files. It is not a pre-registration. Runner SHA-256 values are in [`provenance.json`](provenance.json). The change between Run 1 and Run 2 (the single-fenced-block fix) was made *after* seeing Run 1, so Run 2 is a post-fix confirmation run, not an independent arm.

- **Date:** 2026-12-03
- **Author:** abozena
- **Branch & Base Commit:** `refactor/v2-engine-and-tui` (`3887c51fa62609451e35c2bb3bf2c0ae4d9c7ccd`, uncommitted refactor and TUI changes applied)

## 1. Research / Engineering Question

After splitting `compositional_linker.py` and `runner.py` into SOLID submodules, adding structured trace keys and `event_callback`, and adding the `hivo/tui/` terminal shell: (a) does the offline gate still pass, (b) do the TUI's four live workflows complete on a local model with independent host oracles, and (c) does the live `M1`–`M6` matrix on `qwen2.5-coder:3b` still verify, and if a case fails, does the new per-turn trace identify the earliest failing turn?

## 2. Fixed Inputs & Controlled Variables

- **Benchmark Stage, Suite & Exact Version:** Not a Stage 1+ benchmark. Two custom live suites: the TUI smoke `T1`–`T4` (runner SHA-256 `19895964f85a00ed87c570f7c6a810fd1162c1212dd74d6d974c451237b93f26`) and the `main` live matrix `M1`–`M6` (runner SHA-256 `043455ca4ae311dfb013e58b1e75abc40416e68c30b049d469c5b74e9a7054c8`, identical in both runs).
- **Dataset / Task Set:** Fixed case lists, no sampling seed, no Dev/Held-Out split.
  - `T1` `--doctor` and `--sessions` through the real CLI; oracle: both exit `0`, doctor `ok=true`, no files in the isolated workspace.
  - `T2` live streaming chat (`chat` mode); oracle: exit `0`, at least `2` streamed chunks, no `<think>` tag in the response, one completed turn in SQLite and one JSONL trace, empty workspace. The oracle does **not** assert English or Arabic content.
  - `T3` `single_file` mode creating `math_tool.py`; oracle: independent host Python subprocess checking `cube(3) == 27`, `cube(-2) == -8`, `cube(0) == 0`, and that only the authorized file exists.
  - `T4` `swarm` mode building a two-file CLI (`core_ops.py`, `app_cli.py`) followed by a session resume; oracle: live progress events, independent valid/invalid CLI subprocess runs of `app_cli.py`, and `--sessions` / `--session` resume with `2` completed turns in SQLite.
  - `M1`–`M6`: as defined in the [earlier protocol](../2026-12-03_main-branch-consolidation-and-live-audit/PROTOCOL.md) (`M1` bilingual streaming, `M2` single-file CLI, `M3` multi-file DAG, `M4` brownfield line repair, `M5` Python swarm, `M6` Chromium web swarm), with sealed Docker/Chromium host oracles.
- **Model(s) & Endpoint Config:** Loopback Ollama (`http://127.0.0.1:11434`) `qwen2.5-coder:3b` only (digest in each `results.json`); no fallback, no cloud endpoint, `0` USD. `qwen3.5:2b-q4_K_M` was not run.
- **Hardware & Runtime:** Windows 11 Pro, Python 3.13.7, Ollama 0.40.16, Docker 29.2.1, NVIDIA GeForce RTX 3060 Laptop GPU (6144 MiB). `100%` GPU residency was observed by the maintainer with `ollama ps` during the runs; it is not captured in any `results.json`.
- **Run Budgets & Pre-Run Cost Estimate:** Local-only, `0` USD. The TUI smoke applies `--timeout-sec` (default `300`) per CLI subprocess. The `M3` leaf budget is `8` worker turns in both matrix runs.
- **Decontamination, Isolation & Zero-Leakage Controls:** Oracles and expected outputs are host-owned and never enter prompts; generated programs run only in sealed Docker (matrix) or a host subprocess in a disposable workspace (TUI smoke); each TUI case uses its own workspace and an external state directory.

## 3. Hypothesis

The refactor is behavior-preserving, so the five matrix cases that verified on `qwen2.5-coder:3b` before it (`M1`, `M2`, `M4`, `M5`, `M6`) still verify. `M3` was the open failure from the previous dossier; the new `seq`/`elapsed_ms`/`reason` trace should show which turn first fails. The TUI smoke cases are expected to verify because they drive the same engine entry points.

## 4. Procedure

1. Offline gate: `python scripts/check.py` (unit, integration and regression stage, then the worklog check).
2. TUI live smoke once into a fresh output directory: `python scripts/run_tui_live_smoke.py --output-dir output/tui-live-smoke-v1 --model qwen2.5-coder:3b`.
3. Live matrix, Run 1 (`output/main-live-refactored-3b`), inspect the retained `worker_trace` of any failed case.
4. If a defect is proven from the trace and reproduced offline, add the smallest fix plus a red-first regression test, then Run 2 (`output/main-live-refactored-3b-v2`) into a fresh directory with the same runner.
5. Preservation rule: both matrix runs and the smoke run stay in the denominators; raw outputs remain in gitignored `output/`; [`results.json`](results.json) is a derived, path-sanitized summary.

## 5. Acceptance Criteria

- A case is `verified` only when the engine reports success **and** the host oracle passes on the installed artifacts. Exit code `0`, a completed run or `completed` alone does not count.
- Report the full denominators: offline `568` run / `0` failures / `4` skipped; TUI smoke `N=4`; matrix `N=6` per run, `2` runs. With `N < 30`, percentages are descriptive only; no `pass^k`, no significance claim.
- Keep offline evidence (`scripts/check.py`) separate from live evidence, and keep the Run 1 failure and the fix between runs visible.
