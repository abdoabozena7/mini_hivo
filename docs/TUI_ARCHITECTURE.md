# Interactive TUI Architecture (`docs/TUI_ARCHITECTURE.md`)

> - **Status:** Living current-state implementation documentation (`hivo/tui/`, `scripts/launch_tui.py`, `scripts/run_tui_live_smoke.py`)
> - **Scope:** A local-first terminal shell over the headless v2 engine. It adds no new execution authority: every route calls an existing `hivo/providers/` or `hivo/hybrid/` entry point.
> - **Related Specs:** [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) (engine routes and `event_callback`) · [`TOOLS_ARCHITECTURE.md`](TOOLS_ARCHITECTURE.md) (path and secret fences) · [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md)
> - **Measured Evidence:** [`worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md`](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md) · [`worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md`](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md)

---

## 1. Entry Points

```powershell
python -m hivo.tui --workspace .\scratch-workspace --state-dir .\tui-state          # interactive (needs a real terminal)
python scripts/launch_tui.py --workspace .\scratch-workspace --state-dir .\tui-state  # same CLI, runnable without installing the package
python -m hivo.tui --workspace .\scratch-workspace --state-dir .\tui-state --prompt "Say hello" --json-report -   # headless, one turn
python -m hivo.tui --doctor --workspace .\scratch-workspace --state-dir .\tui-state  # readiness check, no model call
python -m hivo.tui --sessions --state-dir .\tui-state --workspace .\scratch-workspace # list sessions, no model call
```

| Option | Meaning |
| :--- | :--- |
| `--workspace` | Existing directory the agent may touch (default: current directory). |
| `--state-dir` | Sessions, SQLite database, traces and scratch. Must be **disjoint** from the workspace; defaults to `%LOCALAPPDATA%\MiniHivoTUI` on Windows or `~/.local/share/mini-hivo-tui` elsewhere (override with `HIVO_TUI_STATE_DIR`). |
| `--mode` | `chat` (default), `single_file`, `hybrid`, `swarm`. |
| `--model`, `--base-url` | Installed local Ollama tag (default `qwen2.5-coder:3b`) and a literal loopback URL. |
| `--target-file` | Workspace-relative file for `single_file` mode. |
| `--cloud-provider`, `--local-orchestrator` | Orchestrator for `hybrid` mode: a cloud preset (`groq`, `nvidia`, `gemini`, `openrouter`, `cerebras`; key read from its environment variable) or the local model itself. |
| `--session`, `--session-name`, `--resume-latest` | Mutually exclusive session selection. |
| `--prompt`, `--doctor`, `--sessions` | Mutually exclusive headless actions; without one the shell is interactive. |
| `--json-report` | Headless JSON (secrets redacted) to a path **outside** the workspace and managed state, or `-` for stdout. |

Exit codes: `0` completed, `1` failed, `2` blocked or setup error, `130` cancelled.

## 2. Module Map (`hivo/tui/`)

