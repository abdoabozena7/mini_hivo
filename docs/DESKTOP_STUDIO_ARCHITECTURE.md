# Desktop & Web Studio Architecture (`docs/DESKTOP_STUDIO_ARCHITECTURE.md`)

> - **Status:** Living current-state implementation documentation (`hivo/desktop/` + `hivo/providers/streaming.py` + `apps/studio/` + Windows release packaging scripts). Describes the `feat/studio-gui` branch (the engine on `main` at `3887c51` plus the Studio) as measured on `2026-12-03` in [the post-rebase dossier](worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md); live results are small single-trial samples against one local model, not a release or universal-reliability claim.
> - **Branch Layout:** [`BRANCH_GUIDE.md`](BRANCH_GUIDE.md) *(`main` = headless v2 engine; `feat/studio-gui` = `main` + this Studio)*
> - **Governing Rules:** [`../dev_rules/tool_rules.md`](../dev_rules/tool_rules.md) · [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md) *(the desktop layer fences, but never weakens, the v2 tool/orchestration guardrails)*
> - **Engine Reference:** [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) · [`TOOLS_ARCHITECTURE.md`](TOOLS_ARCHITECTURE.md) · [`HYBRID_MODEL_STRATEGY.md`](HYBRID_MODEL_STRATEGY.md)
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

"Wired" means imported/used by `MiniHivoDesktopService` in `runtime_service.py` at the inspected revision. "Library" modules are exported from `hivo/desktop/__init__.py` and unit-tested, but are **not** imported by the running service today; do not assume their behavior is what the live service does (see §3 and §11).

| Module | Role | Status |
| :--- | :--- | :--- |
| `protocol.py` | Versioned (`PROTOCOL_VERSION = "1.0.0"`) frozen DTOs shared with Studio: `HandshakeInfo`, `WorkspaceRecord`, `ChatMessage`, `PlanSnapshot`/`PlanTaskItem`, `ApprovalRequestRecord`, `FileDiffRecord`, `VerificationCheckRecord`, `ProjectMemoryEntry`, `ServerEventEnvelope`, `SubmitTurnRequest`; the 16-command `SLASH_COMMANDS` registry (English + Arabic labels); redaction helpers | Wired |
| `http_server.py` | Loopback-only HTTP/SSE transport, auth/Origin checks, stream tokens, workspace preview with a restrictive CSP, CLI entrypoint `python -m hivo.desktop.http_server --handshake-file … --app-data-dir …` | Wired |
| `runtime_service.py` | `MiniHivoDesktopService`: AppData state, workspace writer leases, run lifecycle, approvals/clarifications, checkpoints/rollback, verification orchestration, `_DesktopRunner(HybridAgentRunner)` | Core |
| `intake_router.py` | `IntakeRouter` compiles a prompt (English/Arabic) into a scoped plan and classifies actions *without executing them*; `PlanApprovalAuthority` binds approvals to a plan hash + workspace-state hash; blocks protected paths (`.env`, `.git`, `.ssh`, `.aws`), Windows device names and absolute/escaping paths | Wired |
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

---

## 3. Single AppData SQLite Authority (WAL)

- **Location.** `default_app_data_dir()` resolves `HIVO_APP_DATA_DIR` if set, else `%LOCALAPPDATA%/MiniHivoDesktop` on Windows (`~/.local/share/mini-hivo-desktop` elsewhere); it must be absolute. When started by the Tauri host, the service receives `--app-data-dir` explicitly (`<host base dir>/data`, or `HIVO_APP_DATA_DIR`). `scripts/launch_studio.py` passes its own `--app-data-dir` (default `MiniHivo` under the platform data directory), so web-mode launches and the installed app do **not** share a database unless the same directory is supplied.
- **One database per AppData directory.** `state.sqlite3` is opened by exactly one service process. `MiniHivoDesktopService` takes an exclusive `desktop-authority` lease under `locks/`, refuses linked/redirected AppData files, creates the directory `0o700`, and sets `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`.
- **Never inside the project.** Sessions, events, runs, checkpoints, pre-write backups, settings and memory live only in AppData; workspaces receive only the files the user authorized. Memory rows are always scoped by `workspace_id`.
- **Per-workspace writer lease.** A turn takes a writer lease for the canonical workspace path; a second run on an overlapping workspace is refused (`409 writer_busy`) rather than interleaved, and the lease is released in `finally`.
- **Live schema.** `runtime_service.py` creates its own `studio_*` tables inline (`studio_workspaces`, `studio_sessions`, `studio_runs`, `studio_messages`, `studio_events` with `(session_id, seq)` primary key, `studio_settings`, `studio_checkpoints`, `studio_mutations`) plus `project_memory`. The separate `DesktopStorage` schema (v2) is a tested library and is not what the service opens today (§11).

