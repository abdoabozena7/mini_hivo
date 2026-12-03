# Orchestration & Providers Architecture (`docs/ORCHESTRATION_ARCHITECTURE.md`)

> - **Status:** Living current-state implementation documentation (`hivo/providers/` + `hivo/hybrid/`)
> - **Governing Rules:** [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md) *(prescriptive guardrails & capability floors)*
> - **Deployment & Provider Reference:** [`HYBRID_MODEL_STRATEGY.md`](HYBRID_MODEL_STRATEGY.md) *(4 GB VRAM tuning, free dev vs. paid target cloud providers, deferred research tracks)*
> - **Active v2 Runtime:** `hivo/providers/` + `hivo/hybrid/` is Mini Hivo's sole active orchestration engine (v2-only), with zero dependencies on the retired v1 historical archive (`mini.py`, `SingleModelPolicy`, `updates/`, `reports/`). Historical creation provenance is preserved read-only in `updates/R_UPDATE_011.md` and `reports/experiment23/`.

---

## 1. Package Module Inventory

### 1.1 Provider-Agnostic Transport Layer (`hivo/providers/`)

| Module | Responsibility | Key Exports / Symbols |
| :--- | :--- | :--- |
| [`env.py`](../hivo/providers/env.py) | Zero-dependency `.env` loader and secret-safe API key resolution (never returns or logs secret values) | `load_dotenv`, `resolve_api_key` |
| [`types.py`](../hivo/providers/types.py) | Frozen endpoint configuration, normalized response & token usage dataclasses, error types, and config-driven endpoint presets | `EndpointConfig`, `TokenUsage`, `ModelResponse`, `ProviderError`, `ProviderConfigError`, `ProviderType`, `StructuredMode`, `DEFAULT_OLLAMA_BASE_URL`, `MAX_LOCAL_WORKER_CTX` (`8192`), `groq_orchestrator`, `nvidia_nim_orchestrator`, `gemini_orchestrator`, `openrouter_orchestrator`, `cerebras_orchestrator`, `ollama_worker` |
| [`clients.py`](../hivo/providers/clients.py) | Stdlib-only (`urllib.request`) OpenAI-compatible cloud client and local Ollama client with wire-format normalization, `<think>`/`reasoning_content` extraction, structured-output fallback, retryable HTTP backoff (`Retry-After` + Go-style `x-ratelimit-reset-*` duration parser clamped to monotonic deadline), and `chat_stream` on both clients (OpenAI-compatible **SSE**, Ollama **NDJSON**; `on_text_delta` callback, `cancel_event`, `deadline_monotonic`). Visible text streams incrementally; tool calls are returned only after the terminal event. `probe_endpoint_health` is a bounded readiness probe. | `ModelClient`, `OpenAICompatClient`, `OllamaClient`, `RawHttpResponse`, `StreamTransportFn`, `create_client`, `normalize_tool_calls`, `strip_think_blocks`, `extract_rate_limit_headers`, `probe_endpoint_health` |
| [`streaming.py`](../hivo/providers/streaming.py) | Incremental stream primitives: split-UTF-8-safe decoding, `<think>` tag filtering across chunk boundaries (reasoning never reaches `on_text_delta`), atomic tool-call assembly, and an interruption error that carries partial visible text but no executable calls | `Utf8ChunkDecoder`, `ThinkTagStreamFilter`, `ToolCallStreamAssembler`, `ProviderStreamInterruptedError` |
| [`__init__.py`](../hivo/providers/__init__.py) | Public package surface | Re-exports all config types, presets, clients, streaming primitives, and env helpers |

### 1.2 Asymmetric Orchestrator + Worker Runtime (`hivo/hybrid/`)

