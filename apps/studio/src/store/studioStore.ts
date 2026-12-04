import { createContext, createElement, useContext, useState, useSyncExternalStore } from "react";
import type { ReactNode } from "react";
import { HivoApiClient, getActiveHivoClient, setActiveHivoClient, setActiveHivoWorkspaceId } from "../api/client";
import type {
  AgentActivity, ApprovalDecision, ApprovalResolution, CheckpointRecord, ClarificationRecord,
  ClarificationSubmission, GitDiffResult, GitStatusResult, ProbeProviderModelsInput, ProviderModelProbe,
  RunControlAction, SessionSnapshot, SessionStreamHandle, SessionSummary, StreamStatus, WorkspaceCommandResult,
} from "../api/client";
import { getRuntimeConnection } from "../api/tauriBridge";
import { APPROVAL_POLICIES, ROUTING_MODES, RUN_STATUSES, SLASH_COMMANDS, VERIFICATION_STATUSES, evaluateSlashCommandAvailability } from "../protocol/types";
import type {
  AgentActivityState, ApprovalPolicy, ApprovalRequestRecord, ChatMessage, FileDiffRecord, JsonObject, MessageRole, PlanSnapshot,
  RoutingMode, RunStatus, ServerEventEnvelope, SlashCommandAvailability, SlashCommandSpec, SubmitTurnRequest,
  VerificationCheckRecord, VerificationStatus, WorkspaceRecord,
} from "../protocol/types";

export type RightTab = "live" | "plan" | "trace" | "approvals";
export type BottomTab = "Closed" | "files" | "diff" | "preview";
export type SettingsTab = "providers" | "doctor" | "memory";
export type ComposerMenu = "mode" | "access" | null;

export type ToolRecordStatus = "running" | "completed" | "failed";

/** One tool call of the active run, folded from `tool.started` / `tool.completed` events. */
export interface ToolRecord {
  tool_call_id: string;
  tool: string;
  agent_id: string | null;
  path: string | null;
  status: ToolRecordStatus;
  error_code: string | null;
  started_at: string | null;
  completed_at: string | null;
}

/** One orchestrator rationale of the active run, folded from `step.rationale` events. */
export interface RationaleStep {
  id: string;
  summary: string;
  agent_id: string | null;
  created_at: string;
}

export interface SessionView {
  messages: ChatMessage[];
  draftMessage: ChatMessage | null;
  streamingDraft: { messageId: string; content: string } | null;
  stepRationale: string | null;
  plan: PlanSnapshot | null;
  diffs: FileDiffRecord[];
  /** Paths changed by the current run (`null` when the run has not reported explicit per-run `modified_files`). */
  runModifiedFiles?: string[] | null;
  approvals: ApprovalRequestRecord[];
  clarifications: ClarificationRecord[];
  checkpoints: CheckpointRecord[];
  verifications: VerificationCheckRecord[];
  verificationStatus: VerificationStatus | null;
  agents: AgentActivity[];
  activeCount: number;
  toolRecords: ToolRecord[];
  rationaleSteps: RationaleStep[];
  traceEvents: ServerEventEnvelope[];
  runStatus: RunStatus;
  runId: string | null;
  lastSeq: number;
}

export interface SlashCommandResult {
  handled: boolean;
  ok: boolean;
  disabledReason?: string;
}

export interface StudioActions {
  initialize: () => Promise<void>;
  connect: () => Promise<void>;
  disconnect: () => void;
  openWorkspace: (path: string) => Promise<WorkspaceRecord | null>;
  selectWorkspace: (workspaceId: string) => Promise<void>;
  refreshSessions: (workspaceId: string) => Promise<SessionSummary[]>;
  createSession: (workspaceId?: string, title?: string) => Promise<SessionSummary | null>;
  selectSession: (workspaceId: string, sessionId: string) => Promise<void>;
  toggleSessionPin: (workspaceId: string, sessionId: string) => void;
  toggleSessionArchive: (workspaceId: string, sessionId: string) => void;
  submitTurn: (turn: string | SubmitTurnRequest) => Promise<boolean>;
  controlRun: (action: RunControlAction) => Promise<boolean>;
  resolveApproval: (approvalId: string, decision: ApprovalResolution | ApprovalDecision) => Promise<boolean>;
  submitClarification: (clarificationId: string, submission: ClarificationSubmission | string) => Promise<boolean>;
  /** Alias of `submitClarification`. */
  resolveClarification: (clarificationId: string, submission: ClarificationSubmission | string) => Promise<boolean>;
  rollbackCheckpoint: (checkpointId: string, confirmed?: boolean) => Promise<boolean>;
  executeSlashCommand: (cmd: string) => Promise<SlashCommandResult>;
  setActiveRightTab: (tab: RightTab) => void;
  setRightDrawerOpen: (open: boolean) => void;
  setActiveBottomTab: (tab: BottomTab) => void;
  setSettingsModalOpen: (tab: SettingsTab | null) => void;
  setRoutingMode: (mode: RoutingMode) => void;
  setApprovalPolicy: (policy: ApprovalPolicy) => void;
  setComposerMenu: (menu: ComposerMenu) => void;
  setTerminalCommand: (command: string) => void;
  refreshWorkspaceGit: (workspaceId?: string) => Promise<boolean>;
  runTerminalCommand: (command?: string) => Promise<boolean>;
  probeModels: (input: ProbeProviderModelsInput) => Promise<ProviderModelProbe>;
  applyEvent: (event: ServerEventEnvelope) => void;
  applySnapshot: (snapshot: SessionSnapshot, workspaceId?: string, sessionId?: string) => void;
  clearError: () => void;
}

export const DEFAULT_TERMINAL_COMMAND = "git status";

export interface StudioState extends SessionView, StudioActions {
  actions: StudioActions;
  workspace_id: string | null;
  session_id: string | null;
  activeWorkspaceId: string | null;
  activeSessionId: string | null;
  workspace: WorkspaceRecord | null;
  session: SessionSummary | null;
  workspaces: WorkspaceRecord[];
  sessionsByWorkspace: Readonly<Record<string, SessionSummary[]>>;
  sessions: SessionSummary[];
  activeRunCounts: Readonly<Record<string, number>>;
  activeRightTab: RightTab;
  rightDrawerOpen: boolean;
  activeBottomTab: BottomTab;
  settingsModalOpen: SettingsTab | null;
  routingMode: RoutingMode;
  approvalPolicy: ApprovalPolicy;
  composerMenu: ComposerMenu;
  confirmClearMemory: boolean;
  rollbackPreview: CheckpointRecord | null;
  connectionStatus: StreamStatus;
  runtimeStatus: StreamStatus;
  connectionError: string | null;
  error: string | null;
  submitting: boolean;
  /** Git and terminal state belong to the active workspace and are reset whenever it changes. */
  gitStatus: GitStatusResult | null;
  gitDiff: GitDiffResult | null;
  gitError: string | null;
  terminalCommand: string;
  terminalResult: WorkspaceCommandResult | null;
  terminalSessionId?: string | null;
  terminalBusy: boolean;
  /**
   * Counts the events after which the active workspace's files may have changed: `file.diff.updated`,
   * `checkpoint.restored` and a run reaching a terminal status. It only grows, so a file listing or preview
   * is stale whenever its value differs from the one it was loaded at.
   */
  workspaceFileRevision: number;
}

export interface StudioStore extends StudioActions {
  getSnapshot: () => StudioState;
  getState: () => StudioState;
  getSessionView: (workspaceId: string, sessionId: string) => SessionView;
  getApi: () => HivoApiClient | null;
  subscribe: (listener: () => void) => () => void;
}

const activeRunStatuses = new Set<RunStatus>(["running", "pausing", "paused", "waiting_clarification", "waiting_approval"]);
const terminalRunStatuses = new Set<RunStatus>(["completed", "verified", "already_verified", "failed", "failed_provider", "cancelled"]);
const roles = new Set<MessageRole>(["user", "assistant", "system", "tool"]);
const agentStates = new Set(["active", "waiting", "completed", "failed", "cancelled"]);
const workspaceKey = (workspaceId: string, sessionId: string) => JSON.stringify([workspaceId, sessionId]);
const SESSION_FLAGS_KEY = "hivo.studio.session-flags.v1";
const ACTIVE_CHAT_KEY = "hivo.studio.active-chat.v1";
const isTraceEvent = (event: ServerEventEnvelope) => !event.type.startsWith("message.") && event.type !== "session.snapshot";

