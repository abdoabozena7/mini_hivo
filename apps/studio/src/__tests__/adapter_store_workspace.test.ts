import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getActiveHivoClient, getActiveHivoWorkspaceId, setActiveHivoClient, setActiveHivoWorkspaceId,
} from "../api/client";
import type {
  GitDiffResult, GitStatusResult, HivoApiClient, ProbeProviderModelsInput, WorkspaceCommandResult,
} from "../api/client";
import type { EventType, JsonObject, ServerEventEnvelope, WorkspaceRecord } from "../protocol/types";
import { createStudioStore, emptySessionView, viewFromEvent, viewFromSnapshot } from "../store/studioStore";
import type { SessionView } from "../store/studioStore";

const workspace = (id: string): WorkspaceRecord => ({
  workspace_id: id, name: id, path: `D:/${id}`, created_at: "2026-01-01T00:00:00Z", last_opened_at: null, available: true,
});

/** A runtime double that implements only what a test lists, like the partial clients older integrations provide. */
function fakeApi(overrides: Record<string, unknown> = {}): HivoApiClient {
  return {
    getHealth: async () => ({ ok: true }),
    listWorkspaces: async () => [workspace("ws-1"), workspace("ws-2")],
    listSessions: async () => [],
    ...overrides,
  } as unknown as HivoApiClient;
}

