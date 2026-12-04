import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setActiveHivoClient } from "../api/client";
import type {
  GitDiffResult, GitStatusResult, HivoApiClient, SessionSnapshot, SessionSummary, WorkspaceCommandResult,
} from "../api/client";
import { App } from "../app/App";
import type {
  ApprovalRequestRecord, EventType, JsonObject, PlanSnapshot, VerificationCheckRecord, WorkspaceRecord,
} from "../protocol/types";
import { createStudioStore, type StudioStore } from "../store/studioStore";

const TS = "2026-12-03T10:00:00Z";
const SCOPE = { workspace_id: "ws-1", session_id: "session-1", run_id: "run-1" };

const workspace = (id: string): WorkspaceRecord => ({
  workspace_id: id, name: id, path: `D:/${id}`, created_at: TS, last_opened_at: null, available: true,
});
const sessionOf = (workspaceId: string): SessionSummary => ({
  session_id: workspaceId === "ws-1" ? "session-1" : "session-2", workspace_id: workspaceId, title: `Chat in ${workspaceId}`,
  created_at: TS, updated_at: TS,
});
const branchStatus = (branch: string): GitStatusResult => ({ is_repo: true, branch, status_text: "", changed_files: [] });
const cleanDiff: GitDiffResult = { is_repo: true, diff: "", truncated: false };
const commandResult = (command: string, stdout: string): WorkspaceCommandResult => ({
  command, cwd: "D:/ws-1", risk: "safe", status: "completed", exit_code: 0, stdout, stderr: "", message: "",
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

// Mirrors what the local 5-layer swarm records: role calls and layer catches decide which stage nodes exist.
const swarmCheck: VerificationCheckRecord = {
  check_id: "local_swarm_5layer", kind: "swarm", name: "Local 5-layer swarm", status: "verified_passed", summary: "5 layers passed.",
  details: {
    role_calls: { topology_planner: 2, leaf_builder: 4, adversarial_falsifier: 1, integration_verifier: 1 },
    layer_catches: { layer1_syntax: 1 },
  },
  artifacts: ["src/a.py", "src/b.py"],
};

const planApproval: ApprovalRequestRecord = {
  approval_id: "approval-plan-1", ...SCOPE, target_type: "plan", summary: "Approve the plan", target_files: ["src/a.py"],
  command: null, plan_hash: "plan-hash-7", workspace_state_hash: "ws-state-hash-9", status: "pending",
  decided_by: null, created_at: TS, decided_at: null,
};
const plan: PlanSnapshot = {
  plan_id: "plan-1", goal: "Build the module", plan_hash: "plan-hash-7", workspace_state_hash: "ws-state-hash-9",
  revision: 1, approved: false, tasks: [],
};

function makeApi(overrides: Record<string, unknown> = {}) {
  return {
    getHealth: async () => ({ ok: true }),
    listWorkspaces: async () => [workspace("ws-1"), workspace("ws-2")],
    listSessions: async (workspaceId: string) => [sessionOf(workspaceId)],
    getSessionSnapshot: async () => ({}),
    connectSessionStream: vi.fn(() => ({ close: vi.fn() })),
    getGitStatus: vi.fn(async (workspaceId: string) => branchStatus(`${workspaceId}-main`)),
    getGitDiff: vi.fn(async () => cleanDiff),
    runWorkspaceCommand: vi.fn(async (_workspaceId: string, command: string) => commandResult(command, `ran ${command}`)),
    controlRun: vi.fn(async () => ({ run_id: "run-1", run_status: "paused" })),
    resolveApproval: vi.fn(async () => planApproval),
    submitTurn: vi.fn(),
    ...overrides,
  };
}

/** Boots a store against a runtime double, selects ws-1 and renders the real App without a second initialize. */
async function mountStudio(api = makeApi()) {
  const store = createStudioStore(api as unknown as HivoApiClient);
  await store.initialize();
  await store.selectWorkspace("ws-1");
  vi.spyOn(store, "initialize").mockResolvedValue(undefined);
  const view = render(<App store={store} />);
  return { api, store, ...view };
}

function hydrate(store: StudioStore, snapshot: SessionSnapshot = {}) {
  act(() => store.applySnapshot({ ...SCOPE, last_seq: 10, run_status: "running", ...snapshot }));
}

function eventEmitter(store: StudioStore) {
  let seq = 10;
  return (type: EventType, payload: JsonObject, scope: Partial<typeof SCOPE> = {}) => act(() => store.applyEvent({
    ...SCOPE, ...scope, event_id: `event-${++seq}`, seq, type, ephemeral: false, created_at: TS, payload,
  }));
}

class ResizeObserverStub {
  static instances: ResizeObserverStub[] = [];
  observe = vi.fn();
  disconnect = vi.fn();
  unobserve = vi.fn();
  constructor() { ResizeObserverStub.instances.push(this); }
}

beforeEach(() => {
  globalThis.localStorage.clear();
  ResizeObserverStub.instances = [];
  // jsdom has no canvas; the dock only needs getContext to be callable.
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setActiveHivoClient(null);
});

describe("OrchCode shell with a hydrated 5-layer swarm", () => {
  it("renders the iconic shell and keeps the swarm dock chip interactive, then drops it for a chat without a swarm", async () => {
    const { store, container } = await mountStudio();
    hydrate(store, { run_id: "run-1", verifications: [swarmCheck] });

    expect(container.querySelector("header.frame-bar")).toBeInTheDocument();
    expect(container.querySelector("aside.project-sidebar")).toBeInTheDocument();
    expect(container.querySelector("main.workspace-canvas")).toBeInTheDocument();
    expect(container.querySelector(".composer-shell .composer-input-frame")).toBeInTheDocument();
    expect(container.querySelector("header.frame-bar img.app-brand-mark")).toHaveAttribute("src", "/hivo-icon.png");
    const mascot = container.querySelector(".hivo-mascot");
    expect(mascot).toHaveAttribute("aria-hidden", "true");
    expect(mascot?.querySelector("img")).toHaveAttribute("src", "/hivo-icon.png");

    const projected = store.getState().verifications.map((check) => check.check_id);
    expect(projected).toEqual(["local_swarm_5layer"]);
    const chip = await screen.findByTitle("Open swarm dock");
    expect(chip).toBeEnabled();
    expect(chip).toHaveTextContent("6 agents");
    expect(chip).toHaveTextContent("1 active");
    expect(screen.queryByRole("dialog", { name: "Swarm dock" })).not.toBeInTheDocument();
    fireEvent.click(chip);
    expect(screen.getByRole("dialog", { name: "Swarm dock" })).toBeVisible();

    // Another workspace's chat has no swarm check, so the stale dock chip must not leak into it.
    fireEvent.click(within(screen.getByTestId("project-sidebar")).getByRole("button", { name: "ws-2" }));
    await waitFor(() => expect(store.getState().activeWorkspaceId).toBe("ws-2"));
    expect(screen.queryByTitle("Open swarm dock")).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Swarm dock" })).not.toBeInTheDocument();
  });
});

describe("Swarm dock modal", () => {
  async function openDock() {
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    const studio = await mountStudio();
    hydrate(studio.store, { run_id: "run-1", verifications: [swarmCheck] });
    fireEvent.click(await screen.findByTitle("Open swarm dock"));
    return { ...studio, dock: within(screen.getByRole("dialog", { name: "Swarm dock" })) };
  }

  it("shows overview stats, maps the graph and inspects a fenced worker as read-only without any network call", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { dock } = await openDock();

    const stat = (label: string) => dock.getByText(label, { selector: ".swarm-stat-card > span" }).closest(".swarm-stat-card");
    expect(stat("Agents")).toHaveTextContent("6");
    expect(stat("Active")).toHaveTextContent("1");
    expect(stat("Done")).toHaveTextContent("5");
    expect(stat("Needs review")).toHaveTextContent("0");

    fireEvent.click(dock.getByRole("tab", { name: /Map/ }));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 5)); });
    expect(dock.getByRole("tab", { name: /Map/ })).toHaveAttribute("aria-selected", "true");
    expect(dock.getByText("Agent map")).toBeVisible();
    expect(document.querySelectorAll(".swarm-radial-node, .swarm-node-dot")).toHaveLength(6);
    const scroller = document.querySelector(".swarm-graph-scroll");
    const mapObservers = ResizeObserverStub.instances.filter((observer) => observer.observe.mock.calls.some(([target]) => target === scroller));
    expect(mapObservers.length).toBeGreaterThan(0);

    const workers = dock.getAllByTitle(/^Layer 2 · Worker \| worker \|/);
    expect(workers).toHaveLength(2);
    fireEvent.click(workers[0]);
    const inspector = document.querySelector(".swarm-agent-inspector") as HTMLElement;
    expect(within(inspector).getByText("Worker status")).toBeVisible();
    expect(inspector).toHaveTextContent("Fenced Mini Hivo worker");
    expect(inspector).toHaveTextContent(/Target files\s*src\/(a|b)\.py/);
    expect(inspector.querySelector("textarea")).toBeNull();
    expect(within(inspector).queryByTitle("Send scoped steer")).not.toBeInTheDocument();
    expect(within(inspector).queryByText("Scoped steer")).not.toBeInTheDocument();
    expect(dock.queryByRole("alert")).not.toBeInTheDocument();

    fireEvent.click(dock.getByRole("tab", { name: /Overview/ }));
    for (const observer of mapObservers) expect(observer.disconnect).toHaveBeenCalled();
    expect(document.querySelector(".swarm-graph-scroll")).toBeNull();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("pauses an active run through store.controlRun and offers resume once the runtime reports paused", async () => {
    const { api, store, dock } = await openDock();
    const controlRun = vi.spyOn(store, "controlRun");

    fireEvent.click(dock.getByTitle("Pause run"));
    await waitFor(() => expect(store.getState().runStatus).toBe("paused"));
    expect(controlRun.mock.calls).toEqual([["pause"]]);
    expect(api.controlRun.mock.calls).toEqual([["session-1", "pause"]]);
    expect(dock.queryByRole("alert")).not.toBeInTheDocument();
    await waitFor(() => expect(dock.getByTitle("Resume run")).toBeEnabled());
    expect(dock.queryByTitle("Pause run")).not.toBeInTheDocument();
  });

  it("keeps the run active and surfaces the failure when the runtime rejects the pause", async () => {
    const api = makeApi({ controlRun: vi.fn(async () => { throw new Error("pause refused"); }) });
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    const { store } = await mountStudio(api);
    hydrate(store, { verifications: [swarmCheck] });
    fireEvent.click(await screen.findByTitle("Open swarm dock"));
    const dock = within(screen.getByRole("dialog", { name: "Swarm dock" }));

    fireEvent.click(dock.getByTitle("Pause run"));
    await waitFor(() => expect(store.getState().error).toBe("pause refused"));
    expect(store.getState().runStatus).toBe("running");
    expect(screen.getByRole("dialog", { name: "Swarm dock" })).toBeVisible();
    await waitFor(() => expect(dock.getByTitle("Pause run")).toBeEnabled());
    expect(dock.queryByTitle("Resume run")).not.toBeInTheDocument();
  });

  it("offers no pause control and never calls the runtime when the run already finished", async () => {
    const { api, store, dock } = await openDock();
    act(() => store.applySnapshot({ ...SCOPE, last_seq: 11, run_status: "completed" }));

    await waitFor(() => expect(dock.queryByTitle("Pause run")).not.toBeInTheDocument());
    expect(dock.queryByTitle("Resume run")).not.toBeInTheDocument();
    await expect(store.controlRun("pause")).resolves.toBe(false);
    expect(store.getState().error).toBe("No active run.");
    expect(api.controlRun).not.toHaveBeenCalled();
  });
});

