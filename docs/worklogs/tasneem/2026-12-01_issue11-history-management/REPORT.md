# Issue #11 — Protocol-Aware History Management Through Live Run 13

## Metadata
- **Date:** 2026-12-01
- **Author:** tasneem
- **Type:** experiment
- **Subsystem:** hivo/hybrid / hivo/providers / context retention
- **Branch & Base Commit:** `tasneem/issue11-history-management` (base `6122da6d9f2a781175e866a8d165beea30f90a16`)
- **Status:** partial
- **Builds On:** [Original four-run Neon Breakout experiment](../../kareem/2026-11-27_breakout-visual-repair-hybrid-ablation/REPORT.md).
- **Next / Open Issue:** Useful context accumulation and real Worker dispatch remain unverified; source eviction and optional-cache allocation remain limitations.
- **Rule Proposal:** None; rule files unchanged.

## TL;DR
Full serialized-message accounting, protocol-aware compaction and configurable final-request guards are implemented in the frozen Run 13 source. Nine real-model diagnostic attempts preserve all failures; Runs 12 and 13 completed without history overflow or HTTP 413 but neither dispatched a Worker. Run 13 created a seven-step plan and delivered useful source before the local quota safeguard stopped further calls. The independent application oracle remained **0/10**; no full-task acceptance or general reliability is established.

## Research Question & Hypotheses
Can bounded, protocol-valid model requests retain enough task evidence for sustained inspection, planning and scoped delegation without silently exceeding request limits?

- **H1:** Complete serialized accounting and final-payload guards prevent avoidable oversized transmission while preserving protocol structure. Offline controls support the implementation. Runs 12–13 demonstrate bounded live transport over their executed turns, not an absolute guarantee against provider rejection.
- **H2:** Task-relevant source/plan retention supports natural Worker progression. This was **not demonstrated**: zero dispatches across nine attempts.

The original baseline counts only message content and can omit bulky assistant arguments from its ceiling. The treatment is reconstructed from the source/test snapshots captured at Run 13 startup, not from the current development checkout. [Source manifest](artifacts/source-manifest.json) records original and canonical-LF hashes.

## Setup & Environment
- One frozen three-file Neon Breakout repair task, nine sequential attempts (Runs005–013), each with a fresh workspace and the independent 10-check Node oracle outside it. These are development diagnostics, not randomized A/B trials or a held-out score.
- Real Groq `qwen/qwen3.8-27b`, medium/parsed reasoning, temperature0, output2048. Ollama `qwen3.5:2b-q4_K_M`, context4096, thinking disabled, output2048, configured and GPU-loaded. Worker inference was never reached.
- Windows / Python 3.12.14. GPU residency was checked for loading, not inferred to prove Worker execution. Historical hardware/runtime details are limited to preserved preflight metadata.
- Final configuration:24 Orchestrator turns,6 Worker turns,10 dispatches,360seconds; history14K/10K characters; final bodies18K/5K characters; input estimates6K/1.8K. A separate40K reported-plus-reserved cloud safeguard bounded campaigns; initial accumulated usage for each attempt is recorded in its artifact.
- Original prompt/fixture unchanged. Local host execution was not Docker-sealed. Network isolation, orphan-history decontamination and fresh grading-container guarantees are not established; these results are ineligible for leaderboard promotion.
- [Protocol and reproduction commands](PROTOCOL.md); exact per-run configurations and source identities are in `artifacts/run-005.json` through `run-013.json`.

## Problem & Root Cause
The original compactor measured `content` alone, excluding serialized `assistant.tool_calls`. The originating experiment recorded HTTP 413 at7,016/7,000 and7,373/7,000 reported ITPM; aggressive8K compression also accompanied a13-turn reread loop. The exact causal contribution of every original request field is not reconstructed here.

The continuation exposed additional confirmed treatment defects: whole protected read batches could not fit; bare-JSON projection missed production untrusted wrappers; failed inspection feedback could pin old grounding; and search outcomes were not initially handled as current source. Later allocation preserved optional cache at the expense of fresh source and could relocate explicit continuations. Run 12 request6 contained1,343 cache characters but32 source characters; requested CSS43–144 was delivered as89–98. Shrink-only allocation also left capacity unused after cache removal.

