# Shared Application Core Architecture (`docs/APP_CORE_ARCHITECTURE.md`)

> - **Status:** Living current-state implementation documentation (`hivo/app_core/`, `tests/test_app_core_parity.py`)
> - **Scope:** The small, standard-library-only package that holds the application policies the interactive TUI (`hivo/tui/`) and the Desktop service (`hivo/desktop/`) must apply identically: secret redaction, endpoint and credential-scope validation, workspace path fences, session titles and read-only chat history, and agent-node normalization. It adds no execution authority and calls no model.
> - **Related Specs:** [`TUI_ARCHITECTURE.md`](TUI_ARCHITECTURE.md) · [`TOOLS_ARCHITECTURE.md`](TOOLS_ARCHITECTURE.md) (path and secret fences) · [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) · [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md) · `docs/DESKTOP_STUDIO_ARCHITECTURE.md` *(on `feat/studio-gui`)*
> - **Measured Evidence:** `docs/worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md`

---

## 1. Why a Shared Core

The TUI and the Desktop service are two surfaces over one engine. Before `hivo/app_core/`, each surface carried its own copy of the same policies, so a fix in one (for example a streamed-credential cut, a loopback-URL rule or an unsafe-path rule) could silently be missing from the other. The core makes each policy exist once; a surface may adapt its result to its own types and transport, but it may not re-implement the decision.

Design invariants:

- **Standard library only, no surface imports.** `hivo/app_core/` imports only the standard library and itself. It never imports `hivo.tui`, `hivo.desktop`, `hivo.providers`, `hivo.hybrid` or `hivo.tools`.
- **Surfaces never import each other.** `hivo/tui/` does not import `hivo/desktop/` and the reverse; shared behavior goes through the core.
- **Pure policy, no I/O of record.** Functions validate, normalize or redact their inputs. The only filesystem access is `Path.resolve()` for the alias checks in `paths.py`; nothing reads or writes workspace or state files.
- **Fail closed.** Invalid endpoints, unsafe paths and overlapping state directories raise `ValueError`; an endpoint key is returned only for its own canonical origin and path.

## 2. Module Map (`hivo/app_core/`)

| Module | Public surface | Policy it owns |
| :--- | :--- | :--- |
| [`redaction.py`](../hivo/app_core/redaction.py) | `redact_sensitive_text`, `redact_data`, `StreamVisibleFilter` | Masks `authorization`, `api_key` and `x-api-key` values, `Bearer` tokens and vendor key prefixes (`sk-`, `gsk_`, `nvapi-`, `AIza`) plus caller-supplied literals in text and nested data; the stream filter hides `<think>` blocks (including nested tags) and withholds any credential fragment until it can tell the fragment is safe, at every character or byte cut of a stream. |
| [`endpoints.py`](../hivo/app_core/endpoints.py) | `CLOUD_PRESETS` (`openai`, `groq`, `nvidia`, `openrouter`, `cerebras`, `gemini`, `deepseek`), `normalize_ollama_loopback_url`, `validate_local_model_tag`, `resolve_preset_api_key`, `build_models_endpoint_url` | Ollama URLs must be literal loopback HTTP with an explicit port in `1`–`65535` and no credentials, path, query or fragment (`localhost` becomes `127.0.0.1`); local model tags must be explicit, non-cloud and free of whitespace and control characters; an environment key is read only when the base URL is the preset's canonical origin and path; the models endpoint appends `/v1/models` or `/models` without a duplicate version. |
| [`paths.py`](../hivo/app_core/paths.py) | `ensure_disjoint_state_dir`, `validate_safe_relative_path` | State and workspace directories must be disjoint in both directions; a workspace-relative path may not be absolute, traverse with `..`, name Git internals (`.git`), secrets (`.env*` other than templates, key files, `credentials*.json`, `.ssh`, `.aws`, `.netrc`, ...) or Windows device names, and is checked again after alias resolution. Rules are applied on any host OS. |
| [`sessions.py`](../hivo/app_core/sessions.py) | `derive_session_title`, `is_auto_title_eligible`, `ChatTurnPair`, `build_readonly_chat_messages` | A session is auto-titled only while its title is empty, a default (`New chat` or the Arabic default) or a generated `Session <hex>` name, never after a user-chosen name; the title is the first meaningful public line (fences, headings, slash prefixes, `<think>` text and secrets removed) capped at `6` words and `60` characters. Read-only chat history keeps the newest complete exchanges (at most `6` pairs, `1,500` characters per message, `6,000` in total), sanitized, and always appends the current prompt verbatim. |
| [`telemetry.py`](../hivo/app_core/telemetry.py) | `NormalizedAgentNode`, `normalize_swarm_stage_event`, `normalize_worker_lifecycle_event` | Turns engine `stage_*`, `layer_catch` and `worker_*` events into immutable agent nodes. A swarm worker's target files are retained on completion, but its **changed** files are claimed only when the stage reports them or the stage is verified; a hybrid worker keeps its reported file delta even on a non-success status. |

