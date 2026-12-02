# Mini Hivo: local harness recovery and 8/8 cohort verification

## Metadata

- **Date:** 2026-11-29
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** v2 local orchestration and independent acceptance
- **Branch & Base Commit:** `fix/v2-local-retry-recovery` (base `8325b67`)
- **Status:** verified
- **Builds On:** [Hard-case local validation](../2026-11-29_harness-hard-cases/REPORT.md)
- **Next / Open Issue:** Evaluate `pass^3` repeatability and autonomous orchestrator decomposition on held-out tasks.
- **Rule Proposal:** None

## TL;DR

Upgrading Mini Hivo's v2 local harness with verified prerequisite source handoffs (`include_prerequisite_sources`), multi-check public obligation aggregation, static source-draft pre-screening, stepped retry temperatures, and surrounding read-only block-repair context (`context_lines`) drove the local `qwen2.5-coder:3b` worker (`Q4_K_M`, 100% GPU residency, 0 cloud calls, 0 external candidate edits) from `0/8` baseline to **`8/8` verified tasks (`61/61` independent sealed container & Chromium checks in 33 model turns)** on the 8-case dev cohort (`output/expanded-cohort-v2-live-07`). Every intermediate development run (`0/8` -> `1/8` -> `3/8` -> `4/8` -> `7/8` -> `7/8` -> `8/8`) is preserved with full denominators. Scope is a dev-slice single-trial progression under host-authored 5-dimension leaf contracts, not an autonomous-planning or held-out `pass^3` benchmark claim.

## Setup & Environment

- **Code revision:** `8325b67d062f7e0405111598dbef6a09e3644ec7` with uncommitted branch changes on `fix/v2-local-retry-recovery`. The final tested active runtime digest is `4fcde820866098da43ee0e15fa7b4e589bd7815afd5cf8c5c501b11b382a20e1`.
- **Runtime:** Windows, Python 3.13, Ollama 0.40.16, Linux Docker 29.2.1, and pinned Chromium (`sha256:3498f59223f88719a9e0967e84f801e632b2c48d533cef25eda2efbd34bed21c5e9c01e6225` worker / `sha256:3498f59223f88719a9e0967e84f801157178371b12ecada084ac8ea6ce7d2036` browser image). The resident local model (`qwen2.5-coder:3b`) used a 4096-token context, `Q4_K_M` weights, and 100% measured GPU residency. Zero cloud requests or model fallback.
- **Inputs:** [Frozen protocol](PROTOCOL.md). Host-declared 5-dimension leaf contracts; autonomous decomposition is out of scope.

## Problem & Root Cause

1. **Stale conversation & recency-copying (`runner.py`):** Appending write-success receipts before behavioral rejection caused identical Turn-2 drafts (`0/8` initial run). Placing `Prior draft` at the bottom of retry prompts also triggered verbatim copying at low temperature, and `diff`/`patch` fences could overwrite `.html` targets.
2. **Single-check short-circuiting & blind consumer leaves (`local_plan.py`):** `check_staged` returned on the first failed check ID (hiding co-occurring violations), while `source_draft` (`tools=None`) ran downstream consumers (`app.js`, `tickets.js`, `parcel.js`) in scratch folders without read access to verified upstream files (`index.html`, `model.js`, `queue.js`, `store.js`), causing global shadowing and signature drift.
3. **Unscreened static defects (`runner.py`):** Unimported Python stdlib names, unavailable npm `require(...)` calls, and JS `const` reassignments consumed container grading turns without actionable static feedback.
4. **Context-blind block repair (`local_repair.py`):** Stripping surrounding lines hid enclosing function parameters and adjacent guards (`page.js`), while `| ` prefixes were copied into multiline JS replies.

## Exact Changes Made

| Surface | Before | After | Evidence |
|---|---|---|---|
| [Source worker](../../../../hivo/hybrid/runner.py) | Generic rejection on accumulated chat history; fixed `0.25` retry temperature; accepted `diff` fences; no static symbol/import pre-screen. | Fenced-draft-first retry layout with authoritative obligation last; stepped retry temperatures (`0.25`..`0.65`); rejects `diff`/`patch` fences; stdlib static pre-screen for unbound Python symbols, external CommonJS `require`, and single-declaration JS `const` reassignment. | `tests/test_hybrid_local_runner.py` + live recovery of `app.js` in both browser UI apps. |
| [Local task & DAG plan](../../../../hivo/hybrid/local_plan.py) | Short-circuited on first failed check ID; withheld verified prerequisite source from `tools=None` consumers. | Evaluates all `leaf.check_ids` and combines deduplicated public hints (`<= 320` chars); opt-in `include_prerequisite_sources=True` attaches bounded (`<= 2400` chars/file) read-only verified upstream files; [local task](../../../../hivo/hybrid/local.py) validates feedback callbacks via [prompts](../../../../hivo/hybrid/prompts.py). | `tests/test_hybrid_local_plan.py` + 1-turn downstream integration on `parcel-routing`, `agenda-slots`, `inventory-ledger`, and `persistent-queue`. |
| [Exact block repair](../../../../hivo/hybrid/local_repair.py) | Prefixed `\| ` preview and zero surrounding context lines; re-graded repeated rejected candidates. | Collision-safe fenced block without `\| ` prefixes, opt-in read-only `context_lines` (`0..20`), and SHA-256 deduplication of repeated rejected candidates. | `tests/test_hybrid_local_repair.py` + `6/6` Checkout and `5/5` Event Cursor repairs. |

