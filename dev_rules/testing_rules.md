# Testing Architecture & Guardrails (`dev_rules/testing_rules.md`)

> - **Version:** `v0.1`
> - **Status:** PROPOSED — NOT APPLIED
> - **Scope:** Independent software testing, system regression, component validation, integration testing, product acceptance, and test evidence across Mini Hivo.
> - **Related Specs:** [Rule Authoring](how_to_make_rules.md), [Repository Workflow](../AGENTS.md), [Documentation Rules](documentation_rules.md), [Orchestration Guardrails](orchestration_rules.md), [Benchmarking Rules](benchmarking_rules.md).
> - **Tag Legend:** `[ENFORCED]` | `[TARGET]` | `[PROCESS]`
> - **Runtime Boundary:** This specification governs development-time testing activities. Runtime code must not depend on this file.

---

## 1. Testing Architectural Model

`[PROCESS]`

Mini Hivo testing is organized into three operational levels based on execution trigger, testing scope, depth, purpose, and responsibility.

| Level | Name | Trigger | Primary Objective |
|---|---|---|---|
| L1 | Periodic System Testing | Scheduled testing cycle | Detect system-wide degradation and regressions. |
| L2 | Independent Post-Change Testing | Completed update, evaluation, or relevant benchmark finding | Verify the reported change and its impact independently. |
| L3 | Deep Component and Integration Testing | Planned campaign, accumulated changes, identified risk, or unresolved failure | Investigate component reliability, limitations, and interactions. |

- Operational testing levels must not be confused with technical testing types.
- A test may belong to multiple operational levels when its purpose supports them.
- Existing valid tests must be reused rather than duplicated without a separate testing objective.
- Testing scope must follow actual runtime dependencies, not merely repository folder structure.
- Developer evaluations are input evidence and must not automatically be treated as independent acceptance.

## 2. Level 1 — Periodic System Testing

`[PROCESS]`

Level 1 consists of a recurring portfolio of tests that verifies the overall health and continued integrity of the system, independently of individual development updates.

### 2.1 Testing Categories

| Category | Responsibility |
|---|---|
| System Health Testing | Verify the readiness of critical runtime components and dependencies. |
| Regression Testing | Detect previously working functionality that has degraded or stopped functioning. |
| Orchestration Testing | Verify routing, task sequencing, delegation, state transitions, and coordination between components. |
| System Integration Testing | Verify that interconnected subsystems continue to operate correctly together. |
| End-to-End Testing | Verify complete execution paths from user request to independently validated artifacts or outcomes. |
| Smoke Testing | Establish basic system readiness before deeper execution. |
| Security Regression Testing | Detect regressions in permissions, isolation, workspace boundaries, and protected resources. |
| Performance Regression Testing | Detect deterioration in latency, resource consumption, throughput, or execution reliability. |
| Product Surface Testing | Verify critical supported TUI, GUI, and service workflows. |
| Benchmark Harness Integrity Testing | Verify that measurement infrastructure remains trustworthy. |

### 2.2 Level 1 Guardrails

- Each periodic cycle must use a declared, versioned baseline suite.
- Critical system workflows and orchestration paths must be represented.
- Comparable historical results must use equivalent test cases, configurations, and verification criteria.
- Changes to the periodic suite must be documented.
- Failed, blocked, skipped, and unexecuted cases must remain visible.
- Unavailable or untested product surfaces must not be represented as tested.
- Recurring failures, unexplained degradation, or cross-component instability must trigger investigation and, when appropriate, Level 3 testing.

## 3. Level 2 — Independent Post-Change Testing

`[PROCESS]`

Level 2 verifies a specific development change or evaluation claim independently of the contributor responsible for that change.

### 3.1 Execution Triggers

- A completed feature, bug fix, or component update.
- A completed developer-side evaluation.
- A benchmark result identifying a reproducible defect or unexpected degradation.
- A change to shared contracts, interfaces, or verification behavior.

### 3.2 Testing Categories

