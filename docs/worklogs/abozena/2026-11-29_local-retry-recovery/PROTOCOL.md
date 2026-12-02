# Experiment protocol: recover rejected local drafts without relaxing acceptance

- **Date:** 2026-11-29
- **Author:** abozena
- **Branch & Base Commit:** `fix/v2-local-retry-recovery` at `8325b67d062f7e0405111598dbef6a09e3644ec7`

## Engineering question

Can the same local worker recover from a rejected draft or repair when the host reprojects the failed public requirement and asks for a clean, distinct retry, without letting private tests or unverified bytes cross the acceptance boundary?

## Fixed inputs

- **Dev slice:** inventory ledger, Task Board, parcel routing, checkout repair, agenda slots, discount cart, persistent queue, and event cursor repair. Six new multi-file projects and two existing-project repairs; eight unique tasks, 25 planned steps, 51 unchanged acceptance checks. The old 0/8 run is preserved. Both new arms receive the same public contracts, clarifying input labels, count text, queue error signaling, Map key order and boolean clock input. Do not treat the historical run as the matched control.
- **Control:** existing retry behavior with opt-in feedback omitted. **Treatment:** focused retry policy and a predeclared mapping from failed check to public requirement. This tests that combined policy, not the isolated lift of one sentence or temperature change.
- **Model:** loopback Ollama `qwen2.5-coder:3b`, digest `f72c60cabf6237b07f6e632b2c48d533cef25eda2efbd34bed21c5e9c01e6225`, Q4_K_M, 4096 context, `think=False`, at 100% measured GPU residency. No model planner, cloud, fallback or repair by a development agent. Model seed is unset in this diagnostic; this is not a repeatability estimate.
- **Limits:** one trial per case and arm, three model turns per step, 1536 output tokens per turn, 110 solve seconds per case, and 25 seconds per grader call. At most 75 planned turns per arm; local compute only. Any follow-up has a fresh manifest and is reported as a separate development arm.
- **Isolation:** empty disposable candidate folders for generation; exact baseline SHA-256 for repairs; no worker shell or access to grader files. Tests run in fresh unprivileged, networkless Linux containers on the same immutable process and Chromium images as the first cohort. References and hidden input/expected-output vectors never enter inference. Public feedback restates an obligation, not a test assertion or a patch.

## Procedure and acceptance

1. Run `python -B scripts/check.py`; require passing offline tests. Reconcile the already executed positive/negative controls and grader/image fingerprints. Preload without generating and require `hivo.benchmarks.preflight` to confirm digest, context, full GPU residency and network isolation.
2. Freeze the active source and driver hashes, public leaf instructions, exact graders, case identities, budgets and artifact paths. Run control and treatment once each in separate fresh scopes. Do not edit the candidates; keep every outcome, including no-ops, fail-fast skips, and blocked infrastructure.
3. Accept a greenfield task only when every required producer is verified before dependent dispatch, all required files persist, and every integration/acceptance check passes on fresh exact-byte readback. For repairs also require valid baseline, exact approved range deltas, all prior passes preserved and unchanged unrelated bytes.
4. Independently rehash persisted bytes and rerun their sealed graders without inference. Report verified tasks out of eight, rejected steps that later pass, turns and the first unrecovered boundaries; keep failed attempts and scope limitations explicit. Separate any additional trials from the matched comparison.

## Development follow-up: projected contracts

The matched run recovered three rejected steps but no complete task. In particular, Task Board's markup passed its own gate without a real `main` element, so a stylesheet could not satisfy the next contract. A new run projects each public leaf request as explicit interface, behavior and edge constraints. The browser producer has an additional public DOM-scope check, qualified on the reference and the same markup with `main` removed; all 51 original checks still run at full acceptance. The source-draft retry may use the last model-owned draft as bounded correction data and falls back to fresh drafting on stagnation or insufficient context. In block repair the requested behavior follows the labeled original source.

This arm is development, not a one-variable comparison or a held-out result. Use the same eight tasks, exact weights, unchanged original thresholds and pinned grader images, a fresh output directory and five turns per step (at most 125 planned live turns), with the original context, output and wall-time caps. No development agent writes or rewrites any candidate. Run the same offline and local preflight gates and exact-byte readback before counting any pass.

## Development follow-up: focused public witnesses

