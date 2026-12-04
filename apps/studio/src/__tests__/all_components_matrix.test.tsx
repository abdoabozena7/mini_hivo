import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentRuntimeSession, AgentRuntimeSwarmNode, AgentRuntimeSwarmState, ProjectKnowledgeTree } from "@hivo/protocol";
import { HivoApiError, setActiveHivoClient } from "../api/client";
import type {
  HealthReport, HivoApiClient, ProbeProviderModelsInput, ProviderModelProbe, ProviderSettings, SessionSnapshot, SessionStreamOptions,
  SessionSummary, UserMemoryInput, WorkspaceFilesResult,
} from "../api/client";
import type { ActivityStreamItem } from "../app/activityStream";
import { App } from "../app/App";
import { CopyMessageButton, MessageMarkdown } from "../app/cards/OrchCodeMarkdown";
import {
  ActionCard, CodeChangesCard, CompactCommandCallout, CompactOutcomeCallout, CurrentStepCard, DecisionCards, InlineActivityFeed,
  InlineAgentOverview, LiveActivity, PrimaryActionCard, ProjectKnowledgeTreePanel, ReasoningTimelineView, RecursiveThoughtChain,
  RunResultCard, SessionTruthStrip, TokenUsageView, type DecisionCardsProps,
} from "../app/cards/OrchCodeRunCards";
import type { AgentSidePanelAgentView, ModelSettings } from "../app/helpers/orchcodeUiHelpers";
import { projectStudioStateToOrchCodeSession } from "../app/orchcodeProjection";
import { AgentIconRow, AgentPanelOverlay, ConfirmationDialog, LivePreviewDrawer, ProviderModelDiscovery } from "../app/overlays/OrchCodeOverlays";
import { SwarmDock } from "../app/SwarmDock";
import { SwarmAgentInspector, VirtualizedSwarmList } from "../app/swarm/SwarmInspectorAndOverview";
import { SwarmEdgeCanvas, SwarmMinimap, SwarmRadialNode } from "../app/swarm/SwarmMapCanvas";
import { computePathIds, emptySwarmLayout, filterSourceNodes, inspectNodeStats, layoutSwarm, prepareSwarmForGraph, withAlpha } from "../app/swarm/swarmLayout";
import { ActivityDrawer, type ActivityTab } from "../features/activity/ActivityDrawer";
import { Composer } from "../features/chat/Composer";
import { MarkdownRenderer } from "../features/chat/MarkdownRenderer";
import { SlashPalette } from "../features/chat/SlashPalette";
import { ThreadFeed } from "../features/chat/ThreadFeed";
import type {
  ApprovalRequestRecord, ChatMessage, FileDiffRecord, JsonObject, PlanSnapshot, PlanTaskItem, ProjectMemoryEntry, ServerEventEnvelope, WorkspaceRecord,
} from "../protocol/types";
import { createStudioStore, type StudioStore } from "../store/studioStore";

const date = "2026-12-04T10:00:00Z";
const scope = { workspace_id: "studio-ws", session_id: "chat-main", run_id: "run-main" };
const project: WorkspaceRecord = {
  workspace_id: scope.workspace_id, name: "Sample project", path: String.raw`C:\work\sample`,
  available: true, created_at: date, last_opened_at: null,
};
const secondProject: WorkspaceRecord = { ...project, workspace_id: "other-ws", name: "Other project", path: String.raw`C:\work\other` };
const primaryChat: SessionSummary = { ...scope, title: "Main chat", updated_at: date };
const defaultCheck = { status: "ok" };
const previewOrigin = "http://127.0.0.1:8123";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function fixtureApi(overrides: Partial<HivoApiClient> = {}) {
  return {
    baseUrl: previewOrigin,
    getHealth: async () => ({ ok: true }),
    listWorkspaces: async () => [project, secondProject],
    listSessions: async (id: string) => id === project.workspace_id ? [primaryChat] : [{
      session_id: "chat-other", workspace_id: id, title: "Other chat", updated_at: date,
    }],
    getSessionSnapshot: async () => ({ last_seq: 0 }),
    connectSessionStream: (_id: string, options: SessionStreamOptions) => {
      const close = vi.fn();
      options.onStatus?.("connected");
      return Object.assign(close, { close, abort: close, done: Promise.resolve() });
    },
    getProviderSettings: async () => ({ cloud_preset: "local_only" }),
    getDoctor: async () => ({ cloud_planner: defaultCheck, ollama: defaultCheck, docker: defaultCheck, chromium: defaultCheck }),
    listMemory: async () => [],
    listWorkspaceFiles: async () => ({ entries: [] }),
    ownsPreviewUrl: (url: string) => url.startsWith(`${previewOrigin}/`),
    ...overrides,
  } as HivoApiClient;
}

async function mountStudio(overrides: Partial<HivoApiClient> = {}, selectProject = true) {
  const store = createStudioStore(fixtureApi(overrides));
  const view = render(<App store={store} />);
  await waitFor(() => expect(store.getState().runtimeStatus).toBe("connected"));
  if (selectProject) await act(async () => { await store.selectWorkspace(project.workspace_id); });
  return { ...view, store };
}

function hydrate(store: StudioStore, snapshot: SessionSnapshot) {
  act(() => store.applySnapshot({ ...scope, last_seq: 10, ...snapshot }));
}

function session(overrides: Partial<AgentRuntimeSession> = {}) {
  const projected = projectStudioStateToOrchCodeSession({ activeSessionId: scope.session_id, workspace: project, session: primaryChat });
  if (!projected) throw new Error("Missing projected test session");
  return { ...projected, ...overrides };
}

function message(content: string, fields: Partial<ChatMessage> = {}): ChatMessage {
  return { ...scope, message_id: "message-1", role: "assistant", content, client_message_id: null, token_usage: null, created_at: date, ...fields };
}

function traceEvent(seq: number, type: ServerEventEnvelope["type"], payload: JsonObject, runId = scope.run_id): ServerEventEnvelope {
  return { ...scope, run_id: runId, event_id: `event-${seq}`, seq, type, ephemeral: false, created_at: date, payload };
}

const diff: FileDiffRecord = {
  path: "src/main.ts", state: "conflict", change_type: "modified", verified: false, pre_sha256: null, post_sha256: null,
  unified_diff: "@@ -1 +1 @@\n-const before = 1;\n+const after = 2;",
};
const approval: ApprovalRequestRecord = {
  ...scope, approval_id: "approval-1", target_type: "plan", summary: "Confirm the revised file scope",
  target_files: [diff.path], command: null, plan_hash: "plan-hash", workspace_state_hash: "workspace-hash", status: "pending",
  decided_by: null, created_at: date, decided_at: null,
};
const checkpoint = { checkpoint_id: "checkpoint-before", label: "Before edit", created_at: date, paths: [diff.path] };
const step: ActivityStreamItem = { id: "review", title: "Review the scope", summary: "Waiting for file evidence.", status: "blocked" };
const toolbar = () => within(screen.getByRole("toolbar", { name: "Run and workspace commands" }));
const sidebar = () => within(screen.getByRole("complementary", { name: "Projects and chats" }));
const settingsDialog = () => screen.getByRole("dialog", { name: "Settings & Project Memory" });
const chatInput = () => screen.getByRole("textbox", { name: "Message" });

const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
function installClipboard(writeText: (text: string) => Promise<void>) {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
  setActiveHivoClient(null);
  localStorage.clear();
});