export function isActiveRunStatus(status: RunStatus | undefined): boolean {
  return status !== undefined && activeRunStatuses.has(status);
}

export function isTerminalRunStatus(status: RunStatus | undefined): boolean {
  return status !== undefined && terminalRunStatuses.has(status);
}

export function studioCommandAvailability(
  spec: SlashCommandSpec,
  state: Pick<StudioState, "workspace_id" | "runStatus" | "checkpoints">,
): SlashCommandAvailability {
  const availability = evaluateSlashCommandAvailability(spec, {
    hasActiveWorkspace: state.workspace_id !== null,
    hasActiveRun: isActiveRunStatus(state.runStatus),
    hasCheckpoint: state.checkpoints.length > 0,
  });
  if (availability.enabled && spec.command === "/pause" && state.runStatus !== "running") {
    return { enabled: false, disabledReason: "Only a running run can be paused." };
  }
  if (availability.enabled && spec.command === "/resume" && state.runStatus !== "paused") {
    return { enabled: false, disabledReason: "Only a paused run can be resumed." };
  }
  return availability;
}

function emptyView(runStatus: RunStatus = "idle", runId: string | null = null): SessionView {
  return {
    messages: [], draftMessage: null, streamingDraft: null, stepRationale: null, plan: null, diffs: [], runModifiedFiles: null,
    approvals: [], clarifications: [], checkpoints: [], verifications: [], verificationStatus: null, agents: [], activeCount: 0,
    toolRecords: [], rationaleSteps: [], traceEvents: [], runStatus, runId, lastSeq: 0,
  };
}

/** A blank per-session view, for adapters that fold snapshots and events without a store. */
export const emptySessionView = emptyView;

const EMPTY_VIEW = emptyView();
const statusOf = (value: unknown): RunStatus | undefined => RUN_STATUSES.find((status) => status === value);
const verificationStatusOf = (value: unknown): VerificationStatus | undefined => VERIFICATION_STATUSES.find((status) => status === value);
const countActive = (agents: AgentActivity[]) => agents.filter((agent) => agent.state === "active").length;
function recordOf(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : null;
}
const text = (value: unknown): string | undefined => typeof value === "string" ? value : undefined;
const errorText = (error: unknown) => error instanceof Error ? error.message : "The local runtime request failed.";

function upsert<T, K extends keyof T>(items: T[], next: T, key: K): T[] {
  const index = items.findIndex((item) => item[key] === next[key]);
  if (index < 0) return [...items, next];
  return items.map((item, at) => at === index ? next : item);
}

function belongsTo(record: Record<string, unknown>, workspaceId: string, sessionId: string): boolean {
  return (record.workspace_id === undefined || record.workspace_id === workspaceId) &&
    (record.session_id === undefined || record.session_id === sessionId);
}

function messageFrom(event: ServerEventEnvelope, raw: Record<string, unknown>, fallback?: ChatMessage | null): ChatMessage | null {
  if (!belongsTo(raw, event.workspace_id, event.session_id)) return null;
  const role = raw.role ?? fallback?.role ?? (event.type === "message.completed" ? "assistant" : undefined);
  const id = text(raw.message_id) ?? text(event.payload.message_id) ?? fallback?.message_id;
  if (!id || !roles.has(role as MessageRole)) return null;
  return {
    message_id: id,
    workspace_id: event.workspace_id,
    session_id: event.session_id,
    run_id: text(raw.run_id) ?? event.run_id ?? fallback?.run_id ?? null,
    role: role as MessageRole,
    content: text(raw.content) ?? text(raw.text) ?? fallback?.content ?? "",
    client_message_id: text(raw.client_message_id) ?? fallback?.client_message_id ?? null,
    token_usage: (recordOf(raw.token_usage) as JsonObject | null) ?? fallback?.token_usage ?? null,
    created_at: text(raw.created_at) ?? fallback?.created_at ?? event.created_at,
  };
}

function setDraft(view: SessionView, draft: ChatMessage | null): void {
  view.draftMessage = draft;
  view.streamingDraft = draft ? { messageId: draft.message_id, content: draft.content } : null;
}

function setRunStatus(view: SessionView, status: RunStatus): void {
  view.runStatus = status;
  if (isTerminalRunStatus(status)) setDraft(view, null);
}

function applyMessages(view: SessionView, event: ServerEventEnvelope): void {
  const payload = event.payload;
  const raw = recordOf(payload.message) ?? payload;
  if (!belongsTo(raw, event.workspace_id, event.session_id)) return;
  const draft = view.draftMessage;
  const messageId = text(raw.message_id) ?? text(payload.message_id);
  const sameDraft = draft && (!event.run_id || !draft.run_id || event.run_id === draft.run_id) &&
    (!messageId || draft.message_id === messageId || draft.message_id.startsWith("draft:"));
  const finalMessage = messageId && view.messages.find((message) => message.message_id === messageId);
  const finishedRun = isTerminalRunStatus(view.runStatus) && eventBelongsToRun(view, event);

  if (event.type === "message.delta") {
    if (finishedRun || finalMessage || (draft && !sameDraft)) return;
    if (!draft && !messageId && event.run_id && view.messages.some((message) =>
      message.role === "assistant" && message.run_id === event.run_id)) return;
    const delta = text(payload.delta ?? payload.text ?? payload.content ?? payload.token ?? raw.delta ?? raw.content);
    if (delta === undefined) return;
    const next = messageFrom(event, {
      ...raw,
      message_id: messageId ?? draft?.message_id ?? `draft:${event.run_id ?? event.session_id}`,
      role: "assistant",
      content: (sameDraft ? draft.content : "") + delta,
    }, sameDraft ? draft : null);
    if (next) setDraft(view, next);
    return;
  }
  const message = messageFrom(event, raw, sameDraft && raw.role !== "user" ? draft : null);
  if (!message) return;
  if (event.type === "message.created" && message.role === "assistant" && !finalMessage) {
    if (!finishedRun) setDraft(view, { ...message, content: message.content || (sameDraft ? draft.content : "") });
    return;
  }
  view.messages = upsert(view.messages, message, "message_id");
  if (event.type === "message.completed" && sameDraft) setDraft(view, null);
}

/**
 * Run-scoped activity: reset agent, tool, and rationale projections between identified runs;
 * identified other-run activity events are excluded, and snapshots retain prior projections
 * only for the same run.
 */
function setRunId(view: SessionView, runId: string | null): void {
  if (view.runId === runId) return;
  const hadPriorRun = Boolean(runId && view.runId);
  if (hadPriorRun) {
    view.agents = [];
    view.activeCount = 0;
    view.stepRationale = null;
  }
  view.runId = runId;
  view.diffs = hadPriorRun ? view.diffs.filter((diff) => diff.state === "written" || diff.state === "verified") : [];
  view.runModifiedFiles = hadPriorRun ? [] : null;
  view.verifications = [];
  view.verificationStatus = null;
  view.toolRecords = [];
  view.rationaleSteps = [];
}

const MAX_TOOL_RECORDS = 500;
const MAX_RATIONALE_STEPS = 200;

function capped<T>(items: T[], limit: number): T[] {
  return items.length > limit ? items.slice(items.length - limit) : items;
}

function foldToolEvent(records: ToolRecord[], event: ServerEventEnvelope): ToolRecord[] | null {
  const payload = event.payload;
  const tool = recordOf(payload.tool_call) ?? recordOf(payload.execution) ?? payload;
  const id = text(tool.tool_call_id) ?? text(tool.call_id) ?? text(payload.tool_call_id);
  const name = text(tool.tool) ?? text(tool.tool_name) ?? text(tool.toolName) ?? text(tool.name) ?? text(payload.tool) ?? text(payload.name);
  if (!id || !name) return null;
  const existing = records.find((record) => record.tool_call_id === id);
  const completed = event.type === "tool.completed";
  const errorCode = completed ? text(tool.error_code) || text(payload.error_code) || null : existing?.error_code ?? null;
  const failed = completed && ((tool.ok ?? payload.ok) === false || errorCode !== null);
  const next: ToolRecord = {
    tool_call_id: id,
    tool: name,
    agent_id: text(tool.agent_id) ?? text(payload.agent_id) ?? existing?.agent_id ?? null,
    path: text(tool.path) ?? text(tool.rel_path) ?? text(tool.file_path) ?? text(tool.file) ?? text(payload.path) ?? existing?.path ?? null,
    // A replayed start must not move a finished call back to running.
    status: completed ? (failed ? "failed" : "completed") : existing && existing.status !== "running" ? existing.status : "running",
    error_code: errorCode,
    started_at: existing?.started_at ?? (completed ? null : event.created_at || null),
    completed_at: completed ? event.created_at || null : existing?.completed_at ?? null,
  };
  return capped(upsert(records, next, "tool_call_id"), MAX_TOOL_RECORDS);
}

