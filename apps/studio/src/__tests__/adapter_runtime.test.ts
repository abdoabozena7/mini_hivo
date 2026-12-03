import { afterEach, describe, expect, it, vi } from "vitest";
import { accessProfileDefaults } from "@hivo/protocol";
import type {
  CommandRequest, FactoryApprovalDecisionRequest, PatchProposal, RecursiveBranchExecutionStartRequest,
} from "@hivo/protocol";
import { HivoApiError, getActiveHivoWorkspaceId, setActiveHivoClient, setActiveHivoWorkspaceId } from "../api/client";
import type { HivoApiClient, SessionSnapshot, SessionStreamOptions } from "../api/client";
import {
  RuntimeHttpError, RuntimeUnavailableError, approveRuntimePatch, checkRuntimeHealth, createRuntimeSession, decideRuntimeProductSpec,
  decideRuntimeTechnicalPlan, getRuntimeSession, pauseRuntimeSession, rejectRuntimePatch, resumeRuntimeSession, runRuntimeTurn,
  sendRuntimeAgentMessage, startRuntimeRecursiveBranchExecution, subscribeRuntimeEvents,
} from "../lib/agentRuntime";
import {
  applyRuntimePatch, clearModelProviderConfig, createRuntimeRun, executeApprovedCommand, getAgentStatuses, getGitDiff, getGitStatus,
  getModelProviderConfig, getTasksForSession, getWorkspaceInfo, listAvailableModels, listWorkspaceFiles, openExternalTarget, openWorkspace,
  readWorkspaceFile, rejectRuntimePatchViaRust, runWorkspaceCommand, saveModelProviderConfig, validateModelProvider,
} from "../lib/tauri";
import type { ModelProviderConfigInput } from "../lib/tauri";
import { canAutoRunRuntimeCommand, executeRuntimeCommandRequest } from "../lib/terminalOrchestrator";
import type { EventType, JsonObject, ServerEventEnvelope, SubmitTurnRequest, WorkspaceRecord } from "../protocol/types";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke }));

const workspace: WorkspaceRecord = {
  workspace_id: "ws-1", name: "proj", path: "D:/proj", created_at: "2026-01-01T00:00:00Z", last_opened_at: null, available: true,
};
const safety = accessProfileDefaults("auto_review");
const enterDesktop = () => Reflect.set(window, "__TAURI_INTERNALS__", {});

function snapshotOf(extra: SessionSnapshot = {}): SessionSnapshot {
  return {
    session: { session_id: "s-1", workspace_id: "ws-1", title: "Build a page", created_at: "2026-01-01T00:00:00Z" },
    run_status: "idle",
    ...extra,
  };
}

/** Registers a runtime double as the shared client; tests list only the members they care about. */
function useRuntime(overrides: Record<string, unknown> = {}) {
  const client = {
    getHealth: vi.fn(async () => ({ ok: true, started_at: "2026-01-01T00:00:00Z" })),
    listWorkspaces: vi.fn(async () => [workspace]),
    openWorkspace: vi.fn(async (_path: string) => workspace),
    createSession: vi.fn(async (_workspaceId: string, _title?: string) => ({ session_id: "s-1", workspace_id: "ws-1" })),
    getSessionSnapshot: vi.fn(async (_sessionId: string) => snapshotOf()),
    submitTurn: vi.fn(async (_sessionId: string, _turn: SubmitTurnRequest) => ({ run_id: "run-1", status: "running" })),
    controlRun: vi.fn(async (_sessionId: string, _action: string) => ({ run_id: "run-1", status: "paused" })),
    ...overrides,
  };
  setActiveHivoClient(client as unknown as HivoApiClient);
  setActiveHivoWorkspaceId("ws-1");
  return client;
}

const envelope = (seq: number, type: EventType, payload: JsonObject, runId: string | null = "run-1"): ServerEventEnvelope => ({
  workspace_id: "ws-1", session_id: "s-1", run_id: runId, event_id: `e-${seq}`, seq, type, ephemeral: false,
  created_at: `2026-01-01T00:00:${String(seq).padStart(2, "0")}Z`, payload,
});

afterEach(() => {
  setActiveHivoClient(null);
  invoke.mockReset();
  vi.restoreAllMocks();
  Reflect.deleteProperty(window, "__TAURI_INTERNALS__");
  delete window.__HIVO_BOOTSTRAP__;
  window.sessionStorage.clear();
});