The projected arm verified the checkout repair but found several repeated, specific public contract failures. Introduce separate checks for SKU shape, quantity type, object keys, clock digits, minute type, directed arcs, trimming before validation, and joining the queue CLI to its stored string IDs. Each positive reference must pass and the relevant previously rejected bytes must fail these new checks independently. Only the public rule (not the input vector, oracle or expected output) is available on rejection. Keep all original acceptance checks and add the two prior DOM scope checks. On focused block repair do not decorate the original source with per-line tokens that the model can copy into its replacement.

Run one new complete eight-case trial with the five-turn budget and same 3B model. An optional second trial on the installed 2B model is a distinct local-model qualification, never a fallback in a run and not evidence for a same-weight harness effect. Do not preempt another loaded model. Retain all runs and rerun the gates before any new inference.

## Development follow-up: exact cross-file call contracts

The witness run passed checkout again and reached the app leaf in Discount Cart. The app called pure helpers as if they owned state or returned promises. Event Cursor no longer copied formatting prefixes, but alternating proposals broke either resume or cursor validation. Re-run the eight tasks once with exact producer call signatures (parameters, return shape, sync semantics), explicit state ownership, and public retry notes that preserve related obligations together. Use the same 3B weights, five-turn cap, unchanged source, and same 61 checks as the witness run. Record this as a separate development arm.

## Development follow-up: minimize writable repair scope

After both local model qualifications, rerun the two original repair cases with the 3B weights and their same 11 checks. The untouched pager already slices and computes its next cursor correctly if `start` is correct. Authorize only the first two statements that compute `start` and reject unknown IDs, wholly inside the original four-line approval. Reverify all five original cursor checks, including invalid cursors, last page and CLI integration. Checkout uses the unchanged approved ranges as a regression case. The baselines, artifact bytes outside approved ranges, whole-task deadline, and five-turn cap remain unchanged. This two-case diagnostic is not an update to the eight-case result.

The two-statement variant still alternated between retaining the old offset and breaking the existing not-found check. A final same-model replay narrows the writable cursor block to the start declaration alone. The unchanged guard owns the error, and the declared output contract for `start` distinguishes null, missing, and found cursors. Keep the two-task denominator and the original 11 checks.

## Phase 2 iteration: compositional prerequisite handoff, multi-check aggregation, static pre-screening, and 5-dimension contracts

Inspecting the 1/8 cohort drafts revealed four concrete harness bottlenecks when `source_draft` workers (`tools=None`) execute multi-file DAGs and targeted block repairs:
1. **Blind consumer leaves:** Downstream files (`app.js`, `tickets.js`, `parcel.js`) ran in empty scratch folders without read access to the verified upstream files (`index.html`, `model.js`, `queue.js`, `store.js`) generated earlier in the same plan, causing workers to shadow globals or misguess return values. Added opt-in `include_prerequisite_sources=True` on `run_local_plan` to pass bounded read-only verified prerequisite sources (`<= 2400` chars/file).
2. **Single-check short-circuiting:** `check_staged` returned on the first failed check ID, hiding simultaneously violated obligations and causing oscillation across retries. Updated `check_staged` to evaluate all leaf checks and combine deduplicated public hints within `<= 320` printable characters.
3. **Recency-copying, static errors, and diff fences on source retries:** Placed fenced `Prior draft` data before the authoritative correction guidance, stepped retry temperatures (`0.25` -> `0.40` -> `0.55` -> `0.65`), rejected unified-diff fences (`diff`/`patch`) in `_decode_source_draft`, and added stdlib static pre-screening for unbound Python symbols, unavailable external CommonJS `require(...)` packages, and single-declaration JS `const` reassignments.
4. **Context-free block repair:** Added opt-in `context_lines` (`0..20`) and rejected-candidate SHA-256 deduplication in `run_local_block_repair` so the worker sees read-only surrounding function lines without widening editable line boundaries.

Each subsequent cohort run (`output/expanded-cohort-v2-live` through `output/expanded-cohort-v2-live-07`, 6-turn leaf ceiling, `context_lines=4`, `qwen2.5-coder:3b` at 100% GPU residency, 0 cloud calls, 0 external edits to candidate files) refined the host-declared 5-dimension leaf contracts (`orchestration_rules.md` §3.1) as trace evidence surfaced contract ambiguities, retaining every intermediate run directory intact.