describe("Studio shell, navigation and command toolbar", () => {
  it("reports runtime health separately from session SSE reconnects and offers recovery only from error", async () => {
    const health = deferred<HealthReport>();
    const getHealth = vi.fn<() => Promise<HealthReport>>().mockReturnValueOnce(health.promise).mockResolvedValue({ ok: true });
    let stream: SessionStreamOptions | undefined;
    const connectSessionStream: HivoApiClient["connectSessionStream"] = (_session: string, options: SessionStreamOptions | SessionStreamOptions["onEvent"]) => {
      if (typeof options === "function") throw new Error("Expected Studio stream options");
      stream = options;
      options.onStatus?.("connected");
      const close = vi.fn();
      return Object.assign(close, { close, abort: close, done: Promise.resolve() });
    };
    const store = createStudioStore(fixtureApi({ getHealth, connectSessionStream }));
    const { container } = render(<App store={store} />);
    const frame = container.querySelector<HTMLElement>("header.frame-bar")!;
    expect(within(frame).getByRole("img", { name: "Hivo Studio" })).toBeVisible();
    const pill = frame.querySelector(".sidebar-connection");
    expect(pill).toHaveAttribute("data-status", "connecting");
    await act(async () => { health.resolve({ ok: false }); });
    expect(pill).toHaveAttribute("data-status", "error");
    expect(pill).toHaveTextContent(/^error$/);
    expect(pill).toHaveAttribute("title", "The local runtime health check did not pass.");
    fireEvent.click(within(frame).getByRole("button", { name: "Reconnect runtime" }));
    await waitFor(() => expect(pill).toHaveAttribute("data-status", "connected"));
    expect(within(frame).queryByRole("button", { name: "Reconnect runtime" })).not.toBeInTheDocument();

    await act(async () => { await store.selectWorkspace(project.workspace_id); });
    hydrate(store, { run_status: "running" });
    const log = within(screen.getByRole("log", { name: "Conversation" }));
    expect(log.getByText("SSE connected")).toBeVisible();
    act(() => stream?.onStatus?.("reconnecting"));
    expect(log.getByText("SSE reconnecting")).toBeVisible();
    expect(pill).toHaveTextContent(/^connected$/);
    act(() => store.disconnect());
    expect(pill).toHaveAttribute("data-status", "disconnected");
    expect(log.getByText("SSE disconnected")).toBeVisible();
    expect(getHealth).toHaveBeenCalledTimes(2);
  });

  it("opens a real folder selection and caps chats without hiding the active chat; pin, archive, restore and switch workspaces", async () => {
    const chats: SessionSummary[] = Array.from({ length: 7 }, (_, index) => ({
      workspace_id: project.workspace_id, session_id: `chat-${index + 1}`, title: `Sample chat ${index + 1}`,
      updated_at: `2026-12-0${index + 1}T10:00:00Z`,
    }));
    const openWorkspace = vi.fn(async (_path: string) => project);
    const listSessions = async (id: string) => id === project.workspace_id ? chats : [{
      session_id: "chat-other", workspace_id: id, title: "Other chat", updated_at: date,
    }];
    const { store } = await mountStudio({ openWorkspace, listSessions }, false);
    const opener = sidebar().getByRole("button", { name: "Open workspace" });
    fireEvent.click(opener);
    const picker = screen.getByRole("dialog", { name: "Open workspace" });
    const folder = within(picker).getByRole("textbox", { name: "Folder path" });
    try {
      fireEvent.change(folder, { target: { value: "   " } });
      fireEvent.click(within(picker).getByRole("button", { name: "Open workspace" }));
      expect(picker).toBeInTheDocument();
      expect(openWorkspace).not.toHaveBeenCalled();
      fireEvent.change(folder, { target: { value: `  ${project.path}  ` } });
      await act(async () => { fireEvent.click(within(picker).getByRole("button", { name: "Open workspace" })); });
    } finally {
      if (picker.isConnected) fireEvent.click(within(picker).getByRole("button", { name: "Cancel" }));
    }
    expect(openWorkspace).toHaveBeenCalledExactlyOnceWith(project.path);
    expect(picker).not.toBeInTheDocument();
    const list = within(sidebar().getByRole("list", { name: `Chats in ${project.name}` }));
    expect(list.getAllByRole("listitem")).toHaveLength(5);
    expect(list.queryByRole("button", { name: "Sample chat 1" })).not.toBeInTheDocument();
    expect(list.getByRole("button", { name: "Sample chat 7" })).toHaveAttribute("aria-current", "true");
    fireEvent.click(list.getByRole("button", { name: "Show more" }));
    expect(list.getAllByRole("listitem")).toHaveLength(7);
    await act(async () => { fireEvent.click(list.getByRole("button", { name: "Sample chat 1" })); });
    fireEvent.click(list.getByRole("button", { name: "Show less" }));
    const activeChat = () => list.getByRole("button", { name: "Sample chat 1" });
    const row = () => within(activeChat().closest<HTMLElement>("[role=listitem]")!);
    expect(list.getAllByRole("listitem")).toHaveLength(5);
    expect(activeChat()).toHaveAttribute("aria-current", "true");
    fireEvent.click(row().getByRole("button", { name: "Pin chat" }));
    expect(within(list.getAllByRole("listitem")[0]).getByRole("button", { name: "Sample chat 1" })).toBe(activeChat());
    expect(row().getByRole("button", { name: "Unpin chat" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(row().getByRole("button", { name: "Unpin chat" }));
    expect(row().getByRole("button", { name: "Pin chat" })).toHaveAttribute("aria-pressed", "false");
    await act(async () => { fireEvent.click(row().getByRole("button", { name: "Archive chat" })); });
    expect(list.queryByRole("button", { name: "Sample chat 1" })).not.toBeInTheDocument();
    expect(store.getState().activeSessionId).not.toBe("chat-1");
    fireEvent.click(sidebar().getByTitle("Archived chats"));
    await act(async () => { fireEvent.click(sidebar().getByTitle("Restore chat")); });
    expect(activeChat()).toHaveAttribute("aria-current", "true");
    expect(sidebar().getByText("No archived chats.")).toBeVisible();
    await act(async () => { fireEvent.click(sidebar().getByRole("button", { name: secondProject.name })); });
    expect(sidebar().getByRole("button", { name: "Other chat" })).toHaveAttribute("aria-current", "true");
    expect(sidebar().getByRole("textbox", { name: "Workspace path" })).toHaveValue(secondProject.path);
    expect(list.queryByRole("button", { name: "Sample chat 1" })).not.toBeInTheDocument();
  });

  it("clamps sidebar drag and keyboard resizing and removes drag listeners on blur and unmount", async () => {
    const { container, unmount } = await mountStudio();
    const resizer = screen.getByRole("button", { name: "Resize sidebar" });
    const width = () => container.querySelector<HTMLElement>(".shell-layout")!.style.getPropertyValue("--sidebar-width");
    // JSDOM needs explicit coordinates on pointer events, but React consumes their native buttons and coordinates.
    const pointer = (target: Window | HTMLElement, type: string, clientX: number, button = 0) =>
      fireEvent(target, new MouseEvent(type, { clientX, button, bubbles: true, cancelable: true }));
    expect(width()).toBe("320px");
    pointer(resizer, "pointerdown", 320, 2);
    expect(document.body).not.toHaveClass("resizing-sidebar");
    pointer(resizer, "pointerdown", 320);
    expect(document.body).toHaveClass("resizing-sidebar");
    pointer(window, "pointermove", 700);
    expect(width()).toBe("520px");
    fireEvent.blur(window);
    expect(document.body).not.toHaveClass("resizing-sidebar");
    pointer(window, "pointermove", 100);
    expect(width()).toBe("520px");
    fireEvent.keyDown(resizer, { key: "ArrowLeft" });
    expect(width()).toBe("504px");
    pointer(resizer, "pointerdown", 504);
    pointer(window, "pointermove", 100);
    expect(width()).toBe("248px");
    unmount();
    expect(document.body).not.toHaveClass("resizing-sidebar");
  });

  it("exercises toolbar commands, their disabled reasons, and the workspace utility buttons", async () => {
    const controlRun = vi.fn(async (_id: string, _action: string) => ({ run_id: scope.run_id, run_status: "paused" as const }));
    const rollbackCheckpoint = vi.fn();
    const { store } = await mountStudio({ controlRun, rollbackCheckpoint }, false);
    const button = (name: string) => toolbar().getByRole("button", { name });
    for (const name of ["Plan", "Tasks", "Changes", "Live activity", "Run trace", "Pause", "Restore checkpoint", "Project memory"]) {
      expect(button(name)).toBeDisabled();
      expect(button(name)).toHaveAttribute("title", "Select a workspace first.");
    }
    expect(button("Settings")).toBeEnabled();
    expect(button("Doctor")).toBeEnabled();
    expect(button("File Explorer")).toBeDisabled();
    fireEvent.click(button("Toggle terminal"));
    const terminal = within(screen.getByRole("region", { name: "Terminal" }));
    expect(terminal.getByRole("button", { name: "Run classified command" })).toBeDisabled();
    fireEvent.click(button("Toggle terminal"));
    expect(screen.queryByRole("region", { name: "Terminal" })).not.toBeInTheDocument();

    await act(async () => { await store.selectWorkspace(project.workspace_id); });
    const sidebarToggle = screen.getByRole("button", { name: "Toggle sidebar" });
    fireEvent.click(sidebarToggle);
    expect(sidebarToggle).toHaveAttribute("aria-expanded", "false");
    vi.useFakeTimers();
    fireEvent.click(button(project.name));
    expect(sidebarToggle).toHaveAttribute("aria-expanded", "true");
    act(() => { vi.advanceTimersToNextFrame(); });
    expect(sidebar().getByRole("textbox", { name: "Workspace path" })).toHaveFocus();
    vi.useRealTimers();
    expect(button("Pause")).toHaveAttribute("title", "No active run.");
    expect(button("Live activity")).toHaveAttribute("title", "No active run.");
    expect(button("Restore checkpoint")).toHaveAttribute("title", "No checkpoint is available.");
    for (const [command, label] of [["Plan", "Plan & Todo"], ["Tasks", "Plan & Todo"], ["Run trace", "Advanced Trace"]]) {
      fireEvent.click(button(command));
      expect(screen.getByRole("tabpanel", { name: label })).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "Close run activity" }));
    }
    fireEvent.click(button("Toggle details panel"));
    expect(button("Toggle details panel")).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(button("Toggle details panel"));
    expect(screen.queryByRole("complementary", { name: "Run activity" })).not.toBeInTheDocument();
    fireEvent.click(button("Changes"));
    expect(screen.getByRole("tabpanel", { name: "Changes" })).toHaveTextContent("No file changes recorded yet.");
    fireEvent.click(screen.getByRole("button", { name: "Close drawer" }));
    await act(async () => { fireEvent.click(button("File Explorer")); });
    expect(screen.getByRole("complementary", { name: "File explorer" })).toBeVisible();
    fireEvent.click(button("File Explorer"));
    expect(screen.queryByRole("complementary", { name: "File explorer" })).not.toBeInTheDocument();
    for (const [command, tab] of [["Project memory", "Project Memory"], ["Doctor", "Diagnostics"], ["Settings", "Models & Access"]]) {
      await act(async () => { fireEvent.click(button(command)); });
      expect(within(settingsDialog()).getByRole("tab", { name: tab })).toHaveAttribute("aria-selected", "true");
      fireEvent.click(within(settingsDialog()).getByRole("button", { name: "Close settings" }));
    }

    hydrate(store, { run_status: "running", checkpoints: [checkpoint] });
    fireEvent.click(button("Live activity"));
    expect(screen.getByRole("tabpanel", { name: "Live" })).toBeVisible();
    fireEvent.click(button("Pause"));
    await waitFor(() => expect(button("Pause")).toBeDisabled());
    expect(button("Pause")).toHaveAttribute("title", "Only a running run can be paused.");
    expect(controlRun).toHaveBeenCalledExactlyOnceWith(scope.session_id, "pause");
    fireEvent.click(button("Restore checkpoint"));
    const confirm = screen.getByRole("dialog", { name: "Restore checkpoint" });
    expect(confirm).toHaveTextContent("Before edit");
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(confirm).not.toBeInTheDocument();
    expect(rollbackCheckpoint).not.toHaveBeenCalled();
  });

  it("raises the mascot over a drawer and keeps it hidden across settings reopen until opted back in", async () => {
    const { container } = await mountStudio();
    const mascot = () => container.querySelector(".hivo-mascot");
    expect(mascot()).toHaveAttribute("aria-hidden", "true");
    expect(mascot()).not.toHaveClass("raised");
    fireEvent.click(toolbar().getByRole("button", { name: "Toggle terminal" }));
    expect(mascot()).toHaveClass("raised");
    fireEvent.click(toolbar().getByRole("button", { name: "Toggle terminal" }));
    expect(mascot()).not.toHaveClass("raised");

    const open = async () => { await act(async () => { fireEvent.click(toolbar().getByRole("button", { name: "Settings" })); }); };
    const preference = () => within(settingsDialog()).getByRole("checkbox", { name: "Show Hivo pet" });
    await open();
    expect(preference()).toBeChecked();
    fireEvent.click(preference());
    expect(mascot()).not.toBeInTheDocument();
    fireEvent.click(within(settingsDialog()).getByRole("button", { name: "Close settings" }));
    await open();
    expect(preference()).not.toBeChecked();
    fireEvent.click(preference());
    expect(mascot()?.querySelector("img")).toHaveAttribute("src", "/hivo-icon.png");
  });
});

describe("OrchCode message Markdown", () => {
  it("renders real headings around an empty heading and distinguishes C++ and longer fences from prose", () => {
    const text = ["# Overview", "###   ", "Text after empty heading", "### Details", "```c++", "int main() { return 0; }", "```",
      "````markdown", "```ts", "const fenced = true;", "```", "````", "Outside the fence"].join("\n");
    const { container } = render(<MessageMarkdown text={text} workspacePath={project.path} onOpenFileReference={vi.fn()} />);
    expect(screen.getAllByRole("heading")).toEqual([
      screen.getByRole("heading", { level: 3, name: "Overview" }), screen.getByRole("heading", { level: 4, name: "Details" }),
    ]);
    expect(screen.getByText(/Text after empty heading/)).toBeVisible();
    expect(screen.getByText("Outside the fence").tagName).toBe("P");
    expect(screen.getByText("c++")).toBeVisible();
    expect(screen.getByText("markdown")).toBeVisible();
    expect([...container.querySelectorAll("pre > code")].map((node) => node.textContent)).toEqual([
      "int main() { return 0; }", "```ts\nconst fenced = true;\n```",
    ]);
  });

  it("pads and trims uneven table rows, preserves escaped pipes, and opens only safe scoped file links", () => {
    const onOpenFile = vi.fn();
    const text = ["| Key | Value |", "| --- | :---: |", String.raw`| x\|y |`, "| a | b | discarded |", "",
      "Open `src/main.ts:7-9` but not [outside](../private.ts) or [unsafe](javascript:void%200)."].join("\n");
    render(<MessageMarkdown text={text} workspacePath={project.path} onOpenFileReference={onOpenFile} />);
    const rows = within(screen.getByRole("table")).getAllByRole("row");
    expect(within(rows[0]).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Key", "Value"]);
    expect(within(rows[1]).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["x|y", ""]);
    expect(within(rows[2]).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["a", "b"]);
    for (const label of ["outside", "unsafe"]) {
      expect(screen.queryByRole("link", { name: label })).not.toBeInTheDocument();
      fireEvent.click(screen.getByText(label));
    }
    expect(onOpenFile).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("link", { name: "src/main.ts:7-9" }));
    expect(onOpenFile).toHaveBeenCalledExactlyOnceWith({ path: "src/main.ts", line: 7, lineEnd: 9 });
  });

  it("copies the exact source text even when the clipboard is temporarily denied", async () => {
    const write = vi.fn<(text: string) => Promise<void>>().mockRejectedValueOnce(new Error("Clipboard denied")).mockResolvedValue(undefined);
    installClipboard(write);
    const text = "**Title**\n\n  indented code\n";
    render(<CopyMessageButton text={text} />);
    const copy = screen.getByRole("button", { name: "Copy message" });
    await act(async () => { fireEvent.click(copy); });
    expect(copy).toBeEnabled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await act(async () => { fireEvent.click(copy); });
    expect(write.mock.calls).toEqual([[text], [text]]);
  });
});

function swarmNode(id: string, overrides: Partial<AgentRuntimeSwarmNode> = {}): AgentRuntimeSwarmNode {
  return {
    id, name: id, kind: "worker", role: "Worker", status: "completed", objective: `Objective for ${id}`,
    ownedPaths: [], targetFiles: [], changedFiles: [], artifactRefs: [], workItemRefs: [], evidenceRefs: [], riskRefs: [],
    updatedAt: date, ...overrides,
  };
}

function swarmOf(nodes: AgentRuntimeSwarmNode[], overrides: Partial<AgentRuntimeSwarmState> = {}): AgentRuntimeSwarmState {
  const statusCounts = { idle: 0, queued: 0, running: 0, completed: 0, blocked: 0, failed: 0 };
  for (const node of nodes) statusCounts[node.status] += 1;
  return {
    schemaVersion: 1, source: "orchestration", rootId: "root", sessionId: scope.session_id, generatedAt: date,
    maxSupportedLogicalAgents: 1_000, effectiveTotalLogicalAgents: nodes.length, activeAgentCount: statusCounts.running,
    statusCounts, nodes, messages: [], ...overrides,
  };
}

