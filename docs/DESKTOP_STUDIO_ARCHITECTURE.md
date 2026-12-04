# Desktop & Web Studio Architecture (`docs/DESKTOP_STUDIO_ARCHITECTURE.md`)

> - **Status:** Living current-state implementation documentation (`hivo/desktop/` + `hivo/providers/streaming.py` + `apps/studio/` + Windows release packaging scripts). Describes the `feat/studio-gui` line (the engine on `main` plus the Studio, now carrying the SOLID-refactored Desktop service and `OrchCode_Studio` frontend) as measured on `2026-12-03` in [the post-rebase dossier](worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md), [the UI-port dossier](worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md) and [the SOLID-refactor dossier](worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md), and re-audited component by component on `2026-12-04` in [the full-component audit dossier](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md); the same day the Desktop service was moved onto the shared [`hivo/app_core/`](APP_CORE_ARCHITECTURE.md) policies and the Studio UX was made truthful and unified (auto-titled sessions, multi-turn diff continuity, a swarm dock that draws only real agents, 1-click Retry, mid-run clarification answered in the main composer, one OrchCode theme), measured in [the shared-core dossier](worklogs/abozena/2026-12-04_shared-app-core-and-ux-truth-audit/REPORT.md); live results are small single-trial samples against one local model, not a release or universal-reliability claim.
> - **Branch Layout:** [`BRANCH_GUIDE.md`](BRANCH_GUIDE.md) *(`main` = standalone v2 engine + `hivo/tui/` interactive TUI; `feat/studio-gui` = `main` + the refactored Desktop service and first-party OrchCode Studio GUI)*
> - **Governing Rules:** [`../dev_rules/tool_rules.md`](../dev_rules/tool_rules.md) · [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md) *(the desktop layer fences, but never weakens, the v2 tool/orchestration guardrails)*
> - **Engine Reference:** [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) · [`TOOLS_ARCHITECTURE.md`](TOOLS_ARCHITECTURE.md) · [`HYBRID_MODEL_STRATEGY.md`](HYBRID_MODEL_STRATEGY.md) · [`APP_CORE_ARCHITECTURE.md`](APP_CORE_ARCHITECTURE.md) *(policies shared with the TUI)*
> - **Third-Party Provenance:** [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) *(MIT-licensed concepts adapted for the DAG scheduler and short-term memory)*
> - **Scope:** Mini Hivo is **v2 only**. Studio drives the existing `hivo/hybrid/` runtime (`HybridAgentRunner` and the `hivo/tools/` write-fenced worker); it contains no retired v1 code.

---

## 1. Topology: One Authority, Thin Clients

```text
React Studio UI (apps/studio, Vite)          Tauri 2 host (apps/studio/src-tauri, Rust)
  Web mode: Vite page + injected bootstrap     Desktop mode: native window, DPAPI vault,
                    │                          allow-listed commands, service supervisor
                    │  loopback HTTP + SSE            │ spawns + health-checks
                    ▼  (auth token per run)           ▼
        hivo/desktop/http_server.py  ──►  hivo/desktop/runtime_service.py  (MiniHivoDesktopService)
                                              │ single authority: AppData state + workspace write leases
                                              ▼
                         HybridAgentRunner (cloud planner + fenced local Worker) via hivo/providers/
```

Design invariants:

- **Single authority.** Only the Python service (`MiniHivoDesktopService`) opens the AppData SQLite database and writes into user workspaces. The React UI and the Tauri host never touch either directly; the UI is a client of `/api/...` routes.
- **Loopback + per-run token.** `DesktopHTTPServer` binds only `127.0.0.1` (any other host is rejected), mints a random `secrets.token_urlsafe(32)` auth token per process, and accepts it only via `X-Hivo-Auth-Token` or `Authorization`. Browser `Origin`s are restricted to loopback or the Tauri origins. SSE connections may instead present a short-lived (single-session, TTL-bound, capped at 1024) `stream_token`, because `EventSource` cannot set headers.
- **Handshake.** The service writes a JSON handshake (`protocol_version`, `port`, `pid`, `started_at`, `auth_token`) to a `--handshake-file`; supervisors read it, then confirm `GET /api/health` with the token before the UI is allowed to connect. Handshake contents are never printed by `scripts/launch_studio.py --headless-check`.
- **Secrets never reach the webview.** Provider API keys are stored by the Tauri host in a per-user DPAPI-encrypted vault and pushed to the service over the authenticated loopback channel; the webview only sees booleans. Public text and events are redacted (`redact_sensitive_text`, event-payload redaction of `authorization`/`api-key` style fields and vendor key prefixes).

---

## 2. Module Inventory (`hivo/desktop/`)

The SOLID refactor (see [its dossier](worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md)) moved five single-responsibility modules out of `runtime_service.py` without changing routes or behavior; an offline test asserts they import without the facade and without import cycles. "Wired" means imported/used by `MiniHivoDesktopService` in `runtime_service.py` at the inspected revision. "Library" modules are exported from `hivo/desktop/__init__.py` and unit-tested, but are **not** imported by the running service today; do not assume their behavior is what the live service does (see §3 and §11).