| Module | Responsibility | Key Exports / Symbols |
| :--- | :--- | :--- |
| [`prompts.py`](../hivo/hybrid/prompts.py) | Role-specific compact system prompts and worker packet formatter (one-small-problem-at-a-time orchestrator planning/delegation/diff-audit rules; ultra-compact worker stop-on-success rules) | `build_orchestrator_system_prompt`, `build_worker_system_prompt`, `format_worker_task_prompt` |
| [`runner.py`](../hivo/hybrid/runner.py) | Asymmetric loop with a hard serialized-history ceiling, call/result pairing, one dispatch per turn, exact target snapshots and rollback, and separate termination and verification states. Delegates history bounding, target snapshots and direct source drafting to the `_runner_*` submodules below. Every trace entry is stamped with `seq` and `elapsed_ms` and can be observed live through `event_callback` (§2.1). | `HybridAgentRunner`, `HybridRunConfig`, `WorkerRunReport`, `HybridRunResult` |
| [`_runner_history.py`](../hivo/hybrid/_runner_history.py) | Bounded conversation history (anchor-pinned compaction) and source-draft retry framing for the runner | internal helpers |
| [`_runner_targets.py`](../hivo/hybrid/_runner_targets.py) | Exact-byte snapshots of worker targets and attributable restoration (rollback) | internal helpers |
| [`_runner_source_draft.py`](../hivo/hybrid/_runner_source_draft.py) | Direct single-file source drafting: reply decoding and static pre-screening. `_extract_single_source_block` accepts a reply that is exactly one fenced block, or one unambiguous fenced block with surrounding prose; it rejects replies with several blocks, unclosed or nested fences, and fence markers outside the single block. | internal helpers (`_decode_source_draft`, `_extract_single_source_block`) |
| [`delta.py`](../hivo/hybrid/delta.py) | Byte-based changed-file inventory and bounded unified-diff feedback with explicit truncation metadata | `compute_worker_delta`, `WorkerDelta` |
| [`dispatch_policy.py`](../hivo/hybrid/dispatch_policy.py) | Opt-in host plan, explicit review decisions, exact file ownership, dependency receipts, and independent leaf checks. The model cannot grant itself approval. | `DispatchPolicy`, `DispatchPlan`, `LeafContract` |
| [`local.py`](../hivo/hybrid/local.py) | Opt-in direct v2 worker for one caller-authorized file, one loopback Ollama model, no model planner or shell. Verification is separate from successful tool execution. Accepts an optional `event_callback(event, payload)` (§2.1). | `run_local_task`, `LocalTaskResult` |
| [`local_plan.py`](../hivo/hybrid/local_plan.py) | Runs a host-declared local DAG one authorized file at a time. It stages outputs, requires verified producer receipts before dependent work, and runs an independent integration check before keeping the plan. Opt-in retries can re-emphasize a failed public requirement. | `run_local_plan`, `LocalPlanResult` |
| [`local_repair.py`](../hivo/hybrid/local_repair.py) | Local repair of one reviewed line range. Retries can use a host-approved public requirement; only bytes accepted by the independent checker are written. | `run_local_block_repair`, `LocalRepairResult` |
| [`swarm_types.py`](../hivo/hybrid/swarm_types.py) | Shared immutable contracts for multi-subagent project topologies, extracted artifact certificates, falsification outcomes, UI smoke actions, and layer verdicts | `SwarmProjectSpec`, `ModuleSpec`, `ArtifactCertificate`, `LayerVerdict`, `FalsificationOutcome`, `UISmokeAction`, `SubAgentCallMetric` |
| [`compositional_linker.py`](../hivo/hybrid/compositional_linker.py) | Public facade for the deterministic zero-LLM Layer 1 (syntax, diff-fence, unbound-symbol, Python comprehension/stale-loop scope, `sys.argv`/`process.argv` off-by-one, dead-empty `Set`, JS TDZ/lexical-scope/const-reassignment, HTML landmark/duplicate-id/defer, CSS focus/button collapse) and Layer 2 (cross-file Python/JS export & arity, container duplication, upstream namespace delegation, `verify_declared_module_dependencies`, and `verify_spec_certificate_alignment`) verifier. The analysis lives in the `_linker_*` submodules below; the facade keeps the public symbols and `verify_spec_certificate_alignment`. | `extract_artifact_certificate`, `format_certificate_summary`, `verify_compositional_links`, `verify_declared_module_dependencies`, `verify_spec_certificate_alignment` |
| [`_linker_common.py`](../hivo/hybrid/_linker_common.py) | Pure source, path and token helpers shared by the linker layers (suffix sets, path normalization, diff detection, certificate construction) | internal helpers |
| [`_linker_python.py`](../hivo/hybrid/_linker_python.py) | Python Layer 1 certificates and structural checks using `ast` and `symtable` | internal helpers |
| [`_linker_web.py`](../hivo/hybrid/_linker_web.py) | JavaScript, HTML and CSS Layer 1 certificate and structural analysis | internal helpers |
| [`_linker_cross_module.py`](../hivo/hybrid/_linker_cross_module.py) | Layer 2 checks for references, assets and declared dependencies across workspace files | `verify_declared_module_dependencies` (re-exported by the facade) |
| [`sandbox_verifier.py`](../hivo/hybrid/sandbox_verifier.py) | Layer 3 isolated container/subprocess runtime verifier checking import purity, CommonJS/callable presence, zero-arg CLI stderr/exit discipline, `pytest.raises` probe shim, `is_probe_self_error`, and `detect_candidate_runtime_crash` | `DockerSandboxExecutor`, `LocalSubprocessSandboxExecutor`, `verify_module_runtime`, `run_sandbox_probe`, `is_probe_self_error`, `detect_candidate_runtime_crash` |
| [`browser_verifier.py`](../hivo/hybrid/browser_verifier.py) | Layer 5 task-agnostic sealed Chromium verifier (Windows-safe zlib CLI compression, `1280x800` & `390x844` responsive geometry & `16x16px` hit-target checks, modal-dialog blocker, empty-startup `aria-live`/list checks, non-destructive `<select>` filter cycle, dynamic button & `localStorage` reload persistence checks, and `window.<Namespace>` X-ray call tracer) | `verify_browser_app`, `run_browser_check`, `BrowserCheckResult` |
| [`subagents.py`](../hivo/hybrid/subagents.py) | Specialized non-thinking local sub-agent roles (`TopologyPlannerAgent`, `InterfaceContractArchitectAgent`, `SpecChecklistAgent`, `LeafBuilderAgent`, `AdversarialFalsifierAgent`, `FunctionFalsifierAgent`, `IntegrationVerifierAgent`, `FailureArbitratorAgent`, `SemanticSpecAuditorAgent`, `BrowserInteractionAuthor`, `RootCauseDiagnosticianAgent`, `DiagnosticRepairAgent`) | `plan_project_topology`, `compile_project_interface_contract`, `compile_leaf_checklist`, `draft_module_source`, `generate_falsification_probe`, `generate_function_falsifier_probe`, `generate_integration_probe`, `arbitrate_probe_failure`, `audit_module_semantics`, `generate_ui_smoke_actions`, `diagnose_verification_failure`, `repair_module_source` |
| [`local_swarm.py`](../hivo/hybrid/local_swarm.py) | Transactional local multi-subagent + 6-stage autonomous verification orchestrator (Layers 1, 2, 3, 4 CodeT `K×M` Candidate×Probe tournament, 4.5 cross-module integration, and 5 headless Chromium) with atomic installation and zero solve-time external-oracle calls. Accepts an optional `event_callback(event, payload)` that observes stage lifecycle and layer-catch events (§2.1). | `run_local_swarm`, `LocalSwarmResult` |
| [`contract_completeness.py`](../hivo/hybrid/contract_completeness.py) | Pure, deterministic, stdlib-only scorer for the 5-dimension contract-completeness $\kappa$ law (`dev_rules/orchestration_rules.md` §3) over `LeafContract`, `ModuleSpec` or mapping leaves, with the `KAPPA_TARGET_FLOOR = 0.90` gate, code-leakage detection, a single-syntax-leaf check, and a compositional pass-probability predictor. Calls no model and reads no files. Background: [`DECOMPOSITION_CAPABILITY_PAPER.md`](DECOMPOSITION_CAPABILITY_PAPER.md) and [`../evidence/asymmetric-decomposition-scaling/`](../evidence/asymmetric-decomposition-scaling/README.md) (historical v1 research evidence, not a current pass guarantee). | `score_leaf_contract`, `summarize_plan_completeness`, `ContractIndicators`, `ContractCompletenessError`, `KAPPA_TARGET_FLOOR`, `validate_no_code_leakage`, `validate_single_syntax_leaf`, `predict_compositional_pass_probability` |
| [`obligations_and_packets.py`](../hivo/hybrid/obligations_and_packets.py) | Deterministic planning checks with no execution or filesystem authority: extracts explicit English interaction/reload/file clauses from a prompt as `BehavioralObligation`s (not a general spec parser), validates that scenario steps cover them, enforces requirement ownership and file fences, and bounds worker packet size | `extract_prompt_obligations`, `validate_obligation_coverage`, `validate_requirement_ownership`, `bound_worker_packet`, `BehavioralObligation` |
| [`__init__.py`](../hivo/hybrid/__init__.py) | Public package surface | Re-exports runner, swarm orchestrator, config/result dataclasses, prompt builders, and the $\kappa$ / obligation helpers |