const root = swarmNode("root", { name: "Coordinator", kind: "root", role: "Orchestrator", status: "completed" });
const worker = swarmNode("worker", { name: "Scoped worker", parentId: root.id, targetFiles: [diff.path], depth: 1 });
const preview = { type: "file", target: "index.html", description: "Static page was prepared" } as const;
const commandRequest = {
  id: "command-1", sessionId: scope.session_id, command: "git status", cwd: project.path, risk: "safe",
  reason: "Check the working tree before changing it.", status: "requested", createdAt: date,
} as const;
const commandFailure = {
  id: "execution-2", sessionId: scope.session_id, autoRun: false, command: "git diff --stat", cwd: project.path,
  risk: "safe", status: "failed", exitCode: 2, stdout: "", stderr: "", createdAt: date,
  diagnosis: { category: "not_git_repository", severity: "warning", summary: "Git metadata is unavailable.", nextStep: "Select a Git workspace." },
} as const;

function agentView(id: string, name: string, overrides: Partial<AgentSidePanelAgentView> = {}): AgentSidePanelAgentView {
  return {
    id, name, role: "Reviewer", color: "#345678", status: "running", currentAction: `Reviewing ${id}`,
    diffLabel: "No changes yet", changedFiles: [], commandsRun: [], recentActions: [], workJournal: [],
    objective: `Objective for ${name}`, tasks: [], targetFiles: [], traceEntries: [], ...overrides,
  };
}