| Module | Role | Status |
| :--- | :--- | :--- |
| `protocol.py` | Versioned (`PROTOCOL_VERSION = "1.0.0"`) frozen DTOs shared with Studio: `HandshakeInfo`, `WorkspaceRecord`, `ChatMessage`, `PlanSnapshot`/`PlanTaskItem`, `ApprovalRequestRecord`, `FileDiffRecord`, `VerificationCheckRecord`, `ProjectMemoryEntry`, `ServerEventEnvelope`, `SubmitTurnRequest`; the 16-command `SLASH_COMMANDS` registry (English + Arabic labels); redaction helpers | Wired |
| `http_server.py` | Loopback-only HTTP/SSE transport, auth/Origin checks, stream tokens, workspace preview with a restrictive CSP, CLI entrypoint `python -m hivo.desktop.http_server --handshake-file … --app-data-dir …` | Wired |
| `runtime_service.py` | `MiniHivoDesktopService` facade (2,647 lines at `2026-12-04`, after the SOLID extraction and the shared-core delegation): AppData state, workspace writer leases, run lifecycle, approvals/clarifications, checkpoints/rollback, verification orchestration, `_DesktopRunner(HybridAgentRunner)`. It composes the five extracted modules below and re-exports `ServiceError` | Core |
| `runtime_common.py` | Shared primitives: `ServiceError`, `utc_now`, ID/JSON/hash/bounded-text helpers, lazy module import and the terminal run-status set. Imports only `protocol.py` | Wired (extracted) |
| `workspace_files.py` | Workspace path policy (relative-only, no escape, secret and device-name paths refused), 8 MiB bounded reads and the file-tree walk that skips `.git`, `.venv`, `node_modules` and similar, plus preview file types | Wired (extracted) |
| `db_schema.py` | Inline `studio_*` SQLite DDL, `open_database` (WAL, `synchronous=FULL`, `foreign_keys=ON`) and row-to-record converters for workspaces, sessions, checkpoints and memory | Wired (extracted) |
| `git_ops.py` | Read-only Git inspection (`inspect_git_status`, `inspect_git_diff`) and the allow-listed terminal runner (`execute_workspace_command`) behind the §4 `git-status`, `git-diff` and `command` routes, including the Docker-isolated `unittest` path | Wired (extracted) |
| `model_discovery.py` | Provider settings normalization, endpoint-scoped credential lookup, `discover_provider_models` and `check_provider_health` with an injectable probe (offline-testable) behind `settings/models` and `doctor` | Wired (extracted) |
| `intake_router.py` | `IntakeRouter` compiles a prompt (English/Arabic; polite openers, a leading file-scope clause such as `In app.py,`, teh marbuta folded to heh, edit compounds and an attached Arabic conjunction before an ASCII file name are normalized) into a scoped plan and classifies actions *without executing them*; `PlanApprovalAuthority` binds approvals to a plan hash + workspace-state hash; blocks protected paths (`.env`, `.git`, `.ssh`, `.aws`), Windows device names and absolute/escaping paths | Wired |
| `project_memory.py` | Project-scoped long-term memory (FTS5-indexed), admitting only explicit user decisions and facts promoted from a verification that really executed; on-read freshness (`stale`) checks | Wired |
| `workspace_registry.py` | Workspace metadata + exclusive writer leases (`WorkspaceWriteLease`, `compute_workspace_id`); the service falls back to its own file lease when absent | Wired |
| `web_verifier.py` / `python_verifier.py` | Independent behavioral verifiers (§8) | Wired |
| `docker_sandbox.py` | `IsolatedDockerSandbox`: disposable staged workspace copy, no network, bounded resources, scrubbed env, secret files excluded; Docker missing/unreachable is `verification_unavailable`, never a pass | Wired |
| `process_supervisor.py` | `ManagedServiceProcess`, Windows Job Object (`KILL_ON_JOB_CLOSE`) + process-tree teardown, handshake/health wait; used by `scripts/launch_studio.py` | Used by launcher |
| `storage.py` | `DesktopStorage`: versioned normalized SQLite schema (`CURRENT_SCHEMA_VERSION = 2`, migrations, `quick_check`, FTS5 memory index) | Library |
| `event_bus.py` | `SessionEventBus`: ordered durable replay + live delivery, `IdempotentSubmissionRegistry` | Library |
| `mutation_journal.py` | `MutationJournal` (preimage-first write/delete journal, `apply_and_commit`, `reconcile_interrupted_mutations`) and `AppDataCheckpointManager` | Library |
| `workspace_diff.py` | Git-independent manifests, `RunDiffTracker` (`proposed → written → verified / user_modified / conflict`), byte-preservation verdicts | Library |
| `short_term_memory.py` | Public chat-context persistence and budgeted prompt compaction | Library |
| `dag_scheduler.py` | `DependencyTaskScheduler` (waves, cycle and file-conflict detection) and `RunLifecycleController` (pause/cancel at safe points, revalidation on resume) | Library |
| `concurrency_gate.py` | Repository-process governance utility used by multi-agent development waves (seat/overlap verification); not part of the runtime request path | Tooling |

**Shared application core.** The service no longer carries private copies of the policies it shares with the TUI; it imports them from [`hivo/app_core/`](../hivo/app_core/) ([`APP_CORE_ARCHITECTURE.md`](APP_CORE_ARCHITECTURE.md)): `protocol.py` and `runtime_service.py` use `redaction` (`redact_sensitive_text`, `redact_data`, and `StreamVisibleFilter`, which `runtime_service.py` extends only as a thin streaming adapter), `model_discovery.py` uses `endpoints` (presets, loopback URL and model-tag validation, endpoint-scoped key lookup, models URL), `workspace_files.py` and `runtime_service.py` use `paths` (safe relative paths, disjoint AppData and workspace directories), `runtime_service.py` uses `sessions` (auto-titles, bounded read-only chat history) and `telemetry` (normalized swarm and worker nodes). `tests/test_app_core_parity.py` fails if the Desktop service forks one of these policies or imports the TUI.

---

## 3. Single AppData SQLite Authority (WAL)

