# Mini Hivo v2: hard-case harness follow-up

## Metadata

- **Date:** 2026-11-29
- **Author:** abozena
- **Type:** experiment
- **Subsystem:** v2 local workflow and independent grading
- **Branch & Base Commit:** `fix/v2-local-harness-audit` (`6122da6`)
- **Status:** partial
- **Builds On:** [Local harness audit implementation and single-file result](../2026-11-29_local-harness-audit/REPORT.md)
- **Next / Open Issue:** The original Breakout target remains 1/10; qualify provider routes and a physical 4-GiB host separately.
- **Rule Proposal:** None

## TL;DR

An unassisted three-file Counter built by the local 3B model passed all six checks in pinned Chromium. The exact original 2B worker reproduced and passed the `think=False` canary, but reached only 1/10 on each of three independent Breakout repair attempts. The runner correctly blocked the unverified producer of the Python duration task. None of the local work is published to GitHub.

## Setup & Environment

- **Base:** `6122da6d9f2a781175e866a8d165beea30f90a16` plus the uncommitted audit and follow-up changes. See exact runtime fingerprints in [provenance.json](provenance.json).
- **Host:** Windows, Python 3.13.7, Docker 29.2.1, Ollama 0.40.16, 6 GiB VRAM. Separate Linux/Python 3.12.3 regression run with real ripgrep 14.1.0.
- **Model routes:** `qwen2.5-coder:3b` for the successful Counter and local policy cohort; exact `qwen3.5:2b-q4_K_M` for Breakout and the thinking canary. Pinned digests and context were verified by the local daemon. No cloud requests during these runs.
- **Scope:** Thirteen frontier agents worked on harness components and checks, not candidate generation. Programmatic host contracts choose the leaf scopes; the local model authors the files. See [protocol](PROTOCOL.md) for precise controls and the retained differences between arms.

## What Was Missing and What Changed

| Area | Prior boundary | Correction and observable behavior |
|---|---|---|
| [Local plan](../../../../hivo/hybrid/local_plan.py) | A single-file direct route did not prove a checked dependency handoff. | Run a host-declared DAG one exact file at a time. Reject unverified dependencies, stage draft bytes, optionally retry rejected new drafts, and require independent root checks. Preserve unrelated bytes on rollback. |
| [Scoped repair](../../../../hivo/hybrid/local_repair.py) and [block anchor](../../../../hivo/hybrid/block_edit.py) | Prose and a reported edit did not establish the right block changed. | Bind an inclusive physical range to exact file SHA-256; carry the rejected candidate's bounded actual diff and vary sampling only after observed failure. Atomically write only an independently accepted candidate. |
| [Sealed browser](../../../../hivo/benchmarks/sealed_browser.py) and [Counter oracle](../../../../hivo/benchmarks/ui_oracle.js) | Browser checks depended on caller-supplied isolation without a real generated UI acceptance. | Verify explicit copied bytes inside a pinned unprivileged Chromium container with no network or candidate mounts. Grade interaction, ARIA, both viewports and preserved UI state. |
| [Pinned cohort](../../../../hivo/benchmarks/pinned_rows.py) and [paired scheduler](../../../../hivo/benchmarks/paired.py) | Manifest validation did not force the actual runner to consume the pinned rows and images. | Match dataset bytes, ordered IDs, revisions and installed image digests before solving. Dispatch matched local attempts with equal limits and count every planned slot. |
| [Runner](../../../../hivo/hybrid/runner.py), [preflight](../../../../hivo/benchmarks/preflight.py) and [benchmark diagnostics](../../../../scripts/run_swebench_hybrid.py) | Callback failure, cancellation, proxy choice, missing Node and dropped failure events were not distinguished. | Keep unresolved clarification blocked; restore only worker-owned files after cancellation; align loopback metadata and execution; reject an unqualified endpoint or missing parser; retain sanitized first-failure status and turn. |

## Verification