## 3. Who Consumes What

| Policy | `hivo/tui/` | `hivo/desktop/` |
| :--- | :--- | :--- |
| Redaction (`redaction`) | `safety.py` (`redact_sensitive_text`, `redact_data`, `StreamVisibleFilter`) | `protocol.py`, `runtime_service.py` |
| Endpoints and credential scope (`endpoints`) | `config.py` (presets, loopback and model-tag validation, key resolution) | `model_discovery.py` |
| Paths (`paths`) | `config.py` (disjoint state dir, safe target path) | `workspace_files.py`, `runtime_service.py` |
| Sessions (`sessions`) | `session_store.py` (first-prompt auto-title), `routes.py` (bounded chat history) | `runtime_service.py` (first-prompt auto-title, read-only follow-up history) |
| Telemetry (`telemetry`) | not consumed | `runtime_service.py` (swarm and worker nodes behind the Studio `agent.status` events) |

The TUI renders engine events directly and has no agent-node view, so it does not use `telemetry`; the parity tests assert that each surface uses the policies it consumes, not that both use all five.

## 4. Enforcement: `tests/test_app_core_parity.py`

[`tests/test_app_core_parity.py`](../tests/test_app_core_parity.py) holds `51` offline tests (`python -m unittest tests.test_app_core_parity`: `51` tests, `OK`). They are collected by `scripts/check.py` through the `test_app_core_*.py` pattern in the `--orchestration` scope and the full gate.

| Test class | What it pins | Class |
| :--- | :--- | :--- |
| `DependencyBoundaryTests` | The core imports only the standard library or itself; the offline runner discovers the core tests only in the intended scopes | unit |
| `RedactionTests`, `EndpointTests`, `SessionTests`, `PathTests`, `TelemetryTests` | The behavior of each module, including credentials split at every cut, loopback and port boundaries, canonical-origin key lookup, title and history caps, escapes, device names and alias resolution, and unverified changes never claimed | unit |
| `TuiDelegationTests`, `DesktopDelegationTests` | Each surface imports the core and keeps no private copy of a policy; the surface result equals the core result for text, structures and streams at every split; the Desktop streaming adapter never publishes what the core filter withholds | unit / controlled functional |
| `AstGateSelfTests`, `SurfaceDelegationMatrixTests` | An AST gate that resolves every import style and reports a surface that forks a core policy (re-implements a function or subclasses `StreamVisibleFilter` to change its behavior); it fails if a surface imports the other surface or stops using a policy it consumes | unit (static analysis) |
| `LiveGuiRunnerContractTests` | The live GUI runner and Playwright spec agree on cases, workspaces, screenshots, seeds and written metrics; Docker preflight and executors never report an unavailable or timed-out run as executed; the case-3 check requires exactly the seven real swarm agents | unit / controlled functional |

Negative and boundary coverage is part of each class (invalid ports and URLs, `..` and device-name paths, tampered case-4 results, a stream cut inside a credential or a `<think>` tag, a forked policy).

Run the scope while iterating: `python scripts/check.py --orchestration`; the full gate remains `python scripts/check.py`.

## 5. Adding or Changing a Shared Policy

1. Put the decision in the matching `hivo/app_core/` module (or add one) with standard-library imports only.
2. Make every surface that needs it call the core; do not copy or subclass-and-change it.
3. Add an offline test in `tests/test_app_core_parity.py` with a negative or boundary case, and extend the surface delegation matrix if a surface gains a consumer.
4. Re-run `python scripts/check.py`.

## 6. Known Gaps

- The core is verified offline. Live behavior is covered only through the surfaces: the TUI and Desktop live runs (`docs/worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md`) exercise the delegated code paths but do not assert each policy individually.
- `telemetry` has one consumer (the Desktop service). If the TUI later renders agent nodes it must use the same normalizers.
- Session auto-titling is shared as a policy, but each surface stores the title itself (SQLite for the TUI, the AppData session row for the Desktop service); the storage is not shared.
- The Studio frontend (TypeScript) and the Tauri host (Rust) cannot import a Python package; their rendering and allow-list rules follow the service's results and are covered by their own tests (`docs/DESKTOP_STUDIO_ARCHITECTURE.md`).
