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
| [`runner.py`](../hivo/hybrid/runner.py) | Asymmetric loop with a hard serialized-history ceiling, call/result pairing, one dispatch per turn, exact target snapshots and rollback, and separate termination and verification states | `HybridAgentRunner`, `HybridRunConfig`, `WorkerRunReport`, `HybridRunResult` |
| [`delta.py`](../hivo/hybrid/delta.py) | Byte-based changed-file inventory and bounded unified-diff feedback with explicit truncation metadata | `compute_worker_delta`, `WorkerDelta` |
| [`dispatch_policy.py`](../hivo/hybrid/dispatch_policy.py) | Opt-in host plan, explicit review decisions, exact file ownership, dependency receipts, and independent leaf checks. The model cannot grant itself approval. | `DispatchPolicy`, `DispatchPlan`, `LeafContract` |
| [`local.py`](../hivo/hybrid/local.py) | Opt-in direct v2 worker for one caller-authorized file, one loopback Ollama model, no model planner or shell. Verification is separate from successful tool execution. | `run_local_task`, `LocalTaskResult` |
| [`local_plan.py`](../hivo/hybrid/local_plan.py) | Runs a host-declared local DAG one authorized file at a time. It stages outputs, requires verified producer receipts before dependent work, and runs an independent integration check before keeping the plan. Opt-in retries can re-emphasize a failed public requirement. | `run_local_plan`, `LocalPlanResult` |
| [`local_repair.py`](../hivo/hybrid/local_repair.py) | Local repair of one reviewed line range. Retries can use a host-approved public requirement; only bytes accepted by the independent checker are written. | `run_local_block_repair`, `LocalRepairResult` |
| [`swarm_types.py`](../hivo/hybrid/swarm_types.py) | Shared immutable contracts for multi-subagent project topologies, extracted artifact certificates, falsification outcomes, UI smoke actions, and layer verdicts | `SwarmProjectSpec`, `ModuleSpec`, `ArtifactCertificate`, `LayerVerdict`, `FalsificationOutcome`, `UISmokeAction`, `SubAgentCallMetric` |
| [`compositional_linker.py`](../hivo/hybrid/compositional_linker.py) | Deterministic zero-LLM Layer 1 (syntax, diff-fence, unbound-symbol, Python comprehension/stale-loop scope, `sys.argv`/`process.argv` off-by-one, dead-empty `Set`, JS TDZ/lexical-scope/const-reassignment, HTML landmark/duplicate-id/defer, CSS focus/button collapse) and Layer 2 (cross-file Python/JS export & arity, container duplication, upstream namespace delegation, `verify_declared_module_dependencies`, and `verify_spec_certificate_alignment`) verifier | `extract_artifact_certificate`, `format_certificate_summary`, `verify_compositional_links`, `verify_declared_module_dependencies`, `verify_spec_certificate_alignment` |
| [`sandbox_verifier.py`](../hivo/hybrid/sandbox_verifier.py) | Layer 3 isolated container/subprocess runtime verifier checking import purity, CommonJS/callable presence, zero-arg CLI stderr/exit discipline, `pytest.raises` probe shim, `is_probe_self_error`, and `detect_candidate_runtime_crash` | `DockerSandboxExecutor`, `LocalSubprocessSandboxExecutor`, `verify_module_runtime`, `run_sandbox_probe`, `is_probe_self_error`, `detect_candidate_runtime_crash` |
| [`browser_verifier.py`](../hivo/hybrid/browser_verifier.py) | Layer 5 task-agnostic sealed Chromium verifier (Windows-safe zlib CLI compression, `1280x800` & `390x844` responsive geometry & `16x16px` hit-target checks, modal-dialog blocker, empty-startup `aria-live`/list checks, non-destructive `<select>` filter cycle, dynamic button & `localStorage` reload persistence checks, and `window.<Namespace>` X-ray call tracer) | `verify_browser_app`, `run_browser_check`, `BrowserCheckResult` |
| [`subagents.py`](../hivo/hybrid/subagents.py) | Specialized non-thinking local sub-agent roles (`TopologyPlannerAgent`, `InterfaceContractArchitectAgent`, `SpecChecklistAgent`, `LeafBuilderAgent`, `AdversarialFalsifierAgent`, `FunctionFalsifierAgent`, `IntegrationVerifierAgent`, `FailureArbitratorAgent`, `SemanticSpecAuditorAgent`, `BrowserInteractionAuthor`, `RootCauseDiagnosticianAgent`, `DiagnosticRepairAgent`) | `plan_project_topology`, `compile_project_interface_contract`, `compile_leaf_checklist`, `draft_module_source`, `generate_falsification_probe`, `generate_function_falsifier_probe`, `generate_integration_probe`, `arbitrate_probe_failure`, `audit_module_semantics`, `generate_ui_smoke_actions`, `diagnose_verification_failure`, `repair_module_source` |
| [`local_swarm.py`](../hivo/hybrid/local_swarm.py) | Transactional local multi-subagent + 6-stage autonomous verification orchestrator (Layers 1, 2, 3, 4 CodeT `K×M` Candidate×Probe tournament, 4.5 cross-module integration, and 5 headless Chromium) with atomic installation and zero solve-time external-oracle calls | `run_local_swarm`, `LocalSwarmResult` |
| [`contract_completeness.py`](../hivo/hybrid/contract_completeness.py) | Pure, deterministic, stdlib-only scorer for the 5-dimension contract-completeness $\kappa$ law (`dev_rules/orchestration_rules.md` §3) over `LeafContract`, `ModuleSpec` or mapping leaves, with the `KAPPA_TARGET_FLOOR = 0.90` gate, code-leakage detection, a single-syntax-leaf check, and a compositional pass-probability predictor. Calls no model and reads no files. Background: [`DECOMPOSITION_CAPABILITY_PAPER.md`](DECOMPOSITION_CAPABILITY_PAPER.md) and [`../evidence/asymmetric-decomposition-scaling/`](../evidence/asymmetric-decomposition-scaling/README.md) (historical v1 research evidence, not a current pass guarantee). | `score_leaf_contract`, `summarize_plan_completeness`, `ContractIndicators`, `ContractCompletenessError`, `KAPPA_TARGET_FLOOR`, `validate_no_code_leakage`, `validate_single_syntax_leaf`, `predict_compositional_pass_probability` |
| [`obligations_and_packets.py`](../hivo/hybrid/obligations_and_packets.py) | Deterministic planning checks with no execution or filesystem authority: extracts explicit English interaction/reload/file clauses from a prompt as `BehavioralObligation`s (not a general spec parser), validates that scenario steps cover them, enforces requirement ownership and file fences, and bounds worker packet size | `extract_prompt_obligations`, `validate_obligation_coverage`, `validate_requirement_ownership`, `bound_worker_packet`, `BehavioralObligation` |
| [`__init__.py`](../hivo/hybrid/__init__.py) | Public package surface | Re-exports runner, swarm orchestrator, config/result dataclasses, prompt builders, and the $\kappa$ / obligation helpers |