The frozen Run 13 treatment prioritizes fresh source, preserves requested range starts and refills from original observations. It still evicts older evidence under pressure and treats some optional cache as a complete message. Neither source retention nor model noncompliance has been established as the sole cause of non-dispatch.

## Exact Changes Made
| Source | Implementation | Safety boundary |
| --- | --- | --- |
| [history.py](../../../../hivo/hybrid/history.py) / `compact_history` | Count normalized serialized messages; validate native/adapted exchanges; retain root, current plan and authoritative outcomes; compact complete groups and valid source views; report irreducible overflow | No fabricated tool result, broken pair or silent protocol slicing; raw transcript unchanged |
| [history_policy.py](../../../../hivo/hybrid/history_policy.py) | Shared outcome retention, canonical ledger for eligible older exchanges, bounded diagnostic receipts, source/discovery projection and refill | Unknown/malformed verification does not manufacture success; different verification identities do not erase failures |
| Same / `source_read_view`, `refill_source_details` | Preserve contiguous requested read prefixes, complete anchors and truthful line/count metadata; expand search/discovery views within the actual final-request predicate | Partial evidence remains explicit; lexical task selection is confined to optional cache, not a replacement read interval |
| [runner.py](../../../../hivo/hybrid/runner.py) | Shared per-role projection; request/floor telemetry; optional role budgets; explicit history errors; context recovery requires a model-authored active plan before further inspection after lossy projection | This planning gate is an intentional orchestration intervention, not mutation authority. Existing Worker fencing and rollback remain |
| [prompts.py](../../../../hivo/hybrid/prompts.py) | Partial-view/inventory guidance supplements existing one-step planning/delegation instructions | Guidance is not proof of understanding or execution |
| [clients.py](../../../../hivo/providers/clients.py), [types.py](../../../../hivo/providers/types.py) | Final body measurement/guard including arguments, schemas, formats and configured fields; `RequestBudget` / `RequestSize` | Exact bytes/characters versus approximate tokens remain distinct. Existing retries/deadlines preserved;413 remains explicit |
| Tests in original `tests/` locations | History, allocation, lifecycle, runner and provider positive/negative controls | Scripted responses remain labeled offline; no claim of real Worker success |

Token estimate: `ceil(UTF8_bytes /3 *1.15)`. The6K value is a local experimental guard, not a universal model context limit. The latest complete exchange remains protocol-native in this frozen implementation; protected authority cannot be discarded to manufacture fit.

## Experiment Results & Intermediate Defects Caught
| Run | Successful cloud responses | Plan steps | Seconds | Final status | Observed boundary |
| --- | ---: | ---: | ---: | --- | --- |
| 005 | 2 | 0 | 2.344 | history_error | Protected three-read exchange exceeded the new request/history floor. |
| 006 | 2 | 0 | 1.937 | history_error | Production wrapped observations were not handled by the first source projector. |
| 007 | 6 | 0 | 137.766 | provider_error | Bounded reads reached the provider; repeated inspection continued until the local quota guard. |
| 008 | 8 | 0 | 197.812 | provider_error | Inventory/index delivery did not produce useful task progression; local quota guard. |
| 009 | 3 | 0 | 6.062 | history_error | Source retention/projection floor stopped execution before planning. |
| 010 | 4 | 7 | 39.938 | history_error | A real seven-step plan was created, followed by a post-plan history floor. |
| 011 | 7 | 7 | 168.062 | history_error | Plan recovery continued; search grounding/context caused another history floor. |
| 012 | 9 | 7 | 222.781 | provider_error | No history overflow or HTTP 413; source starvation and relocated continuations remained. |
| 013 | 8 | 7 | 196.156 | provider_error | No history overflow or HTTP 413; useful source retained, but no dispatch before local quota guard. |

All **9/9 attempts** had zero Worker dispatches/inference and unchanged application files; all independent before/after oracles were **0/10**. Original Runs2–3 did reach Workers; the continuation differs in history treatment and local guards, so the attempt sequence is not a controlled performance-regression attribution.

