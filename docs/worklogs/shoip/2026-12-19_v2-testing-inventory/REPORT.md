# Active v2 testing inventory and evidence boundaries

## Metadata

- **Date:** `2026-12-19`
- **Author:** `shoip`
- **Type:** `analysis`
- **Subsystem:** `tests / scripts/check.py / hivo/benchmarks / TUI / Desktop Studio`
- **Branch & Base Commit:** `main` (base `6930828c428eb29b833f16ca7c839070f510cb14`)
- **Status:** `partial`
- **Builds On:** None
- **Next / Open Issue:** Complete an assertion-by-assertion review of each active test, then define independent L1/L2/L3 selection and evidence criteria; evaluate branch-only Studio and history changes separately.
- **Rule Proposal:** None

## TL;DR

Inspected the active v2 test-selection code, test source trees, relevant runners and available branch-only suites to establish a static testing inventory for Shoip's Testing and Benchmarking work. At the inspected revisions, `main` selects 57 Python test modules with 657 statically identified `test_*` methods; `feat/studio-gui` selects 86 modules with 979 methods; the older-base history branch selects 17 modules with 140 methods. These are source counts, not executed or passing-test counts. No tests, benchmarks, models or application routes were run, and the per-case assertion review remains incomplete.

## Question & Inputs Inspected

- **Question / Trigger:** Which active tests can support periodic system testing (L1), independent post-change testing (L2), and deep component/integration testing (L3), and where would their results be misleading?
- **Sources Inspected:** `scripts/check.py`, `.github/workflows/ci.yml`, `tests/test_tools_*.py`, `tests/test_providers*.py`, `tests/test_hybrid_*.py`, `tests/test_tui_*.py`, `tests/test_app_core_*.py`, `tests/test_benchmark_*.py`, `tests/test_check_runner.py`, `tests/test_worklog_index.py`, `scripts/run_main_live_verification.py`, `scripts/run_tui_live_smoke.py`, `scripts/run_swebench_hybrid.py`, `docs/ORCHESTRATION_ARCHITECTURE.md`, `docs/TUI_ARCHITECTURE.md`, `docs/BENCHMARKING_ARCHITECTURE.md`, and Git trees `origin/feat/studio-gui` (`7b9dfed`) and `origin/tasneem/issue11-history-management` (`8d09a73`). The Studio tree inspection included `scripts/check.py`, `hivo/desktop/`, `apps/studio/e2e/`, `apps/studio/src/__tests__/`, and `docs/DESKTOP_STUDIO_ARCHITECTURE.md`; the history branch inspection included its history/provider test files and worklog report.
- **Method:** Read-only Git tree inspection and static parsing of Python test definitions; selected test bodies, fixtures, assertions, skips and runner gates were read directly. Static method counts can differ from runtime executed counts because of skips, setup failures and parameterized/subtest cases.

## Detailed Findings & Root Cause