| Module | Responsibility |
| :--- | :--- |
| [`cli.py`](../hivo/tui/cli.py) | Argument parsing, headless/interactive split, JSON reports, exit-code mapping. |
| [`controller.py`](../hivo/tui/controller.py) | `TuiController`: session lifecycle, `/mode` and `/model` changes, running a turn on a route, recording the outcome, and building the bounded read-only `chat` context (§3.1). Reading history never starts an execution. |
| [`commands.py`](../hivo/tui/commands.py) | Slash grammar and dispatch: `/new`, `/sessions`, `/switch`, `/resume`, `/rename`, `/mode`, `/model`, `/doctor`, `/diff`, `/history`, `/logs`, `/help`, `/quit`. Unknown or malformed input never exits the loop. |
| [`routes.py`](../hivo/tui/routes.py) | `RouteResult` plus `ChatRoute`, `SingleFileRoute`, `HybridRoute`, `SwarmRoute` (see §3). |
| [`session_store.py`](../hivo/tui/session_store.py) | `SqliteSessionStore`: `sessions` and `turns` tables (WAL, `synchronous=FULL`, foreign keys), private regular-file checks, turns left `running` become `interrupted` and are never replayed. |
| [`trace_sink.py`](../hivo/tui/trace_sink.py) | `JsonlTraceSink`: per-turn append-only diagnostics under `<state-dir>/logs/<session>/<turn>`, separate from workspace files. |
| [`config.py`](../hivo/tui/config.py) | Immutable `TuiConfig`, state-dir resolution, symlink-free `state_path`, target-path validation (no `..`, anchors, Git internals, secret files, Windows device names). |
| [`doctor.py`](../hivo/tui/doctor.py) | Mode-aware readiness: workspace, writable external state, Ollama reachability, model presence, cloud-key presence (presence only, never the value) and route configuration (`hybrid` needs `--cloud-provider` or `--local-orchestrator`, `single_file` needs `--target-file`; otherwise `mode_configured=False` and `ok=False` with a message). |
| [`safety.py`](../hivo/tui/safety.py) | Literal terminal escaping, secret redaction (`redact_data`, `StreamRedactor` for streamed text), single-line compaction. |
| [`view.py`](../hivo/tui/view.py) | `PlainTuiView` (headless, no dependencies) and `RichTuiView` (interactive: input line, session picker, activity indicator, progress labels; imports the optional `rich` and `prompt_toolkit` packages lazily, so headless use needs neither). |

## 3. Routes

| Mode | Engine call | Result handling |
| :--- | :--- | :--- |
| `chat` | `client.chat_stream(...)` on a loopback Ollama client (`think=False`) | Visible text streams through `on_text_delta` (the provider already strips `<think>`); no workspace writes. |
| `single_file` | [`run_local_task`](../hivo/hybrid/local.py) for one target, `event_callback` attached | Byte diff of the target before and after; `verified` or syntax-clean `unverified` is `completed`, otherwise `failed`. No host checker is supplied by the shell, so the shell labels an unchecked write as unverified. |
| `hybrid` | `HybridAgentRunner` with a cloud or local orchestrator, `event_callback` attached, scratch under the state directory, `run_command` disabled | `blocked` when no orchestrator or API key is configured; `completed` only when the run closed and verification did not fail. |
| `swarm` | [`run_local_swarm`](../hivo/hybrid/local_swarm.py), `event_callback` attached | Workspace snapshot (skipping `.git`, secrets and symlinks) before the run; only files whose bytes changed are reported with a unified diff. `completed` only when the swarm status is `verified`. |

Engine events (`worker_*` trace entries, swarm `stage_*` and `layer_catch` events) are redacted, stored on the turn and forwarded to the view as they happen. `Route.run` converts cancellation, interrupted streams, setup errors and provider errors into `cancelled`, `failed` or `blocked` results rather than exceptions.

**Cooperative cancellation.** The controller sets one `cancel_event` per turn (Ctrl+C) and every route receives it: `chat_stream` honors it directly, and for `single_file`, `hybrid` and `swarm` the event is passed to the engine function where its signature declares `cancel_event` (`_supported_kwargs`) and is also checked on every engine event, which raises a single `KeyboardInterrupt` into the engine once the event is set (repeated interrupts could abort engine cleanup callbacks). A cancelled `single_file` or `hybrid` turn rolls back to the original bytes and does not start the next model turn; a cancelled `swarm` stops the planner and closes the client. The turn is recorded as `cancelled`.

### 3.1 Bounded read-only `chat` session context

Only `chat` mode carries conversation memory, so a follow-up such as "what was the code word?" works inside one session:

- **Source and eligibility:** `TuiController._chat_history` reads the current session's most recent turns (look-back `12`) and keeps only turns that are `completed`, were run in `chat` mode and have a non-empty response. Other sessions, `running`, `failed`, `cancelled` and `interrupted` turns are never included.
- **Caps:** at most the last `6` completed `chat` turns (user/assistant pairs), each message truncated to `1,500` characters and the whole history to `6,000` characters; when the budget runs out the newest complete pairs are kept and older ones are dropped.
- **Authority:** the history is passed to `ChatRoute` as `prior_messages` ahead of the new user prompt and is plain context for the model. It is never passed to `single_file`, `hybrid` or `swarm` (`Route.run` discards it outside `chat`), so a mutation route never replays or acts on recorded history; `/resume` and `/switch` still replay nothing.

## 4. Safety Boundaries

- **State outside the workspace:** the state directory must not contain or sit inside the workspace; `--json-report` cannot overwrite managed state; database files must be single-link regular files.
- **Recorded history is not authority:** sessions, diffs and traces are display data. `/resume` and `/switch` select a session without replaying turns.
- **Redaction and literal rendering:** model text, prompts, errors and reports pass through `safety.py` before display or persistence; terminal control sequences are escaped.
- **Local endpoint only for models:** local base URLs are validated as loopback by the engine; cloud orchestrators use the existing preset and `.env` isolation.

## 5. Verification

| Layer | Command | Notes |
| :--- | :--- | :--- |
| Offline unit/route tests | `python scripts/check.py --tui` (also included in `--orchestration` and the full `python scripts/check.py`) | [`tests/test_tui_unit_and_routes.py`](../tests/test_tui_unit_and_routes.py): `37` tests (`OK`), covering the bounded chat history and its isolation from non-chat routes, per-route cancellation and rollback, mode-aware `--doctor` failures and control-character/quote-only rejection; no model, network or Docker. |
| Live TUI smoke | `python scripts/run_tui_live_smoke.py --output-dir output/<fresh-dir> [--model <tag>] [--case T1 --case T2 ...] [--dry-run]` | Drives the real CLI as subprocesses against loopback Ollama with host-owned oracles: `T1` doctor and sessions, `T2` streaming chat persisted to SQLite and JSONL, `T3` single-file synthesis checked by an independent host subprocess, `T4` swarm build with live progress events, an independent CLI oracle and `--session` resume. Requires a fresh `--output-dir`; `--dry-run` checks imports and syntax with zero LLM calls. |
| Live multi-turn chat memory | Two headless `chat` turns on one session against loopback Ollama | Turn 2 had to return a code word given in turn 1; the run also sampled `--doctor` on `hybrid` without an orchestrator. Reports only; the exact command lines were not retained. |

Measured results (`qwen2.5-coder:3b`, single trial each): `4/4` smoke cases verified on `2026-12-03`, and on `2026-12-04` after the cancellation, chat-memory and doctor changes `4/4` again (`T1`–`T4`) plus the multi-turn check `2/2` (turn 2 recalled the turn-1 code word in the same session; the mode-aware `--doctor` sample reported `ok=false`, `mode_configured=false` for unconfigured `hybrid`). Scope, caveats (for example `T2` did not assert language content, GPU residency was not sampled) and the full denominators are in the [first dossier](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md) and the [audit dossier](worklogs/abozena/2026-12-04_full-component-and-workflow-edge-audit/REPORT.md); these are single-trial, single-host observations, not a release score.

## 6. Known Gaps

- Cancellation reaches `single_file`, `hybrid` and `swarm` cooperatively through the per-event interrupt and offline tests (rollback, no next model turn, planner stopped, client closed); it was not exercised live against a running local model.
- `chat` memory is bounded context only (last `6` completed `chat` turns, `1,500` characters per message, `6,000` in total); it is not a long-term memory, is not shared across sessions, and mutation routes never receive it.
- The shell supplies no functional checker for `single_file`, so exact-byte or behavioral verification still requires calling `run_local_task` with a host-owned check.
- The interactive `RichTuiView` (input line, picker, keyboard shortcuts) was not exercised by the live smoke, which drives the headless CLI, and `tests/test_tui_unit_and_routes.py` does not reference it by name; it is unverified here.
- Hybrid mode with a cloud orchestrator was not run live in this update.