describe("runtime health and errors", () => {
  it("reports the start time the runtime gave, or the first healthy check when it gave none", async () => {
    useRuntime();
    expect(await checkRuntimeHealth()).toStrictEqual({ status: "ok", mode: "real_provider", startedAt: "2026-01-01T00:00:00Z" });

    useRuntime({ getHealth: async () => ({ ok: true }) });
    const first = await checkRuntimeHealth();
    expect(Number.isFinite(Date.parse(first.startedAt))).toBe(true);
    expect((await checkRuntimeHealth()).startedAt).toBe(first.startedAt);
  });

  it("treats an unhealthy, silent or unreachable runtime as unavailable", async () => {
    useRuntime({ getHealth: async () => ({ ok: false }) });
    await expect(checkRuntimeHealth()).rejects.toBeInstanceOf(RuntimeUnavailableError);

    useRuntime({ getHealth: () => new Promise(() => undefined) });
    await expect(checkRuntimeHealth(20)).rejects.toThrow("timed out");

    useRuntime({ getHealth: async () => { throw new TypeError("Failed to fetch"); } });
    await expect(checkRuntimeHealth()).rejects.toBeInstanceOf(RuntimeUnavailableError);
  });

  it("is unavailable when no connection can be made", async () => {
    setActiveHivoClient(null);
    window.__HIVO_BOOTSTRAP__ = { baseUrl: "https://attacker.example", authToken: "stolen" };
    await expect(checkRuntimeHealth()).rejects.toBeInstanceOf(RuntimeUnavailableError);
  });

  it("reports HTTP failures with status and code, and forgets a web token the runtime rejected", async () => {
    window.sessionStorage.setItem("hivo-web-bootstrap", "{}");
    useRuntime({ getHealth: async () => { throw new HivoApiError(500, {}, "Runtime request failed (HTTP 500)."); } });
    await expect(checkRuntimeHealth()).rejects.toMatchObject({ name: "RuntimeHttpError", status: 500, code: "runtime_request_failed" });
    expect(window.sessionStorage.getItem("hivo-web-bootstrap")).not.toBeNull();

    useRuntime({ getHealth: async () => { throw new HivoApiError(401, { code: "token_expired" }, "expired"); } });
    await expect(checkRuntimeHealth()).rejects.toMatchObject({ status: 401, code: "token_expired" });
    expect(window.sessionStorage.getItem("hivo-web-bootstrap")).toBeNull();
  });

  it("lets unexpected errors through unchanged", async () => {
    const failure = new RangeError("bug");
    useRuntime({ getHealth: async () => { throw failure; } });
    await expect(checkRuntimeHealth()).rejects.toBe(failure);
  });
});