> **Integration boundary:** `contract_completeness.py` and `obligations_and_packets.py` are standalone checks callable by a host; `local_swarm.py` does not yet call them at runtime.

### 1.3 Live Smoke & Benchmark Harnesses (`scripts/`)
- [`scripts/run_main_live_verification.py`](../scripts/run_main_live_verification.py): Live `main` matrix (`M1` bilingual streaming, `M2` single-file synthesis, `M3` multi-file DAG, `M4` brownfield line repair, `M5` Python swarm, `M6` Chromium web swarm) against loopback Ollama and sealed Docker, with host-owned independent oracles run on the installed bytes. Each model gets its own cohort (no fallback); it requires a fresh `--output-dir`, never overwrites `results.json`, and `--dry-run` checks imports, model tags and image IDs without inference. Measured results: [`worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md`](worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md) and, after the SOLID refactor, [`worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md`](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md).
- [`scripts/launch_tui.py`](../scripts/launch_tui.py) and [`scripts/run_tui_live_smoke.py`](../scripts/run_tui_live_smoke.py): launcher and live smoke (T1-T4) for the interactive terminal shell over these routes; see [`TUI_ARCHITECTURE.md`](TUI_ARCHITECTURE.md).
- [`configs/hybrid-free.example.json`](../configs/hybrid-free.example.json): Example free-tier endpoint pairing (OpenRouter `openai_compat` orchestrator with `think=true`, local Ollama `qwen3.5:2b-q4_K_M` worker with `num_ctx=4096`, `think=false`); the key is read from `OPENROUTER_API_KEY`, never stored in the file.
- [`scripts/run_local_hivo.py`](../scripts/run_local_hivo.py): Single-file prompt CLI over the direct local route; emits an external run receipt and distinguishes a candidate from exact-byte verification.
- [`scripts/probe_hybrid_models.py`](../scripts/probe_hybrid_models.py): Runs dependent tool calls, replays the prior tool result, and checks structured termination. `--local-only` skips cloud configuration.
- [`scripts/run_swebench_hybrid.py`](../scripts/run_swebench_hybrid.py): Zero-leakage official `SWE-bench Verified` Docker runner with streaming `tarfile` extraction (preserving `.git` and Windows `core.symlinks=false` stubs), universal conda activation, pre-solve `[ENV OK]` + baseline oracle check, and 1-image-at-a-time cleanup.