describe("streaming message bubble", () => {
  const bubblesOf = (id: string) => document.querySelectorAll(`[data-testid="message-bubble"][data-message-id="${id}"]`);

  it("keeps one bubble node across deltas and completion without resetting or duplicating text", async () => {
    const { store } = await mountStudio();
    hydrate(store);
    const emit = eventEmitter(store);
    expect(document.querySelector('[data-streaming="true"]')).toBeNull();

    emit("message.delta", { message_id: "msg-1", delta: "Hel" });
    const bubble = document.querySelector('[data-streaming="true"]') as HTMLElement;
    expect(bubble).toHaveAttribute("data-message-id", "msg-1");
    expect(bubble).toHaveTextContent(/^Hel$/);

    emit("message.delta", { message_id: "msg-1", delta: "lo" });
    expect(document.querySelector('[data-streaming="true"]')).toBe(bubble);
    expect(bubble).toHaveTextContent(/^Hello$/);
    expect(bubblesOf("msg-1")).toHaveLength(1);

    emit("message.completed", {
      message: { ...SCOPE, message_id: "msg-1", role: "assistant", content: "**Hello** world", created_at: TS },
    });
    expect(document.querySelector('[data-streaming="true"]')).toBeNull();
    expect(bubblesOf("msg-1")).toHaveLength(1);
    expect(bubblesOf("msg-1")[0]).toBe(bubble);
    expect(bubble).not.toHaveAttribute("data-streaming");
    expect(bubble.querySelector("strong")).toHaveTextContent("Hello");
    expect(bubble).toHaveTextContent("Hello world");
    expect(screen.getAllByTestId("message-bubble")).toHaveLength(1);
  });

  it("ignores late deltas after completion and deltas that belong to another chat", async () => {
    const { store } = await mountStudio();
    hydrate(store);
    const emit = eventEmitter(store);
    emit("message.delta", { message_id: "msg-1", delta: "Part" });
    emit("message.completed", { message: { ...SCOPE, message_id: "msg-1", role: "assistant", content: "Final answer", created_at: TS } });

    emit("message.delta", { message_id: "msg-1", delta: " late" });
    emit("message.delta", { message_id: "msg-9", delta: "foreign" }, { session_id: "session-other" });

    expect(document.querySelector('[data-streaming="true"]')).toBeNull();
    expect(bubblesOf("msg-1")).toHaveLength(1);
    expect(bubblesOf("msg-1")[0]).toHaveTextContent(/^Final answer/);
    expect(bubblesOf("msg-1")[0]).not.toHaveTextContent("late");
    expect(screen.getAllByTestId("message-bubble")).toHaveLength(1);
    expect(screen.queryByText(/foreign/)).not.toBeInTheDocument();
  });
});

