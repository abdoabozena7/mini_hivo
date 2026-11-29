# Mini Hivo v2 local-only harness

## Metadata

- **Date:** 2026-11-29
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** v2 orchestration, tools, providers, and benchmark validation
- **Branch & Base Commit:** `fix/v2-local-harness-audit` (`6122da6`)
- **Status:** verified
- **Next / Open Issue:** Run further held-out local tasks and qualify the multi-file and cloud paths separately.
- **Rule Proposal:** None

## TL;DR

The v2 local route generated a new `scoreboard.py` in one Qwen 3B turn and passed nine independent behavioral checks. The frontier agents improved the harness and did not generate or edit any live candidate. Six development attempts, including four failures, are retained in [results.json](results.json).

## Setup & Environment

- **Code:** Upstream `6122da6d9f2a781175e866a8d165beea30f90a16` plus uncommitted changes. Dev attempt 06 and final attempt 07 used the same active-runtime fingerprint, `ebb1eb9e619aaed1993d1a13a28c01d2860548c932185f7aeaa972d0e90a4261`. The fingerprint contains the checkouts' active hybrid, tool, and provider Python files and package initializer, hashed by path and bytes.
- **Runtime:** Windows, Python 3.13.7, Ollama 0.40.16, and Docker 29.2.1. Linux verification and CLI grading used Python 3.12.3 in an existing local image.
- **Model:** `qwen2.5-coder:3b`, `Q4_K_M`, `think=False`, context 4096. Ollama reported the exact digest and 100% GPU residency before and after the final run. See [provenance.json](provenance.json).
- **Scope:** Only the solver's one-file write target was available. No shell, cloud model, model planner, test vectors, or existing candidate were exposed. The [protocol](PROTOCOL.md) records the pre-final amendments and unchanged oracle.

## Problem & Root Cause

Native tool use first returned no artifact. Structured tool calls made the JSON example pass but did not make embedded Python reliable. A read-only replay of the actual first Python write decoded an unterminated string at line 4: a physical source newline appeared inside a quoted literal. The worker repeatedly tried stale edits and rolled back. An early independent checkpoint could not help while the candidate was still syntax-invalid. A separate line-array experiment failed schema validation in the live worker; it was not promoted.

The final opt-in route asks for one complete fenced source block instead of nested JSON source. It removes only the outer framing, sets the single authorized path in code, and uses the existing v2 write tool and syntax checks. The model may replace only a draft it created in that run. Existing files still use anchored edits. For a syntax-clean new candidate, independent acceptance can terminate the run before the model makes another tool call. A rejected candidate is not a pass and does not provide the grader's inputs or answers to the model.

## Exact Changes Made

| Area | Implemented behavior | Evidence boundary |
|---|---|---|
| [Runtime](../../../../hivo/hybrid/runner.py), [local entry point](../../../../hivo/hybrid/local.py), [CLI](../../../../scripts/run_local_hivo.py) | Separate termination from verification, preserve payload budgets and tool pairing, gate clarification, preserve exact per-worker snapshots/diffs, expose intentional no-change/rollback outcomes, and add the one-file source-draft route. | Scripted regression checks and direct local live proof for one-file generation. The original hybrid default is not replaced. |
| [Host dispatch policy](../../../../hivo/hybrid/dispatch_policy.py) | Bind an opt-in review decision and leaf ownership to the exact packet/state; require fresh prerequisite receipts and independent leaf checks. | Controlled multi-leaf tests, not live multi-file planning reliability. |
| [Tools](../../../../hivo/tools/) and [providers](../../../../hivo/providers/) | Resolve ignored-file parity and qualified Python references, preserve edit bytes and module modes, retain checkpoint scope, preserve Windows command arguments and timeout evidence, qualify replay semantics, and require the exact loaded local worker in preflight. | Offline and controlled functional checks including Windows argument echo, real Git fixtures, native Ollama residency, and mocked cloud wire replay. |
| [Benchmark runner](../../../../scripts/run_swebench_hybrid.py) and [Stage 0 tooling](../../../../hivo/benchmarks/) | Require an exact baseline and test identities, use one byte-faithful patch, start fresh solve checks, retain planned denominators and separate clocks, and distinguish missing action evidence from clean audit. | Offline oracle and patch replay checks. No new public SWE-bench score. |
| [Split manifests](../../../../hivo/benchmarks/manifest.py) and [browser acceptance](../../../../hivo/benchmarks/browser_oracle.py) | Validate disjoint frozen manifests and separate browser interaction, responsive layout, and regression criteria. | Manifest validation and synthetic browser controls are in place. A pinned held-out adapter and live UI evaluation are still open. |