describe("sessions and turns", () => {
  it("opens the workspace, titles the chat from the prompt and remembers its defaults for turns", async () => {
    const client = useRuntime();
    expect(await createRuntimeSession({
      workspacePath: "D:/proj", executionMode: "orchestrated_mode", accessProfile: "auto_review", userPrompt: "Build a page\nwith a header",
    })).toStrictEqual({ sessionId: "s-1", status: "created" });
    expect(client.openWorkspace).toHaveBeenCalledWith("D:/proj");
    expect(client.createSession).toHaveBeenCalledWith("ws-1", "Build a page");

    expect(await runRuntimeTurn("s-1", "Build it")).toStrictEqual({ sessionId: "s-1", status: "running" });
    const [sessionId, turn] = client.submitTurn.mock.calls[0];
    expect(sessionId).toBe("s-1");
    expect(Object.keys(turn).sort()).toStrictEqual(["approval_policy", "client_message_id", "message", "mode"]);
    expect(turn).toMatchObject({ message: "Build it", mode: "hybrid", approval_policy: "auto_safe" });
    expect(turn.client_message_id).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("maps think-first and full access onto plan-first routing and autopilot, and lets a turn override them", async () => {
    const client = useRuntime({ createSession: async () => ({ session_id: "s-2", workspace_id: "ws-1" }) });
    await createRuntimeSession({ workspacePath: "D:/proj", executionMode: "auto_mode", accessProfile: "full_access", thinkFirst: true, userPrompt: "Plan it" });

    await runRuntimeTurn("s-2", "go");
    expect(client.submitTurn.mock.calls[0][1]).toMatchObject({ mode: "plan_first", approval_policy: "autopilot" });
    await runRuntimeTurn("s-2", "chat", undefined, { mode: "chat", approvalPolicy: "plan_approval", clientMessageId: "cm-1" });
    expect(client.submitTurn.mock.calls[1][1]).toStrictEqual({
      client_message_id: "cm-1", message: "chat", mode: "chat", approval_policy: "plan_approval",
    });
    await runRuntimeTurn("never-created", "hi");
    expect(client.submitTurn.mock.calls[2][1]).toMatchObject({ mode: "auto", approval_policy: "auto_safe" });
  });

  it("fails without a chat id, and does not touch the workspace when the runtime is unhealthy", async () => {
    useRuntime({ createSession: async () => ({}) });
    await expect(createRuntimeSession({ workspacePath: "D:/proj", executionMode: "auto_mode", userPrompt: "x" }))
      .rejects.toMatchObject({ name: "RuntimeHttpError", status: 502 });

    const client = useRuntime({ getHealth: async () => ({ ok: false }) });
    await expect(createRuntimeSession({ workspacePath: "D:/proj", executionMode: "auto_mode", userPrompt: "x" }))
      .rejects.toBeInstanceOf(RuntimeUnavailableError);
    expect(client.openWorkspace).not.toHaveBeenCalled();
  });

  it("projects a snapshot with its workspace path and the default access policy", async () => {
    useRuntime({
      getSessionSnapshot: async () => snapshotOf({
        session: { session_id: "s-fresh", workspace_id: "ws-1", title: "Build a page", created_at: "2026-01-01T00:00:00Z" },
        run_status: "waiting_approval",
        messages: [{
          message_id: "m1", workspace_id: "ws-1", session_id: "s-fresh", run_id: null, role: "user", content: "Build a page",
          client_message_id: null, token_usage: null, created_at: "2026-01-01T00:00:01Z",
        }],
      }),
    });
    expect(await getRuntimeSession("s-fresh")).toMatchObject({
      id: "s-fresh", workspacePath: "D:/proj", status: "needs_approval", userPrompt: "Build a page", accessProfile: "auto_review",
      executionMode: "auto_mode",
    });
  });

  it("refuses a snapshot of another chat or one without a workspace", async () => {
    useRuntime({ getSessionSnapshot: async () => snapshotOf({ session: { session_id: "other", workspace_id: "ws-1" } }) });
    await expect(getRuntimeSession("s-1")).rejects.toMatchObject({ name: "RuntimeHttpError", status: 502 });

    useRuntime({ getSessionSnapshot: async () => ({ run_status: "idle" }) });
    await expect(getRuntimeSession("s-1")).rejects.toMatchObject({ name: "RuntimeHttpError", status: 502 });
  });
});

describe("run control and patches", () => {
  it("pauses and resumes through the runtime's run control", async () => {
    const client = useRuntime({
      getSessionSnapshot: async () => snapshotOf({ run_id: "run-1", run: { run_id: "run-1", status: "paused" } }),
    });
    expect(await pauseRuntimeSession("s-1")).toMatchObject({ id: "s-1", status: "paused" });
    expect(client.controlRun).toHaveBeenCalledWith("s-1", "pause");

    client.controlRun.mockResolvedValueOnce({ run_id: "run-1", run_status: "running" } as never);
    expect(await resumeRuntimeSession("s-1")).toStrictEqual({ sessionId: "s-1", status: "running" });
    expect(client.controlRun).toHaveBeenLastCalledWith("s-1", "resume");
  });

  it("reports a run that cannot be controlled as an HTTP error", async () => {
    useRuntime({ controlRun: async () => { throw new HivoApiError(409, { detail: "No active run." }, "x"); } });
    await expect(pauseRuntimeSession("s-1")).rejects.toMatchObject({ name: "RuntimeHttpError", status: 409, message: "No active run." });
  });

  it("approves and rejects a patch by resolving the approval of the same id", async () => {
    const resolveApproval = vi.fn(async (_sessionId: string, approvalId: string, _decision: string) => ({
      approval_id: approvalId, target_type: "delete", summary: "Delete a.html", target_files: ["a.html"], created_at: "2026-01-01T00:00:00Z",
    }));
    useRuntime({ resolveApproval });

    expect(await approveRuntimePatch("s-1", "a1")).toMatchObject({
      applied: false,
      proposal: { id: "a1", status: "approved", riskLevel: "high", requiresApproval: true, filesChanged: [{ path: "a.html", changeType: "delete" }] },
    });
    expect(resolveApproval).toHaveBeenLastCalledWith("s-1", "a1", "approve");
    expect((await rejectRuntimePatch("s-1", "a1")).proposal.status).toBe("rejected");
    expect(resolveApproval).toHaveBeenLastCalledWith("s-1", "a1", "reject");

    expect(await applyRuntimePatch("s-1", "a1")).toMatchObject({ patchId: "a1", status: "approved", authority: "mini_hivo_runtime" });
    expect(await rejectRuntimePatchViaRust("s-1", "a1")).toMatchObject({ patchId: "a1", status: "rejected" });
  });

  it("reports an unknown approval as an HTTP error", async () => {
    useRuntime({ resolveApproval: async () => { throw new HivoApiError(404, { detail: "Approval not found." }, "x"); } });
    await expect(approveRuntimePatch("s-1", "missing")).rejects.toMatchObject({ name: "RuntimeHttpError", status: 404 });
  });

  it.each([
    ["messaging an agent", () => sendRuntimeAgentMessage("s-1", "worker:1", "hi")],
    ["a product specification decision", () => decideRuntimeProductSpec("s-1", {} as FactoryApprovalDecisionRequest)],
    ["a technical plan decision", () => decideRuntimeTechnicalPlan("s-1", {} as FactoryApprovalDecisionRequest)],
    ["recursive branch execution", () => startRuntimeRecursiveBranchExecution("s-1", {} as RecursiveBranchExecutionStartRequest)],
  ])("rejects %s because the Mini Hivo runtime has no such operation", async (_name, call) => {
    await expect(call()).rejects.toMatchObject({ name: "RuntimeHttpError", status: 501 });
  });
});

describe("live event subscription", () => {
  function stream(snapshot: SessionSnapshot = snapshotOf({ last_event_seq: 0 })) {
    const handle: { options: SessionStreamOptions | null } = { options: null };
    const close = vi.fn();
    const connectSessionStream = vi.fn((_sessionId: string, options: SessionStreamOptions) => {
      handle.options = options;
      return Object.assign(close, { close, abort: close, done: Promise.resolve() });
    });
    useRuntime({ connectSessionStream, getSessionSnapshot: async () => snapshot });
    return { close, connectSessionStream, push: (event: ServerEventEnvelope) => handle.options?.onEvent(event), status: (value: Parameters<NonNullable<SessionStreamOptions["onStatus"]>>[0]) => handle.options?.onStatus?.(value) };
  }

  it("replays from the start, emits one session per burst of events and stops on unsubscribe", async () => {
    const live = stream();
    const onSession = vi.fn();
    const onEvent = vi.fn();
    const states: string[] = [];
    const stop = subscribeRuntimeEvents("s-1", undefined, { onSession, onEvent, onStateChange: (state) => states.push(state.status) });

    await vi.waitFor(() => expect(live.connectSessionStream).toHaveBeenCalled());
    expect(live.connectSessionStream).toHaveBeenCalledWith("s-1", expect.objectContaining({ workspaceId: "ws-1", lastSeq: 0 }));
    expect(onSession).toHaveBeenCalledTimes(1);

    live.status("connected");
    live.push(envelope(1, "run.status", { status: "running" }));
    live.push(envelope(2, "step.rationale", { summary: "Reading the page" }));
    live.push(envelope(3, "tool.started", { tool_call_id: "t1", tool: "read_file", path: "index.html" }));
    expect(onSession).toHaveBeenCalledTimes(1);
    await Promise.resolve();

    expect(onSession).toHaveBeenCalledTimes(2);
    expect(onSession.mock.calls[1][0]).toMatchObject({
      status: "running", reasoningSummaries: ["Reading the page"], toolCalls: [{ id: "t1", status: "running" }],
    });
    expect(onEvent).toHaveBeenCalledWith(expect.objectContaining({ type: "runtime.session.updated" }));
    expect(onEvent).toHaveBeenCalledWith(expect.objectContaining({ type: "runtime.progress.updated" }));

    stop();
    expect(live.close).toHaveBeenCalled();
    live.push(envelope(4, "step.rationale", { summary: "Too late" }));
    await Promise.resolve();
    expect(onSession).toHaveBeenCalledTimes(2);
    expect(states).toStrictEqual(["connecting", "connected", "disconnected"]);
  });

  it.each([
    ["verified", "completed"], ["already_verified", "completed"], ["completed", "completed"],
    ["failed", "failed"], ["failed_provider", "failed"], ["cancelled", "failed"],
  ])("announces %s once without announcing waits or pauses as completions", async (terminal, summary) => {
    const live = stream();
    const onEvent = vi.fn();
    const stop = subscribeRuntimeEvents("s-1", undefined, { onEvent });
    const completions = () => onEvent.mock.calls.map(([event]) => event).filter((event) => event.type === "runtime.run.completed");
    try {
      await vi.waitFor(() => expect(live.connectSessionStream).toHaveBeenCalled());
      live.push(envelope(1, "run.status", { status: "waiting_approval" }));
      await Promise.resolve();
      expect.soft(completions()).toEqual([]);

      // A stream burst is projected together; only the terminal frame should emit completion.
      live.push(envelope(2, "run.status", { status: "waiting_clarification" }));
      live.push(envelope(3, "run.status", { status: "pausing" }));
      live.push(envelope(4, "run.status", { status: "paused" }));
      live.push(envelope(5, "run.status", { status: "running" }));
      live.push(envelope(6, "run.status", { run_status: terminal }));
      await Promise.resolve();
      expect(completions()).toEqual([expect.objectContaining({
        sessionId: "s-1", summary: expect.objectContaining({ status: summary }),
      })]);
    } finally { stop(); }
  });

  it("reports a reconnect once the stream is back", async () => {
    const live = stream();
    const onError = vi.fn();
    const onReconnect = vi.fn();
    const stop = subscribeRuntimeEvents("s-1", undefined, { onError, onReconnect });
    await vi.waitFor(() => expect(live.connectSessionStream).toHaveBeenCalled());

    live.status("reconnecting");
    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ status: "reconnecting", reconnecting: true, retryAttempt: 1 }));
    expect(onReconnect).not.toHaveBeenCalled();
    live.status("connected");
    expect(onReconnect).toHaveBeenCalledWith(expect.objectContaining({ status: "connected", connected: true }));
    stop();
  });

  it("reports a rejected token without opening a stream", async () => {
    const connectSessionStream = vi.fn();
    useRuntime({ connectSessionStream, getSessionSnapshot: async () => { throw new HivoApiError(401, { code: "unauthorized" }, "Token rejected."); } });
    const onError = vi.fn();
    subscribeRuntimeEvents("s-1", undefined, { onError });

    await vi.waitFor(() => expect(onError).toHaveBeenCalled());
    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ status: "unauthorized", unauthorized: true, lastError: "Token rejected." }));
    expect(connectSessionStream).not.toHaveBeenCalled();
  });
});