describe("workspace and provider settings", () => {
  it("uses a generic workspace example in both pickers without replacing the selected path", async () => {
    const example = String.raw`C:\workspace\my-project`;
    const current = workspace("ws-1").path;
    const openWorkspace = vi.fn();
    await mountStudio(makeApi({ openWorkspace }));
    const input = screen.getByRole("textbox", { name: "Workspace path" });
    expect(input).toHaveAttribute("placeholder", example);
    expect(input).toHaveValue(current);

    fireEvent.click(screen.getByRole("button", { name: "Open workspace" }));
    const dialog = await screen.findByRole("dialog", { name: "Open workspace" });
    try {
      const folder = within(dialog).getByRole("textbox", { name: "Folder path" });
      expect(folder).toHaveAttribute("placeholder", example);
      expect(folder).toHaveValue(current);
    } finally {
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    }
    expect(dialog).not.toBeInTheDocument();
    expect(openWorkspace).not.toHaveBeenCalled();
  });

  it("keeps model IDs distinct when friendly names match and saves the selected ID", async () => {
    const base = "https://provider.example/v1";
    const models = ["fixture/model-a", "fixture/model-b"].map((id) => ({
      id, name: "Friendly model", provider_id: "openai_compatible", is_local: false,
    }));
    const settings = { cloud_preset: "openai", cloud_planner: { base_url: base, model: models[1].id } };
    const saveProviderSettings = vi.fn(async () => settings);
    const probeProviderModels = vi.fn(async () => ({ valid: true, base_url: base, models, error: null }));
    const { store } = await mountStudio(makeApi({
      getProviderSettings: vi.fn(async () => settings), saveProviderSettings, probeProviderModels,
    }));
    act(() => store.setSettingsModalOpen("providers"));
    fireEvent.click(await screen.findByRole("button", { name: "Refresh Cloud Models" }));
    expect(probeProviderModels).toHaveBeenCalledWith({ provider_type: "openai_compatible", base_url: base, preset: "openai" });
    const select = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Cloud models" });
    expect([...select.options].map((option) => [option.value, option.text])).toEqual(models.map((model) => [model.id, model.name]));
    expect(select).toHaveValue(models[1].id);
    fireEvent.change(select, { target: { value: models[0].id } });
    fireEvent.click(screen.getByRole("button", { name: "Use selected model" }));
    await screen.findByText("Model saved.");
    expect(saveProviderSettings.mock.calls).toEqual([[{ cloud_model: models[0].id }]]);
  });
});