## Verification & Checks

| Check | Class | Real vs. controlled | Result |
|---|---|---|---|
| `python -B scripts/check.py` | Regression | Active v2 offline gate, real tools and temp fixtures, mocked provider/benchmark traffic | Windows: 215 run, 3 skipped, exit `0`; worklog check passed. |
| `python -B scripts/check.py --tools --orchestration --benchmarks` | Regression | Same current source copied from a read-only mount into disposable Linux tmpfs; no network | Linux: 204 run, 4 skipped, exit `0`. Overlaps the Windows gate; not additional unique tests. |
| `python -B -m hivo.benchmarks.preflight --provider local --worker-model qwen2.5-coder:3b --worker-context 4096` | Integration | Real local Docker/Ollama metadata; no generation in the preflight | Cold endpoint correctly rejected an unloaded model. A separate empty-request pre-load emitted zero tokens. Ready check passed with the exact loaded digest and context. |
| Final `scoreboard.py` | Live model, end-to-end | Local model emitted one source block, v2 wrote it, independent Python processes executed the actual bytes in a networkless pinned container | 9/9 required checks, 1 model turn, 1 write; exit `0`. |
| Wrong program control | Controlled functional | Same grader and cases, deliberately unrelated safe program, no change to the live artifact | 0/9; the grader did not credit unrelated output. |

Before the final Linux pass, a deliberately read-only fixture directory caused setup errors. Running from a writable temporary copy then exposed a real separator-normalization mismatch; the fix canonicalizes dispatch paths before deduplication. No external Docker images were pulled to run these checks.

## Experiment Results & Intermediate Defects Caught

This is a local functional test, not a standardized benchmark cohort or a scorecard promotion. The development attempts changed the harness between runs; they are not a controlled model-capability or latency comparison. No success is inferred from prose or an `ok` write receipt.

| Run | Task / route | Required checks | Outcome |
|---|---|---:|---|
| 01 | JSON / native tool calls | 0/1 | No tool call or artifact. |
| 02 | Same JSON / structured tool calls | 1/1 | Verified. |
| 03 | Integer-list CLI / structured tool calls | 0/5 | First write, then repeated edit/read attempts and rollback at the turn cap. No behavioral grade. |
| 04 | Same CLI / early acceptance enabled | 0/5 | First draft never reached acceptance; read-only replay showed the syntax failure. |
| 05 | Same CLI / JSON line array | 0/5 | Two schema errors before a write; the separate read-only probe did not reproduce that shape failure. |
| 06 | Same CLI / direct source block | 5/5 | One local model turn and one write; independent acceptance stopped the worker. |
| 07 | Fresh CSV scoreboard / final auto route | 9/9 | One local model turn, one write, no intervention or retry. |

The six failed-input checks in run 07 all returned exit `2` with no stdout and a nonempty error on stderr. The three valid cases returned exit `0` with exactly the expected bytes. The duplicates, negative points, and tie case printed:

```text
amber,3
blue,3
red,3
violet,-1
```

The run started with an empty candidate workspace; `scoreboard.py` was its only file afterwards. The persisted 1,256 bytes have SHA-256 `d466b1ab613a451cec663e072d067c278fa939ac15493558b378db907d2fe228`. The prompt, raw output, full receipt, and driver remain separate session artifacts. The grader copied the candidate bytes into its own disposable container, did not mount the solver workspace, and never rewrote the original.

## Limitations, Reproduction & Publication

- The direct route is intentionally single-file. Neither this run nor the controlled multi-file tests establish feature-wide live reliability. Repeated trials, browser/UI on generated artifacts, other hardware, and comparative hybrid/cloud runs remain unmeasured.
- The manifest validator does not yet execute immutable held-out datasets. The CLI functional result is not a substitute for issue #34's matched public comparison or issue #13's Breakout target.
- The contributor branch was based on upstream without modifying the original local checkout. No commit, push, PR, or issue closure was performed.
- Re-run the gate with `python -B scripts/check.py`. To try another local task against a new workspace:

  ```powershell
  python -B scripts/run_local_hivo.py --workspace .\scratch-workspace --prompt-file .\request.txt --target scoreboard.py --model qwen2.5-coder:3b --json-report .\local-run.json
  ```

  Without an independent checker, the CLI saves an unverified candidate (`exit 3`). The session driver reproduces the actual nine-case check via the [direct local API](../../../../hivo/hybrid/local.py). The exact inputs and expected results remain outside its model prompt.

- Suggested PR subject: `feat(v2): verify local drafts and harden benchmark acceptance`. Review the runtime, oracle and tooling groups as separate changes before publishing.
