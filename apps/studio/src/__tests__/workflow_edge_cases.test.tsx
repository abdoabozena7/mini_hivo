import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HivoApiError, setActiveHivoClient } from "../api/client";
import type {
  ApprovalResolution, ClarificationRecord, GitDiffResult, GitStatusResult, HivoApiClient,
  SessionStreamOptions, SessionSummary, TurnAccepted, WorkspaceCommandResult,
} from "../api/client";
import { App } from "../app/App";
import type { ApprovalRequestRecord, EventType, JsonObject, SubmitTurnRequest, WorkspaceRecord } from "../protocol/types";
import { createStudioStore } from "../store/studioStore";

const date = "2026-12-04T10:00:00Z";
const scopeA = { workspace_id: "a", session_id: "chat-a" };
const workspaces: WorkspaceRecord[] = ["a", "b"].map((id) => ({
  workspace_id: id, name: `Workspace ${id.toUpperCase()}`, path: `C:\\work\\${id}`,
  available: true, created_at: date, last_opened_at: null,
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const branch = (name: string): GitStatusResult => ({ is_repo: true, branch: name, status_text: "", changed_files: [] });
const gitDiff = (diff: string): GitDiffResult => ({ is_repo: true, diff, truncated: false });
const commandResult = (command: string, stdout: string): WorkspaceCommandResult => ({
  command, cwd: workspaces[0].path, risk: "safe", status: "completed", exit_code: 0, stdout, stderr: "", message: "",
});

function acceptedTurn(request: SubmitTurnRequest, runId = "run-next"): TurnAccepted {
  return {
    run_id: runId, run_status: "running",
    message: {
      ...scopeA, run_id: runId, message_id: `accepted-${runId}`, role: "user", content: request.message,
      client_message_id: request.client_message_id, token_usage: null, created_at: date,
    },
  };
}

function runtimeFixture(overrides: Partial<HivoApiClient> = {}) {
  const subscriptions: Array<{ sessionId: string; options: SessionStreamOptions; close: ReturnType<typeof vi.fn> }> = [];
  const connectSessionStream = vi.fn((sessionId: string, options: SessionStreamOptions) => {
    const close = vi.fn();
    subscriptions.push({ sessionId, options, close });
    options.onStatus?.("connected");
    return Object.assign(close, { close, abort: close, done: Promise.resolve() });
  });
  const submitTurn = vi.fn(async (_sessionId: string, request: SubmitTurnRequest) => acceptedTurn(request));
  const api = {
    getHealth: async () => ({ ok: true }),
    listWorkspaces: async () => workspaces,
    listSessions: async (id: string): Promise<SessionSummary[]> => [{
      session_id: `chat-${id}`, workspace_id: id, title: `Chat ${id.toUpperCase()}`, updated_at: date,
    }],
    getSessionSnapshot: async () => ({ last_seq: 0 }),
    connectSessionStream, submitTurn, ...overrides,
  } as HivoApiClient;
  return { api, subscriptions, submitTurn };
}

async function mountStudio(runtime = runtimeFixture()) {
  const store = createStudioStore(runtime.api);
  const view = render(<App store={store} />);
  await waitFor(() => expect(store.getState().runtimeStatus).toBe("connected"));
  await act(async () => { await store.selectWorkspace("a"); });
  expect(store.getState()).toMatchObject({ activeSessionId: "chat-a", connectionStatus: "connected" });
  return { ...view, ...runtime, store };
}

function emit(stream: ReturnType<typeof runtimeFixture>["subscriptions"][number], seq: number, runId: string, type: EventType, payload: JsonObject) {
  act(() => stream.options.onEvent({
    workspace_id: stream.options.workspaceId!, session_id: stream.sessionId, run_id: runId,
    seq, event_id: `event-${seq}`, type, ephemeral: false, created_at: date, payload,
  }));
}

const composer = () => screen.getByRole("textbox", { name: "Message" });
const enter = () => fireEvent.keyDown(composer(), { key: "Enter" });
function draft(text: string) { fireEvent.change(composer(), { target: { value: text } }); }

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  setActiveHivoClient(null);
  localStorage.clear();
});

describe("workspace and stream ownership", () => {
  it("keeps replacement A live through late callbacks and Git/terminal completions from the old A and B visits", async () => {
    const oldStatus = deferred<GitStatusResult>();
    const oldDiff = deferred<GitDiffResult>();
    const bStatus = deferred<GitStatusResult>();
    const oldTerminal = deferred<WorkspaceCommandResult>();
    const bTerminal = deferred<WorkspaceCommandResult>();
    let aStatusCalls = 0;
    let aDiffCalls = 0;
    const getGitStatus = vi.fn((id: string) => id === "b" ? bStatus.promise
      : ++aStatusCalls === 1 ? oldStatus.promise : Promise.resolve(branch("a-current")));
    const getGitDiff = vi.fn((id: string) => id === "b" ? Promise.resolve(gitDiff("b-diff"))
      : ++aDiffCalls === 1 ? oldDiff.promise : Promise.resolve(gitDiff("a-current-diff")));
    const runWorkspaceCommand = vi.fn((_id: string, text: string) => text === "echo old-a" ? oldTerminal.promise
      : text === "echo old-b" ? bTerminal.promise : Promise.resolve(commandResult(text, "current A output")));
    const { store, subscriptions } = await mountStudio(runtimeFixture({ getGitStatus, getGitDiff, runWorkspaceCommand }));
    const rail = within(screen.getByTestId("project-sidebar"));
    const toolbar = within(screen.getByRole("toolbar", { name: "Run and workspace commands" }));
    const oldA = subscriptions[0];
    expect(oldA).toMatchObject({ sessionId: "chat-a", options: { workspaceId: "a" } });
    expect(getGitStatus.mock.calls).toEqual([["a"]]);

    fireEvent.click(toolbar.getByRole("button", { name: "Toggle terminal" }));
    const terminal = within(screen.getByRole("region", { name: "Terminal" }));
    const runCommand = (text: string) => {
      fireEvent.change(terminal.getByRole("textbox", { name: "Terminal command" }), { target: { value: text } });
      fireEvent.click(terminal.getByRole("button", { name: "Run classified command" }));
    };
    act(() => oldA.options.onStatus?.("reconnecting"));
    expect(store.getState().connectionStatus).toBe("reconnecting");
    runCommand("echo old-a");
    expect(store.getState().terminalBusy).toBe(true);
    fireEvent.click(rail.getByRole("button", { name: "Workspace B" }));
    await waitFor(() => expect(store.getState()).toMatchObject({ activeSessionId: "chat-b", connectionStatus: "connected" }));
    const oldB = subscriptions[1];
    expect(oldA.close).toHaveBeenCalledOnce();
    expect(oldB).toMatchObject({ sessionId: "chat-b", options: { workspaceId: "b" } });
    expect(store.getState()).toMatchObject({ gitStatus: null, terminalResult: null, terminalBusy: false });
    runCommand("echo old-b");
    expect(store.getState().terminalBusy).toBe(true);

    fireEvent.click(rail.getByRole("button", { name: "Workspace A" }));
    await waitFor(() => expect(store.getState()).toMatchObject({ activeSessionId: "chat-a", connectionStatus: "connected", gitStatus: branch("a-current") }));
    const replacement = subscriptions[2];
    expect(subscriptions.map((stream) => stream.sessionId)).toEqual(["chat-a", "chat-b", "chat-a"]);
    expect(oldB.close).toHaveBeenCalledOnce();
    expect(replacement.close).not.toHaveBeenCalled();
    runCommand("echo current-a");
    expect(await terminal.findByText(/current A output/)).toBeVisible();
    expect(runWorkspaceCommand.mock.calls).toEqual([["a", "echo old-a"], ["b", "echo old-b"], ["a", "echo current-a"]]);
    expect(getGitStatus.mock.calls).toEqual([["a"], ["b"], ["a"]]);

    emit(oldA, 100, "obsolete-run", "run.status", { status: "running" });
    await act(async () => {
      oldA.options.onStatus?.("disconnected");
      oldA.options.onError?.(new Error("closed A stream"));
      oldB.options.onStatus?.("disconnected");
      oldStatus.resolve(branch("stale-a"));
      oldDiff.resolve(gitDiff("stale-a-diff"));
      bStatus.reject(new Error("stale B Git error"));
      oldTerminal.resolve(commandResult("echo old-a", "stale A output"));
      bTerminal.reject(new Error("stale B terminal error"));
    });
    expect(store.getState()).toMatchObject({
      activeWorkspaceId: "a", activeSessionId: "chat-a", connectionStatus: "connected", connectionError: null,
      runId: null, lastSeq: 0, gitStatus: branch("a-current"), gitDiff: gitDiff("a-current-diff"), gitError: null, error: null,
    });
    expect(terminal.getByLabelText("Terminal output")).toHaveTextContent("current A output");
    expect(terminal.getByLabelText("Terminal output")).not.toHaveTextContent("stale");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(toolbar.getByRole("button", { name: "Changes" }));
    fireEvent.click(screen.getByText("Git diff · a-current"));
    expect(screen.getByLabelText("Git diff")).toHaveTextContent(/^a-current-diff$/);

    emit(replacement, 1, "replacement-run", "run.status", { status: "running" });
    emit(replacement, 2, "replacement-run", "message.delta", { message_id: "replacement-message", delta: "Replacement stream is live" });
    expect(screen.getByRole("log", { name: "Conversation" })).toHaveTextContent("Replacement stream is live");
    expect(store.getState()).toMatchObject({ runId: "replacement-run", lastSeq: 2, connectionStatus: "connected" });
  });
});

describe("terminal runs that never finish their assistant message", () => {
  it.each(["failed", "cancelled", "failed_provider"] as const)("drops the orphan draft on %s and accepts the next turn", async (status) => {
    const { store, submitTurn, subscriptions: [stream], container } = await mountStudio();
    emit(stream, 1, "run-abandoned", "run.status", { status: "running" });
    emit(stream, 2, "run-abandoned", "message.delta", { message_id: "abandoned", delta: "Unfinished reply" });
    expect(container.querySelector('[data-streaming="true"]')).toHaveTextContent(/^Unfinished reply$/);
    expect(store.getState().streamingDraft).toEqual({ messageId: "abandoned", content: "Unfinished reply" });

    emit(stream, 3, "run-abandoned", "run.status", { status });
    emit(stream, 4, "run-abandoned", "message.delta", { message_id: "abandoned", delta: " late token" });
    expect(store.getState()).toMatchObject({ streamingDraft: null, draftMessage: null, messages: [], runStatus: status });
    expect(container.querySelector('[data-message-id="abandoned"]')).toBeNull();

    draft("Try the next task");
    enter();
    expect(await screen.findByText("Try the next task")).toBeVisible();
    expect(submitTurn).toHaveBeenCalledExactlyOnceWith("chat-a", expect.objectContaining({ message: "Try the next task" }));
    expect(store.getState().runId).toBe("run-next");
    emit(stream, 5, "run-next", "message.delta", { message_id: "fresh", delta: "Fresh" });
    emit(stream, 6, "run-abandoned", "message.delta", { message_id: "abandoned", delta: "stale" });
    emit(stream, 7, "run-next", "message.delta", { message_id: "fresh", delta: " reply" });
    expect(container.querySelector('[data-streaming="true"]')).toHaveTextContent(/^Fresh reply$/);
    expect(store.getState().streamingDraft).toEqual({ messageId: "fresh", content: "Fresh reply" });

    emit(stream, 8, "run-next", "message.completed", { message: { message_id: "fresh", role: "assistant", content: "Fresh final reply" } });
    expect(store.getState().streamingDraft).toBeNull();
    expect(container.querySelectorAll('[data-message-id="fresh"]')).toHaveLength(1);
    expect(screen.getByText("Fresh final reply")).toBeVisible();
    expect(screen.queryByText(/Unfinished reply|late token/)).not.toBeInTheDocument();
  });
});

describe("Studio composer command and retry boundaries", () => {
  it("normalizes Arabic /الخطه to /plan and opens the plan instead of sending a message", async () => {
    const { store, submitTurn } = await mountStudio();
    draft("/الخطه");
    const palette = within(screen.getByRole("listbox", { name: "Slash commands" }));
    const plan = palette.getByRole("option", { name: /\/plan\b/ });
    expect(palette.getAllByRole("option")).toEqual([plan]);
    expect(plan).toHaveAttribute("aria-selected", "true");
    expect(plan).toHaveAttribute("aria-disabled", "false");
    enter();
    expect(await screen.findByRole("tabpanel", { name: "Plan & Todo" })).toHaveTextContent("No plan has been recorded");
    await waitFor(() => expect(composer()).toHaveValue(""));
    expect(store.getState().activeRightTab).toBe("plan");
    expect(submitTurn).not.toHaveBeenCalled();
  });

  it("reports an invalid /mode argument without changing the route, clearing the draft, or submitting", async () => {
    const { store, submitTurn } = await mountStudio();
    draft("/mode invalid");
    expect(screen.queryByRole("listbox", { name: "Slash commands" })).not.toBeInTheDocument();
    enter();
    expect(await screen.findByRole("alert")).toHaveTextContent("Unknown routing mode.");
    expect(composer()).toHaveValue("/mode invalid");
    expect(screen.getByRole("combobox", { name: "Routing mode" })).toHaveValue("auto");
    draft("/mode inspect");
    enter();
    await waitFor(() => expect(composer()).toHaveValue(""));
    expect(store.getState().routingMode).toBe("inspect");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(submitTurn).not.toHaveBeenCalled();
  });

  it("treats a slash-prefixed absolute path with prose as a normal chat turn", async () => {
    const { submitTurn } = await mountStudio();
    const message = "/etc/hosts explain this file";
    draft(message);
    expect(screen.queryByRole("listbox", { name: "Slash commands" })).not.toBeInTheDocument();
    enter();
    const log = within(screen.getByRole("log", { name: "Conversation" }));
    expect(await log.findByText(message)).toBeVisible();
    expect(submitTurn).toHaveBeenCalledExactlyOnceWith("chat-a", {
      message, client_message_id: expect.any(String), mode: "auto", approval_policy: "auto_safe",
    });
    expect(composer()).toHaveValue("");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("retries the original client message ID even after submitting a different rejected draft", async () => {
    const { store, submitTurn } = await mountStudio();
    submitTurn.mockRejectedValueOnce(new Error("First request not accepted"))
      .mockRejectedValueOnce(new Error("Different request not accepted"));
    draft("Original prompt");
    enter();
    expect(await screen.findByRole("alert")).toHaveTextContent("First request not accepted");
    expect(composer()).toHaveValue("Original prompt");
    expect(store.getState().messages).toEqual([]);

    draft("Different prompt");
    enter();
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Different request not accepted"));
    expect(composer()).toHaveValue("Different prompt");
    expect(store.getState().messages).toEqual([]);

    draft("Original prompt");
    enter();
    expect(await screen.findByText("Original prompt")).toBeVisible();
    const [first, different, retry] = submitTurn.mock.calls.map(([, request]) => request);
    expect(submitTurn).toHaveBeenCalledTimes(3);
    expect(different).toMatchObject({ message: "Different prompt" });
    expect(different.client_message_id).not.toBe(first.client_message_id);
    expect(retry).toEqual(first);
    expect(store.getState().messages).toMatchObject([{ content: "Original prompt", client_message_id: first.client_message_id }]);
    expect(composer()).toHaveValue("");
  });

  it("blocks double Enter while submitting and warns on Enter during an active run without losing the next draft", async () => {
    const sending = deferred<TurnAccepted>();
    const { store, submitTurn } = await mountStudio();
    submitTurn.mockReturnValueOnce(sending.promise);
    draft("Start the run");
    enter();
    enter();
    await waitFor(() => expect(submitTurn).toHaveBeenCalledTimes(1));
    expect(store.getState().submitting).toBe(true);
    await act(async () => { sending.resolve(acceptedTurn(submitTurn.mock.calls[0][1])); });
    expect(store.getState().runStatus).toBe("running");
    expect(composer()).toHaveValue("");

    vi.useFakeTimers();
    draft("Do not send this yet");
    fireEvent.keyDown(composer(), { key: "Enter", shiftKey: true });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    enter();
    enter();
    expect(screen.getByRole("alert")).toHaveTextContent("Wait for the current step to finish, resolve the pending gate, or cancel/pause first.");
    expect(composer()).toHaveValue("Do not send this yet");
    expect(submitTurn).toHaveBeenCalledTimes(1);
    expect(store.getState().messages.map((message) => message.content)).toEqual(["Start the run"]);
    act(() => { vi.advanceTimersByTime(4_200); });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(composer()).toHaveValue("Do not send this yet");
  });
});

const approval: ApprovalRequestRecord = {
  ...scopeA, run_id: "run-gate", approval_id: "gate-approval", target_type: "plan", summary: "Review the next change",
  target_files: ["src/main.ts"], command: null, plan_hash: "plan-v1", workspace_state_hash: "state-v1", status: "pending",
  decided_by: null, created_at: date, decided_at: null,
};
const clarification: ClarificationRecord = {
  clarification_id: "gate-clarification", run_id: "run-gate", question: "Which label should be used?", status: "pending", created_at: date,
};

describe("concurrent decisions through the Studio store", () => {
  it("rejects an overlapping approval decision, then releases the gate for a retry after failure", async () => {
    const first = deferred<ApprovalRequestRecord>();
    const approved: ApprovalRequestRecord = { ...approval, status: "approved" };
    const resolveApproval = vi.fn(async (_session: string, _id: string, _request: ApprovalResolution | "approve" | "reject") => approved)
      .mockReturnValueOnce(first.promise);
    const { store, submitTurn, subscriptions: [stream] } = await mountStudio(runtimeFixture({ resolveApproval }));
    emit(stream, 1, "run-gate", "run.status", { status: "waiting_approval" });
    emit(stream, 2, "run-gate", "approval.requested", { approval: { ...approval } });
    const card = within(screen.getByRole("article", { name: "Plan approval" }));
    fireEvent.click(card.getByRole("button", { name: "Approve" }));
    expect(card.getByRole("button", { name: "Approving…" })).toBeDisabled();
    await expect(store.resolveApproval(approval.approval_id, "reject")).resolves.toBe(false);
    await expect(store.resolveApproval("unknown", "approve")).resolves.toBe(false);
    const args = ["chat-a", approval.approval_id, { decision: "approve", plan_hash: "plan-v1", workspace_state_hash: "state-v1" }];
    expect(resolveApproval.mock.calls).toEqual([args]);
    await act(async () => { first.reject(new HivoApiError(409, { detail: "Plan revision changed" }, "Conflict")); });
    expect(card.getByRole("alert")).toHaveTextContent("could not be submitted");
    expect(store.getState().error).toBe("Plan revision changed");

    fireEvent.click(card.getByRole("button", { name: "Approve" }));
    expect(await card.findByRole("status")).toHaveTextContent("Decision submitted");
    expect(resolveApproval.mock.calls).toEqual([args, args]);
    emit(stream, 3, "run-gate", "approval.resolved", { approval: { ...approved } });
    expect(screen.queryByRole("article", { name: "Plan approval" })).not.toBeInTheDocument();
    expect(submitTurn).not.toHaveBeenCalled();
  });

  it("rejects an overlapping clarification and keeps the accepted answer until the resolved event", async () => {
    const first = deferred<ClarificationRecord>();
    const resolved = { ...clarification, status: "resolved" };
    const submitClarification = vi.fn<HivoApiClient["submitClarification"]>().mockResolvedValue(resolved)
      .mockReturnValueOnce(first.promise);
    const { store, submitTurn, subscriptions: [stream] } = await mountStudio(runtimeFixture({ submitClarification }));
    emit(stream, 1, "run-gate", "run.status", { status: "waiting_clarification" });
    emit(stream, 2, "run-gate", "clarification.requested", { clarification: { ...clarification } });
    const gate = within(screen.getByRole("region", { name: "Clarification needed" }));
    const submit = gate.getByRole("button", { name: "Send answers" });
    expect(submit).toBeDisabled();
    fireEvent.change(gate.getByRole("textbox", { name: "Your answer" }), { target: { value: "  Primary label  " } });
    fireEvent.click(submit);
    expect(gate.getByRole("button", { name: "Sending…" })).toBeDisabled();
    await expect(store.resolveClarification(clarification.clarification_id, { answer: "Competing answer" })).resolves.toBe(false);
    await expect(store.resolveClarification("unknown", "Not a real gate")).resolves.toBe(false);
    expect(submitClarification.mock.calls).toEqual([["chat-a", clarification.clarification_id, {
      answer: "Primary label", answers: { "1": "Primary label" },
    }]]);
    await act(async () => { first.resolve(resolved); });
    expect(gate.getByRole("status")).toHaveTextContent("Answers sent");
    expect(gate.getByRole("button", { name: "Send answers" })).toBeDisabled();
    emit(stream, 3, "run-gate", "clarification.resolved", { clarification: { ...resolved } });
    expect(screen.queryByRole("region", { name: "Clarification needed" })).not.toBeInTheDocument();
    expect(submitTurn).not.toHaveBeenCalled();
  });
});