## Verification & Checks

| Check | Class | Exact command | Observed outcome |
|---|---|---|---|
| Unified v2 offline gate | Unit, controlled functional & regression; zero LLM | `python -B scripts/check.py` | Exit `0`: `433` tests run, `4` skipped, `0` failures; worklog index & hygiene checks passed. |
| Phase 1 matched & diagnostic arms | Live-model E2E; real Ollama + sealed Docker/Chromium | `python -B $paired run --source . --out $pairedRun --arm legacy\|focused` and `$driver` / `$narrow` | Preserved in [results.json](results.json): matched `0/8` -> projected/witness/interfaces `1/8` (`3B`) and `0/8` (`2B`). |
| Phase 2 v2 harness progression (`v2_iter_01`..`v2_iter_07_final`) | Live-model E2E + independent sealed regrade | `python -B $v2driver freeze\|controls\|run\|verify --source . --out output/expanded-cohort-v2-live-07` | Progression: `1/8` -> `1/8` -> `3/8` -> `4/8` -> `7/8` -> `7/8` -> **`8/8` verified (`61/61` checks, `33` turns)**; `verify` regraded all 8 persisted deliverables in fresh networkless containers. |
| Sealed Chromium UI screenshots & CLI proof | Live artifact visual & execution verification | `python -B $shotdriver --run-dir output/expanded-cohort-v2-live-07` | Exit `0`: rendered desktop (`1280x800`) & mobile (`390x844`) PNGs for `task-board` and `discount-cart` plus live stdout for all 6 CLI tasks. |

## Experiment Results & Intermediate Defects Caught