describe("workspace and git helpers", () => {
  it("opens a workspace, makes it the adapters' workspace and describes it from git and its files", async () => {
    const client = useRuntime({
      getGitStatus: async () => ({ is_repo: true, branch: "main", status_text: "", changed_files: [] }),
      listWorkspaceFiles: async () => ({
        entries: ["README.md", "package.json", "package-lock.json", "notes.txt"].map((name) => ({ name, path: name })),
      }),
    });
    setActiveHivoWorkspaceId(null);

    expect(await openWorkspace(" D:/proj ")).toMatchObject({
      path: "D:/proj", name: "proj", isGitRepo: true, currentBranch: "main", importantFiles: ["README.md", "package.json"], packageManagers: ["npm"],
    });
    expect(client.openWorkspace).toHaveBeenCalledWith("D:/proj");
    expect(getActiveHivoWorkspaceId()).toBe("ws-1");
  });

  it("still describes a workspace when git and the listing fail, and rejects a blank path", async () => {
    const client = useRuntime({
      getGitStatus: async () => { throw new Error("git missing"); },
      listWorkspaceFiles: async () => { throw new Error("denied"); },
    });
    expect(await openWorkspace("D:/proj")).toMatchObject({ isGitRepo: false, importantFiles: [], packageManagers: [] });

    client.openWorkspace.mockClear();
    await expect(openWorkspace("   ")).rejects.toThrow("Workspace path is required.");
    expect(client.openWorkspace).not.toHaveBeenCalled();
  });

  it("rejects rather than throws when no workspace is open", async () => {
    useRuntime();
    setActiveHivoWorkspaceId(null);
    for (const call of [listWorkspaceFiles, getWorkspaceInfo, getGitStatus, getGitDiff, () => readWorkspaceFile("a.txt"), () => runWorkspaceCommand("git status")]) {
      await expect(call()).rejects.toThrow("Open a workspace first.");
    }
  });

  it("lists files with directory and secret flags and refuses binary content", async () => {
    useRuntime({
      listWorkspaceFiles: async () => ({
        entries: [
          { name: "src", path: "src", is_dir: true }, { name: ".env", path: ".env" }, { name: "keys", path: "keys", kind: "directory" },
          { name: "a.pem", path: "certs/a.pem", type: "file" }, { name: "env.md", path: "env.md" },
        ],
      }),
      readWorkspaceFile: async (_workspaceId: string, path: string) => path === "bin.png" ? { path, content: null, binary: true } : { path, content: "hello" },
    });
    expect(await listWorkspaceFiles()).toStrictEqual([
      { path: "src", name: "src", isDir: true, isSecretCandidate: false },
      { path: ".env", name: ".env", isDir: false, isSecretCandidate: true },
      { path: "keys", name: "keys", isDir: true, isSecretCandidate: false },
      { path: "certs/a.pem", name: "a.pem", isDir: false, isSecretCandidate: true },
      { path: "env.md", name: "env.md", isDir: false, isSecretCandidate: false },
    ]);
    expect(await readWorkspaceFile("a.txt")).toBe("hello");
    await expect(readWorkspaceFile("bin.png")).rejects.toThrow("binary");
  });

  it("maps git status and the git diff, leaving the branch out for a detached head", async () => {
    useRuntime({
      getGitStatus: vi.fn()
        .mockResolvedValueOnce({ is_repo: true, branch: "main", status_text: " M a.py", changed_files: ["a.py"] })
        .mockResolvedValueOnce({ is_repo: true, branch: null, status_text: "", changed_files: [] }),
      getGitDiff: async () => ({ is_repo: true, diff: "diff --git a/a.py b/a.py", truncated: false }),
    });
    expect(await getGitStatus()).toStrictEqual({ isRepo: true, branch: "main", statusText: " M a.py", changedFiles: ["a.py"] });
    expect(await getGitStatus()).toStrictEqual({ isRepo: true, statusText: "", changedFiles: [] });
    expect(await getGitDiff()).toBe("diff --git a/a.py b/a.py");
  });
});