---

## 4. Wire Protocol & Routes

Routes (all under `/api/`, token required; JSON bodies; request bodies rejected on methods that do not accept one):

| Route | Purpose |
| :--- | :--- |
| `GET health`, `GET doctor` | Liveness; diagnostics (Docker, headless Chromium, provider settings) |
| `GET/POST settings/providers`, `PUT/DELETE provider-secrets/{preset}` | Model/provider settings; in-memory key registration (keys pushed by the host vault) |
| `GET/POST workspaces`, `GET workspaces/{id}/files`, `…/file?path=`, `…/preview/{path}` | Open a workspace, list/read files (size-capped, secret paths hidden), sandboxed preview |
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
4. `plan_approval` (or `plan_first`) publishes the plan and waits in `waiting_approval`. Approvals are bound to the plan and workspace-state hashes; `autopilot` cannot expand the authorized file scope. Install, delete, overwrite and scope-expansion each need their own approval.
5. The engine runs `HybridAgentRunner` with a worker binding whose write tools are wrapped so every mutation passes through the pre-write journal (§7). Pause/cancel are honored only at safe boundaries (`_boundary`).
6. Diffs are settled, independent verification runs (§8), and only `verified_passed` with an attributable change set yields `verified`. Completion prose from a model never promotes a run.
7. Terminal bookkeeping resolves dangling approvals/tool calls, stores the final message, releases the lease, and may promote verified facts to project memory.

On service start, `_reconcile` classifies interrupted runs and any `prepared` mutations without rewriting user files (§7).

### 5.1 Swarm Route (`mode="swarm"`)

`MiniHivoDesktopService._swarm` runs the engine's local 5-layer swarm (`run_local_swarm` in `hivo/hybrid/local_swarm.py`, with the falsifier, integration and, for HTML targets, browser layers enabled) against the **local worker only**. The swarm writes into a private scratch stage, never the workspace. The service then checks that the returned artifacts match the authorized file scope and each artifact's SHA-256, publishes a plan with one task per file, and applies the files through the same journaled, approval-gated `write_file` path as every other route (overwrites and scope expansion need their own approval). The result is recorded as the `local_swarm_5layer` check (`kind="swarm_verification"`, with role-call and layer-catch counters), and the independent Python/Web verifiers of §8 still decide `verified`. Swarm mode generates files; a delete-only request is refused. The scripted controlled test is `tests/test_desktop_swarm_mode.py`; the live proof is `Case 5` of `scripts/run_desktop_live_smoke.py`.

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

| Area | Files | Notes |
| :--- | :--- | :--- |
| Connection | `api/client.ts`, `api/tauriBridge.ts` | In desktop mode the connection comes from the host (`get_runtime_connection`); in web mode from a bootstrap object injected by `scripts/launch_studio.py`. Streams use SSE with `Last-Event-ID` resume. |
| State | `store/studioStore.ts`, `protocol/types.ts` | Client store mirroring the service protocol; `localStorage` holds only the active chat id and per-session UI flags |
| Chat | `features/chat/` (`Composer`, `ThreadFeed`, `MarkdownRenderer`, `SlashPalette`) | Message feed, Markdown rendering, composer and slash palette |
| Activity drawer | `features/activity/` | Tabs: **Live**, **Plan & Todo**, **Approvals**, **Advanced Trace** (§9.1) |
| Files & diffs | `features/files/FileAndDiffDrawer.tsx` | Per-file `proposed/written/verified/user_modified/conflict` state and unified diffs |
| Workspaces | `features/workspace/ProjectSidebar.tsx` | Workspaces, chats, pin/archive flags |
| Settings & memory | `features/settings/SettingsAndMemoryModal.tsx` | Providers/models, access, project memory review/clear |

### 9.1 Slash Commands

Typing `/` in the composer opens `SlashPalette`, fed by the 16-entry `SLASH_COMMANDS` registry (commands also declare whether they need an active workspace, active run, or checkpoint, so unavailable ones are disabled):

| Category | Commands |
| :--- | :--- |
| Planning | `/plan`, `/todo` → Plan & Todo tab |
| Run | `/live` → Live tab, `/trace` → Advanced Trace tab, `/pause`, `/resume`, `/cancel` |
| Workspace | `/diff`, `/rollback`, `/memory`, `/clear-memory` |
| Settings | `/models`, `/doctor`, `/mode`, `/access` |
| Session | `/new` |