| Category | Responsibility |
|---|---|
| Claim Verification | Verify that the reported improvement is supported by independent evidence. |
| Unit Testing | Verify the correctness of affected functions and isolated contracts. |
| Integration Testing | Verify interactions between the changed component and affected dependencies. |
| Sanity Testing | Verify that the specific changed functionality behaves as intended. |
| Smoke Testing | Confirm that essential affected workflows remain operational. |
| Targeted Regression Testing | Detect unintended changes to previously working behavior. |
| Live Functional Testing | Verify actual runtime behavior when controlled or scripted evidence is insufficient. |
| Impact Analysis | Identify improvements, regressions, unaffected behaviors, and unresolved risks. |

### 3.3 Level 2 Guardrails

- Each testing activity must reference the change under evaluation and its intended outcome.
- Test selection must follow the affected dependency boundaries and failure risks.
- Independent verification must not rely solely on the change author's reported results.
- Where feasible, reproduce the original failure or limitation against the previous revision before verifying the updated revision.
- A confirmed local improvement must not be generalized into a system-wide improvement without integration evidence.
- Relevant unchanged behaviors must also be verified.
- The sequence of tests must follow prerequisites and dependencies rather than an arbitrary mandatory order.
- Unresolved or cross-component failures must be considered for Level 3 investigation.
- Confirmed defects must be returned to their responsible component owners with reproducible evidence.

## 4. Level 3 — Deep Component and Integration Testing

`[PROCESS]`

Level 3 consists of independent testing campaigns designed to characterize a component, subsystem, or group of interacting components beyond routine regression and individual update verification.

### 4.1 Execution Triggers

- Accumulated changes within a component or subsystem.
- Repeated or unresolved Level 1 or Level 2 failures.
- Identified architectural or operational risks.
- Planned independent testing campaigns.
- Architectural milestones and release-readiness reviews.

### 4.2 Testing Categories

| Category | Responsibility |
|---|---|
| Deep Functional Testing | Verify component behavior across representative functional scenarios. |
| Deep Integration Testing | Investigate complex interactions and dependency failures. |
| Boundary Testing | Identify limits of supported inputs, states, and execution conditions. |
| Edge Case Testing | Investigate unusual but relevant execution scenarios. |
| Exploratory Testing | Discover unexpected behaviors outside existing predefined test cases. |
| Reliability Testing | Determine whether correct behavior can be reproduced consistently. |
| Fault Injection Testing | Assess behavior under controlled dependency and execution failures. |
| Recovery Testing | Verify retries, rollback, cancellation, restart, and recovery mechanisms. |
| Performance Testing | Evaluate load, stress, spike, endurance, and volume behavior within controlled execution limits. |
| Security Testing | Investigate authorization, isolation, integrity, and unsafe execution conditions. |

### 4.3 Component Campaigns

Campaigns must be selected according to the actual system architecture and risk boundaries.

Illustrative campaign targets include:

- Orchestrator and workflow coordination.
- Worker execution and delegation.
- History, memory, and context management.
- Model providers and communication protocols.
- Tool execution and workspace safety.
- Verification, repair, and rollback.
- Session persistence and recovery.
- Terminal and graphical user interfaces.
- Benchmark and grading infrastructure.

### 4.4 Level 3 Guardrails

- Each campaign must declare its scope, hypotheses, scenarios, verification criteria, and execution constraints.
- Fault and performance scenarios must use controlled environments and bounded resources.
- Component correctness must not be inferred from unrelated system-level success.
- Model-dependent findings must distinguish isolated successful trials from repeatable behavior.
- Failed scenarios must be investigated at the earliest observable failing boundary.
- Proven failure causes must be separated from unverified hypotheses.
- Confirmed findings must produce reusable regression cases when appropriate.

## 5. Test Specification Contract

`[PROCESS]`

Every registered test must define:

| Field | Requirement |
|---|---|
| Identity | Stable test ID and version. |
| Objective | Specific requirement, contract, or behavior under verification. |
| Scope | Component and dependency boundaries. |
| Classification | Operational level and technical testing type. |
| Trigger | Conditions requiring execution. |
| Preconditions | Required environment, services, fixtures, and dependencies. |
| Method | Reproducible execution procedure. |
| Oracle | Independent and observable verification criteria. |
| Expected Outcome | Explicit success and failure conditions. |
| Metrics | Measurements relevant to the testing objective. |
| Limitations | What the test cannot establish. |
| Follow-Up | Required next action based on the outcome. |