describe("commands", () => {
  const completed = { command: "git status", cwd: "D:/proj", risk: "safe", status: "completed", exit_code: 0, stdout: "clean", stderr: "", message: "" };

  it("maps command results and explains a blocked command", async () => {
    const run = vi.fn()
      .mockResolvedValueOnce(completed)
      .mockResolvedValueOnce({ ...completed, command: "rm -rf /", risk: "dangerous", status: "blocked", exit_code: null, message: "Command is not allowed." });
    useRuntime({ runWorkspaceCommand: run });

    expect(await runWorkspaceCommand("git status", safety)).toStrictEqual({
      command: "git status", cwd: "D:/proj", risk: "safe", status: "completed", exitCode: 0, stdout: "clean", stderr: "",
    });
    expect(run).toHaveBeenLastCalledWith("ws-1", "git status", { ...safety });

    const blocked = await runWorkspaceCommand("rm -rf /");
    expect(blocked).toMatchObject({
      status: "blocked", message: "Command is not allowed.", diagnosis: { category: "policy_blocked", summary: "Command is not allowed." },
    });
    expect(blocked).not.toHaveProperty("exitCode");
    expect(run).toHaveBeenLastCalledWith("ws-1", "rm -rf /", undefined);
  });

  it("runs an approved command in the workspace of its session and returns the refreshed session", async () => {
    const run = vi.fn(async (_workspaceId: string, _command: string, _settings?: Record<string, unknown>) => completed);
    useRuntime({ runWorkspaceCommand: run });
    setActiveHivoWorkspaceId(null);

    const { result, updatedSession } = await executeApprovedCommand("s-1", "req-1", "git status", true, safety, "ignored-token");
    expect(run).toHaveBeenCalledWith("ws-1", "git status", { ...safety });
    expect(result).toMatchObject({ command: "git status", status: "completed", exitCode: 0 });
    expect(updatedSession.id).toBe("s-1");
  });

  it("refuses to run a command for a session without a workspace", async () => {
    const run = vi.fn();
    useRuntime({ runWorkspaceCommand: run, getSessionSnapshot: async () => ({ run_status: "idle" }) });
    await expect(executeApprovedCommand("s-1", "req-1", "git status", true, safety)).rejects.toThrow("did not identify its workspace");
    expect(run).not.toHaveBeenCalled();
  });

  it("creates unique run ids with a placeholder token and refuses an empty task", async () => {
    const [first, second] = [await createRuntimeRun("Build a page", "strict_gated"), await createRuntimeRun("Build a page", "strict_gated")];
    expect(first.sessionId).toMatch(/^run_[0-9a-f_]{36}$/);
    expect(first.sessionId).not.toBe(second.sessionId);
    expect(first.sessionToken).toBe("hivo-local-session");
    expect(Date.parse(first.sessionTokenExpiresAt)).toBeGreaterThan(Date.now() + 365 * 24 * 60 * 60 * 1000);
    await expect(createRuntimeRun("   ", "strict_gated")).rejects.toThrow("Enter a task before creating a run");
  });

  it("reads tasks and agent statuses from the projected session", async () => {
    const task = (id: string, status: string, verification = "not_run") => ({
      task_id: id, title: `Task ${id}`, description: "", target_files: [], depends_on: [], acceptance_criteria: [],
      status, verification_status: verification, verification_detail: null,
    });
    useRuntime({
      getSessionSnapshot: async () => snapshotOf({
        run: { run_id: "run-1", status: "running" },
        plan: { plan_id: "p", goal: "Build", tasks: [task("t1", "done", "verified_passed"), task("t2", "in_progress")], plan_hash: "h", workspace_state_hash: "w", revision: 1, approved: true },
        active_agents: [{ agent_id: "worker:1", role: "worker", status: "active", label: "Worker 1", parent_id: "orchestrator", depth: 1, kind: "worker" }],
      } as SessionSnapshot),
    });
    expect((await getTasksForSession("s-1")).map((entry) => [entry.id, entry.status])).toStrictEqual([["t1", "done"], ["t2", "in_progress"]]);
    expect(await getAgentStatuses("s-1")).toMatchObject([{ sessionId: "s-1", name: "Worker 1", status: "running" }]);
  });
});