> **Integration boundary:** `contract_completeness.py` and `obligations_and_packets.py` are standalone checks callable by a host; `local_swarm.py` does not yet call them at runtime.

### 1.3 Live Smoke & Benchmark Harnesses (`scripts/`)
- [`scripts/run_main_live_verification.py`](../scripts/run_main_live_verification.py): Live `main` matrix (`M1` bilingual streaming, `M2` single-file synthesis, `M3` multi-file DAG, `M4` brownfield line repair, `M5` Python swarm, `M6` Chromium web swarm) against loopback Ollama and sealed Docker, with host-owned independent oracles run on the installed bytes. Each model gets its own cohort (no fallback); it requires a fresh `--output-dir`, never overwrites `results.json`, and `--dry-run` checks imports, model tags and image IDs without inference. Measured results: [`worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md`](worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md).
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

At the 2026-12-03 `main` consolidation this runs `522` offline tests. `scripts/check.py` strips inherited `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_*` and `GIT_CONFIG_VALUE_*` variables from its child processes so tests that create Git repositories use their own settings.

### Live Evidence Boundary (2026-12-03)

A live `main` matrix (`N=12` case runs: 6 cases × 2 local models) verified `8/12`. Streaming, direct synthesis and brownfield repair verified on both models; the multi-file DAG failed on both; the Python and web swarms verified only on `qwen2.5-coder:3b`. This is a small-sample, single-host, single-run measurement, not a release score. See the [dossier](worklogs/abozena/2026-12-03_main-branch-consolidation-and-live-audit/REPORT.md).