function foldRationaleEvent(steps: RationaleStep[], event: ServerEventEnvelope): RationaleStep[] | null {
  const payload = event.payload;
  const summary = text(payload.summary) ?? text(payload.rationale) ?? text(payload.text);
  if (!summary?.trim()) return null;
  const next: RationaleStep = {
    id: text(payload.step_id) ?? text(payload.id) ?? (event.event_id || `${event.session_id}:${event.seq}`),
    summary,
    agent_id: text(payload.agent_id) ?? null,
    created_at: event.created_at,
  };
  return capped(upsert(steps, next, "id"), MAX_RATIONALE_STEPS);
}

type TraceRecords = Pick<SessionView, "toolRecords" | "rationaleSteps">;

function foldTraceRecords(view: TraceRecords, event: ServerEventEnvelope): TraceRecords | null {
  if (event.type === "tool.started" || event.type === "tool.completed") {
    const toolRecords = foldToolEvent(view.toolRecords, event);
    return toolRecords ? { toolRecords, rationaleSteps: view.rationaleSteps } : null;
  }
  if (event.type === "step.rationale") {
    const rationaleSteps = foldRationaleEvent(view.rationaleSteps, event);
    return rationaleSteps ? { toolRecords: view.toolRecords, rationaleSteps } : null;
  }
  return null;
}

const eventBelongsToRun = (view: Pick<SessionView, "runId">, event: ServerEventEnvelope): boolean => {
  const eventRunId = event.run_id ?? text(event.payload.run_id);
  return !view.runId || !eventRunId || eventRunId === view.runId;
};

/** Events after which a file listing, file content or preview of the workspace may no longer match the disk. */
function changesWorkspaceFiles(event: ServerEventEnvelope): boolean {
  switch (event.type) {
    case "file.diff.updated": case "checkpoint.restored": return true;
    case "run.status": return isTerminalRunStatus(statusOf(event.payload.status ?? event.payload.run_status));
    default: return false;
  }
}

/** Normalizes an `agent.status` record; the optional swarm fields are kept only when they have their documented type. */
function agentFrom(raw: Record<string, unknown>, existing: AgentActivity | undefined, state: AgentActivityState): AgentActivity {
  const next = { ...existing, ...raw, name: text(raw.name ?? raw.label) ?? existing?.name, state } as AgentActivity;
  for (const key of ["id", "role", "label", "kind", "updated_at"] as const) {
    const value = text(raw[key]) ?? existing?.[key];
    if (value === undefined) delete next[key]; else next[key] = value;
  }
  for (const key of ["parent_id", "current_action", "summary", "run_id"] as const) {
    const value = raw[key] === null ? null : text(raw[key]) ?? existing?.[key];
    if (value === undefined) delete next[key]; else next[key] = value;
  }
  const depth = typeof raw.depth === "number" && Number.isSafeInteger(raw.depth) && raw.depth >= 0 ? raw.depth : existing?.depth;
  if (depth === undefined) delete next.depth; else next.depth = depth;
  const files = Array.isArray(raw.target_files)
    ? raw.target_files.filter((file): file is string => typeof file === "string") : existing?.target_files;
  if (files === undefined) delete next.target_files; else next.target_files = files;
  const changed = Array.isArray(raw.changed_files)
    ? raw.changed_files.filter((file): file is string => typeof file === "string") : existing?.changed_files;
  if (changed === undefined) delete next.changed_files; else next.changed_files = changed;
  if (!agentStates.has(String(next.status))) delete next.status;
  return next;
}

function reduceEvent(previous: SessionView, event: ServerEventEnvelope): SessionView {
  const view = { ...previous };
  const payload = event.payload;
  const eventRunId = event.run_id ?? text(payload.run_id);
  const belongsToCurrentRun = !view.runId || !eventRunId || eventRunId === view.runId;
  const belongs = (record: Record<string, unknown>) => belongsTo(record, event.workspace_id, event.session_id);
  if (!event.ephemeral) view.lastSeq = event.seq;
  switch (event.type) {
    case "message.created": case "message.delta": case "message.completed":
      applyMessages(view, event);
      break;
    case "run.status": {
      const status = statusOf(payload.status ?? payload.run_status);
      if (status) {
        setRunId(view, eventRunId ?? view.runId);
        setRunStatus(view, status);
        view.verificationStatus = verificationStatusOf(payload.verification_status) ?? view.verificationStatus;
        if (Array.isArray(payload.modified_files)) {
          const reported = payload.modified_files.filter((file): file is string => typeof file === "string");
          view.runModifiedFiles = Array.from(new Set([...(view.runModifiedFiles ?? []), ...reported]));
        } else if (typeof payload.file_changes === "number" && payload.file_changes === 0 && !view.runModifiedFiles?.length) {
          view.runModifiedFiles = [];
        }
      }
      break;
    }
    case "step.rationale":
      if (belongsToCurrentRun) view.stepRationale = text(payload.rationale ?? payload.summary ?? payload.text) ?? view.stepRationale;
      break;
    case "plan.updated": {
      const plan = recordOf(payload.plan) ?? payload;
      if (typeof plan.plan_id === "string" && Array.isArray(plan.tasks) && belongs(plan)) view.plan = plan as unknown as PlanSnapshot;
      break;
    }
    case "file.diff.updated": {
      if (!belongsToCurrentRun) break;
      const file = recordOf(payload.diff ?? payload.file) ?? payload;
      if (Array.isArray(payload.diffs)) {
        const incoming = payload.diffs as unknown as FileDiffRecord[];
        view.diffs = incoming;
        view.runModifiedFiles = incoming.filter((diff) => diff.state === "written" || diff.state === "verified").map((diff) => diff.path);
      } else if (typeof file.path === "string" && belongs(file)) {
        const record = file as unknown as FileDiffRecord;
        view.diffs = upsert(view.diffs, record, "path");
        if (record.state === "written" || record.state === "verified") {
          view.runModifiedFiles = Array.from(new Set([...(view.runModifiedFiles ?? []), record.path]));
        }
      }
      break;
    }
    case "approval.requested": case "approval.resolved": {
      const approval = recordOf(payload.approval ?? payload.request) ?? payload;
      if (typeof approval.approval_id === "string" && belongs(approval)) {
        const existing = view.approvals.find((record) => record.approval_id === approval.approval_id);
        view.approvals = upsert(view.approvals, { ...existing, ...approval } as unknown as ApprovalRequestRecord, "approval_id");
      }
      break;
    }
    case "clarification.requested": case "clarification.resolved": {
      const clarification = recordOf(payload.clarification ?? payload.request) ?? payload;
      if (typeof clarification.clarification_id === "string" && belongs(clarification)) {
        const existing = view.clarifications.find((record) => record.clarification_id === clarification.clarification_id);
        view.clarifications = upsert(view.clarifications, { ...existing, ...clarification } as ClarificationRecord, "clarification_id");
      }
      break;
    }
    case "checkpoint.created": case "checkpoint.restored": {
      const checkpoint = recordOf(payload.checkpoint) ?? payload;
      if (typeof checkpoint.checkpoint_id === "string" && belongs(checkpoint)) {
        const existing = view.checkpoints.find((record) => record.checkpoint_id === checkpoint.checkpoint_id);
        view.checkpoints = upsert(view.checkpoints, {
          ...existing, ...checkpoint, paths: checkpoint.paths ?? checkpoint.files ?? checkpoint.target_files ?? existing?.paths,
          ...(event.type === "checkpoint.restored" ? { restored: true } : {}),
        } as CheckpointRecord, "checkpoint_id");
      }
      break;
    }
    case "verification.updated": {
      if (!belongsToCurrentRun) break;
      const check = recordOf(payload.check ?? payload.verification) ?? payload;
      view.verificationStatus = verificationStatusOf(payload.verification_status ?? check.verification_status) ?? view.verificationStatus;
      const checks = payload.checks ?? payload.verifications ?? check.checks;
      if (Array.isArray(checks)) view.verifications = checks as unknown as VerificationCheckRecord[];
      else if (typeof check.check_id === "string" && belongs(check)) {
        view.verifications = upsert(view.verifications, check as unknown as VerificationCheckRecord, "check_id");
      }
      break;
    }
    case "agent.status": {
      const agent = recordOf(payload.agent) ?? payload;
      const agentRunId = text(agent.run_id);
      if (!belongsToCurrentRun || (view.runId && agentRunId && agentRunId !== view.runId)) break;
      const state = agent.state ?? agent.status;
      if (typeof agent.agent_id === "string" && typeof state === "string" && agentStates.has(state) && belongs(agent)) {
        const existing = view.agents.find((entry) => entry.agent_id === agent.agent_id);
        const scopedAgent = eventRunId ? { ...agent, run_id: eventRunId } : agent;
        view.agents = upsert(view.agents, agentFrom(scopedAgent, existing, state as AgentActivityState), "agent_id");
        view.activeCount = countActive(view.agents);
      }
      break;
    }
  }
  if (belongsToCurrentRun) Object.assign(view, foldTraceRecords(view, event));
  if (isTraceEvent(event)) view.traceEvents = [...view.traceEvents, event];
  return view;
}