async function openStore(overrides: Record<string, unknown> = {}) {
  const store = createStudioStore(fakeApi(overrides));
  await store.initialize();
  await store.selectWorkspace("ws-1");
  return store;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

const branchStatus = (branch: string): GitStatusResult => ({ is_repo: true, branch, status_text: "", changed_files: [] });
const cleanDiff: GitDiffResult = { is_repo: true, diff: "", truncated: false };
const commandResult = (command: string): WorkspaceCommandResult => ({
  command, cwd: "D:/ws-1", risk: "safe", status: "completed", exit_code: 0, stdout: "ok", stderr: "", message: "",
});

beforeEach(() => globalThis.localStorage.clear());
afterEach(() => setActiveHivoClient(null));

describe("workspace git state", () => {
  it("loads status and diff for the active workspace and drops them when the workspace changes", async () => {
    const getGitStatus = vi.fn(async () => branchStatus("main"));
    const store = await openStore({ getGitStatus, getGitDiff: async () => cleanDiff });
    expect(store.getState()).toMatchObject({ gitStatus: null, gitDiff: null, gitError: null });

    expect(await store.refreshWorkspaceGit()).toBe(true);
    expect(getGitStatus).toHaveBeenCalledWith("ws-1");
    expect(store.getState()).toMatchObject({ gitStatus: branchStatus("main"), gitDiff: cleanDiff, gitError: null });

    await store.selectWorkspace("ws-2");
    expect(store.getState()).toMatchObject({ gitStatus: null, gitDiff: null, gitError: null });
  });

  it("keeps the half that loaded and reports the half that failed", async () => {
    const store = await openStore({
      getGitStatus: async () => branchStatus("main"),
      getGitDiff: async () => { throw new Error("diff unavailable"); },
    });
    expect(await store.refreshWorkspaceGit()).toBe(false);
    expect(store.getState()).toMatchObject({ gitStatus: branchStatus("main"), gitDiff: null, gitError: "diff unavailable" });
  });

  it("refuses to refresh without a workspace, for another workspace, or on a client without the endpoints", async () => {
    const getGitStatus = vi.fn(async () => branchStatus("main"));
    const idle = createStudioStore(fakeApi({ getGitStatus, getGitDiff: async () => cleanDiff }));
    expect(await idle.refreshWorkspaceGit()).toBe(false);

    const store = await openStore({ getGitStatus, getGitDiff: async () => cleanDiff });
    expect(await store.refreshWorkspaceGit("ws-2")).toBe(false);
    expect(getGitStatus).not.toHaveBeenCalled();

    const legacy = await openStore();
    expect(await legacy.refreshWorkspaceGit()).toBe(false);
    expect(legacy.getState()).toMatchObject({ gitStatus: null, gitDiff: null, gitError: null });
  });

  it("discards a refresh that finishes after the workspace changed", async () => {
    const status = deferred<GitStatusResult>();
    const store = await openStore({ getGitStatus: () => status.promise, getGitDiff: async () => cleanDiff });
    const pending = store.refreshWorkspaceGit();
    await store.selectWorkspace("ws-2");

    status.resolve(branchStatus("stale"));
    expect(await pending).toBe(false);
    expect(store.getState()).toMatchObject({ activeWorkspaceId: "ws-2", gitStatus: null, gitDiff: null });
  });

  it("keeps the newest refresh when an older one finishes last", async () => {
    const [first, second] = [deferred<GitStatusResult>(), deferred<GitStatusResult>()];
    const queue = [first, second];
    const store = await openStore({ getGitStatus: () => queue.shift()?.promise, getGitDiff: async () => cleanDiff });
    const older = store.refreshWorkspaceGit();
    const newer = store.refreshWorkspaceGit();

    second.resolve(branchStatus("new"));
    expect(await newer).toBe(true);
    first.resolve(branchStatus("old"));
    expect(await older).toBe(false);
    expect(store.getState().gitStatus?.branch).toBe("new");
  });
});

describe("terminal commands", () => {
  it("runs the default command in the active workspace, records the result and refreshes git for git commands", async () => {
    const runWorkspaceCommand = vi.fn(async (_workspaceId: string, command: string) => commandResult(command));
    const getGitStatus = vi.fn(async () => branchStatus("main"));
    const store = await openStore({ runWorkspaceCommand, getGitStatus, getGitDiff: async () => cleanDiff });
    expect(store.getState().terminalCommand).toBe("git status");

    expect(await store.runTerminalCommand()).toBe(true);
    expect(runWorkspaceCommand).toHaveBeenCalledWith("ws-1", "git status");
    expect(store.getState()).toMatchObject({ terminalResult: commandResult("git status"), terminalBusy: false });
    await vi.waitFor(() => expect(store.getState().gitStatus).toEqual(branchStatus("main")));

    getGitStatus.mockClear();
    expect(await store.runTerminalCommand("python -m pytest")).toBe(true);
    expect(store.getState().terminalCommand).toBe("python -m pytest");
    expect(getGitStatus).not.toHaveBeenCalled();
  });

  it("allows one command at a time", async () => {
    const gate = deferred<WorkspaceCommandResult>();
    const runWorkspaceCommand = vi.fn(() => gate.promise);
    const store = await openStore({ runWorkspaceCommand });

    const first = store.runTerminalCommand("python -m pytest");
    expect(store.getState().terminalBusy).toBe(true);
    expect(await store.runTerminalCommand("git status")).toBe(false);
    expect(runWorkspaceCommand).toHaveBeenCalledTimes(1);

    gate.resolve(commandResult("python -m pytest"));
    expect(await first).toBe(true);
    expect(store.getState().terminalBusy).toBe(false);
  });

  it("drops a result that arrives after the workspace changed and frees the terminal", async () => {
    const gate = deferred<WorkspaceCommandResult>();
    const runWorkspaceCommand = vi.fn((_workspaceId: string, command: string) =>
      command === "slow" ? gate.promise : Promise.resolve(commandResult(command)));
    const store = await openStore({ runWorkspaceCommand });

    const slow = store.runTerminalCommand("slow");
    await store.selectWorkspace("ws-2");
    expect(store.getState()).toMatchObject({ terminalBusy: false, terminalResult: null });

    gate.resolve(commandResult("slow"));
    expect(await slow).toBe(false);
    expect(store.getState().terminalResult).toBeNull();

    expect(await store.runTerminalCommand("echo ok")).toBe(true);
    expect(runWorkspaceCommand).toHaveBeenLastCalledWith("ws-2", "echo ok");
  });

  it("reports a failed request and releases the terminal", async () => {
    const store = await openStore({ runWorkspaceCommand: async () => { throw new Error("runtime offline"); } });
    expect(await store.runTerminalCommand("git status")).toBe(false);
    expect(store.getState()).toMatchObject({ terminalBusy: false, terminalResult: null, error: "runtime offline" });
  });

  it("refuses blank commands, a missing workspace and clients that cannot run commands", async () => {
    const idle = createStudioStore(fakeApi({ runWorkspaceCommand: vi.fn() }));
    expect(await idle.runTerminalCommand("git status")).toBe(false);
    expect(idle.getState().error).toBe("Select a workspace first.");

    const store = await openStore();
    expect(await store.runTerminalCommand("   ")).toBe(false);
    expect(store.getState().error).toBeNull();
    expect(await store.runTerminalCommand("git status")).toBe(false);
    expect(store.getState()).toMatchObject({ error: "This runtime cannot run workspace commands.", terminalBusy: false });
  });

  it("edits the terminal command without running it", async () => {
    const runWorkspaceCommand = vi.fn();
    const store = await openStore({ runWorkspaceCommand });
    store.setTerminalCommand("git diff --stat");
    expect(store.getState().terminalCommand).toBe("git diff --stat");
    expect(runWorkspaceCommand).not.toHaveBeenCalled();
  });
});

describe("model probing", () => {
  const input: ProbeProviderModelsInput = { provider_type: "ollama", base_url: "http://127.0.0.1:11434" };

  it("returns the runtime's answer and turns every failure into an invalid probe", async () => {
    const probe = { valid: true, provider_type: "ollama", base_url: input.base_url, models: [], error: null };
    expect(await (await openStore({ probeProviderModels: async () => probe })).probeModels(input)).toStrictEqual(probe);

    const offline = createStudioStore(fakeApi({ probeProviderModels: async () => { throw new Error("offline"); } }));
    expect(await offline.probeModels(input)).toMatchObject({ valid: false, models: [], error: "offline" });

    expect(await createStudioStore().probeModels(input)).toMatchObject({ valid: false, error: "Connect to the local runtime first." });
    expect(await createStudioStore(fakeApi()).probeModels(input)).toMatchObject({
      valid: false, error: "This runtime cannot list provider models.",
    });
  });
});

describe("shared runtime client", () => {
  it("is registered on connect, follows the active workspace and is released on disconnect", async () => {
    const api = fakeApi();
    const store = createStudioStore(api);
    await store.initialize();
    expect(getActiveHivoClient()).toBe(api);

    await store.selectWorkspace("ws-2");
    expect(getActiveHivoWorkspaceId()).toBe("ws-2");

    store.disconnect();
    expect(getActiveHivoClient()).toBeNull();
    expect(getActiveHivoWorkspaceId()).toBeNull();
  });

  it("leaves another owner's client and workspace alone", async () => {
    setActiveHivoClient(fakeApi());
    setActiveHivoWorkspaceId("owner-workspace");
    const other = createStudioStore(fakeApi());
    await other.selectWorkspace("ws-1");
    other.disconnect();
    expect(getActiveHivoWorkspaceId()).toBe("owner-workspace");
    expect(getActiveHivoClient()).not.toBeNull();
  });
});

describe("tool, rationale and agent tracking", () => {
  const scope = { workspace_id: "ws-1", session_id: "s-1" };
  const at = (seq: number) => `2026-01-01T00:00:${String(seq).padStart(2, "0")}Z`;
  const envelope = (seq: number, type: EventType, payload: JsonObject, runId: string | null = "run-1"): ServerEventEnvelope => ({
    ...scope, run_id: runId, event_id: `e-${seq}`, seq, type, ephemeral: false, created_at: at(seq), payload,
  });
  const running = { run_id: "run-1", status: "running" } as const;

  function openRun() {
    const store = createStudioStore();
    store.applySnapshot({ ...scope, run_id: "run-1", run: running });
    let seq = 0;
    return {
      emit(type: EventType, payload: JsonObject, runId: string | null = "run-1") {
        seq += 1;
        store.applyEvent(envelope(seq, type, payload, runId));
        return seq;
      },
      view: () => store.getSessionView(scope.workspace_id, scope.session_id),
    };
  }

  it("folds tool calls into running, completed and failed records", () => {
    const run = openRun();
    const startedSeq = run.emit("tool.started", { tool_call_id: "t1", tool: "read_file", agent_id: "worker:1", path: "index.html" });
    expect(run.view().toolRecords).toStrictEqual([{
      tool_call_id: "t1", tool: "read_file", agent_id: "worker:1", path: "index.html", status: "running",
      error_code: null, started_at: at(startedSeq), completed_at: null,
    }]);

    const doneSeq = run.emit("tool.completed", { tool_call_id: "t1", tool: "read_file", ok: true });
    expect(run.view().toolRecords[0]).toMatchObject({
      status: "completed", agent_id: "worker:1", path: "index.html", started_at: at(startedSeq), completed_at: at(doneSeq),
    });

    run.emit("tool.started", { tool_call_id: "t2", tool: "write_file", path: "a.html" });
    run.emit("tool.completed", { tool_call_id: "t2", tool: "write_file", ok: false, error_code: "path_denied" });
    expect(run.view().toolRecords[1]).toMatchObject({ status: "failed", error_code: "path_denied", path: "a.html" });
  });

  it("ignores tool events without an id or a name and events from another run", () => {
    const run = openRun();
    run.emit("tool.started", { tool: "read_file" });
    run.emit("tool.started", { tool_call_id: "t1" });
    run.emit("tool.started", { tool_call_id: "t9", tool: "read_file" }, "run-old");
    expect(run.view().toolRecords).toStrictEqual([]);
  });

  it("records rationale steps and skips blank ones", () => {
    const run = openRun();
    const seq = run.emit("step.rationale", { summary: "Read index.html first", agent_id: "orchestrator" });
    expect(run.view().stepRationale).toBe("Read index.html first");
    run.emit("step.rationale", { summary: "   " });
    expect(run.view().rationaleSteps).toStrictEqual([
      { id: `e-${seq}`, summary: "Read index.html first", agent_id: "orchestrator", created_at: at(seq) },
    ]);
  });

  it("starts a new run with empty tool and rationale history", () => {
    const run = openRun();
    run.emit("tool.started", { tool_call_id: "t1", tool: "read_file" });
    run.emit("step.rationale", { summary: "Plan" });
    run.emit("run.status", { status: "running" }, "run-2");
    expect(run.view()).toMatchObject({ runId: "run-2", toolRecords: [], rationaleSteps: [] });
  });

  it("keeps the swarm fields of an agent report and drops values of the wrong type", () => {
    const run = openRun();
    run.emit("agent.status", {
      agent_id: "swarm:worker:a.js", id: "swarm:worker:a.js", role: "worker", status: "active", label: "Worker a.js",
      updated_at: at(1), run_id: "run-1", parent_id: "swarm:planner", depth: 2, kind: "worker", target_files: ["a.js"],
      current_action: "Writing a.js", summary: "Builds a.js",
    });
    expect(run.view().agents[0]).toMatchObject({
      agent_id: "swarm:worker:a.js", role: "worker", state: "active", name: "Worker a.js", parent_id: "swarm:planner",
      depth: 2, kind: "worker", target_files: ["a.js"], current_action: "Writing a.js", summary: "Builds a.js", run_id: "run-1",
    });
    expect(run.view().activeCount).toBe(1);

    run.emit("agent.status", { agent_id: "w:2", status: "waiting", parent_id: 5, depth: -1, target_files: ["b.js", 7], kind: 3 });
    const sparse = run.view().agents[1];
    expect(sparse).toMatchObject({ agent_id: "w:2", state: "waiting", target_files: ["b.js"] });
    expect(sparse).not.toHaveProperty("parent_id");
    expect(sparse).not.toHaveProperty("depth");
    expect(sparse).not.toHaveProperty("kind");
  });

  describe("with events replayed behind the snapshot cursor", () => {
    const snapshot = () => {
      const view = viewFromSnapshot(emptySessionView(), { ...scope, run_id: "run-1", run: running, last_event_seq: 9 }, "ws-1", "s-1");
      if (!view) throw new Error("The snapshot was rejected.");
      return view;
    };
    const fold = (view: SessionView, ...events: ServerEventEnvelope[]) =>
      events.reduce((current, event) => viewFromEvent(current, event) ?? current, view);
    const started = envelope(1, "tool.started", { tool_call_id: "t1", tool: "read_file", path: "index.html" });
    const completed = envelope(3, "tool.completed", { tool_call_id: "t1", tool: "read_file", ok: true });

    it("rebuilds the history without moving the snapshot cursor", () => {
      const view = fold(snapshot(), started, envelope(2, "step.rationale", { summary: "Look first" }), completed);
      expect(view.lastSeq).toBe(9);
      expect(view.toolRecords).toMatchObject([{ tool_call_id: "t1", status: "completed", started_at: at(1), completed_at: at(3) }]);
      expect(view.rationaleSteps).toMatchObject([{ summary: "Look first" }]);
      expect(viewFromEvent(view, started)).toBeNull();
    });

    it("never reopens a finished call when its start is replayed late", () => {
      const view = fold(snapshot(), completed, started);
      expect(view.toolRecords).toMatchObject([{ status: "completed", started_at: at(1), completed_at: at(3) }]);
    });

    it("rebuilds records from a snapshot's trace events in sequence order", () => {
      const view = viewFromSnapshot(
        emptySessionView(),
        { ...scope, run_id: "run-1", run: running, last_event_seq: 9, trace_events: [completed, started] },
        "ws-1", "s-1",
      );
      expect(view?.toolRecords).toMatchObject([{ tool_call_id: "t1", status: "completed", started_at: at(1) }]);
    });
  });
});