- **Location.** `default_app_data_dir()` resolves `HIVO_APP_DATA_DIR` if set, else `%LOCALAPPDATA%/MiniHivoDesktop` on Windows (`~/.local/share/mini-hivo-desktop` elsewhere); it must be absolute. When started by the Tauri host, the service receives `--app-data-dir` explicitly (`<host base dir>/data`, or `HIVO_APP_DATA_DIR`). `scripts/launch_studio.py` passes its own `--app-data-dir` (default `MiniHivo` under the platform data directory), so web-mode launches and the installed app do **not** share a database unless the same directory is supplied.
- **One database per AppData directory.** `state.sqlite3` is opened by exactly one service process. `MiniHivoDesktopService` takes an exclusive `desktop-authority` lease under `locks/`, refuses linked/redirected AppData files, creates the directory `0o700`, and sets `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`.
- **Never inside the project.** Sessions, events, runs, checkpoints, pre-write backups, settings and memory live only in AppData; workspaces receive only the files the user authorized. Memory rows are always scoped by `workspace_id`.
- **Per-workspace writer lease.** A turn takes a writer lease for the canonical workspace path; a second run on an overlapping workspace is refused (`409 writer_busy`) rather than interleaved, and the lease is released in `finally`.
- **Live schema.** `db_schema.py` (opened by `runtime_service.py`) creates its own `studio_*` tables inline (`studio_workspaces`, `studio_sessions`, `studio_runs`, `studio_messages`, `studio_events` with `(session_id, seq)` primary key, `studio_settings`, `studio_checkpoints`, `studio_mutations`) plus `project_memory`. The separate `DesktopStorage` schema (v2) is a tested library and is not what the service opens today (§11).

---

## 4. Wire Protocol & Routes

Routes (all under `/api/`, token required; JSON bodies; request bodies rejected on methods that do not accept one):

| Route | Purpose |
| :--- | :--- |
| `GET health`, `GET doctor` | Liveness; diagnostics (Docker, headless Chromium, provider settings) |
| `GET/POST settings/providers`, `PUT/DELETE provider-secrets/{preset}` | Model/provider settings; in-memory key registration (keys pushed by the host vault) |
| `POST settings/models` | Model discovery for the Studio model picker (`discover_models`): `ollama` (loopback `http` only, `/api/tags`, embedding models filtered) or `openai_compatible` (`https` or loopback `http`): appends `/models` to a configured API path, or `/v1/models` to a bare origin or `/api`. Discovery uses the same endpoint-scoped vault and preset environment keys as runs and doctor; credentials in URLs, query/fragment and redirects are refused, and errors are redacted; an unreachable provider returns `valid: false` with an error, never a guessed list |
| `GET/POST workspaces`, `GET workspaces/{id}/files`, `…/file?path=`, `…/preview/{path}` | Open a workspace, list/read files (size-capped, secret paths hidden), sandboxed preview |
| `GET workspaces/{id}/git-status`, `GET workspaces/{id}/git-diff` | Read-only Git inspection for the Studio source-control view (`get_git_status`, `get_git_diff`): NUL-framed `status --porcelain`, working-tree `diff`. Both apply the file-browser path policy and omit renames if either path is protected; bounded output and an 8 s deadline, repository filters/hooks disabled, redacted; a non-repository returns `is_repo: false`, a workspace outside the registry is refused |
| `POST workspaces/{id}/command` | Read-only check runner for the Studio terminal (`run_workspace_command`): only allow-listed `git` inspection subcommands (`status`, `diff`, `log`, `show`, `branch` with fixed option sets), `python --version`, `python -m py_compile <relative files>` (no bytecode written) and, only when the `allowTestRuns` safety setting is on, `python -m unittest …` inside the networkless Docker sandbox on a read-only staged copy; shell operators, other binaries, protected/escaping paths and writes return `status: "blocked"`. Git `diff`/`show`/`log` patch blocks use the same path filter as the source-control view; 15 s deadline, bounded output |
| `GET /hivo-icon.png` (static, no `/api/` prefix) | Studio brand icon served from `apps/studio/dist` by exact root-asset name (`hivo-icon.png`/`hivo-icon.ico` plus `favicon*`); no other root file is served |
| `GET/POST workspaces/{id}/sessions`, `GET/POST/DELETE workspaces/{id}/memory` | Chats and project memory |
| `GET sessions/{id}`, `GET sessions/{id}/events` | Snapshot; Server-Sent Events with `Last-Event-ID` / `after_seq` replay |
| `POST sessions/{id}/stream-token`, `turns`, `control`, `approvals/{id}`, `clarifications`, `rollback` | Mint SSE token; submit a turn (idempotent by `client_message_id`, `202`); `pause`/`resume`/`cancel`; resolve approval/clarification; restore a checkpoint |

Event types (`EVENT_TYPES`): `session.snapshot`, `message.created|delta|completed`, `step.rationale`, `plan.updated`, `agent.status`, `tool.started|completed`, `approval.requested|resolved`, `clarification.requested|resolved`, `file.diff.updated`, `checkpoint.created|restored`, `verification.updated`, `memory.updated`, `run.status`. Persisted events carry a monotonic per-session `seq`; reconnecting with `Last-Event-ID` replays missed events, and `message.delta` frames are ephemeral (live only, not replayed).

Vocabularies: routing modes `auto | chat | inspect | single_file | hybrid | swarm | plan_first`; approval policies `auto_safe | plan_approval | autopilot`; run statuses `idle, running, pausing, paused, waiting_clarification, waiting_approval, completed, verified, already_verified, cancelled, failed, failed_provider`; diff states `proposed, written, verified, user_modified, conflict`; verification statuses `not_run, running, verified_passed, already_verified, verified_failed, verification_unavailable`; approval targets `plan, install, delete, scope_expansion, overwrite`.

---