/** A `session.snapshot` event carries the session summary flat, so a title at the top level is the session's new title. */
function flatSessionSummary(snapshot: SessionSnapshot, workspaceId: string, sessionId: string): SessionSummary | undefined {
  const title = text(snapshot.title);
  if (!title?.trim()) return undefined;
  const raw = recordOf(snapshot);
  const createdAt = text(raw?.created_at);
  const updatedAt = text(raw?.updated_at);
  return {
    session_id: sessionId, workspace_id: workspaceId, title,
    ...(createdAt ? { created_at: createdAt } : {}), ...(updatedAt ? { updated_at: updatedAt } : {}),
  };
}

/** Folds a REST snapshot into a session view; null when the snapshot is stale or belongs to another chat. */
export function viewFromSnapshot(
  previous: SessionView, snapshot: SessionSnapshot, workspaceId: string, sessionId: string,
): SessionView | null {
  const summary = snapshot.session;
  if (!belongsTo(snapshot as Record<string, unknown>, workspaceId, sessionId) ||
    (summary && (summary.workspace_id !== workspaceId || summary.session_id !== sessionId))) return null;
  const cursor = snapshot.last_event_seq ?? snapshot.last_seq ?? snapshot.seq;
  if (cursor !== undefined ? cursor < previous.lastSeq : previous.lastSeq > 0) return null;
  const messages = snapshot.messages?.filter((message) => message.workspace_id === workspaceId && message.session_id === sessionId);
  const agents = snapshot.agents ?? snapshot.active_agents?.flatMap((record) => {
    const state = record.state ?? record.status;
    return state && agentStates.has(state) ? [agentFrom({ ...record }, undefined, state)] : [];
  });
  const runId = snapshot.run === null ? null : snapshot.run?.run_id ?? snapshot.run_id ?? summary?.run_id ?? summary?.active_run_id ?? previous.runId;
  const sameRun = runId === previous.runId;
  const rawRun = recordOf(snapshot.run);
  const snapshotModified = Array.isArray(rawRun?.modified_files)
    ? rawRun.modified_files.filter((file): file is string => typeof file === "string")
    : typeof rawRun?.file_changes === "number" && rawRun.file_changes === 0 ? [] : undefined;
  const next: SessionView = {
    ...previous,
    messages: messages ?? previous.messages,
    plan: snapshot.plan === undefined ? previous.plan : snapshot.plan,
    diffs: snapshot.diffs ?? (sameRun ? previous.diffs : previous.diffs.filter((diff) => diff.state === "written" || diff.state === "verified")),
    runModifiedFiles: snapshotModified !== undefined
      ? (sameRun && previous.runModifiedFiles ? Array.from(new Set([...previous.runModifiedFiles, ...snapshotModified])) : snapshotModified)
      : (sameRun ? previous.runModifiedFiles ?? null : null),
    approvals: snapshot.approvals?.filter((approval) => approval.workspace_id === workspaceId && approval.session_id === sessionId) ?? previous.approvals,
    clarifications: snapshot.clarifications ?? previous.clarifications,
    checkpoints: snapshot.checkpoints?.map((record) => ({ ...record, paths: record.paths ?? record.files ?? record.target_files })) ?? previous.checkpoints,
    verifications: snapshot.verifications ?? snapshot.verification ?? (sameRun ? previous.verifications : []),
    verificationStatus: verificationStatusOf(snapshot.run?.verification_status) ?? (sameRun ? previous.verificationStatus : null),
    agents: agents ?? (sameRun ? previous.agents : []),
    activeCount: agents ? countActive(agents) : sameRun ? previous.activeCount : 0,
    stepRationale: sameRun ? previous.stepRationale : null,
    toolRecords: sameRun ? previous.toolRecords : [],
    rationaleSteps: sameRun ? previous.rationaleSteps : [],
    traceEvents: snapshot.trace_events?.filter((event) => event.workspace_id === workspaceId && event.session_id === sessionId) ?? previous.traceEvents,
    runId,
    runStatus: statusOf(snapshot.run?.status ?? snapshot.run_status ?? snapshot.status ?? summary?.run_status ?? summary?.status) ?? previous.runStatus,
    lastSeq: cursor ?? previous.lastSeq,
  };
  const draft = next.draftMessage;
  if (isTerminalRunStatus(next.runStatus) || (draft && messages?.some((message) => message.message_id === draft.message_id ||
    (draft.message_id.startsWith("draft:") && message.role === "assistant" && message.run_id === draft.run_id)))) {
    setDraft(next, null);
  }
  if (snapshot.trace_events) {
    for (const event of [...next.traceEvents].sort((left, right) => left.seq - right.seq)) {
      if (eventBelongsToRun(next, event)) Object.assign(next, foldTraceRecords(next, event));
    }
  }
  return next;
}

/** Folds one stream event into a session view; null when the event changes nothing. */
export function viewFromEvent(previous: SessionView, event: ServerEventEnvelope): SessionView | null {
  if (!event.ephemeral && event.seq <= previous.lastSeq) {
    // Replayed history never overwrites the canonical snapshot; it only completes the trace and its derived records.
    if (!isTraceEvent(event) || previous.traceEvents.some((entry) => entry.seq === event.seq)) return null;
    const records = eventBelongsToRun(previous, event) ? foldTraceRecords(previous, event) : null;
    return { ...previous, ...records, traceEvents: [...previous.traceEvents, event].sort((a, b) => a.seq - b.seq) };
  }
  if (event.type === "session.snapshot") {
    const snapshot = recordOf(event.payload.snapshot) ?? event.payload;
    return viewFromSnapshot(previous, { ...snapshot, last_seq: snapshot.last_seq ?? event.seq } as SessionSnapshot, event.workspace_id, event.session_id);
  }
  return reduceEvent(previous, event);
}

interface SessionFlags { pinned?: boolean; archived?: boolean }
function loadSessionFlags(): Record<string, SessionFlags> {
  try {
    const saved: unknown = JSON.parse(globalThis.localStorage.getItem(SESSION_FLAGS_KEY) ?? "{}");
    return Object.fromEntries(Object.entries(recordOf(saved) ?? {}).flatMap(([key, value]) => {
      const flags = recordOf(value);
      return flags ? [[key, {
        pinned: typeof flags.pinned === "boolean" ? flags.pinned : undefined,
        archived: typeof flags.archived === "boolean" ? flags.archived : undefined,
      }]] : [];
    }));
  } catch { return {}; }
}

/**
 * Single UI state authority: runtime APIs own SQLite and workspace access, not this store.
 * Sequence-watermarked SSE events reconcile with snapshots without replacing newer state.
 */