describe("auto-run policy", () => {
  const request = (extra: Partial<CommandRequest> = {}): CommandRequest => ({
    id: "req-1", sessionId: "s-1", command: "git status", cwd: "D:/proj", risk: "safe", reason: "check", status: "requested",
    createdAt: "2026-01-01T00:00:00Z", ...extra,
  });
  const agent = { source: "agent", trigger: "manual" } as const;

  it("allows an autonomous session to auto-run only what its settings allow", async () => {
    useRuntime();
    const session = await getRuntimeSession("s-1");
    expect(session.accessProfile).toBe("auto_review");
    expect(canAutoRunRuntimeCommand(session, request(), safety)).toBe(true);

    const refusals: Array<[string, Parameters<typeof canAutoRunRuntimeCommand>]> = [
      ["a profile without autonomy", [{ ...session, accessProfile: "default_permissions" }, request(), safety]],
      ["a patch still waiting", [{ ...session, patchProposals: [{ status: "proposed" } as PatchProposal] }, request(), safety]],
      ["a finished request", [session, request({ status: "executed" }), safety]],
      ["a medium command", [session, request({ risk: "medium" }), safety]],
      ["a blocked dangerous command", [session, request({ risk: "dangerous" }), safety]],
      ["a network command", [session, request({ provenance: { ...agent, networkDetected: true } }), safety]],
      ["a background command", [session, request({ provenance: { ...agent, backgroundDetected: true } }), safety]],
    ];
    for (const [reason, args] of refusals) expect(canAutoRunRuntimeCommand(...args), reason).toBe(false);

    expect(canAutoRunRuntimeCommand(session, request({ provenance: { ...agent, networkDetected: true } }), { ...safety, autoRunNetworkCommands: true })).toBe(true);
    expect(canAutoRunRuntimeCommand(session, request({ risk: "dangerous" }), { ...safety, blockDangerousCommands: false })).toBe(true);
  });

  it("executes a command request in the session's workspace", async () => {
    const run = vi.fn(async (_workspaceId: string, _command: string, _settings?: Record<string, unknown>) => completed());
    useRuntime({ runWorkspaceCommand: run });
    const session = await getRuntimeSession("s-1");

    const { result } = await executeRuntimeCommandRequest({ session, request: request(), autoRun: true, safetySettings: safety });
    expect(run).toHaveBeenCalledWith("ws-1", "git status", expect.objectContaining({ blockDangerousCommands: true }));
    expect(result.status).toBe("completed");
  });

  function completed() {
    return { command: "git status", cwd: "D:/proj", risk: "safe" as const, status: "completed" as const, exit_code: 0, stdout: "", stderr: "", message: "" };
  }
});

