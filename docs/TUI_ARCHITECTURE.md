# Interactive TUI Architecture (`docs/TUI_ARCHITECTURE.md`)

> - **Status:** Living current-state implementation documentation (`hivo/tui/`, `scripts/launch_tui.py`, `scripts/run_tui_live_smoke.py`)
> - **Scope:** A local-first terminal shell over the headless v2 engine. It adds no new execution authority: every route calls an existing `hivo/providers/` or `hivo/hybrid/` entry point.
> - **Related Specs:** [`ORCHESTRATION_ARCHITECTURE.md`](ORCHESTRATION_ARCHITECTURE.md) (engine routes and `event_callback`) · [`TOOLS_ARCHITECTURE.md`](TOOLS_ARCHITECTURE.md) (path and secret fences) · [`../dev_rules/orchestration_rules.md`](../dev_rules/orchestration_rules.md)
> - **Measured Evidence:** [`worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md`](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md)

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
| [`controller.py`](../hivo/tui/controller.py) | `TuiController`: session lifecycle, `/mode` and `/model` changes, running a turn on a route, recording the outcome. Reading history never starts an execution. |
| [`commands.py`](../hivo/tui/commands.py) | Slash grammar and dispatch: `/new`, `/sessions`, `/switch`, `/resume`, `/rename`, `/mode`, `/model`, `/doctor`, `/diff`, `/history`, `/logs`, `/help`, `/quit`. Unknown or malformed input never exits the loop. |
| [`routes.py`](../hivo/tui/routes.py) | `RouteResult` plus `ChatRoute`, `SingleFileRoute`, `HybridRoute`, `SwarmRoute` (see §3). |
| [`session_store.py`](../hivo/tui/session_store.py) | `SqliteSessionStore`: `sessions` and `turns` tables (WAL, `synchronous=FULL`, foreign keys), private regular-file checks, turns left `running` become `interrupted` and are never replayed. |
| [`trace_sink.py`](../hivo/tui/trace_sink.py) | `JsonlTraceSink`: per-turn append-only diagnostics under `<state-dir>/logs/<session>/<turn>`, separate from workspace files. |
| [`config.py`](../hivo/tui/config.py) | Immutable `TuiConfig`, state-dir resolution, symlink-free `state_path`, target-path validation (no `..`, anchors, Git internals, secret files, Windows device names). |
| [`doctor.py`](../hivo/tui/doctor.py) | Workspace, writable external state, Ollama reachability, model presence, and cloud-key presence (presence only, never the value). |
| [`safety.py`](../hivo/tui/safety.py) | Literal terminal escaping, secret redaction (`redact_data`, `StreamRedactor` for streamed text), single-line compaction. |
| [`view.py`](../hivo/tui/view.py) | `PlainTuiView` (headless, no dependencies) and `RichTuiView` (interactive: input line, session picker, activity indicator, progress labels; imports the optional `rich` and `prompt_toolkit` packages lazily, so headless use needs neither). |

## 3. Routes

| Mode | Engine call | Result handling |
| :--- | :--- | :--- |
| `chat` | `client.chat_stream(...)` on a loopback Ollama client (`think=False`) | Visible text streams through `on_text_delta` (the provider already strips `<think>`); no workspace writes. |
| `single_file` | [`run_local_task`](../hivo/hybrid/local.py) for one target, `event_callback` attached | Byte diff of the target before and after; `verified` or syntax-clean `unverified` is `completed`, otherwise `failed`. No host checker is supplied by the shell, so the shell labels an unchecked write as unverified. |
| `hybrid` | `HybridAgentRunner` with a cloud or local orchestrator, `event_callback` attached, scratch under the state directory, `run_command` disabled | `blocked` when no orchestrator or API key is configured; `completed` only when the run closed and verification did not fail. |
| `swarm` | [`run_local_swarm`](../hivo/hybrid/local_swarm.py), `event_callback` attached | Workspace snapshot (skipping `.git`, secrets and symlinks) before the run; only files whose bytes changed are reported with a unified diff. `completed` only when the swarm status is `verified`. |

Engine events (`worker_*` trace entries, swarm `stage_*` and `layer_catch` events) are redacted, stored on the turn and forwarded to the view as they happen. `Route.run` converts cancellation, interrupted streams, setup errors and provider errors into `cancelled`, `failed` or `blocked` results rather than exceptions. Cancellation is cooperative only where the callee accepts `cancel_event` (today `chat_stream`); the controller still sets the event and records `cancelled` on Ctrl+C, and routes pass it to engine functions only when their signature declares it (`_supported_kwargs`).

## 4. Safety Boundaries

- **State outside the workspace:** the state directory must not contain or sit inside the workspace; `--json-report` cannot overwrite managed state; database files must be single-link regular files.
- **Recorded history is not authority:** sessions, diffs and traces are display data. `/resume` and `/switch` select a session without replaying turns.
- **Redaction and literal rendering:** model text, prompts, errors and reports pass through `safety.py` before display or persistence; terminal control sequences are escaped.
- **Local endpoint only for models:** local base URLs are validated as loopback by the engine; cloud orchestrators use the existing preset and `.env` isolation.

## 5. Verification

| Layer | Command | Notes |
| :--- | :--- | :--- |
| Offline unit/route tests | `python scripts/check.py --tui` (also included in `--orchestration` and the full `python scripts/check.py`) | [`tests/test_tui_unit_and_routes.py`](../tests/test_tui_unit_and_routes.py); no model, network or Docker. |
| Live TUI smoke | `python scripts/run_tui_live_smoke.py --output-dir output/<fresh-dir> [--model <tag>] [--case T1 --case T2 ...] [--dry-run]` | Drives the real CLI as subprocesses against loopback Ollama with host-owned oracles: `T1` doctor and sessions, `T2` streaming chat persisted to SQLite and JSONL, `T3` single-file synthesis checked by an independent host subprocess, `T4` swarm build with live progress events, an independent CLI oracle and `--session` resume. Requires a fresh `--output-dir`; `--dry-run` checks imports and syntax with zero LLM calls. |

Measured result (2026-12-03, `qwen2.5-coder:3b`): `4/4` smoke cases verified. Scope, caveats (for example `T2` did not assert language content) and the full denominators are in the [dossier](worklogs/abozena/2026-12-03_v2-engine-refactor-and-live-tui/REPORT.md); this is a single-trial, single-host observation, not a release score.

## 6. Known Gaps

- Only `chat_stream` receives and honors the cancel event; the engine entry points used by `single_file`, `hybrid` and `swarm` do not declare `cancel_event` today, so cancelling those turns relies on the `KeyboardInterrupt` path. Cancellation of those routes was not exercised live.
- The shell supplies no functional checker for `single_file`, so exact-byte or behavioral verification still requires calling `run_local_task` with a host-owned check.
- The interactive `RichTuiView` (input line, picker, keyboard shortcuts) was not exercised by the live smoke, which drives the headless CLI, and `tests/test_tui_unit_and_routes.py` does not reference it by name; it is unverified here.
- Hybrid mode with a cloud orchestrator was not run live in this update.