## 5. Run Lifecycle

1. `submit_turn` validates the request, deduplicates by `client_message_id`, takes the workspace writer lease, persists the run and user message, and starts a run thread.
2. `IntakeRouter` classifies the prompt. In `auto` mode a compiled plan promotes the run to `hybrid`; read-only questions route to `chat`/`inspect` (no writes authorized). Requests outside the file scope are refused with an explicit reason.
3. The target set is fixed before writes (asked via a clarification when missing). If the requested behavior **already** verifies on the untouched workspace, the run ends `already_verified` with zero writes.
4. `plan_approval` (or `plan_first`) publishes the plan and waits in `waiting_approval`. Approvals are bound to the plan and workspace-state hashes; `autopilot` cannot expand the authorized file scope. Install, delete, overwrite and scope-expansion each need their own approval; an explicit deletion request keeps its confirmation under every approval policy, including `autopilot`.
5. The engine runs `HybridAgentRunner` with a worker binding whose write tools are wrapped so every mutation passes through the pre-write journal (§7). Pause/cancel are honored only at safe boundaries (`_boundary`).
6. Diffs are settled, independent verification runs (§8), and only `verified_passed` with an attributable change set yields `verified`. Completion prose from a model never promotes a run.
7. Terminal bookkeeping resolves dangling approvals/tool calls, stores the final message, releases the lease, and may promote verified facts to project memory.

On service start, `_reconcile` classifies interrupted runs and any `prepared` mutations without rewriting user files (§7).

### 5.2 Auto-Titled Sessions and Multi-Turn Continuity

- **Auto-titling.** When `submit_turn` accepts a turn for a session whose title is still empty, a default (`New chat` or its Arabic default) or a generated `Session <hex>` name, the service names it after the prompt (`sessions.derive_session_title`: the first meaningful public line, secrets and `<think>` text removed, at most `6` words and `60` characters) in the same transaction as the run and user message, and emits a `session.snapshot` event **before the run completes**; the Studio store shows that title in the session list and the active session at once. A user-chosen title is never replaced, and a blank snapshot title or one for another chat is ignored by the store.
- **Read-only follow-up keeps the verified diff.** A follow-up question after a verified write (for example "Why this wording?") routes read-only: the earlier run's verified diff list is carried onto the new run unchanged, the new run reports `0` file changes and no verification records of its own, and the workspace file is not touched (byte and mtime preserved). The follow-up's model context is the structured user/assistant history of the last `6` completed, verified or already-verified runs of the same session (`sessions.build_readonly_chat_messages`, the shared caps of [`APP_CORE_ARCHITECTURE.md`](APP_CORE_ARCHITECTURE.md)) plus a `Verified: <path>` note, never a replay of writes.
- **Interrupted stream.** A stream that stops keeps the safe public partial text and releases the workspace writer lease only after the journaled rollback completes.

### 5.1 Swarm Route (`mode="swarm"`)

`MiniHivoDesktopService._swarm` runs the engine's local 5-layer swarm (`run_local_swarm` in `hivo/hybrid/local_swarm.py`, with the falsifier, integration and, for HTML targets, browser layers enabled) against the **local worker only**. The swarm writes into a private scratch stage, never the workspace. The service then checks that the returned artifacts match the authorized file scope and each artifact's SHA-256, publishes a plan with one task per file, and applies the files through the same journaled, approval-gated `write_file` path as every other route (overwrites and scope expansion need their own approval). The result is recorded as the `local_swarm_5layer` check (`kind="swarm_verification"`, with role-call and layer-catch counters), and the independent Python/Web verifiers of §8 still decide `verified`. `run_local_swarm(..., event_callback=...)` (`hivo/hybrid/local_swarm.py`, `_SwarmTelemetry`) reports the stage lifecycle as it happens: `stage_started`, `stage_completed` and `layer_catch` events carrying a nested node (`node_id`, `parent_id`, `role`, `label`, `depth`, `current_action`, `target_files`, `summary`) for the Decomposer, per-module Worker, Falsifier, Layer 4.5 Integration and Verifier stages. The service's `_swarm_event` forwards them through the existing `agent.status` event (redacted), so the Studio swarm dock shows live nodes without a new event type; the callback is optional, observer exceptions are swallowed, and the swarm result is unchanged when it is omitted. Swarm mode generates files; a delete-only request is refused. The scripted controlled test is `tests/test_desktop_swarm_mode.py`; the live proof is `Case 5` of `scripts/run_desktop_live_smoke.py`.

**Truthful node reporting.** `_swarm_event` and the hybrid worker lifecycle go through `hivo/app_core/telemetry.py` (`normalize_swarm_stage_event`, `normalize_worker_lifecycle_event`), so a node is built the same way for every consumer: a swarm worker's `target_files` are kept when its stage completes, but its `changed_files` are claimed only when the stage reports them or the stage is verified, and a hybrid worker keeps its reported file delta even on a non-success status. The Studio dock (§9) therefore shows a worker as having changed a file only once that file landed. In the live 4-case GUI run the `2`-file `swarm` build showed exactly the `7` real agents: Orchestrator, Layer 1 · Decomposer, Layer 2 · Worker (`calc_core.py`), Layer 2 · Worker (`cli.py`), Layer 3 · Falsifier, Layer 4.5 · Integration and Layer 5 · Verifier.

---

## 6. Streaming Providers (`hivo/providers/streaming.py`)

Used by `chat_stream` on `OpenAICompatClient` and `OllamaClient` (`hivo/providers/clients.py`) so Studio can show live `message.delta` text without weakening tool-call safety:

| Component | Guarantee |
| :--- | :--- |
| `Utf8ChunkDecoder` | Incremental UTF-8 decoding across arbitrary chunk boundaries; invalid bytes interrupt the stream |
| `_StreamFrames` | SSE (cloud) / NDJSON (Ollama) framing, line-ending tolerant |
| `ThinkTagStreamFilter` | Strips `<think>…</think>` reasoning even when tags are split across chunks; only visible text reaches `on_text_delta` |
| `ToolCallStreamAssembler` | Buffers OpenAI index-keyed fragments (and Ollama native calls) and validates the **whole** batch only after the terminator; invalid/duplicate/incomplete calls are rejected, never executed partially |
| `ProviderStreamInterruptedError` | Truncated/invalid streams carry visible `partial_text` for diagnostics but **no executable calls** |

`StreamTransportFn` allows an injected transport for offline tests. Deadline clamping and `429`/`5xx` handling follow [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md).

---

## 7. Pre-Write Mutation Journal & Checkpoints

- **Preimage first.** Before any workspace write or delete, the service records a `prepared` row in `studio_mutations` (`before_bytes`, expected `after_sha`) bound to a checkpoint; only then is the file written. After the write the row becomes `written`, `unchanged`, or `user_modified` (disk matches neither the preimage nor the expected result).
- **User edits win.** If the target changed between planning and journaling, or after journaling, the write is refused/marked `user_modified` (`DESKTOP_USER_MODIFIED`) instead of overwriting. Rollback restores only paths whose current bytes still equal the run's recorded `after_sha`; otherwise it returns `409 user_modified` and **no files are restored**.
- **Crash recovery.** On startup `prepared` rows are reconciled by comparing disk digests to the journal: unchanged, written-but-unverified, or conflict — user files are never rewritten blindly.
- **Path safety.** Targets are workspace-relative; absolute paths, `..`, links escaping the root, protected names and secret paths are rejected.
- **Library equivalent.** `mutation_journal.MutationJournal` implements the same pattern with a stricter API (`begin_mutation → apply_and_commit`, statuses `aborted_clean` / `recovered_unverified_write` / `conflict_user_modified`, per-path pending uniqueness, `PRAGMA synchronous=FULL`) and is covered by its own tests; it is not what the service calls today.

---

## 8. Independent Behavioral Verification

The model's own claim is never the oracle. `_verify` composes host-owned checks and treats "could not check" as **not verified**:

| Verifier | What it does | Failure semantics |
| :--- | :--- | :--- |
| Static web (`_StaticWebVerifier`) | Parses HTML for expected text/structure; rejects external resources and unverifiable interactive behavior | Interactive/styled behavior without a browser oracle → `verification_unavailable` |
| `WebBehavioralVerifier` (`web_verifier.py`) | Serves the workspace on loopback and drives headless Chromium (Playwright) with a request guard; derives a `WebBehaviorSpec` from the prompt (add task, filter by search/status, reload persistence; Arabic and English labels); fails on console/page errors | Chromium missing → `verification_unavailable` |
| `PythonBehavioralVerifier` (`python_verifier.py`) | Stages a copy, import-gates modules, runs the CLI/unittest/pytest behavior derived from the prompt (`CliCase`, JSON subset assertions, error-path cases, tracebacks fail) | Runs only through the Docker executor |
| `IsolatedDockerSandbox` | Executes the Python checks in a no-network container on a disposable copy | Docker unavailable → `verification_unavailable` |

Status roll-up: any `verified_failed` wins; otherwise any `verification_unavailable` check (or no `verified_passed`) yields `verification_unavailable`; only an all-passed set is `verified_passed`. A run is `verified` only when engine and verification both pass and the diff is attributable to the run.

---

## 9. Studio Frontend (`apps/studio/`)

React 19 + TypeScript + Vite (`apps/studio/src/`), Tauri 2 shell (`apps/studio/src-tauri/`).

**Provenance.** The UI is the first-party `OrchCode_Studio` desktop UI (branded `Hivo Studio`), authored and owned by the repository's copyright holder (see [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)), integrated directly into `apps/studio/` rather than re-implemented as a lookalike. It is a *client* of the Python authority of §1: it holds no state of record, writes no files, and reaches AppData only through `/api/...`. Evidence: [the UI-port dossier](worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md).