- Test identities must remain independent of their execution schedule.
- Tests reused across operational levels must retain the same identity unless their requirement or verification criteria change.
- Test implementation status must remain separate from test execution status.

## 6. Verification and Evidence Integrity

`[PROCESS]`

- A model-generated success claim must not be accepted as independent proof of correctness.
- Verification must examine actual runtime behavior, artifacts, state transitions, or independently evaluated postconditions.
- Unit coverage of a standalone helper must not be represented as runtime integration coverage.
- Scripted responses, mocked dependencies, and live-model execution must be identified separately.
- Tests must include relevant negative and boundary scenarios, not only successful paths.
- Test failures must not be concealed through weakened assertions, silent skips, or undocumented changes to verification criteria.
- Findings must distinguish product defects from test infrastructure, model, environment, and provider failures.

## 7. Result Interpretation

`[PROCESS]`

| Status | Meaning |
|---|---|
| PASS | The declared verification criteria were satisfied. |
| FAIL | A valid executed test violated its expected criteria. |
| BLOCKED | A prerequisite or dependency prevented valid execution. |
| INVALID | The test setup, fixture, or verification mechanism compromised the result. |
| INCONCLUSIVE | Available evidence is insufficient to establish a reliable outcome. |
| SKIPPED / NOT RUN | The test was not executed; the reason must be recorded. |

Improvement and regression are comparative classifications, separate from execution status.

- Improvements and regressions must be supported by comparable baseline evidence.
- Functional success must not conceal performance, reliability, or security degradation.
- Missing evidence must not be interpreted as successful verification.
- Retried tests must preserve the original failure evidence.
- No result may support a claim broader than its actual testing scope.

## 8. Testing Lifecycle and Escalation

`[PROCESS]`

| Observation | Required Follow-Up |
|---|---|
| Level 1 detects a regression | Investigate the affected boundary and initiate focused validation or a deeper campaign. |
| Level 2 confirms a defect | Return reproducible evidence to the responsible contributor and independently verify the subsequent fix. |
| Level 2 cannot establish the failure cause | Escalate to Level 3 when deeper component or integration investigation is required. |
| Level 3 discovers a reproducible defect | Register an appropriate regression case for future Level 1 or Level 2 execution. |
| A test oracle becomes invalid | Quarantine affected results and restore measurement integrity before relying on them. |
| A prerequisite is unavailable | Record the blocked status and resume only when valid execution conditions are restored. |

## 9. Testing and Benchmarking Boundary

`[PROCESS]`

- Testing primarily establishes whether declared requirements and contracts are satisfied.
- Benchmarking measures capability, efficiency, and reliability under declared workloads and controlled conditions.
- Shared fixtures, execution infrastructure, traces, and independent oracles may support both activities.
- Benchmark harness self-tests establish measurement integrity and must not be reported as agent capability scores.
- Benchmark findings may trigger Level 2 or Level 3 testing.
- Tests or tasks used for development diagnosis must not subsequently be represented as independent held-out benchmark evidence without appropriate qualification.
- Benchmark-specific protocols, grading criteria, isolation requirements, and publication rules remain governed by `benchmarking_rules.md`.

## 10. Ownership and Documentation

`[PROCESS]`

- Independent testing activities must have identified execution and review responsibilities.
- Component contributors remain responsible for implementing their own changes and providing initial evaluation evidence.
- Independent testers must preserve the separation between development claims and independently verified outcomes.
- Every meaningful testing activity must retain reproducible evidence according to `documentation_rules.md`.
- Test inventories, schedules, concrete configurations, coverage matrices, and historical results belong in living documentation or worklogs, not in this rules file.
- Rule changes must follow the propose-only lifecycle defined in `how_to_make_rules.md`.

## 11. Revision Log

| Version | Date | Summary |
|---|---|---|
| `v0.1` | 2026-12-19 | Proposed three-level independent testing architecture, test specification contract, evidence integrity, result interpretation, escalation, and benchmarking boundaries. |