describe("individual run, decision and activity cards", () => {
  it("SessionTruthStrip reports provider failure independently of the connection and does not invent telemetry", () => {
    const { container } = render(<SessionTruthStrip session={session({ status: "failed_provider" })} connectionState="connected" sseState="error" />);
    expect(screen.getByText("Provider failed")).toBeVisible();
    expect(screen.getByText("Runtime connected")).toBeVisible();
    expect(screen.getByText("SSE error")).toBeVisible();
    expect(screen.getByText("Last event never")).toBeVisible();
    expect(screen.getByText("Certification uncertified")).toBeVisible();
    expect(container.querySelector(".thread-status-row")).toHaveClass("failed");
    expect(screen.queryByText(/Session completed/)).not.toBeInTheDocument();
  });

  it("CurrentStepCard exposes a blocked step and changes the details affordance without calling it early", () => {
    const onOpenActivity = vi.fn();
    const view = (canReconnect: boolean) => <CurrentStepCard session={session({ status: "blocked" })}
      currentStep={step} onOpenActivity={onOpenActivity} canReconnect={canReconnect} />;
    const { rerender } = render(view(false));
    expect(screen.getByText(step.title)).toBeVisible();
    expect(screen.getByText(step.summary)).toBeVisible();
    expect(screen.getByText("No verification record yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Open details" })).not.toBeInTheDocument();
    rerender(view(true));
    expect(onOpenActivity).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Open details" }));
    expect(onOpenActivity).toHaveBeenCalledOnce();
  });

  it("PrimaryActionCard prioritizes approval over preview and stays empty with no action", () => {
    const onOpenApprovals = vi.fn(), onOpenPreview = vi.fn(), onOpenActivity = vi.fn();
    const view = (current: AgentRuntimeSession, approvalProps: DecisionCardsProps = { clarifications: [] }) =>
      <PrimaryActionCard session={current} approvalProps={approvalProps} showInlineApprovals={false}
        onOpenApprovals={onOpenApprovals} onOpenPreview={onOpenPreview} onOpenActivity={onOpenActivity} />;
    const { container, rerender } = render(view(session()));
    expect(container).toBeEmptyDOMElement();
    const ready = session({ nextAction: { kind: "preview_ready", message: "Review the static page", preview } });
    rerender(view(ready));
    fireEvent.click(screen.getByRole("button", { name: "Open preview" }));
    fireEvent.click(screen.getByRole("button", { name: "Details" }));
    expect(onOpenPreview).toHaveBeenCalledOnce();
    expect(onOpenActivity).toHaveBeenCalledOnce();
    rerender(view(ready, { clarifications: [], approvals: [approval] }));
    expect(screen.queryByRole("button", { name: "Open preview" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Review pending requests" }));
    expect(onOpenApprovals).toHaveBeenCalledOnce();
  });

  it.each([undefined, null])("ApprovalCard accepts a wire record whose target_files is %s and excludes resolved cards", async (targetFiles) => {
    const { target_files: _files, ...rest } = approval;
    // Older runtimes omit this field or report null rather than the protocol's declared array.
    const sparse = (targetFiles === undefined ? rest : { ...rest, target_files: targetFiles }) as unknown as ApprovalRequestRecord;
    const onApprove = vi.fn(async () => true);
    render(<DecisionCards approvals={[sparse, { ...approval, approval_id: "old", status: "approved" }]}
      clarifications={[]} onApprove={onApprove} />);
    const card = within(screen.getByRole("article", { name: "Plan approval" }));
    expect(card.queryByRole("list", { name: "Target files" })).not.toBeInTheDocument();
    expect(card.getAllByText("None listed")).toHaveLength(2);
    expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(card.getByRole("button", { name: "Reject" })).toBeDisabled();
    fireEvent.click(card.getByRole("button", { name: "Approve" }));
    expect(await card.findByRole("status")).toHaveTextContent("Decision submitted");
    expect(onApprove).toHaveBeenCalledExactlyOnceWith(sparse);
    expect(card.getByRole("button", { name: "Approve" })).toBeDisabled();
  });

  it("ClarificationCard rejects blank answers and duplicate question IDs, then submits the exact valid answers", async () => {
    const onClarify = vi.fn(async () => true);
    render(<DecisionCards onClarify={onClarify} clarifications={[
      { clarification_id: "good", questions: [{ question_id: "theme", prompt: "Choose a theme", options: [{ label: "Dark", value: "dark-mode" }] }, "Name this palette"] },
      { clarification_id: "duplicate", questions: [
        { question_id: "same", prompt: "First prompt", options: [] }, { question_id: "same", prompt: "Second prompt", options: [] },
      ] },
      { clarification_id: "old", status: "resolved", question: "Obsolete question" },
    ]} />);
    const [valid, invalid] = screen.getAllByTestId("clarification-card");
    const form = within(valid);
    const answer = form.getByRole("textbox", { name: "Your answer" });
    const send = form.getByRole("button", { name: "Send answers" });
    expect(send).toBeDisabled();
    fireEvent.click(form.getByRole("radio", { name: "Dark" }));
    fireEvent.change(answer, { target: { value: "   " } });
    expect(send).toBeDisabled();
    fireEvent.submit(valid);
    fireEvent.submit(invalid);
    expect(onClarify).not.toHaveBeenCalled();
    expect(within(invalid).getByRole("alert")).toHaveTextContent("one to three distinct questions");
    expect(screen.queryByText("Obsolete question")).not.toBeInTheDocument();
    fireEvent.change(answer, { target: { value: "  Blue dusk  " } });
    fireEvent.click(send);
    expect(await form.findByRole("status")).toHaveTextContent("Answers sent");
    expect(onClarify).toHaveBeenCalledExactlyOnceWith("good", { theme: "dark-mode", "2": "Blue dusk" });
    expect(answer).toBeDisabled();
  });

  it("ReasoningTimelineView expands and collapses a rich row but leaves a detail-free row inert", () => {
    const onOpenActivity = vi.fn();
    const current = session({
      status: "completed", swarmState: swarmOf([root, worker]),
      progressEvents: [{ id: "logged", sessionId: scope.session_id, taskTitle: "Logged the phase", stage: "planning",
        summary: "Logged.", status: "completed", targetFiles: [], createdAt: date }],
    });
    render(<ReasoningTimelineView session={current} mode="inline" onOpenActivity={onOpenActivity} />);
    const timeline = within(screen.getByRole("region", { name: "Reasoning" }));
    expect(timeline.getByRole("button", { name: /Logged the phase/ })).toBeDisabled();
    const parent = timeline.getByRole("button", { name: /^Reasoning/ });
    expect(parent).toHaveAttribute("aria-expanded", "false");
    expect(timeline.queryByRole("button", { name: /Scoped worker/ })).not.toBeInTheDocument();
    fireEvent.click(parent);
    expect(parent).toHaveAttribute("aria-expanded", "true");
    expect(timeline.getByRole("button", { name: /Scoped worker/ })).toBeVisible();
    expect(timeline.getByText(diff.path)).toBeVisible();
    fireEvent.click(parent);
    expect(timeline.queryByRole("button", { name: /Scoped worker/ })).not.toBeInTheDocument();
    fireEvent.click(timeline.getByRole("button", { name: "Details" }));
    expect(onOpenActivity).toHaveBeenCalledOnce();
  });

  it("RecursiveThoughtChain exposes a child and parent prompt on expansion and disappears without steps", () => {
    const onOpenActivity = vi.fn();
    const nodes = [{ ...root, taskPrompt: "Keep the change inside the file fence" }, worker];
    const { container, rerender } = render(<RecursiveThoughtChain session={session({ swarmState: swarmOf(nodes) })} onOpenActivity={onOpenActivity} />);
    const chain = within(screen.getByRole("region", { name: "Recursive thought and action chain" }));
    const parent = chain.getByRole("button", { name: /Coordinator/ });
    expect(chain.queryByRole("button", { name: /Scoped worker/ })).not.toBeInTheDocument();
    expect(chain.queryByText(nodes[0].taskPrompt!)).not.toBeInTheDocument();
    fireEvent.click(parent);
    expect(chain.getByRole("button", { name: /Scoped worker/ })).toBeVisible();
    expect(chain.getByText(nodes[0].taskPrompt!)).toBeVisible();
    expect(chain.getByText("Chain settled.")).toBeVisible();
    fireEvent.click(parent);
    expect(chain.queryByText(nodes[0].taskPrompt!)).not.toBeInTheDocument();
    rerender(<RecursiveThoughtChain session={session()} onOpenActivity={onOpenActivity} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("InlineAgentOverview caps the visible roster and opens details for the remaining agents", () => {
    const open = vi.fn();
    const agents = Array.from({ length: 5 }, (_, i) => agentView(`agent-${i}`, `Reviewer ${i}`));
    render(<InlineAgentOverview agents={agents} onOpenActivity={open} />);
    expect(screen.getByText("Reviewer 3")).toBeVisible();
    expect(screen.queryByText("Reviewer 4")).not.toBeInTheDocument();
    expect(screen.getByText("+1 more")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Open side panel" }));
    expect(open).toHaveBeenCalledOnce();
  });

  it("InlineActivityFeed hides an empty list and keeps durable steps in supplied order", () => {
    const { container, rerender } = render(<InlineActivityFeed items={[]} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<InlineActivityFeed items={[{ id: "inspect", title: "Inspected", summary: "Found a change", status: "completed" }, step]} />);
    const titles = [...container.querySelectorAll("strong")].map((node) => node.textContent);
    expect(titles).toEqual(["Inspected", step.title]);
    expect(screen.getByText(step.summary).closest(".inline-activity-row")).toHaveClass("blocked");
  });

  it("CompactCommandCallout replaces the pending request with the latest failure and recovery hint", () => {
    const open = vi.fn();
    const view = (current: AgentRuntimeSession) => <CompactCommandCallout session={current} onOpenActivity={open} />;
    const { container, rerender } = render(view(session()));
    expect(container).toBeEmptyDOMElement();
    rerender(view(session({ commandRequests: [commandRequest] })));
    expect(screen.getByText(commandRequest.reason)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Show command details" }));
    expect(open).toHaveBeenCalledOnce();
    const earlier = { ...commandFailure, status: "completed" as const, id: "earlier", command: "git branch" };
    rerender(view(session({ commandRequests: [commandRequest], commandExecutions: [earlier, commandFailure] })));
    expect(screen.getByText(/failed \| exit 2/i)).toBeVisible();
    expect(screen.getByText(commandFailure.diagnosis.nextStep)).toBeVisible();
    expect(screen.queryByText(earlier.command)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show command details" })).not.toBeInTheDocument();
  });

  it("CompactOutcomeCallout renders failed_provider without implying completion and drops duplicate final summaries", () => {
    const state = { activeSessionId: scope.session_id, workspace: project, runId: scope.run_id };
    const open = vi.fn();
    const view = (current: AgentRuntimeSession) => <CompactOutcomeCallout session={current} onOpenPreview={open} onOpenFileReference={vi.fn()} />;
    const failed = projectStudioStateToOrchCodeSession({ ...state, runStatus: "failed_provider" })!;
    const { container, rerender } = render(view(failed));
    expect(screen.getByText("Needs review")).toBeVisible();
    expect(screen.getByText("provider failed")).toBeVisible();
    expect(screen.getByText("The model provider failed during the run.")).toBeVisible();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
    const finished = projectStudioStateToOrchCodeSession({ ...state, runStatus: "completed", messages: [message("Completed")] })!;
    rerender(view(finished));
    expect(container).toBeEmptyDOMElement();
    expect(open).not.toHaveBeenCalled();
  });

  it("ProjectKnowledgeTreePanel reports ownership and orphaned files without inventing a selected route", () => {
    const { container, rerender } = render(<ProjectKnowledgeTreePanel session={session()} />);
    expect(container).toBeEmptyDOMElement();
    const freshness = { status: "stale" as const, checkedAt: date, staleReasons: ["Source changed"], changedFiles: [diff.path], newFiles: [], deletedFiles: [] };
    const tree: ProjectKnowledgeTree = {
      id: "tree", workspaceRoot: project.path, rootNodeId: "root", createdAt: date, updatedAt: date, memoryFreshness: freshness,
      nodes: [{ nodeId: "root", scope: "Project root", summary: "Tracks module ownership", filesOwned: [diff.path], parent: null,
        children: ["pending-child"], importantSymbols: [], dependencies: [], risks: [], freshness, whoUnderstandsThisArea: [],
        completeness: { status: "incomplete", missingFields: ["children"] } }],
      fileOwnership: [{ path: diff.path, primaryOwnerNodeId: "root", reviewerNodeIds: [], dependencyNodeIds: [] }], ownershipMap: {},
      orphanedFiles: [{ path: "scripts/loose.ts", reason: "Unassigned" }], rootRoutingGuarantees: [], routeDetails: [], evidenceSources: [],
      completeness: { status: "incomplete", incompleteNodeIds: ["root"], missingNodeFields: [] },
    };
    rerender(<ProjectKnowledgeTreePanel session={session({ projectKnowledgeTree: tree })} />);
    expect(screen.getByText("Root children: pending-child")).toBeVisible();
    expect(screen.getByText("Tree readiness: incomplete")).toBeVisible();
    expect(screen.getByText("Orphaned files: scripts/loose.ts")).toBeVisible();
    expect(screen.getByText(diff.path)).toBeVisible();
    expect(screen.getByText("No edit route selected yet.")).toBeVisible();
    expect(screen.queryByText(/^Selected node:/)).not.toBeInTheDocument();
  });

  it("RunResultCard presents recorded command failure and only opens a prepared preview on demand", () => {
    const open = vi.fn();
    const { container, rerender } = render(<RunResultCard session={session()} onOpenPreview={open} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<RunResultCard session={session({ commandExecutions: [commandFailure], previewRecommendation: preview })} onOpenPreview={open} />);
    expect(screen.getByText("Exit code: 2")).toBeVisible();
    expect(screen.getByText(/Diagnosis: Git metadata is unavailable/)).toBeVisible();
    expect(screen.getByText(/Preview target: index.html/)).toBeVisible();
    expect(open).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Open preview" }));
    expect(open).toHaveBeenCalledOnce();
  });

  it("CodeChangesCard hides an empty diff and sends review and file-list clicks to different handlers", () => {
    const onOpenActivity = vi.fn(), onOpenDiff = vi.fn();
    const props = { session: session(), onOpenActivity, onOpenDiff };
    const { container, rerender } = render(<CodeChangesCard {...props} patchStats={[]} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<CodeChangesCard {...props} patchStats={[{ path: diff.path, added: 0, removed: 3, changeType: "modify" }]} />);
    expect(screen.getByText(diff.path)).toBeVisible();
    expect(screen.getByText("+0 -3")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(onOpenDiff).toHaveBeenCalledOnce();
    expect(onOpenActivity).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Open file list" }));
    expect(onOpenActivity).toHaveBeenCalledOnce();
  });

  it("ActionCard keeps provider-supplied descriptions literal and renders only the current action", () => {
    const verify = vi.fn();
    const literal = "Inspect the <strong>reported evidence</strong> before proceeding.";
    const { container, rerender } = render(<ActionCard title="Check evidence" message={literal} actions={null} />);
    expect(screen.getByText(literal)).toBeVisible();
    expect(container.querySelector(".thread-entry-body strong")).toBeNull();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    rerender(<ActionCard title="Evidence ready" message="A report was received."
      actions={<button type="button" onClick={verify}>View report</button>} />);
    expect(screen.queryByText(literal)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "View report" }));
    expect(verify).toHaveBeenCalledOnce();
  });

  it("TokenUsageView treats zero as reported and excludes malformed provider counts", () => {
    const { rerender } = render(<TokenUsageView usage={{ total_tokens: "11", reasoning_tokens: -1, output_tokens: 2.5 }} />);
    expect(screen.getByText("No token counts have been reported.")).toBeVisible();
    rerender(<TokenUsageView usage={{ prompt_tokens: -2, input_tokens: 2, output_tokens: 0, reasoning_tokens: 0.1, cached_tokens: null }} />);
    const data = screen.getByTestId("activity-token-usage");
    expect([...data.querySelectorAll("dt, dd")].map((entry) => entry.textContent)).toEqual(["Input", "2", "Output", "0"]);
  });

  it("LiveActivity keeps current-run agents and validated calls, rejecting foreign and unvalidated records", () => {
    render(<LiveActivity tab="live" onTabChange={vi.fn()} runId={scope.run_id} runStatus="running"
      events={[traceEvent(1, "step.rationale", { phase: "Inspecting", rationale: "Check module boundaries" })]}
      agents={[{ agent_id: "current", name: "Live reviewer", state: "active", run_id: scope.run_id },
        { agent_id: "queued", state: "queued" }, { agent_id: "stale", name: "Old worker", state: "active", run_id: "old" }]}
      toolExecutions={[{ toolName: "Read source", outcome: "Read only", files: [diff.path], run_id: scope.run_id },
        { toolName: "Unvalidated tool", outcome: "Unknown", validated: false }]}
      verificationStatus="verification_unavailable" tokenUsage={{ total_tokens: 5 }} />);
    expect(screen.getByTestId("activity-phase")).toHaveTextContent("Inspecting");
    expect(screen.getByTestId("activity-step-rationale")).toHaveTextContent("Check module boundaries");
    expect(screen.getByTestId("active-agents-count")).toHaveTextContent(/^1$/);
    expect(screen.getByTestId("queued-agents-count")).toHaveTextContent(/^1$/);
    expect(screen.queryByText("Old worker")).not.toBeInTheDocument();
    expect(screen.getByTestId("live-tool-call")).toHaveTextContent("Read source");
    expect(screen.queryByText("Unvalidated tool")).not.toBeInTheDocument();
    expect(screen.getByTestId("activity-verification-summary")).toHaveTextContent("Unavailable");
    expect(screen.getByTestId("activity-token-usage")).toHaveTextContent("Total5");
  });
});

const initialTask: PlanTaskItem = {
  task_id: "task-1", title: "Update entry point", description: "Inspect the current entry point",
  target_files: [diff.path], depends_on: [], acceptance_criteria: ["Preserve existing behavior"],
  status: "pending", verification_status: "not_run", verification_detail: null,
};
const plan: PlanSnapshot = {
  plan_id: "plan-1", revision: 1, plan_hash: "plan-hash", workspace_state_hash: "workspace-hash",
  approved: false, goal: "Review application entry points", tasks: [initialTask],
};

describe("activity, file and agent overlays", () => {
  it("RunActivityPanel traverses every tab, rejects an out-of-workspace plan edit and redacts the current trace", async () => {
    const resolveApproval = vi.fn(async () => approval);
    const { store } = await mountStudio({ resolveApproval });
    const apiValue = "fixture-value-to-hide";
    const bearerValue = "fixture-bearer-to-hide";
    hydrate(store, {
      run_status: "waiting_approval", plan, approvals: [approval],
      trace_events: [traceEvent(2, "step.rationale", {
        rationale: "Inspect the current module", request: { api_key: apiValue, note: `Bearer ${bearerValue}`, path: diff.path },
      }), traceEvent(1, "step.rationale", { rationale: "Foreign run event" }, "old-run")],
    });
    fireEvent.click(toolbar().getByRole("button", { name: "Toggle details panel" }));
    const activity = within(screen.getByRole("complementary", { name: "Run activity" }));
    const tab = (name: string) => activity.getByRole("tab", { name });
    const pane = (name: string) => within(activity.getByRole("tabpanel", { name }));
    expect(tab("Live")).toHaveAttribute("aria-selected", "true");
    expect(pane("Live").getByTestId("activity-step-rationale")).toHaveTextContent("Inspect the current module");

    fireEvent.keyDown(tab("Live"), { key: "ArrowRight" });
    expect(tab("Plan & Todo")).toHaveFocus();
    const todo = pane("Plan & Todo");
    expect(todo.getByTestId("plan-revision")).toHaveTextContent("Revision 1");
    fireEvent.click(todo.getByText("Suggest / Edit Plan"));
    const description = todo.getByRole("textbox", { name: "Task description" });
    const paths = todo.getByRole("textbox", { name: "Target files (one path per line)" });
    const submit = todo.getByRole("button", { name: "Submit plan edit" });
    expect(submit).toBeDisabled();
    fireEvent.change(description, { target: { value: "Revise entry point assertions" } });
    fireEvent.change(paths, { target: { value: "../outside.ts" } });
    fireEvent.click(submit);
    expect(await todo.findByRole("alert")).toHaveTextContent("The edit could not be submitted");
    expect(todo.getByTestId("plan-revision")).toHaveTextContent("Revision 1");
    expect(resolveApproval).not.toHaveBeenCalled();
    fireEvent.change(paths, { target: { value: "src/main.ts\n\nsrc/index.ts" } });
    fireEvent.click(submit);
    await waitFor(() => expect(todo.getByTestId("plan-revision")).toHaveTextContent("Revision 2"));
    expect(todo.getByTestId("plan-task-task-1")).toHaveTextContent("Revise entry point assertions");
    expect(store.getState().plan?.tasks[0]).toEqual(initialTask);
    expect(resolveApproval).not.toHaveBeenCalled();

    fireEvent.click(tab("Approvals"));
    const pending = within(pane("Approvals").getByRole("article", { name: "Plan approval" }));
    fireEvent.click(pending.getByRole("button", { name: "Approve" }));
    expect(await pending.findByRole("status")).toHaveTextContent("Decision submitted");
    expect(resolveApproval).toHaveBeenCalledExactlyOnceWith(scope.session_id, approval.approval_id, {
      decision: "approve", plan_hash: plan.plan_hash, workspace_state_hash: plan.workspace_state_hash,
      updated_plan: { tasks: [{ ...initialTask, description: "Revise entry point assertions", target_files: ["src/main.ts", "src/index.ts"] }] },
    });

    fireEvent.keyDown(tab("Approvals"), { key: "End" });
    expect(tab("Advanced Trace")).toHaveFocus();
    const trace = pane("Advanced Trace");
    const record = trace.getByTestId("trace-event");
    fireEvent.click(within(record).getByText("step.rationale"));
    expect(record.querySelector("pre")).toBeVisible();
    expect(record).toHaveTextContent("Inspect the current module");
    expect(record).toHaveTextContent(diff.path);
    expect(record).toHaveTextContent("[REDACTED]");
    expect(record).not.toHaveTextContent(apiValue);
    expect(record).not.toHaveTextContent(bearerValue);
    expect(trace.queryByText(/Foreign run event/)).not.toBeInTheDocument();
    fireEvent.keyDown(trace.getByRole("heading", { name: "Run trace" }), { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "Run activity" })).not.toBeInTheDocument();
  });

  it("FileExplorerPanel expands folders, filters workspace paths and returns focus on Escape from the filter", async () => {
    const listWorkspaceFiles = vi.fn(async (_id: string, dir = ""): Promise<WorkspaceFilesResult> => ({
      entries: dir === "src" ? [{ name: "main.ts", path: "src/main.ts" }, { name: "note.md", path: "src/note.md" }] : [
        { name: "src", path: "src", is_dir: true }, { name: "README.md", path: "README.md" },
        { name: ".git", path: ".git", is_dir: true }, { name: "outside.txt", path: "../outside.txt" },
      ],
    }));
    await mountStudio({ listWorkspaceFiles });
    const open = toolbar().getByRole("button", { name: "File Explorer" });
    open.focus();
    fireEvent.click(open);
    const explorer = within(screen.getByRole("complementary", { name: "File explorer" }));
    const tree = within(explorer.getByRole("tree", { name: `${project.name} files` }));
    expect(await tree.findByRole("button", { name: "main.ts" })).toBeVisible();
    expect(listWorkspaceFiles.mock.calls).toEqual([[scope.workspace_id, ""], [scope.workspace_id, "src"]]);
    expect(tree.queryByRole("button", { name: ".git" })).not.toBeInTheDocument();
    expect(tree.queryByRole("button", { name: "outside.txt" })).not.toBeInTheDocument();
    const src = tree.getByRole("button", { name: "src" });
    fireEvent.click(src);
    expect(tree.queryByRole("button", { name: "main.ts" })).not.toBeInTheDocument();
    fireEvent.click(src);
    expect(tree.getByRole("button", { name: "main.ts" })).toBeVisible();
    const filter = explorer.getByRole("textbox", { name: "Filter files" });
    fireEvent.change(filter, { target: { value: " NOTE.MD " } });
    expect(tree.getByRole("button", { name: "note.md" })).toBeVisible();
    expect(tree.queryByRole("button", { name: "main.ts" })).not.toBeInTheDocument();
    expect(tree.queryByRole("button", { name: "README.md" })).not.toBeInTheDocument();
    fireEvent.change(filter, { target: { value: "nothing-matches" } });
    expect(tree.getByText("No files match this filter.")).toBeVisible();
    filter.focus();
    fireEvent.keyDown(filter, { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "File explorer" })).not.toBeInTheDocument();
    expect(open).toHaveFocus();
  });

  it("FileReferencePanel highlights existing lines, clamps line zero, and Escape restores focus to the reference", async () => {
    const write = vi.fn(async (_text: string) => undefined);
    installClipboard(write);
    const readWorkspaceFile = vi.fn(async (_id: string, path: string) => ({ path, content: "first line\r\nsecond line\r\nthird line" }));
    const { store } = await mountStudio({ readWorkspaceFile });
    hydrate(store, { run_status: "completed", messages: [message("See [src/main.ts:0] and [src/main.ts:2-999].")] });
    const panel = () => within(screen.getByRole("complementary", { name: "File preview" }));
    const highlighted = async () => {
      const code = await panel().findByRole("region", { name: `${diff.path} preview` });
      return [...code.querySelectorAll(".file-reference-line.highlighted code")].map((line) => line.textContent);
    };
    const zero = screen.getByRole("link", { name: "src/main.ts:0" });
    zero.focus();
    fireEvent.click(zero);
    expect(await highlighted()).toEqual(["first line"]);
    expect(panel().getByText("Line 1")).toBeVisible();
    await act(async () => { fireEvent.click(panel().getByRole("button", { name: "Copy location" })); });
    expect(write).toHaveBeenCalledExactlyOnceWith("src/main.ts:1");
    fireEvent.keyDown(panel().getByRole("button", { name: "Close file preview" }), { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "File preview" })).not.toBeInTheDocument();
    expect(zero).toHaveFocus();

    fireEvent.click(screen.getByRole("link", { name: "src/main.ts:2-999" }));
    expect(await highlighted()).toEqual(["second line", "third line"]);
    expect(readWorkspaceFile.mock.calls).toEqual([[scope.workspace_id, diff.path], [scope.workspace_id, diff.path]]);
  });

  it("LivePreviewDrawer sandboxes the new iframe and ignores a replaced preview's late failure", async () => {
    const obsolete = deferred<string>();
    const url = `${previewOrigin}/preview/new.html`;
    const resolve = vi.fn((_id: string, path: string) => path === "old.html" ? obsolete.promise : Promise.resolve(url));
    const onOpenFiles = vi.fn(), onClose = vi.fn();
    const view = (path: string) => <LivePreviewDrawer workspaceId={scope.workspace_id} path={path} resolvePreviewUrl={resolve}
      onClose={onClose} onOpenFiles={onOpenFiles} />;
    const { rerender } = render(view("old.html"));
    expect(screen.getByRole("status")).toHaveTextContent("Starting preview");
    expect(screen.queryByTitle("Preview of old.html")).not.toBeInTheDocument();
    rerender(view("new.html"));
    const frame = await screen.findByTitle("Preview of new.html");
    expect(frame).toHaveAttribute("src", url);
    expect(frame).toHaveAttribute("sandbox", "");
    expect(frame).toHaveAttribute("referrerpolicy", "no-referrer");
    await act(async () => { obsolete.reject(new Error("Old preview not found")); });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(frame).toBeInTheDocument();
    expect(resolve.mock.calls).toEqual([[scope.workspace_id, "old.html"], [scope.workspace_id, "new.html"]]);
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    fireEvent.click(screen.getByRole("button", { name: "Close files and changes" }));
    expect(onOpenFiles).toHaveBeenCalledOnce();
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("FileAndDiffDrawer clears a rejected preview on file switch, shows binary and missing errors, and renders an actual diff", async () => {
    const paths = ["index.html", "archive.bin", "missing.txt", "notes.txt"];
    const listWorkspaceFiles = async () => ({ entries: paths.map((path) => ({ name: path, path })) });
    const readWorkspaceFile = vi.fn(async (_id: string, path: string) => {
      if (path === "missing.txt") throw new HivoApiError(404, { detail: "The file was removed" }, "Not Found");
      return path === "archive.bin" ? { path, content: null, binary: true } : { path, content: `Contents of ${path}` };
    });
    const getPreviewUrl = vi.fn(async () => ({ url: "https://outside.example/preview" }));
    const { store } = await mountStudio({ listWorkspaceFiles, readWorkspaceFile, getPreviewUrl });
    hydrate(store, { run_status: "completed", diffs: [diff] });
    fireEvent.click(within(screen.getByTestId("composer")).getByRole("button", { name: project.name }));
    const drawer = within(screen.getByRole("complementary", { name: "Files and changes" }));
    expect(drawer.getByRole("tab", { name: "Files" })).toHaveAttribute("aria-selected", "true");
    expect(drawer.getByText("Choose a file to inspect its content.")).toBeVisible();
    fireEvent.click(await drawer.findByRole("button", { name: "index.html" }));
    expect(await drawer.findByText("Contents of index.html")).toBeVisible();
    fireEvent.click(drawer.getByRole("button", { name: "Open Preview" }));
    expect(await drawer.findByRole("alert")).toHaveTextContent("Preview unavailable: The preview URL is not served by the local runtime.");
    expect(drawer.queryByTitle("Preview of index.html")).not.toBeInTheDocument();
    expect(getPreviewUrl).toHaveBeenCalledExactlyOnceWith(scope.workspace_id, "index.html");

    fireEvent.click(drawer.getByRole("button", { name: "archive.bin" }));
    expect(await drawer.findByRole("alert")).toHaveTextContent("Binary file; text preview unavailable.");
    expect(drawer.queryByText(/Preview unavailable:/)).not.toBeInTheDocument();
    fireEvent.click(drawer.getByRole("button", { name: "missing.txt" }));
    expect(await drawer.findByRole("alert")).toHaveTextContent("The file was removed");
    expect(drawer.queryByText(/Binary file/)).not.toBeInTheDocument();
    fireEvent.click(drawer.getByRole("button", { name: "notes.txt" }));
    expect(await drawer.findByText("Contents of notes.txt")).toBeVisible();
    expect(drawer.queryByRole("alert")).not.toBeInTheDocument();
    expect(readWorkspaceFile.mock.calls).toEqual(paths.map((path) => [scope.workspace_id, path]));

    fireEvent.click(drawer.getByRole("tab", { name: "Changes (1)" }));
    const changes = within(drawer.getByRole("tabpanel", { name: "Changes (1)" }));
    const change = changes.getByRole("button", { name: /src\/main.ts modified conflict/ });
    expect(changes.getByRole("note")).toHaveTextContent("Disk content differs");
    expect(changes.queryByLabelText("Unified diff")).not.toBeInTheDocument();
    fireEvent.click(change);
    expect(change).toHaveAttribute("aria-expanded", "true");
    expect(changes.getByLabelText("Unified diff")).toHaveTextContent("removed: -const before = 1;");
    expect(changes.getByLabelText("Unified diff")).toHaveTextContent("added: +const after = 2;");
    expect(changes.getByText("No checkpoint is available.")).toBeVisible();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "Files and changes" })).not.toBeInTheDocument();
  });

  it("AgentIconRow opens AgentPanelOverlay, updates the selected details and returns focus on Escape", () => {
    const first = agentView("first", "Reviewer One");
    const second = agentView("second", "Reviewer Two", {
      assignedPrompt: "Inspect the suspect module",
      traceEntries: [{ id: "trace", title: "Checked ownership bounds", summary: "The change stayed in scope.", status: "completed" }],
    });
    const agents = [first, second];
    const onOpenDiff = vi.fn();
    function Host() {
      const [selected, setSelected] = useState("");
      return <><AgentIconRow agents={agents} selectedAgentId={selected} panelOpen={Boolean(selected)} onSelectAgent={setSelected} />
        {selected && <AgentPanelOverlay agents={agents} backgroundJobs={[]} selectedAgentId={selected} onSelectAgent={setSelected}
          onOpenDiff={onOpenDiff} onClose={() => setSelected("")} />}</>;
    }
    render(<Host />);
    const launch = screen.getByTitle("Reviewer One | Reviewer | Running");
    launch.focus();
    fireEvent.click(launch);
    const panel = within(screen.getByRole("complementary", { name: "Agent panel" }));
    expect(panel.getByText("No commands yet")).toBeVisible();
    expect(panel.queryByText("Checked ownership bounds")).not.toBeInTheDocument();
    fireEvent.click(panel.getByRole("button", { name: "Reviewer Two" }));
    expect(panel.getByText("Checked ownership bounds")).toBeVisible();
    const details = panel.getByText("Show more");
    fireEvent.click(details);
    expect(panel.getByText("Inspect the suspect module")).toBeVisible();
    fireEvent.click(panel.getByRole("button", { name: "Review changes" }));
    expect(onOpenDiff).toHaveBeenCalledOnce();
    fireEvent.keyDown(details, { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "Agent panel" })).not.toBeInTheDocument();
    expect(launch).toHaveFocus();
  });

  it("ProgressHoverRail cancels a pending close on re-entry and hides after the final leave", async () => {
    const { store, container } = await mountStudio();
    hydrate(store, { run_status: "running" });
    vi.useFakeTimers();
    const hotzone = container.querySelector(".progress-rail-hotzone")!;
    const rail = container.querySelector<HTMLElement>("aside.progress-rail")!;
    expect(rail).not.toHaveClass("open");
    fireEvent.mouseEnter(hotzone);
    expect(rail).toHaveClass("open");
    expect(within(rail).getByText("Working now")).toBeVisible();
    expect(within(rail).queryByRole("button", { name: "Open preview" })).not.toBeInTheDocument();
    fireEvent.mouseLeave(hotzone);
    act(() => { vi.advanceTimersByTime(179); });
    expect(rail).toHaveClass("open");
    fireEvent.mouseEnter(rail);
    act(() => { vi.advanceTimersByTime(180); });
    expect(rail).toHaveClass("open");
    fireEvent.click(within(rail).getByRole("button", { name: "Show details" }));
    expect(screen.getByRole("complementary", { name: "Run activity" })).toBeVisible();
    fireEvent.mouseLeave(rail);
    act(() => { vi.advanceTimersByTime(180); });
    expect(rail).not.toHaveClass("open");
  });
});

describe("settings, memory and confirmation dialogs", () => {
  it("StudioSettings validates and normalizes Ollama URLs, and clears the correct saved key through the vault", async () => {
    const raw: ProviderSettings = { cloud_preset: "openai", cloud_planner: { configured: true, base_url: "https://example.test/v1" } };
    const saveProviderSettings = vi.fn(async (patch: ProviderSettings) => ({ ...raw, ...patch, cloud_planner: { configured: false } }));
    const invoke = vi.fn(async (command: string, _args?: unknown) => {
      if (command === "get_provider_secret_status") return { openai: true };
      if (command === "delete_provider_secret") return { provider: "openai", configured: false, synced: true };
      throw new Error(`Unexpected native command: ${command}`);
    });
    vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
    await mountStudio({ getProviderSettings: async () => raw, saveProviderSettings });
    fireEvent.click(toolbar().getByRole("button", { name: "Settings" }));
    const settings = within(settingsDialog());
    expect(await settings.findByText("saved in vault")).toBeVisible();
    const clear = settings.getByRole("button", { name: "Clear saved key" });
    expect(settings.getByPlaceholderText("Enter a new key to replace the saved one")).toHaveValue("");
    fireEvent.click(clear);
    expect(await settings.findByText("OpenAI key cleared from the secure vault.")).toBeVisible();
    expect(settings.queryByRole("button", { name: "Clear saved key" })).not.toBeInTheDocument();
    expect(invoke.mock.calls.map(([command]) => command)).toEqual(["get_provider_secret_status", "delete_provider_secret"]);
    expect(invoke.mock.calls[1][1]).toEqual({ provider: "openai" });

    const base = settings.getByRole("textbox", { name: "Base URL" });
    const save = settings.getByRole("button", { name: "Save model settings" });
    fireEvent.change(base, { target: { value: "ftp://localhost:11434" } });
    expect(base).toHaveAttribute("aria-invalid", "true");
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(saveProviderSettings).not.toHaveBeenCalled();
    fireEvent.change(base, { target: { value: "http://localhost:11434" } });
    fireEvent.change(settings.getByLabelText("Worker model"), { target: { value: "  worker:v2  " } });
    fireEvent.click(save);
    expect(await settings.findByText("Settings saved.")).toBeVisible();
    expect(saveProviderSettings).toHaveBeenCalledExactlyOnceWith({
      cloud_preset: "openai", ollama_base_url: "http://127.0.0.1:11434", worker_model: "worker:v2",
    });
    expect(base).toHaveValue("http://127.0.0.1:11434");
  });

  it("ProviderModelDiscovery ignores a stale preset probe on the same component and saves only a current model ID", async () => {
    const obsolete = deferred<ProviderModelProbe>();
    const response = (input: ProbeProviderModelsInput, id: string): ProviderModelProbe => ({
      valid: true, provider_type: input.provider_type, base_url: input.base_url, error: null,
      models: [{ id, name: "Friendly model", provider_id: input.preset ?? "ollama", is_local: false }],
    });
    const probe = vi.fn((input: ProbeProviderModelsInput) => input.preset === "openai" ? obsolete.promise : Promise.resolve(response(input, "fresh-model")));
    const store = createStudioStore(fixtureApi({ probeProviderModels: probe }));
    const selectModel = vi.fn(async (_kind: string, _id: string) => undefined);
    const settings: ModelSettings = {
      cloud_preset: "openai", cloud_base_url: "https://providers.test/v1", ollama_base_url: "http://127.0.0.1:11434", worker_model: "worker:v1",
    };
    const view = (modelSettings: ModelSettings) => <ProviderModelDiscovery store={store} settings={modelSettings} onSelectModel={selectModel} />;
    const { rerender } = render(view(settings));
    const refresh = screen.getByRole("button", { name: "Refresh Cloud Models" });
    fireEvent.click(refresh);
    expect(screen.getByRole("status")).toHaveTextContent("Listing models");
    const staleInput = { provider_type: "openai_compatible", preset: "openai", base_url: settings.cloud_base_url! } as const;
    expect(probe).toHaveBeenCalledExactlyOnceWith(staleInput);
    rerender(view({ ...settings, cloud_preset: "groq" }));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    await act(async () => { obsolete.resolve(response(staleInput, "stale-model")); });
    expect(screen.queryByRole("combobox", { name: "Cloud models" })).not.toBeInTheDocument();
    fireEvent.click(refresh);
    const select = await screen.findByRole("combobox", { name: "Cloud models" });
    expect(select).toHaveValue("fresh-model");
    expect([...select.querySelectorAll("option")].map((option) => option.value)).toEqual(["fresh-model"]);
    expect(probe.mock.calls).toEqual([[staleInput], [{ ...staleInput, preset: "groq" }]]);
    fireEvent.click(screen.getByRole("button", { name: "Use selected model" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Model saved.");
    expect(selectModel).toHaveBeenCalledExactlyOnceWith("cloud", "fresh-model");
    rerender(view({ ...settings, cloud_preset: "local_only" }));
    expect(refresh).toBeDisabled();
    expect(screen.queryByRole("combobox", { name: "Cloud models" })).not.toBeInTheDocument();
  });

  it("Doctor reports unavailable infrastructure with remediation and surfaces a rejected refresh", async () => {
    const checks = deferred<Awaited<ReturnType<HivoApiClient["getDoctor"]>>>();
    const getDoctor = vi.fn<HivoApiClient["getDoctor"]>().mockReturnValueOnce(checks.promise)
      .mockRejectedValueOnce(new Error("Diagnostic runtime offline"));
    await mountStudio({ getDoctor });
    fireEvent.click(toolbar().getByRole("button", { name: "Doctor" }));
    const diagnostic = within(within(settingsDialog()).getByRole("tabpanel", { name: "Diagnostics" }));
    expect(diagnostic.getByRole("status")).toHaveTextContent("Running checks");
    expect(diagnostic.getByRole("button", { name: "Checking…" })).toBeDisabled();
    await act(async () => { checks.resolve({
      checked_at: date, cloud_planner: { status: "unconfigured" }, ollama: { status: "ok", models: ["worker:v1"] },
      docker: { status: "error", detail: "Daemon unavailable" }, chromium: { status: "warn" },
    }); });
    const docker = within(diagnostic.getByText("Docker isolation").closest("li")!);
    expect(docker.getByText("Unavailable")).toBeVisible();
    expect(docker.getByText(/Start Docker Desktop/)).toBeVisible();
    expect(diagnostic.getByText("Installed models: worker:v1")).toBeVisible();
    expect(diagnostic.getByText(/Local-only mode is selected/)).toBeVisible();
    fireEvent.click(diagnostic.getByRole("button", { name: "Run checks again" }));
    expect(await diagnostic.findByRole("alert")).toHaveTextContent("Diagnostics failed: Diagnostic runtime offline");
    expect(getDoctor).toHaveBeenCalledTimes(2);
    expect(diagnostic.getByRole("button", { name: "Run checks again" })).toBeEnabled();
  });

  it("Project Memory scopes entries, adds and deletes rules, and requires explicit /clear-memory confirmation", async () => {
    const existing: ProjectMemoryEntry = {
      memory_id: "old", workspace_id: scope.workspace_id, kind: "source_fact", title: "Retired note", content: "Old note content",
      source_type: "workspace", source_path: diff.path, source_sha256: "1234567890abcdef", verified: true, stale: true, created_at: date, updated_at: date,
    };
    const foreign = { ...existing, memory_id: "foreign", workspace_id: secondProject.workspace_id, title: "Foreign note" };
    let records = [existing, foreign];
    const listMemory = vi.fn(async () => records);
    const rule = "Keep public routes backward compatible";
    const addUserMemory = vi.fn(async (workspaceId: string, input: UserMemoryInput) => {
      const created = {
        ...existing, ...input, kind: "decision", source_type: "user_decision",
        memory_id: "new", workspace_id: workspaceId, source_path: null, source_sha256: null, stale: false,
      };
      records = [...records, created];
      return created;
    });
    const deleteMemory = vi.fn(async (workspaceId: string, id: string) => {
      records = records.filter((entry) => entry.workspace_id !== workspaceId || entry.memory_id !== id);
      return { deleted: 1 };
    });
    const clearMemory = vi.fn(async (workspaceId: string) => {
      records = records.filter((entry) => entry.workspace_id !== workspaceId);
      return { deleted: 1 };
    });
    await mountStudio({ listMemory, addUserMemory, deleteMemory, clearMemory });
    fireEvent.click(toolbar().getByRole("button", { name: "Project memory" }));
    const memory = () => within(within(settingsDialog()).getByRole("tabpanel", { name: "Project Memory" }));
    expect(await memory().findByText("Invalidated / Stale")).toBeVisible();
    expect(memory().queryByText("Foreign note")).not.toBeInTheDocument();
    const input = memory().getByRole("textbox", { name: "Add a project rule" });
    const add = memory().getByRole("button", { name: "Add rule" });
    fireEvent.change(input, { target: { value: "  " } });
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(addUserMemory).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: `  ${rule}  ` } });
    fireEvent.click(add);
    expect(await memory().findByRole("button", { name: `Delete memory: ${rule}` })).toBeVisible();
    expect(memory().getByText("user_decision")).toBeVisible();
    expect(addUserMemory).toHaveBeenCalledExactlyOnceWith(scope.workspace_id, { title: rule, content: rule, kind: "user_decision" });
    expect(input).toHaveValue("");
    fireEvent.click(memory().getByRole("button", { name: "Delete memory: Retired note" }));
    await waitFor(() => expect(memory().queryByText("Retired note")).not.toBeInTheDocument());
    expect(deleteMemory).toHaveBeenCalledExactlyOnceWith(scope.workspace_id, "old");

    const requestClear = async () => {
      fireEvent.click(within(settingsDialog()).getByRole("button", { name: "Close settings" }));
      fireEvent.change(chatInput(), { target: { value: "/clear-memory" } });
      fireEvent.keyDown(chatInput(), { key: "Enter" });
      return within(await memory().findByRole("alertdialog", { name: "Confirm clearing project memory" }));
    };
    const first = await requestClear();
    expect(first.getByText(/Remove all 1 memory item/)).toBeVisible();
    expect(clearMemory).not.toHaveBeenCalled();
    fireEvent.click(first.getByRole("button", { name: "Cancel" }));
    expect(memory().queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(memory().getByRole("button", { name: `Delete memory: ${rule}` })).toBeVisible();
    expect(clearMemory).not.toHaveBeenCalled();
    const confirm = await requestClear();
    fireEvent.click(confirm.getByRole("button", { name: "Clear memory" }));
    expect(await memory().findByText("No project memory yet.")).toBeVisible();
    expect(clearMemory).toHaveBeenCalledExactlyOnceWith(scope.workspace_id);
    expect(memory().getByRole("button", { name: "Clear project memory…" })).toBeDisabled();
    expect(records).toEqual([foreign]);
  });

  it("ConfirmationDialog honors its disabled action, Escape and focus restoration", () => {
    const onConfirm = vi.fn();
    function Host() {
      const [open, setOpen] = useState(false);
      return <><button onClick={() => setOpen(true)}>Review change</button>
        {open && <ConfirmationDialog title="Confirm guarded change" confirmLabel="Apply change" disabled
          onClose={() => setOpen(false)} onConfirm={onConfirm}><p>Evidence is required.</p></ConfirmationDialog>}</>;
    }
    render(<Host />);
    const open = screen.getByRole("button", { name: "Review change" });
    open.focus();
    fireEvent.click(open);
    const dialog = within(screen.getByRole("dialog", { name: "Confirm guarded change" }));
    const cancel = dialog.getByRole("button", { name: "Cancel" });
    expect(cancel).toHaveFocus();
    const apply = dialog.getByRole("button", { name: "Apply change" });
    expect(apply).toBeDisabled();
    fireEvent.click(apply);
    expect(onConfirm).not.toHaveBeenCalled();
    fireEvent.keyDown(cancel, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(open).toHaveFocus();
  });

  it("the inline checkpoint picker resets acknowledgement on selection changes and reports unverified checks", async () => {
    const rollbackCheckpoint = vi.fn(async () => checkpoint);
    const { store } = await mountStudio({ rollbackCheckpoint });
    const newer = { ...checkpoint, checkpoint_id: "checkpoint-after", label: "After edit", created_at: "2026-12-04T11:00:00Z" };
    hydrate(store, {
      run_status: "completed", checkpoints: [checkpoint, newer], diffs: [diff],
      verifications: [{ check_id: "browser", name: "Browser check", kind: "behavioral", status: "verification_unavailable",
        summary: "Verifier offline", details: null, artifacts: [] }],
    });
    fireEvent.click(toolbar().getByRole("button", { name: "Changes" }));
    const drawer = within(screen.getByRole("complementary", { name: "Files and changes" }));
    const results = within(drawer.getByRole("region", { name: "Verification results" }));
    expect(results.getByText(/this work is NOT verified/)).toBeVisible();
    expect(results.getByRole("note")).toHaveTextContent("unverified, not as passed");
    const picker = within(drawer.getByRole("region", { name: "Checkpoint rollback" }));
    const select = picker.getByRole("combobox", { name: "Checkpoint" });
    expect(select).toHaveValue(newer.checkpoint_id);
    const review = () => fireEvent.click(picker.getByRole("button", { name: /^Review rollback/ }));
    const restore = () => picker.getByRole("button", { name: "Restore checkpoint" });
    const acknowledge = () => fireEvent.click(picker.getByRole("checkbox", { name: /I understand my external edits/ }));
    review();
    expect(restore()).toBeDisabled();
    acknowledge();
    expect(restore()).toBeEnabled();
    fireEvent.change(select, { target: { value: checkpoint.checkpoint_id } });
    review();
    expect(restore()).toBeDisabled();
    expect(rollbackCheckpoint).not.toHaveBeenCalled();
    acknowledge();
    await act(async () => { fireEvent.click(restore()); });
    expect(rollbackCheckpoint).toHaveBeenCalledExactlyOnceWith(scope.session_id, checkpoint.checkpoint_id);
    expect(picker.queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("RollbackDialog protects external edits and keeps the runtime's 409 conflict inside the open dialog", async () => {
    const attempt = deferred<Awaited<ReturnType<HivoApiClient["rollbackCheckpoint"]>>>();
    const rollbackCheckpoint = vi.fn((_session: string, _id: string) => attempt.promise);
    const { store } = await mountStudio({ rollbackCheckpoint });
    hydrate(store, { run_status: "completed", checkpoints: [{ ...checkpoint, user_modified_paths: [diff.path] }], diffs: [diff] });
    fireEvent.click(toolbar().getByRole("button", { name: "Restore checkpoint" }));
    const modal = screen.getByRole("dialog", { name: "Restore checkpoint" });
    const dialog = within(modal);
    const restore = dialog.getByRole("button", { name: "Restore checkpoint" });
    expect(dialog.getByRole("list")).toHaveTextContent(diff.path);
    expect(dialog.getAllByRole("listitem")).toHaveLength(1);
    expect(restore).toBeDisabled();
    fireEvent.click(restore);
    expect(rollbackCheckpoint).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole("checkbox", { name: /I understand my external edits/ }));
    fireEvent.click(restore);
    expect(rollbackCheckpoint).toHaveBeenCalledExactlyOnceWith(scope.session_id, checkpoint.checkpoint_id);
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeDisabled();
    fireEvent.keyDown(modal, { key: "Escape" });
    expect(modal).toBeInTheDocument();

    const conflict = "Workspace changed after the checkpoint (409 conflict).";
    await act(async () => { attempt.reject(new HivoApiError(409, { detail: conflict }, "Conflict")); });
    const alert = dialog.getByRole("alert");
    expect(alert).toHaveTextContent(conflict);
    expect(screen.getAllByText(conflict)).toEqual([alert]);
    expect(modal).toBeVisible();
    expect(dialog.getByRole("button", { name: "Restore checkpoint" })).toBeEnabled();
    expect(store.getState().rollbackPreview?.checkpoint_id).toBe(checkpoint.checkpoint_id);
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    expect(modal).not.toBeInTheDocument();
  });
});

describe("swarm dock, graph and canvas", () => {
  it("re-roots cycles and a self-parent, and terminates each layout and inspection walk within the cycle budget", () => {
    const nodes = [root, swarmNode("cycle-a", { parentId: "cycle-b" }), swarmNode("cycle-b", { parentId: "cycle-a", objective: "Needle match" }),
      swarmNode("work", { kind: "work_item", parentId: "cycle-b" }), swarmNode("self", { parentId: "self" })];
    const swarm = swarmOf(nodes);
    function exercise() {
      const layout = layoutSwarm(swarm, new Set(), "", "all");
      const edge = layout.edges[0];
      // Probe the path walker with raw cyclic edges too; layout normally repairs them first.
      const rawCycle = { ...layout, edges: [["cycle-a", "cycle-b"], ["cycle-b", "cycle-a"], ["cycle-b", "work"], ["self", "self"]]
        .map(([fromId, toId]) => ({ ...edge, fromId, toId })) };
      return {
        layout, path: computePathIds(layout, "cycle-a"), rawPath: computePathIds(rawCycle, "cycle-a"), selfPath: computePathIds(rawCycle, "self"),
        missing: computePathIds(rawCycle, "missing"), cycle: inspectNodeStats(swarm, "cycle-a"), self: inspectNodeStats(swarm, "self"),
        filtered: filterSourceNodes(nodes, root.id, "needle", "all"),
      };
    }
    const measured = exercise();
    expect(new Set(measured.layout.nodes.map((node) => node.sourceId))).toEqual(new Set(nodes.map((node) => node.id)));
    expect(measured.layout.nodes).toHaveLength(nodes.length);
    expect(measured.layout.edges).toHaveLength(nodes.length - 1);
    expect(measured.layout.edges).toContainEqual(expect.objectContaining({ fromId: root.id, toId: "self" }));
    expect(measured.path).toEqual(new Set([root.id, "cycle-a", "cycle-b", "work"]));
    expect(measured.rawPath).toEqual(new Set(["cycle-a", "cycle-b", "work"]));
    expect(measured.selfPath).toEqual(new Set(["self"]));
    expect(measured.missing.size).toBe(0);
    expect(measured.cycle).toEqual({ directChildren: 1, agentCount: 1, workItemCount: 1 });
    expect(measured.self).toEqual({ directChildren: 0, agentCount: 0, workItemCount: 0 });
    expect(measured.filtered.map((node) => node.id)).toEqual([root.id, "cycle-a", "cycle-b"]);
    // A median of warmed synchronous samples avoids conflating a single scheduler/GC pause with graph work.
    const samples = Array.from({ length: 5 }, () => {
      const start = performance.now();
      exercise();
      return performance.now() - start;
    }).sort((a, b) => a - b);
    expect(samples[2]).toBeLessThan(20);
  });

  it("preserves synthetic Cluster nodes under an active search, renders no matches, and closes from the search input", () => {
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    vi.useFakeTimers();
    const matching = Array.from({ length: 230 }, (_, i) => swarmNode(`node-${i}`, {
      name: `Marlin worker ${String(i).padStart(3, "0")}`, parentId: root.id, depth: 1,
    }));
    const unrelated = swarmNode("unrelated", { name: "Different project worker", parentId: root.id, depth: 1 });
    const swarm = swarmOf([root, ...matching, unrelated]);
    const selected = matching.at(-1)!;
    const clustered = prepareSwarmForGraph(swarm, selected.id, "MARLIN", "all");
    expect(clustered.nodes.length).toBeLessThan(matching.length);
    expect(clustered.nodes).toContain(selected);
    expect(clustered.nodes).not.toContain(unrelated);
    expect(clustered.nodes.some((node) => node.role === "Cluster" && node.parentId === root.id)).toBe(true);
    expect(filterSourceNodes(swarm.nodes, root.id, "nothing matches", "all")).toEqual([]);
    expect(filterSourceNodes(swarm.nodes, root.id, "marlin", "failed")).toEqual([]);

    render(<SwarmDock session={session({ swarmState: swarm })} sessionToken="" onSessionUpdate={vi.fn()} />);
    fireEvent.click(screen.getByTitle("Open swarm dock"));
    const modal = screen.getByRole("dialog", { name: "Swarm dock" });
    expect(modal).toHaveAttribute("aria-modal", "true");
    const dock = within(modal);
    const map = dock.getByRole("tab", { name: "Map" });
    fireEvent.click(map);
    const search = dock.getByPlaceholderText("Find agents or files");
    fireEvent.change(search, { target: { value: " marlin " } });
    expect(map).toHaveAttribute("aria-selected", "true");
    expect(dock.getByTitle(/\| Cluster \|/)).toBeInTheDocument();
    expect(dock.queryByTitle(/^Different project worker \|/)).not.toBeInTheDocument();
    fireEvent.change(search, { target: { value: "absolutely-no-match" } });
    expect(modal.querySelector(".swarm-radial-node, .swarm-node-dot")).toBeNull();
    fireEvent.click(dock.getByRole("tab", { name: "Overview" }));
    const list = within(dock.getByRole("region", { name: "Virtualized agent list" }));
    expect(list.getByText("0 matching")).toBeVisible();
    expect(list.queryByRole("button")).not.toBeInTheDocument();
    fireEvent.click(map);
    search.focus();
    expect(search).toHaveFocus();
    fireEvent.keyDown(search, { key: "Escape" });
    expect(modal).not.toBeInTheDocument();
  });

  it("uses the mini chip for an empty swarm and gives a blocked run a new-run affordance without opening it itself", () => {
    const onStartNewSession = vi.fn();
    const view = (current: AgentRuntimeSession | null) => <SwarmDock session={current} sessionToken="" onSessionUpdate={vi.fn()} onStartNewSession={onStartNewSession} />;
    const { rerender } = render(view(null));
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    rerender(view(session({ status: "blocked", swarmState: swarmOf([]) })));
    fireEvent.click(screen.getByTitle("Open swarm dock (new)"));
    const dock = within(screen.getByRole("dialog", { name: "Swarm dock" }));
    expect(dock.getByText("Session blocked")).toBeVisible();
    expect(dock.getByText("No durable activity yet.")).toBeVisible();
    expect(dock.getByText("No node selected")).toBeVisible();
    const summary = within(dock.getByRole("region", { name: "Run summary" }));
    expect(summary.getByText("Agents").parentElement?.querySelector("strong")).toHaveTextContent(/^0$/);
    expect(onStartNewSession).not.toHaveBeenCalled();
    fireEvent.click(dock.getByRole("button", { name: "Start new run" }));
    expect(onStartNewSession).toHaveBeenCalledOnce();
    fireEvent.click(dock.getByTitle("Close swarm dock"));
    expect(screen.queryByRole("dialog", { name: "Swarm dock" })).not.toBeInTheDocument();
  });

  it("VirtualizedSwarmList clamps a scrolled tail to a shorter list and does not leave phantom rows", () => {
    const nodes = Array.from({ length: 40 }, (_, i) => swarmNode(`Agent ${String(i).padStart(2, "0")}`));
    const onSelect = vi.fn();
    const view = (visible: AgentRuntimeSwarmNode[]) => <VirtualizedSwarmList nodes={visible} selectedId={nodes[0].id} onSelect={onSelect} />;
    const { container, rerender } = render(view(nodes));
    const scroll = container.querySelector<HTMLDivElement>(".swarm-agent-list-scroll")!;
    expect(screen.getByRole("button", { name: /^Agent 00/ })).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Agent 39/ })).not.toBeInTheDocument();
    fireEvent.scroll(scroll, { target: { scrollTop: 1_512 } });
    expect(screen.getByRole("button", { name: /^Agent 39/ })).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Agent 00/ })).not.toBeInTheDocument();
    rerender(view(nodes.slice(0, 2)));
    expect(scroll.scrollTop).toBe(0);
    expect(screen.getAllByRole("button")).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: /^Agent 01/ }));
    expect(onSelect).toHaveBeenCalledExactlyOnceWith(nodes[1].id);
    rerender(view([]));
    expect(screen.getByText("0 matching")).toBeVisible();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("SwarmAgentInspector scopes message bubbles and prevents blank or non-agent steering", async () => {
    const item = swarmNode("work-item", { kind: "work_item", parentId: worker.id });
    const swarm = swarmOf([root, worker, item], {
      source: "recursive_factory", messages: [
        { id: "local", agentId: worker.id, role: "agent", content: "Recorded worker reply", error: "Provider refused a prior attempt", createdAt: date },
        { id: "foreign", agentId: "other", role: "system", content: "Other agent's message", createdAt: date },
      ],
    });
    const onSessionUpdate = vi.fn();
    const view = (node: AgentRuntimeSwarmNode) => <SwarmAgentInspector session={session({ swarmState: swarm })}
      node={node} swarm={swarm} sessionToken="" onSessionUpdate={onSessionUpdate} />;
    const { rerender } = render(view(worker));
    expect(screen.getByText("Recorded worker reply")).toBeVisible();
    expect(screen.getByText("Provider refused a prior attempt")).toBeVisible();
    expect(screen.queryByText("Other agent's message")).not.toBeInTheDocument();
    const box = screen.getByPlaceholderText("Message Scoped worker");
    const send = screen.getByTitle("Send scoped steer");
    fireEvent.change(box, { target: { value: "  " } });
    expect(send).toBeDisabled();
    fireEvent.change(box, { target: { value: "  Review the evidence  " } });
    expect(send).toBeEnabled();
    fireEvent.click(send);
    expect(await screen.findByText(/Messaging an individual agent/)).toBeVisible();
    expect(box).toHaveValue("  Review the evidence  ");
    expect(onSessionUpdate).not.toHaveBeenCalled();
    rerender(view(item));
    expect(screen.getByText("Runtime record")).toBeVisible();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.queryByText(/Messaging an individual agent/)).not.toBeInTheDocument();
  });

  it("SwarmRadialNode separates collapsing and selecting, and leaves a compact hit target at low zoom", () => {
    const branch = swarmNode("branch", { name: "Deep agent", parentId: worker.id, goalAligned: false });
    const leaf = swarmNode("leaf", { parentId: branch.id });
    const layout = layoutSwarm(swarmOf([root, worker, branch, leaf]), new Set(), "", "all");
    const layoutNode = layout.nodes.find((node) => node.sourceId === branch.id)!;
    const onSelect = vi.fn(), onToggleCollapse = vi.fn(), onHover = vi.fn();
    const view = (zoom: number) => <SwarmRadialNode layoutNode={layoutNode} selected onPath onSelect={onSelect}
      onToggleCollapse={onToggleCollapse} onHover={onHover} zoom={zoom} />;
    const { rerender } = render(view(0.9));
    const collapse = screen.getByRole("button", { name: "Collapse children" });
    expect(collapse).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTitle("Goal drift detected")).toBeVisible();
    fireEvent.keyDown(collapse, { key: "Enter" });
    fireEvent.click(collapse);
    expect(onToggleCollapse.mock.calls).toEqual([[branch.id], [branch.id]]);
    expect(onSelect).not.toHaveBeenCalled();
    rerender(view(0.5));
    const dot = screen.getByTitle(/^Deep agent \|/);
    expect(dot).toHaveClass("swarm-node-dot", "selected");
    expect(screen.queryByRole("button", { name: "Collapse children" })).not.toBeInTheDocument();
    fireEvent.mouseEnter(dot);
    fireEvent.mouseLeave(dot);
    fireEvent.click(dot);
    expect(onHover.mock.calls).toEqual([[branch.id], [null]]);
    expect(onSelect).toHaveBeenCalledOnce();
  });

  it("SwarmEdgeCanvas draws an in-view edge, culls it off-screen, and SwarmMinimap only pans with measurable bounds", () => {
    const context = {
      setTransform: vi.fn(), clearRect: vi.fn(), save: vi.fn(), restore: vi.fn(), beginPath: vi.fn(), arc: vi.fn(),
      stroke: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), bezierCurveTo: vi.fn(), fill: vi.fn(), strokeRect: vi.fn(),
    };
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as unknown as CanvasRenderingContext2D);
    const mapLayout = layoutSwarm(swarmOf([root, worker]), new Set(), "", "all");
    const pathIds = new Set([root.id, worker.id]);
    const onJump = vi.fn();
    const view = (layout: typeof mapLayout, x: number) => {
      const viewport = { x, y: x, w: 200, h: 200 };
      return <><SwarmEdgeCanvas layout={layout} viewport={viewport} pathIds={pathIds} hoverId={null} selectedId={worker.id} zoom={0.4} />
        <SwarmMinimap layout={layout} viewport={viewport} pathIds={pathIds} onJump={onJump} /></>;
    };
    const { container, rerender } = render(view(mapLayout, 450));
    expect(context.bezierCurveTo).toHaveBeenCalledTimes(1);
    const mini = container.querySelector<HTMLCanvasElement>(".swarm-minimap")!;
    fireEvent.click(mini, { clientX: 96, clientY: 75 });
    expect(onJump).not.toHaveBeenCalled();
    vi.spyOn(mini, "getBoundingClientRect").mockReturnValue(new DOMRect(10, 20, 172, 110));
    fireEvent.click(mini, { clientX: 96, clientY: 75 });
    expect(onJump).toHaveBeenCalledOnce();
    expect(onJump.mock.calls[0][0]).toBeCloseTo(mapLayout.centerX);
    expect(onJump.mock.calls[0][1]).toBeCloseTo(mapLayout.centerY);
    context.bezierCurveTo.mockClear();
    rerender(view(mapLayout, 10_000));
    expect(context.bezierCurveTo).not.toHaveBeenCalled();
    rerender(view(emptySwarmLayout(), 0));
    fireEvent.click(mini, { clientX: 96, clientY: 75 });
    expect(onJump).toHaveBeenCalledOnce();
  });

  it.each([
    ["#abc", 0.4, "rgba(170, 187, 204, 0.4)"],
    ["rgb(300, 10, 20)", 2, "rgba(255, 10, 20, 1)"],
    [undefined, -1, "rgba(143, 143, 143, 0)"],
    ["invalid", Number.NaN, "rgba(143, 143, 143, 1)"],
  ] as const)("withAlpha renders safe CSS for %s with alpha %s", (color, alpha, expected) => {
    expect(withAlpha(color, alpha)).toBe(expected);
  });
});