export function createStudioStore(initialApi?: HivoApiClient): StudioStore {
  let api = initialApi ?? null;
  let initialization: Promise<void> | null = null;
  let connectionEpoch = 0;
  let selectionEpoch = 0;
  let runtimeError: string | null = null;
  const listeners = new Set<() => void>();
  const views = new Map<string, SessionView>();
  const streams = new Map<string, { handle?: SessionStreamHandle }>();
  const streamStatuses = new Map<string, StreamStatus>();
  const streamErrors = new Map<string, string>();
  const streamObservers = new Map<string, Set<() => void>>();
  const hydrating = new Map<string, Promise<void>>();
  const sessionListRequests = new Map<string, Promise<SessionSummary[]>>();
  const submitting = new Set<string>();
  const resolvingApprovals = new Set<string>();
  const resolvingClarifications = new Set<string>();
  const flags = loadSessionFlags();
  /**
   * Workspace-generation guards discard stale Git and terminal results across workspace
   * switches; request and connection epochs also reject superseded asynchronous work.
   */
  // Each counter invalidates older in-flight work: the generation changes with the active workspace, the request
  // counters with every new git refresh or terminal run.
  let workspaceGeneration = 0;
  let gitRequest = 0;
  let terminalRequest = 0;
  let state: StudioState;

  function publish(patch: Partial<StudioState> = {}): void {
    let next = { ...state, ...patch };
    if (next.workspace_id !== state.workspace_id) {
      ++workspaceGeneration;
      ++gitRequest;
      ++terminalRequest;
      next = { ...next, gitStatus: null, gitDiff: null, gitError: null, terminalResult: null, terminalSessionId: null, terminalBusy: false };
    }
    const workspaceId = next.workspace_id;
    const sessionId = next.session_id;
    const key = workspaceId && sessionId ? workspaceKey(workspaceId, sessionId) : null;
    const sessions = workspaceId ? next.sessionsByWorkspace[workspaceId] ?? [] : [];
    state = {
      ...next, ...(key ? views.get(key) ?? EMPTY_VIEW : EMPTY_VIEW),
      activeWorkspaceId: workspaceId, activeSessionId: sessionId, sessions,
      session: sessions.find((entry) => entry.session_id === sessionId) ?? null,
      workspace: next.workspaces.find((entry) => entry.workspace_id === workspaceId) ?? null,
      connectionStatus: (key ? streamStatuses.get(key) : undefined) ?? next.runtimeStatus,
      connectionError: (key ? streamErrors.get(key) : undefined) ?? runtimeError,
      submitting: key ? submitting.has(key) : false,
    };
    if (api && getActiveHivoClient() === api) setActiveHivoWorkspaceId(workspaceId);
    for (const listener of listeners) listener();
  }

  function active(workspaceId: string, sessionId?: string): boolean {
    return workspaceId === state.workspace_id && (sessionId === undefined || sessionId === state.session_id);
  }

  function currentIds(): { workspaceId: string; sessionId: string; key: string } | null {
    return state.workspace_id && state.session_id ? {
      workspaceId: state.workspace_id, sessionId: state.session_id, key: workspaceKey(state.workspace_id, state.session_id),
    } : null;
  }
  const keyIsActive = (key: string) => currentIds()?.key === key;

  function requireApi(): HivoApiClient {
    if (!api) throw new Error("Connect to the local runtime first.");
    return api;
  }

  function patchSessions(workspaceId: string, sessions: SessionSummary[]): void {
    publish({
      sessionsByWorkspace: { ...state.sessionsByWorkspace, [workspaceId]: sessions },
      activeRunCounts: { ...state.activeRunCounts, [workspaceId]: sessions.filter((session) =>
        isActiveRunStatus(session.run_status ?? session.status)).length },
    });
  }

  function withFlags(session: SessionSummary): SessionSummary {
    const preferences = flags[workspaceKey(session.workspace_id, session.session_id)];
    return { ...session, pinned: preferences?.pinned ?? session.pinned ?? false, archived: preferences?.archived ?? session.archived ?? false };
  }

  function saveSession(session: SessionSummary): void {
    const sessions = state.sessionsByWorkspace[session.workspace_id] ?? [];
    const prior = sessions.find((entry) => entry.session_id === session.session_id);
    patchSessions(session.workspace_id, upsert(sessions, withFlags({ ...prior, ...session }), "session_id"));
  }

  function getView(workspaceId: string, sessionId: string): SessionView {
    return views.get(workspaceKey(workspaceId, sessionId)) ?? EMPTY_VIEW;
  }

  /** Stores the view and publishes it; returns whether listeners were notified. */
  function changeView(workspaceId: string, sessionId: string, value: SessionView): boolean {
    views.set(workspaceKey(workspaceId, sessionId), value);
    const session = state.sessionsByWorkspace[workspaceId]?.find((entry) => entry.session_id === sessionId);
    const firstPrompt = (!session?.title || session.title === "New chat")
      ? value.messages.find((message) => message.role === "user")?.content.split(/\r?\n/, 1)[0].slice(0, 100)
      : undefined;
    if (session && (firstPrompt || value.runStatus !== (session.run_status ?? session.status ?? "idle") ||
      value.runId !== (session.run_id ?? session.active_run_id ?? null))) {
      saveSession({ ...session, ...(firstPrompt ? { title: firstPrompt } : {}), run_status: value.runStatus, run_id: value.runId });
      return true;
    }
    if (!active(workspaceId, sessionId)) return false;
    publish();
    return true;
  }

  function refreshSessions(workspaceId: string): Promise<SessionSummary[]> {
    const existing = sessionListRequests.get(workspaceId);
    if (existing) return existing;
    const epoch = connectionEpoch;
    const request = (async () => {
      const sessions = await requireApi().listSessions(workspaceId);
      if (epoch !== connectionEpoch) return [];
      const merged = new Map((state.sessionsByWorkspace[workspaceId] ?? []).map((session) => [session.session_id, session]));
      for (const session of sessions) {
        if (session.workspace_id !== workspaceId || !session.session_id) continue;
        const view = views.get(workspaceKey(workspaceId, session.session_id));
        merged.set(session.session_id, withFlags({ ...merged.get(session.session_id), ...session,
          ...(view?.lastSeq ? { run_status: view.runStatus, run_id: view.runId } : {}),
        }));
      }
      const result = Array.from(merged.values());
      patchSessions(workspaceId, result);
      return result;
    })().finally(() => { if (epoch === connectionEpoch) sessionListRequests.delete(workspaceId); });
    sessionListRequests.set(workspaceId, request);
    return request;
  }

  function applySnapshot(snapshot: SessionSnapshot, workspaceId?: string, sessionId?: string): void {
    const nested = snapshot.session;
    const wid = workspaceId ?? nested?.workspace_id ?? snapshot.workspace_id;
    const sid = sessionId ?? nested?.session_id ?? snapshot.session_id;
    if (!wid || !sid) return;
    const next = viewFromSnapshot(getView(wid, sid), snapshot, wid, sid);
    if (!next) return;
    const summary = nested ?? flatSessionSummary(snapshot, wid, sid);
    if (summary) {
      views.set(workspaceKey(wid, sid), next);
      const preview = summary.title === "New chat" ? next.messages.find((message) => message.role === "user")?.content.split(/\r?\n/, 1)[0].slice(0, 100) : undefined;
      saveSession({ ...summary, title: preview || summary.title, run_status: next.runStatus, run_id: next.runId });
    } else changeView(wid, sid, next);
  }

  function applyEvent(event: ServerEventEnvelope): void {
    if (!event.workspace_id || !event.session_id) return;
    const { workspace_id: wid, session_id: sid } = event;
    const previous = getView(wid, sid);
    if (event.type === "session.snapshot" && (event.ephemeral || event.seq > previous.lastSeq)) {
      const snapshot = recordOf(event.payload.snapshot) ?? event.payload;
      applySnapshot({ ...snapshot, last_seq: snapshot.last_seq ?? event.seq } as SessionSnapshot, wid, sid);
      return;
    }
    const next = viewFromEvent(previous, event);
    if (!next) return;
    // Replays behind the snapshot cursor are history the snapshot already shows, and another workspace's files are not on screen.
    const live = event.ephemeral || event.seq > previous.lastSeq;
    const filesChanged = live && changesWorkspaceFiles(event) && (state.workspace_id === null || wid === state.workspace_id);
    // The bump rides along with the view's own notification when there is one.
    if (filesChanged) state = { ...state, workspaceFileRevision: state.workspaceFileRevision + 1 };
    if (!changeView(wid, sid, next) && filesChanged) publish();
  }

  function closeStream(key: string): void {
    const stream = streams.get(key);
    streams.delete(key);
    streamStatuses.delete(key);
    streamErrors.delete(key);
    stream?.handle?.close();
  }

  function pruneStreams(): void {
    for (const key of streams.keys()) {
      if (!keyIsActive(key) && !submitting.has(key) && !isActiveRunStatus(views.get(key)?.runStatus)) closeStream(key);
    }
  }

  function hydrate(workspaceId: string, sessionId: string): Promise<void> {
    const key = workspaceKey(workspaceId, sessionId);
    if (streams.has(key)) return Promise.resolve();
    const prior = hydrating.get(key);
    if (prior) return prior;
    const epoch = connectionEpoch;
    const task = (async () => {
      const client = requireApi();
      // Replay durable trace events not included in the REST snapshot without replacing its canonical view.
      const before = getView(workspaceId, sessionId);
      const resumeSeq = before.traceEvents.at(-1)?.seq ?? 0;
      streamStatuses.set(key, "connecting");
      streamErrors.delete(key);
      if (keyIsActive(key)) publish();
      const snapshot = await client.getSessionSnapshot(sessionId);
      if (epoch !== connectionEpoch) return;
      applySnapshot(snapshot, workspaceId, sessionId);
      if (!keyIsActive(key) && !submitting.has(key) && !isActiveRunStatus(views.get(key)?.runStatus)) return;
      // The client can report status synchronously, before it returns the handle.
      const stream: { handle?: SessionStreamHandle } = {};
      streams.set(key, stream);
      const isCurrentStream = () => epoch === connectionEpoch && streams.get(key) === stream;
      try {
        const handle = client.connectSessionStream(sessionId, {
          workspaceId,
          lastSeq: resumeSeq,
          onEvent: (event) => {
            if (!isCurrentStream() || event.workspace_id !== workspaceId || event.session_id !== sessionId) return;
            applyEvent(event);
          },
          onStatus: (status) => {
            if (!isCurrentStream()) return;
            if (status === "connected") streamErrors.delete(key);
            if (status === "error") streams.delete(key);
            streamStatuses.set(key, status);
            for (const listener of streamObservers.get(key) ?? []) listener();
            if (keyIsActive(key)) publish();
          },
          onError: (error) => {
            if (!isCurrentStream()) return;
            streamErrors.set(key, errorText(error));
            if (keyIsActive(key)) publish();
          },
        });
        if (isCurrentStream()) stream.handle = handle;
        else handle.close();
      } catch (error) {
        if (!isCurrentStream()) return;
        streams.delete(key);
        throw error;
      }
    })().catch((error: unknown) => {
      if (epoch !== connectionEpoch) return;
      streamStatuses.set(key, "error");
      streamErrors.set(key, errorText(error));
      for (const listener of streamObservers.get(key) ?? []) listener();
      if (keyIsActive(key)) publish();
    }).finally(() => { if (epoch === connectionEpoch) hydrating.delete(key); });
    hydrating.set(key, task);
    return task;
  }

  function projectSession(workspaceId: string, sessionId: string | null): Promise<void> {
    if (sessionId) {
      const key = workspaceKey(workspaceId, sessionId);
      const session = state.sessionsByWorkspace[workspaceId]?.find((entry) => entry.session_id === sessionId);
      if (!views.has(key)) views.set(key, emptyView(session?.run_status ?? session?.status, session?.run_id ?? session?.active_run_id));
    }
    if (state.workspaces.some((workspace) => workspace.workspace_id === workspaceId)) {
      try { globalThis.localStorage.setItem(ACTIVE_CHAT_KEY, JSON.stringify({ workspaceId, sessionId })); } catch { /* Storage is optional. */ }
    }
    publish({ workspace_id: workspaceId, session_id: sessionId, error: null, rollbackPreview: null });
    pruneStreams();
    return sessionId && api ? hydrate(workspaceId, sessionId) : Promise.resolve();
  }

  async function finishWorkspaceSelection(workspaceId: string, selection: number): Promise<void> {
    try {
      const sessions = await refreshSessions(workspaceId);
      if (selection !== selectionEpoch) return;
      const next = sessions.filter((session) => !session.archived)
        .sort((left, right) => (right.updated_at ?? right.created_at ?? "").localeCompare(left.updated_at ?? left.created_at ?? ""))[0];
      if (next && !state.session_id) await projectSession(workspaceId, next.session_id);
    } catch (error) {
      if (selection === selectionEpoch) publish({ error: errorText(error) });
    }
  }

  function initialize(): Promise<void> {
    if (initialization) return initialization;
    const epoch = connectionEpoch;
    const initialSelection = selectionEpoch;
    initialization = (async () => {
      runtimeError = null;
      publish({ runtimeStatus: "connecting" });
      try {
        const client = initialApi ?? new HivoApiClient(await getRuntimeConnection());
        const [health, workspaces] = await Promise.all([client.getHealth(), client.listWorkspaces()]);
        if (epoch !== connectionEpoch) return;
        if (health.ok === false) throw new Error("The local runtime health check did not pass.");
        api = client;
        setActiveHivoClient(client);
        publish({ workspaces, runtimeStatus: "connected", error: null });
        await Promise.allSettled(workspaces.map((workspace) => refreshSessions(workspace.workspace_id)));
        if (epoch !== connectionEpoch) return;
        const selected = currentIds();
        if (selected) await hydrate(selected.workspaceId, selected.sessionId);
        else if (selectionEpoch === initialSelection && !state.workspace_id) {
          let saved: Record<string, unknown> | null = null;
          try { saved = recordOf(JSON.parse(globalThis.localStorage.getItem(ACTIVE_CHAT_KEY) ?? "null")); } catch { /* Storage is optional. */ }
          const workspaceId = text(saved?.workspaceId);
          if (workspaceId && workspaces.some((workspace) => workspace.workspace_id === workspaceId)) {
            const candidates = (state.sessionsByWorkspace[workspaceId] ?? []).filter((entry) => !entry.archived);
            const entry = candidates.find((candidate) => candidate.session_id === saved?.sessionId) ?? candidates[0];
            await projectSession(workspaceId, entry?.session_id ?? null);
          }
        }
      } catch (error) {
        if (epoch === connectionEpoch) {
          runtimeError = errorText(error);
          publish({ runtimeStatus: "error" });
        }
      }
    })().finally(() => { if (epoch === connectionEpoch) initialization = null; });
    return initialization;
  }

  function disconnect(): void {
    ++connectionEpoch;
    ++selectionEpoch;
    initialization = null;
    hydrating.clear();
    sessionListRequests.clear();
    for (const key of streams.keys()) closeStream(key);
    streamStatuses.clear();
    streamErrors.clear();
    runtimeError = null;
    // Previews are blob URLs owned by the client; nothing can reload them once the runtime is gone.
    if (api && typeof api.clearPreviewUrls === "function") api.clearPreviewUrls();
    if (api && getActiveHivoClient() === api) setActiveHivoClient(null);
    publish({ runtimeStatus: "disconnected", terminalBusy: false });
    for (const observers of streamObservers.values()) for (const listener of observers) listener();
  }

  async function openWorkspace(path: string): Promise<WorkspaceRecord | null> {
    const value = path.trim();
    if (!value) return null;
    const selection = ++selectionEpoch;
    try {
      const workspace = await requireApi().openWorkspace(value);
      publish({ workspaces: upsert(state.workspaces, workspace, "workspace_id") });
      if (selection === selectionEpoch) {
        if (!active(workspace.workspace_id)) await projectSession(workspace.workspace_id, null);
        await finishWorkspaceSelection(workspace.workspace_id, selection);
      }
      return workspace;
    } catch (error) {
      if (selection === selectionEpoch) publish({ error: errorText(error) });
      return null;
    }
  }

  async function selectWorkspace(workspaceId: string): Promise<void> {
    if (active(workspaceId)) return;
    const selection = ++selectionEpoch;
    await projectSession(workspaceId, null);
    await finishWorkspaceSelection(workspaceId, selection);
  }

  async function selectSession(workspaceId: string, sessionId: string): Promise<void> {
    ++selectionEpoch;
    await projectSession(workspaceId, sessionId);
  }

  async function createSession(workspaceId = state.workspace_id ?? undefined, title?: string): Promise<SessionSummary | null> {
    if (!workspaceId) { publish({ error: "Select a workspace first." }); return null; }
    const selection = ++selectionEpoch;
    try {
      const session = await requireApi().createSession(workspaceId, title);
      if (session.workspace_id !== workspaceId || !session.session_id) throw new Error("The new chat belongs to another workspace.");
      saveSession(session);
      if (selection === selectionEpoch) await projectSession(workspaceId, session.session_id);
      return session;
    } catch (error) {
      if (selection === selectionEpoch) publish({ error: errorText(error) });
      return null;
    }
  }

  function toggleFlag(workspaceId: string, sessionId: string, flag: keyof SessionFlags): void {
    const session = state.sessionsByWorkspace[workspaceId]?.find((entry) => entry.session_id === sessionId);
    if (!session) return;
    const key = workspaceKey(workspaceId, sessionId);
    const value = !session[flag];
    flags[key] = { ...flags[key], [flag]: value };
    try { globalThis.localStorage.setItem(SESSION_FLAGS_KEY, JSON.stringify(flags)); } catch { /* Storage is optional. */ }
    saveSession({ ...session, [flag]: value });
    if (flag === "archived" && value && active(workspaceId, sessionId)) {
      ++selectionEpoch;
      const next = state.sessions.find((entry) => entry.session_id !== sessionId && !entry.archived);
      void projectSession(workspaceId, next?.session_id ?? null);
    }
  }

  async function submitTurn(turn: string | SubmitTurnRequest): Promise<boolean> {
    const message = typeof turn === "string" ? turn.trim() : turn.message.trim();
    if (!message) return false;
    if (!state.session_id && state.workspace_id) {
      const created = await createSession(state.workspace_id);
      if (!created || !active(created.workspace_id, created.session_id)) return false;
    }
    const ids = currentIds();
    if (!ids || submitting.has(ids.key) || isActiveRunStatus(state.runStatus)) return false;
    const request: SubmitTurnRequest = typeof turn === "string" ? {
      client_message_id: globalThis.crypto.randomUUID(), message, mode: state.routingMode, approval_policy: state.approvalPolicy,
    } : turn;
    const initial = getView(ids.workspaceId, ids.sessionId);
    submitting.add(ids.key);
    publish({ error: null });
    try {
      await hydrate(ids.workspaceId, ids.sessionId);
      const ready = await new Promise<boolean>((resolve) => {
        const observers = streamObservers.get(ids.key) ?? new Set<() => void>();
        const finish = (connected: boolean) => {
          observers.delete(check);
          if (!observers.size) streamObservers.delete(ids.key);
          clearTimeout(timeout);
          resolve(connected);
        };
        const check = () => {
          const status = streamStatuses.get(ids.key);
          if (status === "connected" || status === "error" || state.runtimeStatus === "disconnected") finish(status === "connected");
        };
        const timeout = setTimeout(() => finish(false), 3_000);
        observers.add(check);
        streamObservers.set(ids.key, observers);
        check();
      });
      if (!ready) throw new Error("The chat is not connected to the runtime. Reconnect and try again.");
      const accepted = await requireApi().submitTurn(ids.sessionId, request);
      const view = getView(ids.workspaceId, ids.sessionId);
      const next = { ...view };
      if (accepted.message?.workspace_id === ids.workspaceId && accepted.message.session_id === ids.sessionId) {
        next.messages = upsert(next.messages, accepted.message, "message_id");
      }
      if (!accepted.deduplicated && view.runId === initial.runId && view.runStatus === initial.runStatus) {
        setRunId(next, accepted.run_id);
        setRunStatus(next, statusOf(accepted.run_status ?? accepted.status) ?? "running");
      }
      changeView(ids.workspaceId, ids.sessionId, next);
      if (!streams.has(ids.key)) void hydrate(ids.workspaceId, ids.sessionId);
      return true;
    } catch (error) {
      if (keyIsActive(ids.key)) publish({ error: errorText(error) });
      return false;
    } finally {
      submitting.delete(ids.key);
      if (keyIsActive(ids.key)) publish();
    }
  }

  async function inActiveSession(
    run: (client: HivoApiClient, ids: NonNullable<ReturnType<typeof currentIds>>) => Promise<void>,
  ): Promise<boolean> {
    const ids = currentIds();
    if (!ids) { publish({ error: "Select a chat first." }); return false; }
    try {
      publish({ error: null });
      await run(requireApi(), ids);
      return true;
    } catch (error) {
      if (keyIsActive(ids.key)) publish({ error: errorText(error) });
      return false;
    }
  }

  function controlRun(action: RunControlAction): Promise<boolean> {
    const runId = state.runId;
    if (!runId || !isActiveRunStatus(state.runStatus)) {
      publish({ error: "No active run." });
      return Promise.resolve(false);
    }
    return inActiveSession(async (client, ids) => {
      const initial = getView(ids.workspaceId, ids.sessionId);
      const result = await client.controlRun(ids.sessionId, action);
      const view = getView(ids.workspaceId, ids.sessionId);
      const status = statusOf(result?.run_status ?? result?.status);
      if (status && view.runStatus === initial.runStatus && view.runId === runId) {
        const next = { ...view };
        setRunStatus(next, status);
        changeView(ids.workspaceId, ids.sessionId, next);
      }
    });
  }

  function resolveOnce(inFlight: Set<string>, id: string, run: Parameters<typeof inActiveSession>[0]): Promise<boolean> {
    const key = JSON.stringify([state.workspace_id, state.session_id, id]);
    if (inFlight.has(key)) return Promise.resolve(false);
    inFlight.add(key);
    return inActiveSession(run).finally(() => { inFlight.delete(key); });
  }

  function resolveApproval(approvalId: string, decision: ApprovalResolution | ApprovalDecision): Promise<boolean> {
    const approval = state.approvals.find((record) => record.approval_id === approvalId);
    if (!approval) return Promise.resolve(false);
    return resolveOnce(resolvingApprovals, approvalId, async (client, ids) => {
      await client.resolveApproval(ids.sessionId, approvalId, typeof decision === "string" ? {
        decision, plan_hash: approval.plan_hash, workspace_state_hash: approval.workspace_state_hash,
      } : decision);
    });
  }

  function submitClarification(clarificationId: string, submission: ClarificationSubmission | string): Promise<boolean> {
    if (!state.clarifications.some((entry) => entry.clarification_id === clarificationId)) return Promise.resolve(false);
    return resolveOnce(resolvingClarifications, clarificationId, async (client, ids) => {
      await client.submitClarification(ids.sessionId, clarificationId, submission);
    });
  }

  function rollbackCheckpoint(checkpointId: string, confirmed = false): Promise<boolean> {
    const checkpoint = state.checkpoints.find((entry) => entry.checkpoint_id === checkpointId);
    if (!checkpoint) return Promise.resolve(false);
    if (!confirmed) {
      publish({ rollbackPreview: checkpoint, activeBottomTab: "diff" });
      return Promise.resolve(true);
    }
    return inActiveSession(async (client, ids) => {
      await client.rollbackCheckpoint(ids.sessionId, checkpointId);
      if (keyIsActive(ids.key)) publish({ rollbackPreview: null, activeBottomTab: "diff" });
    });
  }

  async function executeSlashCommand(input: string): Promise<SlashCommandResult> {
    const [command, argument] = input.trim().toLowerCase().split(/\s+/, 2);
    const spec = SLASH_COMMANDS.find((entry) => entry.command === command);
    if (!spec) return { handled: false, ok: false, disabledReason: "Unknown slash command." };
    const available = studioCommandAvailability(spec, state);
    if (!available.enabled) {
      publish({ error: available.disabledReason });
      return { handled: true, ok: false, disabledReason: available.disabledReason };
    }
    let ok = true;
    switch (spec.command) {
      case "/plan": case "/todo": actions.setActiveRightTab("plan"); break;
      case "/live": actions.setActiveRightTab("live"); break;
      case "/trace": actions.setActiveRightTab("trace"); break;
      case "/diff": actions.setActiveBottomTab("diff"); break;
      case "/memory": actions.setSettingsModalOpen("memory"); break;
      case "/clear-memory": publish({ settingsModalOpen: "memory", confirmClearMemory: true }); break;
      case "/models": actions.setSettingsModalOpen("providers"); break;
      case "/doctor": actions.setSettingsModalOpen("doctor"); break;
      case "/mode": {
        const mode = ROUTING_MODES.find((entry) => entry === argument);
        if (mode) actions.setRoutingMode(mode);
        else if (!argument) publish({ composerMenu: "mode", error: null });
        else {
          const error = "Unknown routing mode.";
          publish({ error });
          return { handled: true, ok: false, disabledReason: error };
        }
        break;
      }
      case "/access": actions.setSettingsModalOpen("providers"); break;
      case "/pause": ok = await controlRun("pause"); break;
      case "/resume": ok = await controlRun("resume"); break;
      case "/cancel": ok = await controlRun("cancel"); break;
      case "/rollback": {
        actions.setActiveBottomTab("diff");
        const checkpoint = [...state.checkpoints].reverse().sort((left, right) =>
          (right.created_at ?? "").localeCompare(left.created_at ?? ""))[0];
        if (checkpoint) ok = await rollbackCheckpoint(checkpoint.checkpoint_id, false);
        break;
      }
      case "/new": ok = (await createSession()) !== null; break;
    }
    return { handled: true, ok };
  }

  async function refreshWorkspaceGit(workspaceId: string | undefined = state.workspace_id ?? undefined): Promise<boolean> {
    const client = api;
    if (!client || !workspaceId || workspaceId !== state.workspace_id) return false;
    if (typeof client.getGitStatus !== "function" || typeof client.getGitDiff !== "function") return false;
    const generation = workspaceGeneration;
    const epoch = connectionEpoch;
    const request = ++gitRequest;
    const isCurrent = () => request === gitRequest && generation === workspaceGeneration &&
      epoch === connectionEpoch && state.workspace_id === workspaceId;
    try {
      const [status, diff] = await Promise.allSettled([client.getGitStatus(workspaceId), client.getGitDiff(workspaceId)]);
      if (!isCurrent()) return false;
      const failure = [status, diff].find((result): result is PromiseRejectedResult => result.status === "rejected");
      publish({
        gitStatus: status.status === "fulfilled" ? status.value : null,
        gitDiff: diff.status === "fulfilled" ? diff.value : null,
        gitError: failure ? errorText(failure.reason) : null,
      });
      return failure === undefined;
    } catch (error) {
      if (isCurrent()) publish({ gitStatus: null, gitDiff: null, gitError: errorText(error) });
      return false;
    }
  }

  async function runTerminalCommand(command?: string): Promise<boolean> {
    const value = (command ?? state.terminalCommand).trim();
    const workspaceId = state.workspace_id;
    if (!value || state.terminalBusy) return false;
    if (!workspaceId) { publish({ error: "Select a workspace first." }); return false; }
    const client = api;
    if (!client) { publish({ error: "Connect to the local runtime first." }); return false; }
    if (typeof client.runWorkspaceCommand !== "function") {
      publish({ error: "This runtime cannot run workspace commands." });
      return false;
    }
    const generation = workspaceGeneration;
    const epoch = connectionEpoch;
    const request = ++terminalRequest;
    const executedSessionId = state.session_id;
    const isCurrent = () => request === terminalRequest && generation === workspaceGeneration &&
      epoch === connectionEpoch && state.workspace_id === workspaceId;
    publish({ terminalCommand: value, terminalBusy: true, error: null });
    try {
      const result = await client.runWorkspaceCommand(workspaceId, value);
      if (!isCurrent()) return false;
      publish({ terminalResult: result, terminalSessionId: executedSessionId, terminalBusy: false });
      if (/^git(?:\s|$)/i.test(value)) void refreshWorkspaceGit(workspaceId);
      return true;
    } catch (error) {
      if (isCurrent()) publish({ terminalBusy: false, error: errorText(error) });
      return false;
    }
  }

  async function probeModels(input: ProbeProviderModelsInput): Promise<ProviderModelProbe> {
    const failed = (error: string): ProviderModelProbe => ({
      valid: false, provider_type: input.provider_type, base_url: input.base_url, models: [], error,
    });
    try {
      const client = requireApi();
      if (typeof client.probeProviderModels !== "function") return failed("This runtime cannot list provider models.");
      return await client.probeProviderModels(input);
    } catch (error) {
      return failed(errorText(error));
    }
  }

  const actions: StudioActions = {
    initialize, connect: initialize, disconnect, openWorkspace, selectWorkspace, refreshSessions, createSession, selectSession,
    toggleSessionPin: (workspaceId, sessionId) => toggleFlag(workspaceId, sessionId, "pinned"),
    toggleSessionArchive: (workspaceId, sessionId) => toggleFlag(workspaceId, sessionId, "archived"),
    submitTurn, controlRun, resolveApproval, submitClarification, resolveClarification: submitClarification,
    rollbackCheckpoint, executeSlashCommand,
    setActiveRightTab: (activeRightTab) => publish({ activeRightTab, rightDrawerOpen: true }),
    setRightDrawerOpen: (rightDrawerOpen) => publish({ rightDrawerOpen }),
    setActiveBottomTab: (activeBottomTab) => publish({ activeBottomTab }),
    setSettingsModalOpen: (settingsModalOpen) => publish({ settingsModalOpen, confirmClearMemory: false }),
    setRoutingMode: (routingMode) => publish({ routingMode, composerMenu: null, error: null }),
    setApprovalPolicy: (approvalPolicy) => publish({ approvalPolicy, composerMenu: null }),
    setComposerMenu: (composerMenu) => publish({ composerMenu }),
    setTerminalCommand: (terminalCommand) => publish({ terminalCommand }),
    refreshWorkspaceGit, runTerminalCommand, probeModels,
    applyEvent, applySnapshot,
    clearError: () => publish({ error: null }),
  };
  state = {
    ...EMPTY_VIEW, ...actions, actions,
    workspace_id: null, session_id: null, activeWorkspaceId: null, activeSessionId: null, workspace: null, session: null,
    workspaces: [], sessions: [], sessionsByWorkspace: {}, activeRunCounts: {},
    activeRightTab: "live", rightDrawerOpen: false, activeBottomTab: "Closed", settingsModalOpen: null,
    routingMode: "auto", approvalPolicy: "auto_safe", composerMenu: null, confirmClearMemory: false, rollbackPreview: null,
    connectionStatus: "disconnected", runtimeStatus: "disconnected", connectionError: null, error: null, submitting: false,
    gitStatus: null, gitDiff: null, gitError: null, terminalCommand: DEFAULT_TERMINAL_COMMAND, terminalResult: null,
    terminalSessionId: null, terminalBusy: false, workspaceFileRevision: 0,
  };
  return {
    ...actions, getSnapshot: () => state, getState: () => state, getSessionView: getView, getApi: () => api,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
}

const StudioContext = createContext<StudioStore | null>(null);

export interface StudioStoreProviderProps {
  store?: StudioStore;
  api?: HivoApiClient;
  children: ReactNode;
}

export function StudioStoreProvider({ store, api, children }: StudioStoreProviderProps) {
  const [owned] = useState(() => store ?? createStudioStore(api));
  return createElement(StudioContext.Provider, { value: store ?? owned }, children);
}

export const StudioProvider = StudioStoreProvider;

export function useStudioStoreApi(): StudioStore {
  const store = useContext(StudioContext);
  if (!store) throw new Error("Studio components must be mounted inside StudioStoreProvider.");
  return store;
}

export function useStudioStore(): StudioState;
export function useStudioStore<T>(selector: (state: StudioState) => T): T;
export function useStudioStore<T>(selector?: (state: StudioState) => T): StudioState | T {
  const store = useStudioStoreApi();
  const state = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
  return selector ? selector(state) : state;
}

export function useStudioActions(): StudioActions {
  return useStudioStoreApi();
}

export type {
  AgentActivity, CheckpointRecord, ClarificationRecord, GitDiffResult, GitStatusResult, ProbeProviderModelsInput,
  ProviderModelProbe, SessionSnapshot, SessionSummary, WorkspaceCommandResult,
} from "../api/client";