| Area | Files | Notes |
| :--- | :--- | :--- |
| Shell & views | `app/App.tsx` (1,377 lines), `app/hooks.ts`, `app/appCompatCss.ts`, `app/styles.css`, `main.tsx` | The ported `Hivo Studio` shell, now a composition root: conversation, reasoning timeline, activity/plan/approval/trace panes, source-control view, terminal, model picker and settings, English/Arabic (RTL) rendering. The model picker displays friendly names and saves provider model IDs. `hooks.ts` holds the shared hooks (`usePreference`, `useWorkspaceFiles`, `isSafeRelativeFilePath`), `appCompatCss.ts` the compatibility/activity CSS strings (`APP_COMPAT_CSS`, `ACTIVITY_CSS`) injected by the shell, `styles.css` the ported theme; `public/hivo-icon.png` is the brand icon served at `/hivo-icon.png` (§4) |
| Helpers, cards & overlays | `app/helpers/orchcodeUiHelpers.ts`, `app/cards/OrchCodeMarkdown.tsx`, `app/cards/OrchCodeRunCards.tsx`, `app/overlays/OrchCodeOverlays.tsx` | Extracted from the former monolithic `App.tsx` so each file has one UI responsibility: UI constants and pure helpers (model-settings parsing, plan drafts, approval/clarification currency, command availability, terminal formatting); the Markdown renderer and file-reference parsing; the run cards (decision, result, code-changes, activity and reasoning cards); and the overlays (settings, provider model discovery, confirmation/rollback dialogs, file explorer, live-progress and agent panels) |
| Swarm dock | `app/SwarmDock.tsx` + `app/swarm/swarmLayout.ts`, `app/swarm/SwarmInspectorAndOverview.tsx`, `app/swarm/SwarmMapCanvas.tsx` | Live view of the nested 5-layer swarm nodes (Decomposer, per-module Workers, Falsifier, Integration, Verifier) built from `agent.status` events (§5.1). `SwarmDock.tsx` is the dock container; `swarmLayout.ts` computes node layout, `SwarmMapCanvas.tsx` draws the map and `SwarmInspectorAndOverview.tsx` renders the inspector and overview. Pause/resume call the service's `control` route, while per-agent messaging is reported as unsupported by the adapter. The dock draws only agents that actually reported (`projection/swarmGraph.ts`, `involvesSwarm`): a plain chat that reports only the orchestrator placeholder shows no swarm, the legacy `Local swarm` wrapper node is dropped once the real stage nodes report, a stage's objective stays its fixed purpose while its reported action changes, and a worker is credited with the files it targets only once they landed; a finished node says how it ended instead of "nothing reported" |
| Projection | `app/orchcodeProjection.ts` (re-export barrel) + `app/projection/{types,core,timelineAndPipeline,swarmGraph,session}.ts`, `app/reasoningTimeline.ts`, `app/activityStream.ts` | Pure functions projecting the Mini Hivo store/events (`StudioState`, `ServerEventEnvelope`) into the `OrchCode` session shape, the reasoning timeline and the primary activity stream; `orchcodeProjection.ts` keeps the public import path and re-exports from `projection/` (shared types, core run-status mapping, timeline/pipeline, swarm graph, session assembly). The projection reads the service's recorded state and does not decide run or verification outcomes. The swarm excludes agents scoped to a different run, and the HTML preview picker only considers written or verified, non-deleted files |
| OrchCode protocol | `protocol/orchcode/` (`index.ts`, `sessions.ts`, `events.ts`, `agents.ts`, `approvals.ts`, `patch.ts`, `tools.ts`, `models.ts`, `orchestration.ts`, `task-graph.ts`, `agent-runtime.ts`, `acp.ts`, `project-understanding.ts`) | Type-only contract of the ported UI (`@hivo/protocol` types). It is a view-model vocabulary, not a second wire protocol: the only wire protocol remains `protocol/types.ts` (mirrors `hivo/desktop/protocol.py`) |
| Runtime adapters | `lib/agentRuntime.ts`, `lib/terminalOrchestrator.ts`, `lib/tauri.ts`, `types/tauri.ts` | Adapters that map the ported UI's runtime/terminal/Tauri calls onto `HivoApiClient` and the allow-listed host commands. Terminal input goes only to `POST /api/workspaces/{id}/command` (read-only checks, §4); a patch approve/reject resolves the service's approval (`resolveApproval`) and the service, not the UI, applies or discards the change. The adapter announces completion only on terminal run-status events |
| Connection | `api/client.ts`, `api/tauriBridge.ts` | In desktop mode the connection comes from the host (`get_runtime_connection`); in web mode from a bootstrap object injected by `scripts/launch_studio.py`. Streams use SSE with `Last-Event-ID` resume. `client.ts` adds `getGitStatus`, `getGitDiff`, `runWorkspaceCommand` and model discovery (`POST /api/settings/models`, with a doctor-report fallback for runtimes without that route), each normalizing untrusted responses |
| State | `store/studioStore.ts`, `protocol/types.ts` | Client store mirroring the service protocol; another run clears previous agents, tool records and rationale, and late agent events from older runs are ignored. `localStorage` holds the active chat id and per-session UI flags |
| Retained components | `features/chat/` (`Composer`, `ThreadFeed`, `MarkdownRenderer`, `SlashPalette`), `features/activity/`, `features/files/FileAndDiffDrawer.tsx`, `features/settings/SettingsAndMemoryModal.tsx` | Pre-port components that `App.tsx` still composes (slash palette, `TodoPlanView`, `AdvancedTracingView`, approval/clarification cards, file/diff drawer, settings and memory modal). The dead, unreferenced `features/workspace/ProjectSidebar.tsx` and `styles/studio.css` pair was removed in the SOLID refactor (nothing imported either file) |

### 9.1 Truthful Run UX: Retry, Composer Clarification, Titles and Theme

- **1-click Retry.** When a run ends `failed`, `failed_provider` or `cancelled`, the conversation shows a `Retry last request` button (`App.tsx`, `canRetryRun`; the toolbar has a matching recovery cluster). It re-submits the last user request as a **new** turn with a new `client_message_id` (the service deduplicates by that id), so the cancelled run stays in history and a new run starts.
- **Mid-run clarification in the main composer.** While a run is `waiting_clarification` with exactly one current question, the composer placeholder becomes `Reply to Hivo's question above (or pick an option)...` and the send button is labelled `Send answer`; typing in the composer resolves that pending clarification so the **same run** continues, and the composer returns to its normal placeholder. The inline card keeps the question and its option pills (`ApprovalAndClarificationCards`). With more than one pending clarification, or a clarification holding several questions, the composer stays a normal message box.
- **Session titles.** The store applies a `session.snapshot` title immediately (§5.2), so a new chat leaves `New chat` as soon as its first prompt is accepted.
- **Unified OrchCode theme.** One token set in `app/styles.css` (with the compatibility and activity rules in `app/appCompatCss.ts`) styles the toolbar clusters, run-status colors, dialogs, the activity drawer, approval and clarification cards, the file/diff drawer and settings, so no surface keeps a separate palette. Evidence is the screenshots of the live GUI run, not a visual-regression suite.
- **Local truth tests.** [`gui_truth_projection_and_cache.test.tsx`](../apps/studio/src/__tests__/gui_truth_projection_and_cache.test.tsx) (the new Vitest file of the `13`) pins the swarm graph truth, reasoning timeline, verification summary, token usage, terminal command records, store title and file-change counting, the bounded preview blob cache (newest `12` kept, revoked on disconnect) and the swarm inspector text.