| Finding | Classification | Concrete evidence | Open uncertainty |
| :--- | :--- | :--- | :--- |
| The default v2 offline gate selects only explicit test filename patterns plus worklog-index validation. Broad `unittest discover` is not the active offline gate. | Observation | `scripts/check.py::discover_v2_test_modules`, `tests/test_check_runner.py`, `.github/workflows/ci.yml` | Fresh gate result at this revision was not measured. |
| `main` contains 57 selected modules / 657 static `test_*` methods: tools 93, providers 49, hybrid 314, TUI 61, app-core 51, benchmark 76, gate/worklog 13. | Observation | Static read of the selected `tests/` source at `6930828` | Methods are not executed-case or pass counts. |
| The Studio branch adds Desktop, audit, acceptance, red-team and release Python suites (86 selected modules / 979 static methods total), plus separate Vitest, Rust and Playwright suites. Its `--studio` action is separate from the default Python gate. | Observation | `origin/feat/studio-gui:scripts/check.py`, `apps/studio/package.json`, `apps/studio/e2e/` | Branch suites were not executed; no current compatibility result with latest `main`. |
| Some Desktop library modules have unit tests but are not called by `MiniHivoDesktopService`; those passes cannot be credited to the live service. | Observation | `origin/feat/studio-gui:docs/DESKTOP_STUDIO_ARCHITECTURE.md` section 2/11 and the `test_desktop_*` tree | Runtime imports should be rechecked when the branch changes. |
| Contract-completeness and obligation helpers are tested as standalone modules, while `local_swarm.py` does not call them at runtime in the inspected `main` architecture. | Observation | `hivo/hybrid/contract_completeness.py`, `hivo/hybrid/obligations_and_packets.py`, `tests/test_hybrid_contract_completeness.py`, `tests/test_hybrid_obligations_and_packets.py`, `docs/ORCHESTRATION_ARCHITECTURE.md` | Other host callers may use these helpers; no swarm enforcement claim is supported. |
| Most active Python tests exercise real production functions with scripted model/transport inputs and temporary state. The controlled tool connectivity test is not a real-model end-to-end result. | Observation | `tests/test_tools_connectivity_e2e.py`, `tests/test_hybrid_runner.py`, `tests/test_providers_streaming.py` | Real-model capability and reliability require separate live evidence. |
| Conditional skips can leave browser, Node, symlink or Desktop parity boundaries unexercised despite an otherwise green gate. | Observation | Skip decorators/branches in `tests/test_app_core_parity.py`, `test_benchmark_browser_oracle.py`, `test_benchmark_ui_contract.py`, `test_hybrid_browser_verifier.py`, `test_hybrid_sandbox_verifier.py`, and tool tests | Exact skip set depends on the run environment. |
| The history branch has focused compaction/request-budget tests, but its recorded full gate was not green and its nine diagnostic attempts reached zero Worker dispatches. | Historical documented result | `origin/tasneem/issue11-history-management:docs/worklogs/tasneem/2026-12-01_issue11-history-management/REPORT.md` | The branch behavior is not part of `main`; no fresh run was performed. |
| Benchmark self-tests verify the grader, isolation, manifests and accounting; they do not measure agent solve capability. | Observation | `tests/test_benchmark_*.py`, `hivo/benchmarks/`, `scripts/run_swebench_hybrid.py` | A held-out score requires a separately executed frozen cohort. |

The operational level mapping is reusable rather than exclusive: the selected offline gate is an L1 baseline and an L2 prerequisite for affected changes; focused tool/provider/hybrid tests support L3 fault isolation; live M1-M6 and T1-T4 suites can sample system behavior but need pinned repeated runs for reliability claims. Studio service and UI tests apply only to the Studio branch. A benchmark result should be interpreted after its harness self-tests, baseline validity and independent oracle pass.

## Recommended Next Actions

1. Build a per-case review register from the actual assertion bodies, recording fixtures, mocks, oracle, negative cases, skips and component dependencies. The current static inventory is a starting point, not an assertion-complete audit.
2. Define L1 critical workflow selection separately for `main` and `feat/studio-gui`, with a cross-branch compatibility check after shared engine changes.
3. For L2, select changed-component tests, dependent integration tests and an independent postcondition for the original claim; preserve failures and blocked outcomes.
4. Use L3 for repeated model-dependent failures, cross-component regressions, unconnected tested libraries, and suspected false-positive oracles. Record model, host, branch, runner and fixture revisions before comparing results.

## Limitations & Known Gaps

- No test or benchmark was executed. No fresh pass count, coverage percentage, or functional improvement is claimed.
- The static scan located test methods and selected bodies, but did not establish every assertion, fixture and external dependency for all 979 Studio-branch Python methods or every parameterized frontend case.
- Historical reports describe their own tested revisions. The Studio and history refs are not merged into `main`, and the latter has an older base.
- User-owned untracked files present before this work, including PDFs under `docs/worklogs/shoip/` and `dev_rules/testing_rules.md`, were not inspected as test evidence or modified.

## Artifacts, Reproduction & Rule Proposals

- **Sibling Artifacts:** None; this report is a static analysis record.
- **Living Docs Updated (`docs/`):** `docs/worklogs/INDEX.md` regenerated for this dossier only.
- **Proposed Rule Updates (NOT APPLIED):** None.
- **Containing PR / Commit:** Pending; worktree changes are uncommitted.
- **Read-only inventory commands used:** `git status --short --branch`, `git ls-tree -r --name-only <ref> tests`, `git show <ref>:<path>`, and static source parsing through `python -c` without importing test modules or executing tests.