---

## 2. Core Runtime Flow & Current Guarantees

```text
User Task
  -> HybridAgentRunner.run(workspace_root, task)
     1. Build static orchestrator ToolBinding (auto-omits ask_user if headless; attaches extra_orchestrator_tools & optional run_command)
     2. Orchestrator Loop (up to max_orchestrator_turns, max_elapsed_sec):
        - Bound serialized history (including call arguments); keep the task and intact call/result groups or stop explicitly
        - Call cloud/orchestrator client (think=True, strips reasoning into telemetry)
        - Execute read/plan/verify tools or dispatch_worker(packet):
            a. Apply the optional host dispatch policy, then snapshot exact bytes of the fenced files
            b. Spawn fenced static coder worker ToolBinding (default 3 tools: read_file, edit_file, write_file)
            c. Run worker sub-loop (think=False, capped num_ctx, max_worker_turns, max_consecutive_worker_errors=2)
            d. On failed writes/checks: restore the snapshot when rollback is enabled; report rollback errors explicitly
            e. Return actual changed files and a bounded diff, with a truncation flag and original character count
     3. Return loop termination separately from the result of the trusted host checker, if supplied
```

### Key Configuration Defaults (`HybridRunConfig`)
- `max_orchestrator_turns = 16`, `max_worker_turns = 6`, `max_worker_dispatches = 6`, `max_consecutive_worker_errors = 2`
- `orchestrator_max_read_lines = 200`, `orchestrator_max_output_chars = 16_000`, `worker_max_read_lines = 180`
- `max_history_chars = 20_000`, `worker_max_history_chars = 10_000`, `max_worker_diff_chars = 2_400`, `max_elapsed_sec = 300.0`, `auto_checkpoint_worker = True`
- `protected_paths: tuple[str, ...] = ()`, `extra_orchestrator_tools: tuple[ToolSpec, ...] = ()`

### 2.1 Structured Trace & Live Event Observation