describe("workspace switching and approval decisions", () => {
  it("discards terminal and git results from the previous workspace, including ones that finish late", async () => {
    const staleGit = deferred<GitStatusResult>();
    const staleTerminal = deferred<WorkspaceCommandResult>();
    const api = makeApi({
      getGitStatus: vi.fn((workspaceId: string) => workspaceId === "ws-1" ? staleGit.promise : Promise.resolve(branchStatus("ws-2-main"))),
      runWorkspaceCommand: vi.fn((_workspaceId: string, command: string) =>
        command.endsWith("-x") ? staleTerminal.promise : Promise.resolve(commandResult(command, "ws-1 pytest output"))),
    });
    const { store } = await mountStudio(api);
    expect(await store.runTerminalCommand("python -m pytest")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Toggle terminal" }));
    expect(screen.getByLabelText("Terminal output")).toHaveTextContent("ws-1 pytest output");

    const pending = store.runTerminalCommand("python -m pytest -x");
    expect(store.getState().terminalBusy).toBe(true);
    fireEvent.click(within(screen.getByTestId("project-sidebar")).getByRole("button", { name: "ws-2" }));
    await waitFor(() => expect(store.getState().activeWorkspaceId).toBe("ws-2"));
    await waitFor(() => expect(store.getState().gitStatus?.branch).toBe("ws-2-main"));
    expect(store.getState()).toMatchObject({ terminalResult: null, terminalBusy: false });
    expect(screen.getByLabelText("Terminal output")).toHaveTextContent(/^Nothing has run\./);
    expect(screen.queryByText(/ws-1 pytest output/)).not.toBeInTheDocument();

    await act(async () => {
      staleGit.resolve(branchStatus("stale-branch"));
      staleTerminal.resolve(commandResult("python -m pytest -x", "stale-terminal"));
      await expect(pending).resolves.toBe(false);
    });
    expect(store.getState().gitStatus?.branch).toBe("ws-2-main");
    expect(store.getState().terminalResult).toBeNull();
    expect(screen.getByLabelText("Terminal output")).not.toHaveTextContent("stale-terminal");
    expect(document.body).not.toHaveTextContent("stale-branch");
    expect(within(screen.getByTestId("project-sidebar")).getByText("ws-2-main")).toBeVisible();
  });

  describe.each(["approve", "reject"] as const)("pending plan approval: %s", (decision) => {
    const button = decision === "approve" ? "approve-button" : "reject-button";

    async function mountApproval(api = makeApi()) {
      const studio = await mountStudio(api);
      const submitTurn = vi.spyOn(studio.store, "submitTurn");
      const resolveApproval = vi.spyOn(studio.store, "resolveApproval");
      hydrate(studio.store, {
        run_status: "waiting_approval", plan,
        approvals: [
          planApproval,
          { ...planApproval, approval_id: "approval-old-run", run_id: "run-0" },
          { ...planApproval, approval_id: "approval-done", status: "approved" },
        ],
      });
      return { ...studio, submitTurn, resolveApproval };
    }

    it("calls resolveApproval with the exact hashes and never submits a chat turn", async () => {
      const { api, store, submitTurn, resolveApproval } = await mountApproval();
      const card = within(await screen.findByTestId("approval-request-approval-plan-1"));
      expect(screen.getAllByTestId(button)).toHaveLength(1);
      expect(screen.queryByTestId("approval-request-approval-old-run")).not.toBeInTheDocument();
      expect(screen.queryByTestId("approval-request-approval-done")).not.toBeInTheDocument();
      expect(card.getByTestId("approval-plan-hash")).toHaveTextContent("plan-hash-7");

      fireEvent.click(card.getByTestId(button));
      const resolution = { decision, plan_hash: "plan-hash-7", workspace_state_hash: "ws-state-hash-9" };
      await waitFor(() => expect(api.resolveApproval).toHaveBeenCalledTimes(1));
      expect(resolveApproval.mock.calls).toEqual([["approval-plan-1", resolution]]);
      expect(api.resolveApproval.mock.calls).toEqual([["session-1", "approval-plan-1", resolution]]);
      expect(await card.findByRole("status")).toHaveTextContent("Decision submitted");
      expect(submitTurn).not.toHaveBeenCalled();
      expect(api.submitTurn).not.toHaveBeenCalled();
      expect(store.getState().messages).toEqual([]);
      expect(screen.getByRole("textbox", { name: "Message" })).toHaveValue("");

      // A decided card is locked: a second click must not post another resolution.
      fireEvent.click(card.getByTestId("approve-button"));
      fireEvent.click(card.getByTestId("reject-button"));
      expect(api.resolveApproval).toHaveBeenCalledTimes(1);
    });

    it("uses the revised plan_hash when the approval is re-requested before the click", async () => {
      const { api, store, resolveApproval } = await mountApproval();
      await screen.findByTestId("approval-request-approval-plan-1");
      eventEmitter(store)("approval.requested", { approval: { ...planApproval, plan_hash: "plan-hash-8", workspace_state_hash: "ws-state-hash-10" } });
      const card = within(await screen.findByTestId("approval-request-approval-plan-1"));
      await waitFor(() => expect(card.getByTestId("approval-plan-hash")).toHaveTextContent("plan-hash-8"));

      fireEvent.click(card.getByTestId(button));
      const resolution = { decision, plan_hash: "plan-hash-8", workspace_state_hash: "ws-state-hash-10" };
      await waitFor(() => expect(resolveApproval).toHaveBeenCalledTimes(1));
      expect(resolveApproval.mock.calls[0]).toEqual(["approval-plan-1", resolution]);
      expect(api.resolveApproval.mock.calls).toEqual([["session-1", "approval-plan-1", resolution]]);
      expect(JSON.stringify(api.resolveApproval.mock.calls)).not.toContain("plan-hash-7");
    });

    it("stays retryable and posts no chat message when the runtime rejects the decision", async () => {
      const api = makeApi({ resolveApproval: vi.fn(async () => { throw new Error("hash mismatch"); }) });
      const { store, submitTurn } = await mountApproval(api);
      const card = within(await screen.findByTestId("approval-request-approval-plan-1"));

      fireEvent.click(card.getByTestId(button));
      expect(await card.findByRole("alert")).toHaveTextContent("could not be submitted");
      expect(store.getState().error).toBe("hash mismatch");
      expect(card.getByTestId("approve-button")).toBeEnabled();
      expect(card.getByTestId("reject-button")).toBeEnabled();
      expect(submitTurn).not.toHaveBeenCalled();
      expect(api.submitTurn).not.toHaveBeenCalled();
      expect(store.getState().messages).toEqual([]);
    });
  });
});