### 9.2 Slash Commands

Typing `/` in the composer opens `SlashPalette`, fed by the 16-entry `SLASH_COMMANDS` registry (commands also declare whether they need an active workspace, active run, or checkpoint, so unavailable ones are disabled):

| Category | Commands |
| :--- | :--- |
| Planning | `/plan`, `/todo` → Plan & Todo tab |
| Run | `/live` → Live tab, `/trace` → Advanced Trace tab, `/pause`, `/resume`, `/cancel` |
| Workspace | `/diff`, `/rollback`, `/memory`, `/clear-memory` |
| Settings | `/models`, `/doctor`, `/mode`, `/access` |
| Session | `/new` |

Destructive commands (`/rollback`, `/clear-memory`) open a review step and never act silently.

### 9.3 Plan / Todo / Diff / Live / Advanced Tracing

- **Plan & Todo** (`TodoPlanView`): plan revision, tasks with dependencies, target files and per-task verification status; supports plan editing (`onEditPlan`).
- **Diff** (`FileAndDiffDrawer`): unified diffs from the service, conflict/user-modified flags, checkpoint restore review.
- **Live** (`ActivityDrawer`): active/waiting/completed agents (`agent.status`), step rationales, tool start/complete, run controls.
- **Approvals**: approval and clarification cards (`ApprovalAndClarificationCards`) bound to the plan hash.
- **Advanced Tracing** (`AdvancedTracingView`): recorded events, tool executions and mutation journal entries for post-hoc inspection.

### 9.4 Tauri Host (`src-tauri/`)

- `supervisor.rs`: resolves Python (`HIVO_PYTHON_EXE`, bundled `python/python.exe`, then system `python`), starts `hivo.desktop.http_server` with a private handshake file, validates the handshake, confirms `GET /api/health`, and ties the child to a Windows Job Object (`KILL_ON_JOB_CLOSE`).
- `vault.rs`: DPAPI (current-user) encrypted `vault.bin`; plaintext keys are pushed to the service only over the authenticated channel. On non-Windows development hosts the file is **not** encrypted.
- `lib.rs` + `capabilities/default.json`: explicit command allowlist (`get_runtime_connection`, `pick_workspace_folder`, `save/get/delete provider secret`, `open_external_safe`); dialog/fs/shell plugins are not exposed to the webview. `open_external_safe` permits only `https` or loopback `http` URLs without embedded credentials, or existing files and folders inside approved workspaces; it refuses executable and script extensions (including `py`, `pyw` and `sh`), `.app` bundles and Windows NTFS alternate-data-stream paths. `vault::push_all` continues past a provider the service rejects and reports only provider names, never keys, and stored keys are synced to the service before the runtime connection is published.
- `tauri.conf.json`: strict CSP (`connect-src` limited to self, IPC and loopback), NSIS (per-user install) and MSI targets, bundled `service/` and `python/` resources.

---

## 10. Launch & Windows Release Packaging

```powershell
python scripts/launch_studio.py --headless-check   # start the service, print readiness JSON (no token), exit
python scripts/launch_studio.py --web               # service + Vite Studio in the browser (default mode; needs `npm ci` in apps/studio)
python scripts/launch_studio.py --desktop           # service + Tauri release binary, else a locally installed Tauri CLI
```

`launch_studio.py` starts one `ManagedServiceProcess`, hands the handshake to the UI (a single-use `#hivo_bootstrap` ticket exchange in web mode, handshake file in desktop mode), forwards SIGINT/SIGTERM/SIGBREAK, and tears down the whole process tree on exit. Relaunch to authenticate a fresh page load. `--desktop` prefers `apps/studio/src-tauri/target/release/mini-hivo-desktop.exe` (produced by the release build below) and otherwise needs a locally installed Tauri CLI.

```powershell
python scripts/build_windows_release.py --output-dir output/windows-release
python scripts/build_windows_release.py --output-dir output/windows-release --python-runtime <embedded-python-dir>
python scripts/build_windows_release.py --tauri-installers   # additionally NSIS/MSI via cargo tauri build
python scripts/build_windows_release.py --stage-only         # icons, frontend build and staged resources, no compile
python scripts/build_windows_release.py --icons-only
```

`build_windows_release.py` generates icons, builds the Studio frontend (`npm run build`), stages `hivo/` and `THIRD_PARTY_NOTICES.md` as Tauri resources, compiles `mini-hivo-desktop.exe` with `cargo build --release --features tauri/custom-protocol`, and assembles `<output-dir>/MiniHivoDesktop` with `release-manifest.json` (SHA-256 per file), `Install-MiniHivoDesktop.ps1` and `Uninstall-MiniHivoDesktop.ps1`. The per-user installer verifies the manifest, copies the bundle to `%LOCALAPPDATA%\Programs\MiniHivoDesktop` and creates the Start Menu shortcut `Mini Hivo\Mini Hivo Desktop.lnk`; no administrator rights are needed. Without `--python-runtime` the bundle relies on a system Python (the script warns). It refuses to build off Windows x64 and to clear directories outside `src-tauri`. NSIS/MSI installers are opt-in via `--tauri-installers`. Code signing and release publication are not automated; see §11.

---

## 11. Verification Entry Points, Known Gaps & Limits

