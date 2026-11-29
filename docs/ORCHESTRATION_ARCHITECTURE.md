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
| [`clients.py`](../hivo/providers/clients.py) | Stdlib-only (`urllib.request`) OpenAI-compatible cloud client and local Ollama client with wire-format normalization, `<think>`/`reasoning_content` extraction, structured-output fallback, and retryable HTTP backoff (`Retry-After` + Go-style `x-ratelimit-reset-*` duration parser clamped to monotonic deadline) | `ModelClient`, `OpenAICompatClient`, `OllamaClient`, `RawHttpResponse`, `create_client`, `normalize_tool_calls`, `strip_think_blocks`, `extract_rate_limit_headers` |
| [`__init__.py`](../hivo/providers/__init__.py) | Public package surface | Re-exports all config types, presets, clients, and env helpers |

### 1.2 Asymmetric Orchestrator + Worker Runtime (`hivo/hybrid/`)

| Module | Responsibility | Key Exports / Symbols |
| :--- | :--- | :--- |
| [`prompts.py`](../hivo/hybrid/prompts.py) | Role-specific compact system prompts and worker packet formatter (one-small-problem-at-a-time orchestrator planning/delegation/diff-audit rules; ultra-compact worker stop-on-success rules) | `build_orchestrator_system_prompt`, `build_worker_system_prompt`, `format_worker_task_prompt` |
| [`runner.py`](../hivo/hybrid/runner.py) | Asymmetric loop with a hard serialized-history ceiling, call/result pairing, one dispatch per turn, exact target snapshots and rollback, and separate termination and verification states | `HybridAgentRunner`, `HybridRunConfig`, `WorkerRunReport`, `HybridRunResult` |
| [`delta.py`](../hivo/hybrid/delta.py) | Byte-based changed-file inventory and bounded unified-diff feedback with explicit truncation metadata | `compute_worker_delta`, `WorkerDelta` |
| [`dispatch_policy.py`](../hivo/hybrid/dispatch_policy.py) | Opt-in host plan, explicit review decisions, exact file ownership, dependency receipts, and independent leaf checks. The model cannot grant itself approval. | `DispatchPolicy`, `DispatchPlan`, `LeafContract` |
| [`local.py`](../hivo/hybrid/local.py) | Opt-in direct v2 worker for one caller-authorized file, one loopback Ollama model, no model planner or shell. Verification is separate from successful tool execution. | `run_local_task`, `LocalTaskResult` |
| [`local_plan.py`](../hivo/hybrid/local_plan.py) | Runs a host-declared local DAG one authorized file at a time. It stages outputs, requires verified producer receipts before dependent work, and runs an independent integration check before keeping the plan. | `run_local_plan`, `LocalPlanResult` |
| [`local_repair.py`](../hivo/hybrid/local_repair.py) | Local repair of one reviewed line range. Feedback is an actual bounded diff of the rejected block; only bytes accepted by the independent checker are written. | `run_local_block_repair`, `LocalRepairResult` |
| [`__init__.py`](../hivo/hybrid/__init__.py) | Public package surface | Re-exports runner, config/result dataclasses, and prompt builders |

### 1.3 Live Smoke & Benchmark Harnesses (`scripts/`)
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

---

## 3. Standalone Offline Verification Suite

All provider normalization, backoff parsing, `.env` isolation, history compaction, worker fencing, circuit breakers, and atomic rollback behaviors are verified offline with zero LLM calls:

```powershell
python -m unittest tests.test_providers tests.test_hybrid_runner -v
```
