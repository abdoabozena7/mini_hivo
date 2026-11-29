# Hard-case local validation protocol

The previous single-file live result is immutable. This follow-up starts from the same upstream base (`6122da6`) and the existing, uncommitted v2 fixes. Development agents can change the harness and graders; they cannot create or edit a live candidate. Solver input never includes oracle code, expected fixtures, or a reference implementation.

## Cases and authority

- **Held-out multi-file Python:** An empty directory, one root prompt, two host-specified leaf file contracts, and one pinned local model per leaf and overall run. Verify `durations.py` before `duration_sum.py` may see its declared interface. The independent Python grader checks valid and invalid parser input, CLI output and error handling, and that changing the dependency only in a sealed test copy affects the CLI. Require exactly two generated files and all six independent checks. No shell is exposed to the solver.
- **Frozen Breakout repair:** Copy the original PR #10 baseline exactly and run its unchanged ten-check oracle in a separate networkless container. Only the specified contiguous block may change per repair. A failed trial must not write a diff into the solver workspace. Verify its check plus all previously passing checks before accepting a new block. Pin the original 2B tag if locally available. This is a local-only, host-contract run, not the old cloud-orchestrator arm.
- **Held-out browser UI:** An empty directory and an explicit three-file counter task. The isolated browser grader checks behavior, desktop/mobile layout, and regression independently; hold the examiner and browser image out of solve. Negative visual-only or behavior-only controls must not pass together. Keep a failed candidate or typed block and do not claim a browser success from syntax or Node-only checks.
- **Matched local policy comparison:** Compare the same small, disjoint synthetic cases across the selected local policy arms, using common context, time, turn, and output ceilings. Preserve every arm's planned case and outcome. This diagnostic is not the larger public benchmark comparison requested by issue #34.

## Limits

Run the active offline gate first and require exact Ollama tag, digest, context and full GPU residency before live coding. Keep only the selected model resident; do not preempt another user workload. Target at most four turns per multi-file leaf and two or three attempts per repair block with a global deadline. Use fresh output directories and retain original candidates, prompts and test receipts. No cloud inference. This host has 6 GiB VRAM; measuring allocation below 4 GiB here does not establish physical 4-GB GPU generalization.

Use the grader's actual persisted-byte checks, not return text or candidate-authored tests, for acceptance. No issue is marked closed or benchmark promoted on the basis of an unverified experiment.

Pre-retry amendment: the first multi-file attempt rejected a bad producer and never launched the consumer. A staged checker then rejected the same draft, but the deterministic worker returned identical bytes through its remaining turns. The next development attempt keeps the prompt, verifier, model and limits unchanged, but uses bounded sampling at temperature `0.25` only after a source draft is rejected. First drafts retain the existing temperature.

A separate development arm permits narrower, host-authored leaf projections of the same public request, without copying unrelated requirements from the other leaf. This arm is labeled separately because its leaf prompts differ. No programming solution, verifier input, or expected output enters the worker prompt. The required integration checks are unchanged.

A Breakout retry arm is separate from the first exact-model run. The first run mostly repeated identical rejected changes. The retry arm changes sampling only after a rejected, syntax-invalid or unchanged proposal (`0.3` on the second attempt; at most `0.6` thereafter) and re-emphasizes the public behavior without conveying grader details. The original fixture, block contracts, and ten checks are unchanged.

A final dev-only Breakout arm tries a smaller approved slice inside each original block: preserve the surrounding function/branch or selector, and only request its body or the four currently out-of-flow declarations. It uses shorter projections of the same public behaviors. This is a separate scope-and-handoff arm, not an isolated variable estimate; the exact model and grader remain fixed.