### Run 13 observations
- Eight HTTP 200 and six HTTP 429 responses, with retries recovered. No history overflow or HTTP 413.
- Seven model-authored plan steps; first HUD step in progress. Useful source included CSS19–66, containing the complete`.hud` block, and JavaScript7–31.
- Subsequent HTML/search inspection replaced earlier source views; the model searched the HUD again. The latest successful tool was `read_file(style.css, start_line=25, end_line=130)`.
- Before turn9 transport:32,567 reported tokens +5,915 estimated next input +2,048 output reservation =40,530 >40,000. Result`provider_error` represents the **local quota safeguard**, not a provider outage.
- Maximum transmitted body15,642 characters and estimated input5,997. Requests remained within configured local bounds; provider tokenization is not exact in this estimate.
- No agent verification command, persisted mutation, transaction acceptance or task completion occurred. Source availability is not durable model understanding.

## Verification & Checks
Publication reconstruction and offline validation were performed2026-12-03 with no live inference.

| Class | Actual result |
| --- | --- |
| Historical baseline/red controls | [Initial offline results](artifacts/initial-offline-results.json) retain baseline failure, red/subtest records and sandbox errors. Initial treatment selected cohort37/37; full92:89pass,1failure,2skips |
| Run 13 pre-live selected cohort | Recorded85/85 passed; [source manifest](artifacts/source-manifest.json) ties the tested modules to the frozen snapshot |
| Accounting reproduction | [Offline control](artifacts/accounting-control.json): original projector20,809 message characters against1,500; frozen treatment447; complete old exchange evicted and root preserved |
| Fresh selected regression / controlled integration | **85/85 passed**, exit0; scripted model responses with real production tools, serialization and temporary file state |
| Fresh full active-v2 gate | **140 run:137passed,1failed,2skipped**, exit1. Existing `test_search_code_literal_regex_binary_skip_and_cap`: expected1 match, observed2. Two Windows symlink skips. This is not full-suite green |
| Captured-request reconstruction | [Nine Run 12 request views](artifacts/run12-request-reconstruction.json) fit with requested starts preserved; offline rehydration from production fixture tools, not new model responses |
| Lifecycle reconstruction | [13 prefixes](artifacts/lifecycle-prefix-validation.json) passed, combining captured histories and synthetic future Worker/failure/repair receipts; not live proof |
| Source reconstruction | All11 frozen source/test hashes verified before copying. Canonical LF equivalents are verified against staged Git blobs; no source transformations beyond repository newline normalization |

Selected/full cohorts overlap and are not additive. Historical validation counts describe their own source versions, not independent experimental tasks.

Documentation/index checks also passed (`python -B scripts/check.py --worklogs`:11tests, exit0; index current). These checks overlap the full suite.

The search failure predates this treatment; tool discovery implementation and its test are unchanged from the base. It is retained rather than fixed in a historical-source publication. No additional runtime fix is included to change the recorded milestone.

## Known Limitations
- Issue #11 is **not resolved** against real Worker-progression criteria. Numeric request compliance is narrower than productive execution.
- Explicit planning recovery can consume turns and alter inspection behavior. It is not an authorization or success gate.
- Fresh requested prefixes can still lose previously delivered coverage as the protected plan footprint changes. Source cache/inventory is not a semantic working memory.
- Optional cache remains capacity-dependent and can be omitted as a whole even when smaller useful excerpts could fit. This remains an observed technical limitation of the published snapshot.
- Exact provider-token calibration and task/model generalization are unverified. Extremely large protected arguments, source lines or authority can still fail explicitly.
- No real Worker mutation, repair, verification closure or full application acceptance was demonstrated by these nine attempts. Controlled tests cannot substitute for those observations.
- Local diagnostic isolation is weaker than sealed benchmark requirements. No scorecard promotion or general success-rate estimate is supported.

## Artifacts & Reproduction
- [Protocol](PROTOCOL.md), [results](results.json), [provenance](provenance.json), [source manifest](artifacts/source-manifest.json).
- Per-attempt sanitized artifacts: `artifacts/run-005.json` through `run-013.json`, containing actual action sequences, request-view measurements, outcomes, configurations and original-evidence digests.
- Raw transcripts, credentials, host paths, databases and full runtime workspaces remain local-only. Published artifact hashes identify sanitized derivatives separately from original raw evidence.
- Implementation and tests remain in their normal project locations. No source copies are embedded in this dossier.

## Future Work
The unresolved questions are the retention of active-step evidence across inspection, the distinction between new evidence and reacquisition, and whether sufficient retained context results in natural model-selected delegation. These are separate from the application's 10-check acceptance target. No additional live execution was performed during publication.