Destructive commands (`/rollback`, `/clear-memory`) open a review step and never act silently.

### 9.2 Plan / Todo / Diff / Live / Advanced Tracing

- **Plan & Todo** (`TodoPlanView`): plan revision, tasks with dependencies, target files and per-task verification status; supports plan editing (`onEditPlan`).
- **Diff** (`FileAndDiffDrawer`): unified diffs from the service, conflict/user-modified flags, checkpoint restore review.
- **Live** (`ActivityDrawer`): active/waiting/completed agents (`agent.status`), step rationales, tool start/complete, run controls.
- **Approvals**: approval and clarification cards (`ApprovalAndClarificationCards`) bound to the plan hash.
- **Advanced Tracing** (`AdvancedTracingView`): recorded events, tool executions and mutation journal entries for post-hoc inspection.

### 9.3 Tauri Host (`src-tauri/`)

- `supervisor.rs`: resolves Python (`HIVO_PYTHON_EXE`, bundled `python/python.exe`, then system `python`), starts `hivo.desktop.http_server` with a private handshake file, validates the handshake, confirms `GET /api/health`, and ties the child to a Windows Job Object (`KILL_ON_JOB_CLOSE`).
- `vault.rs`: DPAPI (current-user) encrypted `vault.bin`; plaintext keys are pushed to the service only over the authenticated channel. On non-Windows development hosts the file is **not** encrypted.
- `lib.rs` + `capabilities/default.json`: explicit command allowlist (`get_runtime_connection`, `pick_workspace_folder`, `save/get/delete provider secret`, `open_external_safe`); dialog/fs/shell plugins are not exposed to the webview. `open_external_safe` permits only `https` or loopback `http` URLs without embedded credentials, or existing paths inside approved workspaces.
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

All commands run from the repository root. Measured outcomes are in [the dossier](worklogs/abozena/2026-12-03_studio-gui-branch-and-live-verification/REPORT.md); the full runbook is in [`BRANCH_GUIDE.md`](BRANCH_GUIDE.md#5-verification-suites).

| Layer | Command | Class |
| :--- | :--- | :--- |
| Full offline gate (engine + Desktop suites + worklog check) | `python scripts/check.py` | unit / integration / controlled functional |
| Desktop offline tests only | `python scripts/check.py --desktop` | unit / controlled functional |
| Swarm route (scripted worker, real swarm) | `python -m unittest tests.test_desktop_swarm_mode` | controlled functional |
| Studio TypeScript, Vitest, Rust | `python scripts/check.py --studio` | unit |
| Browser E2E (scripted streaming fixture, live specs skipped) | `npx --prefix apps/studio playwright test --config apps/studio/playwright.config.ts` | controlled functional |
| Release bundle + installed-release smoke | `python scripts/build_windows_release.py --output-dir output/windows-release`, then `python -m unittest tests.test_installed_release_smoke -v` | integration |
| Live Desktop API journeys (`7` cases incl. swarm) | `python scripts/run_desktop_live_smoke.py --worker-model qwen2.5-coder:3b --docker-image <local-image> --output-dir output/<new-dir>` | live E2E |
| Live Chromium Studio GUI journeys (`2` cases) | `python scripts/run_gui_live_playwright.py --worker-model qwen2.5-coder:3b --output-dir output/<new-dir>` | live E2E |

Limits to keep in view:

- Scripted/controlled runs establish controller and verifier behavior, **not** live-model reliability. The only live-model evidence is the dossier's `7/7` Desktop API and `2/2` GUI single-trial runs on local Ollama `qwen2.5-coder:3b`; no cloud-orchestrator Studio run and no repeatability rate (`pass^k`) is claimed.
- Library modules in §2 (`storage`, `event_bus`, `mutation_journal`, `workspace_diff`, `short_term_memory`, `dag_scheduler`) are not yet consumed by `MiniHivoDesktopService`, which carries inline equivalents; converging them is open work.
- Web-mode launches and the installed app use different default AppData directories (§3).
- The Web preview and Chromium verifier require a local Chromium; Docker is required for Python behavior verification. Without them runs end `verification_unavailable`, not `verified`.
- The Windows release is unsigned, relies on a system Python unless `--python-runtime` is supplied, stages the whole `hivo/` tree (including retired v1 top-level modules), and the NSIS/MSI path and a second clean machine were not exercised.
- Live runs use new output directories each time; raw results and screenshots stay in gitignored `output/`.