describe("model providers", () => {
  const ollama: ModelProviderConfigInput = {
    id: "ollama", providerType: "ollama", providerName: "Ollama", baseUrl: "http://127.0.0.1:11434", selectedModel: "qwen2.5-coder:3b",
  };
  const groq: ModelProviderConfigInput = {
    id: "groq", providerType: "openai_compatible", providerName: "Groq", baseUrl: "https://api.groq.com/openai/v1", selectedModel: "llama-3.3", apiKey: "gsk-secret",
  };
  const probe = (models: string[], extra: Record<string, unknown> = {}) => ({
    valid: true, provider_type: "ollama", base_url: ollama.baseUrl, error: null,
    models: models.map((id) => ({ id, name: id, provider_id: "ollama", is_local: true })), ...extra,
  });

  it("lists the models a provider reports and refuses an invalid probe", async () => {
    const probeProviderModels = vi.fn(async (_input: unknown) => probe(["qwen2.5-coder:3b"]));
    useRuntime({ probeProviderModels });
    expect(await listAvailableModels(ollama)).toStrictEqual([
      { id: "qwen2.5-coder:3b", name: "qwen2.5-coder:3b", providerId: "ollama", isLocal: true },
    ]);
    expect(probeProviderModels).toHaveBeenCalledWith({ provider_type: "ollama", base_url: ollama.baseUrl, selected_model: "qwen2.5-coder:3b" });

    await listAvailableModels(groq);
    expect(probeProviderModels).toHaveBeenLastCalledWith({
      provider_type: "openai_compatible", base_url: groq.baseUrl, preset: "groq", api_key: "gsk-secret", selected_model: "llama-3.3",
    });

    probeProviderModels.mockResolvedValueOnce(probe([], { valid: false, error: "connection refused" }));
    await expect(listAvailableModels(ollama)).rejects.toThrow("connection refused");
  });

  it("validates the selected model against the provider's list without echoing the API key", async () => {
    useRuntime({ probeProviderModels: async () => probe(["qwen2.5-coder:latest"]) });
    expect(await validateModelProvider({ ...ollama, selectedModel: "qwen2.5-coder" })).toMatchObject({ isValid: true, apiKeyConfigured: false });

    const missing = await validateModelProvider({ ...groq, selectedModel: "gpt-ghost" });
    expect(missing).toMatchObject({ isValid: false, apiKeyConfigured: true, lastValidationError: "Model gpt-ghost is not available from this provider." });
    expect(JSON.stringify(missing)).not.toContain("gsk-secret");
  });

  it("saves Ollama settings and sends a cloud key only through the desktop vault", async () => {
    const saveProviderSettings = vi.fn(async (settings: Record<string, unknown>) => settings);
    useRuntime({ saveProviderSettings, probeProviderModels: async () => probe(["llama-3.3"]) });

    await saveModelProviderConfig(ollama);
    expect(saveProviderSettings).toHaveBeenLastCalledWith({ ollama_base_url: ollama.baseUrl, worker_model: "qwen2.5-coder:3b" });

    saveProviderSettings.mockClear();
    await expect(saveModelProviderConfig(groq)).rejects.toThrow("desktop app");
    expect(saveProviderSettings).not.toHaveBeenCalled();

    enterDesktop();
    invoke.mockResolvedValue({ provider: "groq", configured: true, synced: true });
    const saved = await saveModelProviderConfig(groq);
    expect(saveProviderSettings).toHaveBeenCalledWith({ cloud_base_url: groq.baseUrl, cloud_model: "llama-3.3", cloud_preset: "groq" });
    expect(invoke).toHaveBeenCalledWith("save_provider_secret", { provider: "groq", apiKey: "gsk-secret" });
    expect(JSON.stringify([saved, saveProviderSettings.mock.calls])).not.toContain("gsk-secret");
  });

  it("keeps custom endpoints in the generic slot and refuses to vault a key for them", async () => {
    const saveProviderSettings = vi.fn(async (settings: Record<string, unknown>) => settings);
    useRuntime({ saveProviderSettings, probeProviderModels: async () => probe(["local-model"]) });
    const gateway: ModelProviderConfigInput = { ...groq, id: "gateway", providerName: "My gateway", baseUrl: "https://gateway.example/v1", selectedModel: "local-model" };

    enterDesktop();
    await expect(saveModelProviderConfig(gateway)).rejects.toThrow("built-in provider endpoints");
    expect(saveProviderSettings).not.toHaveBeenCalled();
    expect(invoke).not.toHaveBeenCalled();

    await saveModelProviderConfig({ ...gateway, apiKey: undefined });
    expect(saveProviderSettings).toHaveBeenCalledWith({ cloud_base_url: gateway.baseUrl, cloud_model: "local-model", cloud_preset: "openai" });
  });

  it("describes the runtime's provider settings and reports none when they are incomplete", async () => {
    const settings = {
      mode: "hybrid", cloud_preset: "groq", ollama_base_url: ollama.baseUrl, worker_model: "qwen2.5-coder:3b",
      ollama: { base_url: ollama.baseUrl, model: "qwen2.5-coder:3b" }, cloud_planner: { base_url: groq.baseUrl, model: "llama-3.3", configured: true },
    };
    const read = vi.fn().mockResolvedValueOnce(settings).mockResolvedValueOnce({ ...settings, mode: "local_only" }).mockResolvedValueOnce({ mode: "auto" });
    useRuntime({ getProviderSettings: read });

    expect(await getModelProviderConfig()).toStrictEqual({
      id: "mini-hivo-ollama", providerType: "ollama", providerName: "Ollama", baseUrl: ollama.baseUrl, selectedModel: "qwen2.5-coder:3b",
      routerModel: "llama-3.3", apiKeyConfigured: true, isValid: true,
    });
    expect(await getModelProviderConfig()).toMatchObject({ apiKeyConfigured: false });
    expect(await getModelProviderConfig()).toBeNull();
  });

  it("switches to local-only and removes vaulted keys only inside the desktop app", async () => {
    const saveProviderSettings = vi.fn(async (settings: Record<string, unknown>) => settings);
    useRuntime({ saveProviderSettings, getProviderSettings: async () => ({ keys_saved: ["groq", "openai", 7] }) });

    await clearModelProviderConfig();
    expect(saveProviderSettings).toHaveBeenLastCalledWith({ mode: "local_only" });
    expect(invoke).not.toHaveBeenCalled();

    enterDesktop();
    invoke.mockResolvedValue({ provider: "x", configured: false, synced: true });
    await clearModelProviderConfig();
    expect(invoke.mock.calls).toStrictEqual([["delete_provider_secret", { provider: "groq" }], ["delete_provider_secret", { provider: "openai" }]]);
  });
});

describe("opening links", () => {
  it("opens HTTPS links in the browser and refuses everything else", async () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    await openExternalTarget("https://example.com/docs");
    expect(open).toHaveBeenCalledWith("https://example.com/docs", "_blank", "noopener,noreferrer");

    open.mockClear();
    await expect(openExternalTarget("javascript:alert(1)")).rejects.toThrow("Only HTTPS");
    await expect(openExternalTarget("http://attacker.example/")).rejects.toThrow("Only HTTPS");
    expect(open).not.toHaveBeenCalled();
  });
});