- **Stamped trace entries:** every `HybridAgentRunner` trace entry (and therefore every `worker_trace` entry in `LocalTaskResult` and in the live matrix `results.json`) starts with `event`, then carries `seq` (1-based position in the trace) and `elapsed_ms` (monotonic milliseconds since the run began, rounded to `0.1`), followed by event-specific keys.
- **`reason`:** `worker_candidate_checked` records `passed` and `reason` (`accepted` or `rejected`); `worker_finished` records the stop `reason` (for example `candidate_verified`, `max_turns`). A `worker_tool` entry with an `error_code` (for example `TOOL_SCHEMA_ERROR`) shows a turn the model spent without a usable action.
- **`draft_sha256`:** when a host `accept_candidate` check runs on a source draft, `worker_candidate_checked` adds the SHA-256 of the checked bytes. It identifies a draft without storing its source, so a repeated draft is visible as a repeated digest. It is omitted when no digest is available.
- **`event_callback`:** `run_local_task(..., event_callback=fn)` and `HybridAgentRunner(..., event_callback=fn)` call `fn(event, payload)` for every trace entry as it is emitted (payload includes `seq` and `elapsed_ms`). `run_local_swarm(..., event_callback=fn)` calls it for `stage_started`, `stage_completed` and `layer_catch`. The callback is an observer: a non-callable value is rejected up front (`run_local_task`); an exception raised by it never changes the run (the runner records an `event_callback_error` trace entry, the swarm ignores it). The terminal shell in [`TUI_ARCHITECTURE.md`](TUI_ARCHITECTURE.md) uses this hook for live progress.

### Evidence Boundary

The host can opt into verified dependency ordering; default hybrid plans do not gain that authority automatically. Neither a successful tool action nor `completed` substitutes for independent functional verification. The local-only CLI is intentionally single-file. The separate local plan API requires host-declared interfaces and checks: it does not claim that a small local model discovered the decomposition itself. Provider-route comparisons and generalization to other local models require separate measurements.

### Focused local retries

For staged new source files, `run_local_plan(..., retry_rejected_drafts=True, public_check_hints=..., include_prerequisite_sources=...)` aggregates all failed leaf-check obligations into a bounded public hint (`<= 320` printable characters) without exposing check IDs, input vectors, expected output, or raw diagnostics, and can optionally attach bounded read-only excerpts of verified direct prerequisite files (`include_prerequisite_sources=True`) so downstream source-draft workers do not shadow or guess upstream exports. A direct source task or authorized block repair can opt in via a separate trusted `public_retry_feedback` callback.

Source retries run static pre-screening (unbound Python symbols and unavailable external CommonJS packages), step retry sampling temperatures (`0.25` up to `0.65`), and carry a complete model-owned draft as correction data when it fits; a repeated draft or a draft that does not fit restarts with the task and bounded feedback. Block repair (`run_local_block_repair(..., context_lines=...)`) presents optional read-only surrounding lines and the exact authorized slice as collision-safe fenced data before desired behavior, deduplicating repeated rejected candidates. Neither route is enabled by default.

---

## 3. Standalone Offline Verification Suite

All provider normalization (including SSE/NDJSON streaming framing, split-UTF-8 and `<think>` filtering, and interrupted-stream handling), backoff parsing, `.env` isolation, history compaction, worker fencing, circuit breakers, atomic rollback, $\kappa$ scoring, and obligation checks are verified offline with zero LLM calls:

```powershell
python -B scripts/check.py
```

On the 2026-12-03 `refactor/v2-engine-and-tui` branch this runs `568` offline tests (`0` failures, `4` skipped), including `hivo/tui/` (`python scripts/check.py --tui` selects only those; `--orchestration` now includes them). The `main` consolidation ran `522`. `scripts/check.py` strips inherited `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_*` and `GIT_CONFIG_VALUE_*` variables from its child processes so tests that create Git repositories use their own settings.

### Live Evidence Boundary (2026-12-03)

A live `main` matrix (`N=12` case runs: 6 cases × 2 local models) verified `8/12`. Streaming, direct synthesis and brownfield repair verified on both models; the multi-file DAG failed on both; the Python and web swarms verified only on `qwen2.5-coder:3b`. This is a small-sample, single-host, single-run measurement, not a release score. See the [dossier](worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md).

### Live Evidence Boundary after the SOLID refactor (2026-12-03, `qwen2.5-coder:3b` only)

With the `_linker_*` and `_runner_*` submodules in place, a first `M1`–`M6` run verified `5/6`; its new `worker_trace` showed `M3` turns 4, 6 and 8 rejected with `TOOL_SCHEMA_ERROR` because a single fenced block with a short preamble was not accepted as a draft. After `_extract_single_source_block` accepted that unambiguous shape (with an offline regression test), the next run verified `6/6`. A separate live TUI smoke verified `4/4`. Both are single-trial, single-model, single-host observations (`N=6` and `N=4`), not a release score, and the `6/6` run is not a controlled A/B of the fix. See the [dossier](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md).