describe("standalone Studio feature components", () => {
  it("ActivityDrawer wraps keyboard tabs, scopes approvals to the displayed run and can be dismissed", () => {
    function Host() {
      const [tab, setTab] = useState<ActivityTab>("live");
      const [open, setOpen] = useState(true);
      return <ActivityDrawer open={open} tab={tab} onTabChange={setTab} onClose={() => setOpen(false)}
        runId={scope.run_id} approvals={[{ ...approval, run_id: "old-run" }]} />;
    }
    render(<Host />);
    const drawer = within(screen.getByRole("complementary", { name: "Run activity" }));
    const live = drawer.getByRole("tab", { name: "Live" });
    expect(drawer.getByTestId("activity-phase")).toHaveTextContent("No phase reported");
    fireEvent.keyDown(live, { key: "ArrowLeft" });
    const trace = drawer.getByRole("tab", { name: "Advanced Trace" });
    expect(trace).toHaveFocus();
    expect(trace).toHaveAttribute("aria-selected", "true");
    expect(drawer.getByText("No events have been recorded.")).toBeVisible();
    fireEvent.keyDown(trace, { key: "Home" });
    expect(live).toHaveFocus();
    fireEvent.click(drawer.getByRole("tab", { name: "Approvals" }));
    expect(drawer.getByText("No pending approvals or clarification questions.")).toBeVisible();
    expect(drawer.queryByRole("article", { name: "Plan approval" })).not.toBeInTheDocument();
    fireEvent.click(drawer.getByRole("button", { name: "Close run activity" }));
    expect(screen.queryByRole("complementary", { name: "Run activity" })).not.toBeInTheDocument();
  });

  it("Composer keeps run controls active while sending is blocked and ignores IME and Shift+Enter when free", async () => {
    const onSubmit = vi.fn(async () => true), onResume = vi.fn();
    const { rerender } = render(<Composer initialValue="Keep the draft" onSubmit={onSubmit} runStatus="paused"
      onResume={onResume} sendDisabled sendDisabledReason="Paused at a checkpoint" />);
    const input = chatInput();
    const send = screen.getByRole("button", { name: "Send message" });
    expect(send).toBeDisabled();
    expect(send).toHaveAttribute("title", "Paused at a checkpoint");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(input).toHaveValue("Keep the draft");
    expect(onSubmit).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    expect(onResume).toHaveBeenCalledOnce();
    rerender(<Composer onSubmit={onSubmit} createClientMessageId={() => "test-message-id"} />);
    fireEvent.change(input, { target: { value: "  Explain the module  " } });
    fireEvent.change(screen.getByRole("combobox", { name: "Mode" }), { target: { value: "inspect" } });
    fireEvent.change(screen.getByRole("combobox", { name: "Approval" }), { target: { value: "plan_approval" } });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(onSubmit).not.toHaveBeenCalled();
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith({
      client_message_id: "test-message-id", message: "Explain the module", mode: "inspect", approval_policy: "plan_approval",
    });
    expect(input).toHaveValue("");
  });

  it("standalone SlashPalette refuses disabled choices and clears the active descendant for an empty search", () => {
    const onExecute = vi.fn(), onClose = vi.fn();
    const availability = { hasActiveWorkspace: true, hasActiveRun: false, hasCheckpoint: false };
    const view = (query: string) => <SlashPalette query={query} availability={availability} onExecute={onExecute} onClose={onClose} />;
    const { rerender } = render(view("/pause"));
    const palette = screen.getByRole("listbox", { name: "Slash commands" });
    const pause = within(palette).getByRole("option", { name: /\/pause/ });
    expect(pause).toHaveAttribute("aria-disabled", "true");
    expect(pause).toHaveTextContent("No active run.");
    fireEvent.keyDown(palette, { key: "Tab" });
    fireEvent.click(pause);
    expect(onExecute).not.toHaveBeenCalled();
    rerender(view("/no-such-command"));
    expect(palette).toHaveTextContent("No matching commands");
    expect(palette).not.toHaveAttribute("aria-activedescendant");
    fireEvent.keyDown(palette, { key: "Escape" });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("ThreadFeed preserves manually scrolled history and excludes internal tool messages when jumping to latest", () => {
    const user = message("**Untouched user Markdown**", { message_id: "user", role: "user", token_usage: { total_tokens: 10 } });
    const tool = message("Hidden tool details", { role: "tool", message_id: "tool" });
    const assistant = message("**New evidence**", { token_usage: { input_tokens: 6, output_tokens: 4 } });
    const { rerender } = render(<ThreadFeed messages={[user]} />);
    const log = screen.getByRole("log", { name: "Conversation" });
    Object.defineProperties(log, { scrollHeight: { configurable: true, value: 1_000 }, clientHeight: { configurable: true, value: 200 } });
    fireEvent.scroll(log, { target: { scrollTop: 100 } });
    rerender(<ThreadFeed messages={[user, tool, assistant]} streamingDraft={{ messageId: assistant.message_id, content: "Old draft" }} />);
    expect(log.scrollTop).toBe(100);
    expect(log).toHaveTextContent(user.content);
    expect(log).not.toHaveTextContent("Hidden tool details");
    expect(log).not.toHaveTextContent("Old draft");
    expect(screen.getAllByTestId("token-usage").map((usage) => usage.textContent)).toEqual(["6 in · 4 out · 10 total tokens"]);
    const jump = screen.getByRole("button", { name: /Jump to latest/ });
    fireEvent.click(jump);
    expect(log.scrollTop).toBe(1_000);
    expect(jump).not.toBeInTheDocument();
  });

  it("MarkdownRenderer and CodeBlock preserve quoted text and recover from failed clipboard writes without sticky feedback", async () => {
    vi.useFakeTimers();
    const write = vi.fn<(text: string) => Promise<void>>().mockRejectedValueOnce(new Error("Clipboard denied")).mockResolvedValue(undefined);
    installClipboard(write);
    render(<MarkdownRenderer text={"> Original quote\n\n```ts\n  const value = 2;\n```"} />);
    expect(screen.getByText("Original quote")).toBeVisible();
    const code = within(screen.getByTestId("code-block"));
    expect(code.getByTestId("code-lang")).toHaveTextContent("ts");
    const copy = code.getByRole("button", { name: "Copy code" });
    await act(async () => { fireEvent.click(copy); });
    expect(copy).toHaveTextContent(/^Copy$/);
    await act(async () => { fireEvent.click(copy); });
    expect(copy).toHaveTextContent(/^Copied$/);
    expect(write.mock.calls).toEqual([["  const value = 2;"], ["  const value = 2;"]]);
    act(() => { vi.advanceTimersByTime(1_500); });
    expect(copy).toHaveTextContent(/^Copy$/);
  });
});
