# Experiment Protocol — `main` Branch Consolidation & Live Verification Audit

> **Provenance note:** this protocol was written down after the three live runs, from the fixed case list, oracles and settings in [`scripts/run_main_live_verification.py`](../../../../scripts/run_main_live_verification.py) and the three retained `results.json` files. It is not a pre-registration. The runner source that produced the reported (`final`) run is pinned by SHA-256 in [`provenance.json`](provenance.json). The two earlier runs (`v1`, `v2`) used earlier runner revisions that were not retained; they are reported as development runs, not as comparable arms.

- **Date:** 2026-12-03
- **Author:** abozena
- **Branch & Base Commit:** `main` (`4a3dc391736fffdb1f4bf42f4fa220427403c243`, uncommitted consolidation changes applied)

## 1. Research / Engineering Question

After consolidating the standalone v2 engine on `main` (streaming providers, opt-in `git_status` / `get_diff` / `manage_process`, the $\kappa$ scorer, obligation/packet checks, and `GIT_CONFIG_*` isolation in the offline gate), does the headless engine still complete real local workflows end to end with two small local Ollama models? Specifically: which of the six cases `M1`–`M6` are verified by an independent host-owned oracle on the installed bytes, and at which verification layer do the failures occur?

## 2. Fixed Inputs & Controlled Variables

- **Benchmark Stage, Suite & Exact Version:** Not a Stage 1+ benchmark. Custom six-case live matrix, `scripts/run_main_live_verification.py` (runner SHA-256 `c5efe50b68c08c22fd9b41336f340ed5384b1d27b0c16f4f50c71ba1a117d17f` for the reported run).
- **Dataset / Task Set:** Fixed case list, no sampling seed, no Dev/Held-Out split (cases are the runner's built-in tasks):
  - `M1` live bilingual (English + Arabic) streaming via `chat_stream`; oracle: both scripts present, no `<think>` leak, first visible token measured from the start of `chat_stream`.
  - `M2` direct single-file CLI synthesis; oracle: valid and invalid CLI arguments in sealed Docker subprocesses.
  - `M3` multi-file dependency DAG (producer/consumer); oracle: leaf checks, CLI integration and dependency substitution in sealed Docker.
  - `M4` targeted brownfield repair of authorized lines 6–7; oracle: exact host byte comparison outside the approved range plus sealed Docker behavior checks.
  - `M5` two-file Python project swarm (`square_core.py`, `cli_squares.py`); oracle: independent valid/invalid CLI invocations in sealed Docker (final scenarios `3 4 0 -> 25`, `2 2 -> 8`, `5 bad -> nonzero exit`, no arguments -> nonzero exit).
  - `M6` interactive three-file web swarm; oracle: sealed Layer 5 Chromium plus a host-authored counter/task smoke sequence on the installed bytes.
- **Model(s) & Endpoint Config:** Loopback Ollama (`http://127.0.0.1:11434`): `qwen2.5-coder:3b` and `qwen3.5:2b-q4_K_M`, each as its own cohort over all six cases; no model fallback, no cloud endpoint, no cloud spend. Digests are recorded in `results.json` (`meta.preflight`).
- **Hardware & Runtime:** Windows 11 Pro, Python 3.13.7, Ollama 0.40.16, Docker 29.2.1, NVIDIA GeForce RTX 3060 Laptop GPU (6144 MiB). Local GPU residency was **not** measured for this run, so latency and tokens/sec are host observations, not a validated residency-controlled KPI.
- **Run Budgets & Pre-Run Cost Estimate:** Local-only, `0` USD. The runner applies the engine's own per-case limits (for example `max_worker_turns = 6` and a `600 s` swarm cap). Observed wall time per full run: about 3–4 minutes.
- **Decontamination, Isolation & Zero-Leakage Controls:** Generated programs run only in the sealed Docker sandbox (image IDs pinned in `meta.preflight.sealed_docker_images`); checkers and expected outputs are host-owned and never enter prompts; each case uses a disposable workspace and only `results.json` is retained. There is no hidden-test or `.git` surface in these cases.

## 3. Hypothesis

The consolidated engine completes the direct, brownfield-repair and streaming cases on both models (`M1`, `M2`, `M4`). Multi-file orchestration (`M3`, `M5`, `M6`) is expected to be the failure boundary for the smaller `qwen3.5:2b-q4_K_M` model, with failures caught by the deterministic layers (syntax, linker, falsifier, integration) rather than passed through silently.

## 4. Procedure

1. Offline gate before and after the documentation update: `python scripts/check.py`. Readiness without inference is available through `python scripts/run_main_live_verification.py --dry-run` (imports, model tags, image IDs).
2. Run the matrix once per output directory (`--output-dir` must be fresh; `results.json` is created exclusively): `v1`, `v2` (development runs) and `final` (reported run).
3. Evaluate every case with its independent host oracle on the exact bytes installed on disk; copy no generated source into the dossier.
4. Preservation rule: all failed cases and all three runs stay in the denominators. The raw outputs remain in gitignored `output/`; [`results.json`](results.json) is a derived summary.

## 5. Acceptance Criteria

- A case is `verified` only when the engine reports success **and** the host oracle passes on the installed artifacts. A completed run, exit code `0` or an engine-reported `completed` alone does not count.
- Report the full denominator (`N=12` case runs per run: 6 cases × 2 models). With `N < 30`, percentages are descriptive only; no statistical claim, no `pass^k` (a single trial per case).
- Separate offline evidence (`python scripts/check.py`) from live evidence, and keep intermediate runner/grader defects visible rather than rewriting history.
