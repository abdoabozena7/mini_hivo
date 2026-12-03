# Isolate the offline check from inherited Git overrides

## Metadata

- **Date:** `2026-12-01`
- **Author:** Codex
- **Type:** `change`
- **Subsystem:** offline verification
- **Branch & Base Commit:** `codex/offline-check-git-env` (base `8325b67`)
- **Status:** `verified`
- **Rule Proposal:** None

## TL;DR

The offline check now runs test fixtures without inheriting command-line Git config from the host. A regression test reproduced the Windows failure in a temporary repository and passed with the fix. A fresh local Ollama run also created and verified the requested Python file.

## Problem & Root Cause

The original Windows checkout reported five failures, one error and four skips across 433 tests. Git failed at fixture setup with `missing config value GIT_CONFIG_VALUE_0`, and a benchmark fixture stopped before recording a solve. A direct probe showed that Git worked before Python saved and restored its environment via `patch.dict`. After restoration, Git received the configured count without an empty value it needed. The source-draft test also failed once in the original run and passed both in isolation and when the full original suite ran with the Git count set to zero. Its initial failure remains unexplained.

## Exact Changes Made

| File / Symbol | Before | Change | After | Verification |
| :--- | :--- | :--- | :--- | :--- |
| [`scripts/check.py`](../../../../scripts/check.py) `_run_cmd` | Offline children inherited command-line Git config | Filter the override count, keys, values and legacy parameters from the child environment | Test fixtures can initialize Git under a launcher with incomplete overrides | Real `git init` in the regression fixture |
| [`tests/test_check_runner.py`](../../../../tests/test_check_runner.py) | Coverage for module selection and PR diff rules | Run the CLI with an incomplete override block and a sentinel setting | The fixture requires successful Git initialization, absent overrides and a preserved sentinel | Regression fails before the change and passes after it |

## Verification & Checks

| Check / Suite | Verification Class | Mocked vs. Real | Exact Command | Outcome | Exit |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Incomplete Git config before the fix | Controlled functional | Real check CLI and Git, synthetic inherited overrides | `python -m unittest tests.test_check_runner.CheckRunnerTests.test_offline_suite_isolates_git_config_overrides` | 1 failure. Git exited 128 | `1` |
| Check runner after the fix | Regression and controlled functional | Same real CLI and Git fixture | `python -m unittest -v tests.test_check_runner` | 5 passed | `0` |
| Unified check | Regression | Project offline suite and worklog validator | `python scripts/check.py -v` | 274 passed, 4 skipped across 278 tests. Worklog validation passed | `0` |
| Original checkout with the patched runner | Regression | Original checkout and its existing changes, with the patched test launcher | `python scripts/check.py --repo-root ../mini_hivo -v` | 429 passed, 4 skipped across 433 tests. Worklog validation passed | `0` |
| Local one-file smoke | Live-model E2E | Real Ollama worker, real file and independent byte and behavior checks | Command below | `verified`. File matched SHA-256 and returned 9, 0 and 16 for -3, 0 and 4 | `0` |

## Limitations & Known Gaps

- The live result covers one single-file task on the local model. Cloud orchestration and live benchmarks were outside this run.
- A focused rerun with Git overrides disabled hit a transient Windows directory lock during cleanup. The full original-checkout run with the patched runner completed successfully.
- The change is uncommitted. Source digests in [provenance.json](provenance.json) use LF-normalized bytes. The containing commit is pending.

## Artifacts, Reproduction & Rule Proposals

The check logs are `output/offline-check-regression-red-final.log`, `output/offline-check-regression-green.log`, `output/offline-check-full.log` and `output/offline-check-original-checkout.log`. Reproduce the live smoke from the repository root with a fresh workspace at `output/local-post-fix/workspace` and the following UTF-8 prompt at `output/local-post-fix/request.txt`. Use LF line endings and end the prompt with one LF.

```text
Create result.py containing exactly these two lines with one LF at the end, no comments, and no extra blank lines:
def square(n):
    return n * n
```

```powershell
python scripts/run_local_hivo.py --workspace output/local-post-fix/workspace --prompt-file output/local-post-fix/request.txt --target result.py --model qwen2.5-coder:3b --max-tokens 256 --max-turns 2 --max-elapsed-sec 75 --json-report output/local-post-fix/run.json --expected-sha256 4e712fa266f44fc8af7c54c32b9377f8c8e7914ff4d05cad8536bb4631c11d6a
```

## Proposed PR

**fix(check): isolate offline tests from inherited Git overrides**

Windows launchers can supply empty Git configuration values that disappear when Python restores the process environment. Scope those overrides out of the offline test subprocesses so fixture repositories can initialize. A regression test reproduces the missing-value failure using real Git. The unified offline check and a one-file local Ollama smoke both passed.