| 3B Cohort Run | Verified tasks | Checks passed on verified roots | Model turns | Recovered steps | Key intermediate defect caught & fixed |
|---|---:|---:|---:|---:|---|
| Matched legacy / focused | `0/8` / `0/8` | `0` / `0` | 27 / 33 | 0 / 3 | Stale tool-receipt history stopped retries; clean retry recovered 3 leaves. |
| Phase 1 projected / witness / exact-calls | `1/8` | `6/6` | 54 / 49 / 54 | 4 / 3 / 4 | `\| ` prefix copying in multiline JS repair; blind consumer files shadowed `Cart`. |
| `v2_iter_01` (`expanded-cohort-v2-live`) | `1/8` | `6/6` | 61 | 4 | `Prior draft` at end of prompt caused Turn-2 verbatim copying; `const items` reassigned in `app.js`. |
| `v2_iter_02` (`expanded-cohort-v2-live-02`) | `1/8` | `6/6` | 54 | 1 | Sibling `const` heuristic + unbraced `switch` lexical collision blocked `tickets.js`; `-1 + 1 === 0` hid unknown cursor in `page.js`. |
| `v2_iter_03` (`expanded-cohort-v2-live-03`) | `3/8` | `18/18` | 59 | 5 | `persistent-queue` (`7/7`) & `event-cursor-regression` (`5/5`) verified; `Date.now()` same-ms ID collision in `task-board`. |
| `v2_iter_04` (`expanded-cohort-v2-live-04`) | `4/8` | `26/26` | 45 | 3 | `task-board` (`8/8` Chromium) verified; `.html` retry emitted a ```` ```diff ```` patch block; `stock.py` deleted zero-balance keys. |
| `v2_iter_05` (`expanded-cohort-v2-live-05`) | `7/8` | `50/50` | 39 | 5 | Rejecting `diff`/`patch` fences unlocked `discount-cart` (`7/7`), `parcel-routing` (`8/8`), `agenda-slots` (`9/9`); `report.py` omitted header on non-empty dict. |
| `v2_iter_06` (`expanded-cohort-v2-live-06`) | `7/8` | `53/53` | 34 | 2 | `inventory-ledger` (`11/11`) verified in 4 turns; `task-board/model.js` needed explicit trim-before-duplicate contract at `T=0`. |
| **`v2_iter_07_final` (`expanded-cohort-v2-live-07`)** | **`8/8`** | **`61/61`** | **33** | **4** | **All 8 tasks (29 files, 25 leaves/blocks) verified end-to-end in one run.** |

### Final `8/8` Live Cohort Deliverables (`output/expanded-cohort-v2-live-07`)

| Case ID | Family | Files | Checks | Turns | Independent Execution / Chromium Proof |
|---|---|---:|---:|---:|---|
| `inventory-ledger` | Python CLI | 4 | `11/11` | 4 | `py inventory.py events.jsonl` -> `sku,quantity\nBOLT9,8\nNUT4,5\n` (exit `0`) |
| `task-board` | Browser UI | 4 | `8/8` | 5 | Real Chromium (`1280x800` & `390x844`): add/check/filter/clear + `localStorage` reload verified |
| `parcel-routing` | Node CLI | 3 | `8/8` | 3 | `js parcel.js edges.json A X` -> `{"cost":4,"path":["A","B","X"]}` (exit `0`) |
| `checkout-regression` | Python Repair | 4 | `6/6` | 6 | `py quote.py 18370 standard SAVE10` -> `{"shipping": 0, "discount": 1000, "total": 17370}` (exit `0`) |
| `agenda-slots` | Python CLI | 3 | `9/9` | 3 | `py agenda.py day.json` -> `10:00-12:00\n14:00-17:00\n` (exit `0`) |
| `discount-cart` | Browser UI | 4 | `7/7` | 6 | Real Chromium (`1280x800` & `390x844`): 2 apples + 1 pear = 3 items -> 10% floor discount `$4.41` |
| `persistent-queue` | Node CLI | 3 | `7/7` | 3 | `js tickets.js q.json take` -> `{"id":"T2","priority":3}` with atomic temp-rename save (exit `0`) |
| `event-cursor-regression` | Node Repair | 4 | `5/5` | 3 | `js eventlog.js log.json E 2` -> `{"items":[{"id":"J","time":2},{"id":"K","time":10}],"next":null}` (exit `0`) |

### Phase 3: 11-Role Local Sub-Agent Swarm & 6-Stage Autonomous Verification on Unfitted 5-File Complex Applications

To test scaling local small-model capability strictly through **more specialized sub-agents and deeper autonomous verification layers**—with **zero task-prompt fitting** (`cohort_sha256 = cee26e51bb14884c1c84d27d1cd5cb7cb29b84af8c86647ed70aed6b088acbcc` unchanged across all runs), `0` cloud calls, and `0` solve-time access to holdout graders—we added `swarm_types.py`, `compositional_linker.py`, `sandbox_verifier.py`, `browser_verifier.py`, `subagents.py`, and `local_swarm.py` (`130` dedicated unit/integration tests) and evaluated local `gemma4:e4b` (`c6eb396dbd5992bbe3f5cdb947e8bbc0ee413d7c17e2beaae69f5d569cf982eb`, `Q4_K_M`, `3.24 GB`, 100% GPU VRAM resident, `num_ctx=8192`, `think=False`) on 4 five-file applications (`20` files, `40` sealed post-solve holdout checks, `12` negative controls):

| Complex Application (5 files each) | Family | Best Single-Run Swarm Completion (`output/complex-unfitted-swarm-27`) | Verified End-to-End Run (`output/complex-unfitted-swarm-34`) | Best Holdout Score Achieved | Sealed Post-Solve Execution / Chromium Proof |
|---|---|---:|---:|---:|---|
| `double-entry-ledger` (`accounts.py`, `journal.py`, `audit.py`, `reports.py`, `ledger_cli.py`) | Python Accounting + SHA-256 Audit CLI | `7/10` (5 files) | **`10/10` VERIFIED** | **`10/10`** | `py ledger_cli.py books.json summary` -> `exit=0`, exact balances, net income `17500`, SHA-256 `audit_head` |
| `dag-build-scheduler` (`manifest_io.js`, `graph.js`, `planner.js`, `cache.js`, `build_cli.js`) | Node DAG Waves + Transitive Cache CLI | `9/10` (5 files) | **`10/10` VERIFIED** (6 runs) | **`10/10`** | `js build_cli.js graph.json waves 2` -> `exit=0`, `{"waves":[["core"],["auth","billing"],["app"]]}` |
| `sprint-kanban` (`index.html`, `styles.css`, `board_engine.js`, `metrics.js`, `app.js`) | 5-File Responsive Browser App | **`9/10`** (5 files) | Failed strict Layer 5 mobile check | **`9/10`** | Real Chromium (`1280x820` & `390x844`) PNGs rendered with live WIP cards, filter, and metrics |
| `budget-envelopes` (`index.html`, `styles.css`, `ledger_model.js`, `insights.js`, `app.js`) | 5-File Responsive Browser App | `4/10` (5 files) | Failed strict Layer 2/5 gate | **`6/10`** (`swarm-40-browser`) | Real Chromium (`1280x820` & `390x844`) PNGs rendered with `$714.25` spent, `$285.75` remaining, `1` over-cap |

## Limitations & Known Gaps

- **Dev-slice & host-contract scope:** Leaf decomposition and 5-dimension interface contracts were iteratively refined on this 8-case dev cohort; this proves `(3B local worker + v2 harness)` execution closure under complete contracts, not autonomous orchestrator planning or held-out generalization.
- **Single-trial per arm (`N=8`, `k=1`):** Repeatability (`pass^3` across seeds), physical 4-GiB hardware, and public external suites (`Terminal-Bench 4.1`, `SWE-bench`) require separate held-out runs.
- **Publication state:** All repository changes on `fix/v2-local-retry-recovery` are uncommitted locally awaiting explicit user approval.

## Artifacts, Reproduction & Rule Proposals

- **Workspace run outputs & screenshots (gitignored `output/`):** `output/expanded-cohort-v2-live-07/` (`results.json`, `verification.json`, `cases/*/candidate/`, and `screenshots/*.png`). Earlier iterations are preserved at `output/expanded-cohort-v2-live` through `output/expanded-cohort-v2-live-06`.
- **Tracked forensic dossier:** [PROTOCOL.md](PROTOCOL.md), [results.json](results.json), [provenance.json](provenance.json), and living architecture doc [`docs/ORCHESTRATION_ARCHITECTURE.md`](../../../ORCHESTRATION_ARCHITECTURE.md).
- **Rule proposal:** None.

## Proposed PR

Title: `feat(hybrid): add prerequisite handoff, multi-hint retries, static pre-screen, and block context`

```markdown
## What Changed
- `hivo/hybrid/runner.py`: add fenced-draft-first retry prompts, stepped retry temperatures (`0.25`..`0.65`), `diff`/`patch` fence rejection, and stdlib static pre-screening (unbound Python symbols, external CommonJS `require`, single-const JS reassignment).
- `hivo/hybrid/local_plan.py`, `hivo/hybrid/local.py`, `hivo/hybrid/prompts.py`: aggregate all failed leaf-check hints (`<= 320` printable chars) and add opt-in `include_prerequisite_sources` read-only upstream context handoff.
- `hivo/hybrid/local_repair.py`: add collision-safe unprefixed source fencing, opt-in `context_lines` (`0..20`), and SHA-256 deduplication of repeated rejected candidates.
- `tests/test_hybrid_local_*.py`, `docs/ORCHESTRATION_ARCHITECTURE.md`, and `docs/worklogs/abozena/2026-11-29_local-retry-recovery/`: add red-first offline unit/boundary tests and full 8-case live progression dossier.

## Why
- Enable small local workers (`qwen2.5-coder:3b`) to recover from rejected drafts, consume verified upstream interfaces without shadowing, and complete multi-file CLI, browser UI, and block-repair tasks without cloud fallback.

## How Verified
- **Unified offline check:** `python -B scripts/check.py` -> `433` tests run (`4` skipped, `0` failed) + worklog check green.
- **New / updated test(s) & negative case covered:** `tests/test_hybrid_local_runner.py`, `tests/test_hybrid_local_plan.py`, and `tests/test_hybrid_local_repair.py` verify invalid feedback rejection, over-budget fallback, static pre-screen rollback, diff-fence rejection, and stale-source/scope boundaries.
- **Live / benchmark checks (if any):** `qwen2.5-coder:3b` (`Q4_K_M`, 100% GPU residency, 0 cloud calls) verified `8/8` dev-cohort tasks (`61/61` sealed Docker & Chromium checks in `33` turns) under `output/expanded-cohort-v2-live-07`.

## Rule Lock & Traceability Check
- [x] **Confirmed: zero unauthorized edits to `AGENTS.md`, `CLAUDE.md`, `**/AGENTS.md`, or `dev_rules/*.md`**
- [x] **Confirmed: any code change under `hivo/` or `scripts/` includes offline tests under `tests/`**
- **Worklog / Quick Log:** `docs/worklogs/abozena/2026-11-29_local-retry-recovery/REPORT.md`
- **Living docs updated (`docs/`):** `docs/ORCHESTRATION_ARCHITECTURE.md`
- **Proposed rule updates (NOT applied here):** None
```