All commands run from the repository root. Measured outcomes are in [the post-rebase dossier](worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md), [the UI-port dossier](worklogs/abozena/2026-12-03_orchcode-studio-ui-port/REPORT.md), [the SOLID-refactor dossier](worklogs/abozena/2026-12-03_solid-refactor-and-branch-convergence/REPORT.md) and, for the latest component-level and workflow-edge audit, [the full-component audit dossier](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md); the full runbook is in [`BRANCH_GUIDE.md`](BRANCH_GUIDE.md#5-verification-suites). Latest measured counts at `2026-12-04` (working tree of `feat/unified-core-and-ux-polish`, re-run in the shared-core dossier): `979` offline Python tests (`OK`, `6` skipped; `61` of them the TUI suite and `51` the `hivo/app_core/` parity suite), Vitest `315` tests across `13` files (the new `gui_truth_projection_and_cache.test.tsx` joins `all_components_matrix.test.tsx` and `workflow_edge_cases.test.tsx`), Rust `22` cargo tests, live Desktop API journeys `7/7`, live Chromium OrchCode GUI journeys `4/4` with `23` screenshots on the final run (the `4`th case is the mid-run clarification, cancel and 1-click Retry, and brownfield-approval case) and, for the TUI, live smoke `4/4` (see [`TUI_ARCHITECTURE.md`](TUI_ARCHITECTURE.md)). Across the whole GUI sequence of that dossier `12` case executions ran (`11` passed, `1` failed; a further `1` was never run), so the `4/4` is the last of three runs that reached case `3`. All live figures are single-trial. The earlier audit's counts (`897` Python, `277` Vitest in `12` files, GUI `3/3` after five failed runs) are in [its dossier](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md).

| Layer | Command | Class |
| :--- | :--- | :--- |
| Full offline gate (engine + Desktop suites + worklog check) | `python scripts/check.py` | unit / integration / controlled functional |
| Desktop offline tests only | `python scripts/check.py --desktop` | unit / controlled functional |
| Swarm route (scripted worker, real swarm) | `python -m unittest tests.test_desktop_swarm_mode` | controlled functional |
| Studio TypeScript, Vitest, Rust | `python scripts/check.py --studio` | unit (`315` Vitest in `13` files, `22` cargo) |
| Browser E2E (scripted streaming fixture, live specs skipped) | `npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts` | controlled functional |
| Release bundle + installed-release smoke | `python scripts/build_windows_release.py --output-dir output/windows-release`, then `python -m unittest tests.test_installed_release_smoke -v` | integration |
| Live Desktop API journeys (`7` cases incl. swarm) | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/<new-dir>` | live E2E |
| Live Chromium OrchCode GUI journeys (`4` cases: English hello, Arabic hello, the full-component swarm showcase with `11` screenshots, and mid-run clarification / cancel with 1-click Retry / brownfield approval with `6`; `23` screenshots in total) | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/<new-dir>` | live E2E |

Limits to keep in view:

- Scripted/controlled runs establish controller and verifier behavior, **not** live-model reliability. The live-model evidence is single-trial on local Ollama `qwen2.5-coder:3b`: the earlier dossiers' `7/7` Desktop API and `2/2` GUI runs; the SOLID-refactor dossier's runs against the refactored tree (a cold Desktop run of `6/7` where Case 5 timed out with `Ollama: Run deadline exceeded while streaming` after `241.2 s` while an unrelated resident `gemma4:e4b` spilled to CPU, which was infrastructure and not a product verdict, then a warm `7/7` and `2/2` GUI journeys); and the full-component audit's `7/7` Desktop journeys and `3/3` GUI showcase on `2026-12-04`. That GUI showcase passed only on its sixth run: runs `1`–`5` were `2/3` each (`13/18` case executions over six runs) and caught `2` product defects (the Project Memory badge read `entry.kind` instead of `entry.source_type`, and `IntakeRouter` kept the colon of a typed parameter such as `a: int`) plus `3` spec defects, so showcase stability is unproven. The shared-core dossier then ran the `4`-case GUI spec in three full runs: the first ended `2` passed, `1` failed (the Agent panel overlay was still visible after Escape; the cause was not separated between product and spec by a retained diff) and `1` not run, and the next two passed `4/4`; a case-`4`-only debug run between them passed `1/1`. The final run's swarm case took `165.8 s` to verified against `47.2 s` in the previous run on the same model, a spread that was not investigated (GPU residency was not sampled). Live mid-run clarification, Retry and auto-title behavior was observed on `3` case-`4` executions (all passed); the Desktop `7/7` run followed the `hivo/app_core/` delegation. GPU residency was not sampled in these runs. No cloud-orchestrator Studio run and no repeatability rate (`pass^k`) is claimed.
- Library modules in §2 (`storage`, `event_bus`, `mutation_journal`, `workspace_diff`, `short_term_memory`, `dag_scheduler`) are not yet consumed by `MiniHivoDesktopService`, which carries inline equivalents (the live schema now sits in `db_schema.py`); converging them is open work.
- The `/command` check runner is read-only inspection, not a general terminal: anything outside its allow-list is `blocked`, and `python -m unittest` is available only with the `allowTestRuns` safety setting and a locally cached Docker image (otherwise `blocked`).
- Web-mode launches and the installed app use different default AppData directories (§3).
- The Web preview and Chromium verifier require a local Chromium; Docker is required for Python behavior verification. Without them runs end `verification_unavailable`, not `verified`.
- The Windows release is unsigned, relies on a system Python unless `--python-runtime` is supplied, stages the whole `hivo/` tree (including retired v1 top-level modules), and the NSIS/MSI path and a second clean machine were not exercised.
- Live runs use new output directories each time; raw results and screenshots stay in gitignored `output/`.