| Check | Evidence class | Exact outcome |
|---|---|---|
| `python -B scripts/check.py` | Offline regression | Windows: 276 tests run, 4 skipped, exit `0`; worklog gate also passed. |
| `python -B scripts/check.py --tools --orchestration --benchmarks` | Offline regression | Linux with actual ripgrep: 265 run, 5 skipped, exit `0`. Overlaps Windows; not an extra unique test count. |
| Owned-child timeout | Controlled functional | Actual Windows launcher exited with child pipes open. The tool kept both stdout messages, returned `COMMAND_TIMEOUT`, confirmed teardown, and prevented the child's late side effect. |
| Fresh solve checkpoints | Controlled functional | Two real invocations of the production Docker lifecycle received distinct container IDs; a generated ignored marker in the first was absent at the start of the second. |
| Browser controls | Controlled functional, real Chromium | The reference passed 6/6; visual-only, behavior-only, and unpatched controls failed their required checks. An initial image with non-traversable oracle directory was quarantined before a model ran. |
| Counter | Live model, end-to-end | Qwen 3B authored `index.html`, `styles.css`, and `app.js`, one turn per leaf. Three leaf receipts plus independent root acceptance. Fresh regrading verified the same untouched bytes: 6/6. |
| Duration plan | Live model, negative | A syntax-valid producer validated the whole suffixed input as digits and rejected valid inputs. Five attempts across two exact local variants never reached a verified producer. No dependent CLI was dispatched and no artifacts leaked into the failed workspaces. |
| Breakout | Live model, partial | Frozen baseline 0/10; each of three exact 2B attempts ended 1/10. The full-block and adaptive runs passed pause; the narrower-body run passed the HUD check instead. Different runs' successes are not combined. |
| Matched local policy cohort | Live model, diagnostic | Three tasks times three routes, nine attempts retained: native 0/3, structured JSON 2/3, auto 2/3. Same per-attempt bounds; no public benchmark score or superiority conclusion. |
| Thinking and native canaries | Live model, capability | Exact 2B with engine default produced empty content after spending all 32 tokens on thinking. With `think=False`, exact `HIVO_PREFLIGHT_OK` arrived in six tokens with `stop`. The longer dependent native replay test still returned `OUTPUT_MISMATCH`. |
| Worker residency | Integration | Same exact 2B measured 1,626,865,662 GPU-resident bytes at context 4096 and 1,744,327,146 at context 8192; both 100% resident on this 6-GiB host only. |

For Counter, the first live run failed the markup leaf's exact-heading check. The next preserved the original acceptance criteria but projected each leaf's own public requirements instead of repeating all three files' tasks. The accepted checker verified actual increment, decrement below zero, reset, polite announcement, desktop/mobile layout, heading and initial state. The HTML, CSS and JavaScript files had matching pre/post grade hashes. No work outside the harness edited a candidate.

For Breakout, both early runs returned the same final bytes. Representative rejections were changes to indentation without removing an out-of-flow HUD and a right-wall velocity change without the required position clamp. The narrowed run accepted a real HUD change but not the other nine original checks. Failed proposals did not mutate the accepted workspace. The original oracle was not rewritten to count partial success.

## Issue Disposition

| Issue | What is supported by evidence |
|---|---|
| #14, #15, #16, #17 | Local verification is green for real ripgrep parity on Windows/Linux, exact oracle identity and valid exits, and byte-faithful artifact capture/replay. |
| #18, #19, #20, #21, #22, #23, #24, #25 | Local controlled/regression evidence covers truthful status, pending clarification, terminal validity, exact targets, diff caps, timeouts, preservation and structured termination. |
| #27, #28, #29, #30 | Exact loopback preflight, complete planned counts/clocks, fresh actual Docker scopes, and sanitised first-event diagnostics are implemented and checked. |
| #32, #33, #35 | Host-bound approval and dependency failures covered offline. A local three-file UI ran successfully through sealed Chromium. Python duration generation failed honestly; not every multi-file task is qualified. |
| #36, #37, #38, #39, #40, #41, #42, #43, #44 | Local functional/regression evidence for tool binding, untouched bytes, prompt handoff, module syntax and missing Node, native Windows args and teardown, cancellation rollback, v2-only imports and qualified references. |
| #2, #3, #4 | Retired v1 unchanged. Active v2 handles BOM prompt decoding; the actual exact 2B thinking probe confirms the v2 control. Real 4-GiB hardware and old v1 task claims remain unverified. |
| #11, #26, #31 | Code and offline wire/history checks are in place. The exact 2B native solve canary fails at terminal output; no live cloud identity or quota comparison was attempted under the local-only scope. |
| #12, #13 | CSS syntax diagnostics and bounded exact repair are verified. The original 10/10 empirical target is not met; only 1/10 on each exact 2B attempt. |
| #34 | Pinned dataset/image plumbing and nine actual same-budget local trials are verified. A full held-out public minimal/only/hybrid comparison with uncertainty and repeatability is not done. |

## Reproduction and Publication

- See [results.json](results.json) and [provenance.json](provenance.json) for exact evidence and source identity. The session runner retains the original prompts, all failed and accepted receipts, and untouched outputs. Run a fresh case with `mini_hivo_hard_cases.py --source . --case browser --projected --browser-image <local-image-id> --out <new-external-directory>`. Run `--case breakout --model qwen3.5:2b-q4_K_M` for the original full-block protocol and `--projected` for the separately labeled body-only trial.
- The browser runtime image is a local derivative of the pinned Playwright base, with the installed same-version Playwright core and trusted oracle under `/opt/hivo-browser/`. The build itself uses no solver files. Pinned container and tool details are in the provenance.
- The original checkout, Git index, rule files, and historical logs remain untouched. No commit, push, PR, issue closure, or public scorecard promotion.
- Suggested PR subject: `feat(v2): verify scoped local plans and frozen hard-case evaluation`. Maintain separate acceptance boundaries for runtime correctness, benchmark integrity, and measured model quality.
