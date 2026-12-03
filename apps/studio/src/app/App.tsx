import {
  Archive, ArrowUp, Bot, ChevronDown, ChevronRight, ClipboardList, Code2, Copy, Diff, FileText,
  FolderOpen, FolderTree, GitBranch, Globe, Languages, ListTodo, LoaderCircle, MessageSquarePlus,
  PanelLeft, Pause, Pin, Play, RefreshCw, RotateCcw, Settings, ShieldCheck, Square, Stethoscope,
  TerminalSquare, ToggleLeft, ToggleRight, Trash2, Workflow, X,
} from "lucide-react";
import { Fragment, memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties, KeyboardEvent, MouseEvent, PointerEvent, ReactNode, RefObject } from "react";
import { createPortal } from "react-dom";
import type {
  AgentRiskRef, AgentRuntimeSession, AgentRuntimeSwarmNode, AgentWorkJournalEntry, AgentWorkStatus,
  EvidenceRef, PatchChangeStats, ProviderFailureDetails, RunMode, WorkerSpec, WorkOrder,
} from "@hivo/protocol";
import type { CheckpointRecord, HivoApiClient, ProviderModelInfo, SessionSummary, StreamStatus, WorkspaceCommandResult } from "../api/client";
import { WORKSPACE_PATH_EXAMPLE, getProviderSecretStatus, isTauriDesktop, openExternalSafe, pickWorkspaceFolder, saveProviderSecret } from "../api/tauriBridge";
import type { ActivityDrawerProps, RunAgentActivity } from "../features/activity/ActivityDrawer";
import { AdvancedTracingView, activityObject, activityString, eventsForRun, redactClientSecrets, toolsFromEvents, traceText } from "../features/activity/AdvancedTracingView";
import { ApprovalAndClarificationCards } from "../features/activity/ApprovalAndClarificationCards";
import type { ApprovalAndClarificationCardsProps, PendingClarification } from "../features/activity/ApprovalAndClarificationCards";
import { TodoPlanView, VerificationBadge } from "../features/activity/TodoPlanView";
import type { PlanEditRequest } from "../features/activity/TodoPlanView";
import { defaultClientMessageId } from "../features/chat/Composer";
import { filterSlashCommands, isSlashPaletteQuery, slashItemName } from "../features/chat/SlashPalette";
import { FileAndDiffDrawer, isAllowedPreviewUrl } from "../features/files/FileAndDiffDrawer";
import type { CheckpointSummary, FileContentState } from "../features/files/FileAndDiffDrawer";
import { CLOUD_PRESETS, SettingsAndMemoryModal, normalizeDoctorReport } from "../features/settings/SettingsAndMemoryModal";
import type { CloudPreset, StudioModelSettings, StudioModelSettingsUpdate } from "../features/settings/SettingsAndMemoryModal";
import { AGENT_ACTIVITY_STATES, APPROVAL_POLICIES, ROUTING_MODES, SLASH_COMMANDS, VERIFICATION_STATUSES } from "../protocol/types";
import type {
  ApprovalPolicy, ApprovalRequestRecord, JsonObject, JsonValue, PlanSnapshot, PlanTaskItem, ProjectMemoryEntry,
  RoutingMode, ServerEventEnvelope, SlashCommandSpec, SubmitTurnRequest, VerificationStatus, WorkspaceRecord,
} from "../protocol/types";
import { StudioProvider, isActiveRunStatus, studioCommandAvailability, useStudioStore, useStudioStoreApi } from "../store/studioStore";
import type { RightTab, StudioState, StudioStore } from "../store/studioStore";
import { buildPrimaryActivityItems, describeCurrentStep, describeNextProgressStep } from "./activityStream";
import type { ActivityStreamItem } from "./activityStream";
import { projectStudioStateToOrchCodeSession } from "./orchcodeProjection";
import type { ProjectedOrchCodeSession } from "./orchcodeProjection";
import { buildReasoningTimeline, isArabicReasoningSession } from "./reasoningTimeline";
import type { ReasoningTimelineItem } from "./reasoningTimeline";
import { SwarmDock } from "./SwarmDock";

const MAX_VISIBLE_PROJECT_SESSIONS = 5;
const DEFAULT_COMPOSER_SCALE = 0.78;
const MIN_COMPOSER_SCALE = 0.55;
const MAX_COMPOSER_SCALE = 1.35;
const COMPOSER_SCALE_STEP = 0.1;
const DEFAULT_SIDEBAR_WIDTH = 320;
const MIN_SIDEBAR_WIDTH = 248;
const MAX_SIDEBAR_WIDTH = 520;
const COLLAPSED_SIDEBAR_WIDTH = 72;
const COMPOSER_SCALE_KEY = "hivo.composerScale";
const RTL_TEXT_MODE_KEY = "hivo.rtlTextMode";
const SIDEBAR_WIDTH_KEY = "hivo.sidebarWidth";
const COLLAPSED_PROJECTS_KEY = "hivo.collapsedProjects";
const PET_VISIBLE_KEY = "hivo.petVisible";

const TOOLBAR_COMMANDS = [
  ["/plan", ClipboardList], ["/todo", ListTodo], ["/diff", Diff], ["/live", Workflow],
  ["/trace", GitBranch], ["/pause", Pause], ["/rollback", RotateCcw], ["/memory", FileText],
  ["/doctor", Stethoscope], ["/models", Settings],
] as const;

const ACCESS_LABEL: Record<ApprovalPolicy, string> = {
  auto_safe: "Bounded", plan_approval: "Plan approval", autopilot: "Full access",
};
const ACCESS_DETAIL: Record<ApprovalPolicy, string> = {
  auto_safe: "Run safe actions inside the workspace. Higher-risk changes ask first.",
  plan_approval: "Review the plan before any files change.",
  autopilot: "Run without prompts within the workspace fence. Runtime safety checks still apply.",
};
const ROUTING_LABEL: Record<RoutingMode, string> = {
  auto: "Auto", chat: "Chat", inspect: "Inspect", single_file: "Single file",
  hybrid: "Hybrid", swarm: "Swarm", plan_first: "Plan first",
};

export interface AppProps {
  store?: StudioStore;
}

export function App({ store }: AppProps = {}) {
  return <StudioProvider store={store}><OrchCodeStudioInner /></StudioProvider>;
}

const SKIPPED_DIRECTORIES = new Set([".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"]);
const MAX_TREE_FILES = 1500;
const MAX_TREE_DEPTH = 6;

const DEFAULT_MODEL_SETTINGS: StudioModelSettings = {
  cloud_preset: null,
  ollama_base_url: "http://127.0.0.1:11434",
  worker_model: "qwen2.5-coder:3b",
};

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function str(value: JsonValue | undefined): string | undefined {
  return typeof value === "string" ? value : undefined;
}

function normalizePreset(value: string | undefined): CloudPreset | undefined {
  if (!value) return undefined;
  const key = value.trim().toLowerCase().replace(/-/g, "_");
  if (key === "ollama" || key === "local" || key === "local_only") return "local_only";
  return CLOUD_PRESETS.find((preset) => preset === key);
}

function jsonObject(value: JsonValue | undefined): JsonObject | undefined {
  return value && typeof value === "object" && !Array.isArray(value) ? value : undefined;
}

type ModelSettings = StudioModelSettings & { cloud_base_url?: string };

function modelSettingsFrom(raw: JsonObject): ModelSettings {
  const cloud = jsonObject(raw.cloud_planner ?? raw.orchestrator);
  const ollama = jsonObject(raw.ollama);
  const preset = str(raw.cloud_preset) ?? str(raw.orchestrator_provider) ?? str(raw.preset) ?? str(raw.provider);
  return {
    cloud_preset: raw.mode === "local_only" ? "local_only" : normalizePreset(preset) ?? null,
    cloud_model: str(cloud?.model) ?? str(raw.cloud_model) ?? str(raw.orchestrator_model),
    cloud_configured: cloud?.configured === true,
    cloud_base_url: str(cloud?.base_url) ?? str(raw.cloud_base_url),
    ollama_base_url: str(raw.ollama_base_url) ?? str(ollama?.base_url) ?? str(raw.ollama_url) ?? DEFAULT_MODEL_SETTINGS.ollama_base_url,
    worker_model: str(raw.worker_model) ?? str(ollama?.model) ?? str(raw.ollama_model) ?? DEFAULT_MODEL_SETTINGS.worker_model,
  };
}

function verificationOverall(
  checks: readonly { status: VerificationStatus }[],
  runStatus: string,
): VerificationStatus | undefined {
  if (runStatus === "already_verified") return "already_verified";
  if (checks.length === 0) return undefined;
  const statuses = checks.map((check) => check.status);
  if (statuses.includes("verified_failed")) return "verified_failed";
  if (statuses.includes("verification_unavailable")) return "verification_unavailable";
  if (statuses.includes("running")) return "running";
  if (statuses.includes("not_run")) return "not_run";
  return statuses.every((status) => status === "already_verified") ? "already_verified" : "verified_passed";
}

function checkpointSummary(record: CheckpointRecord): CheckpointSummary {
  return {
    checkpoint_id: record.checkpoint_id,
    label: record.label ?? record.summary ?? record.checkpoint_id,
    created_at: record.created_at ?? "",
    paths: record.paths ?? record.files ?? record.target_files,
    user_modified_paths: record.user_modified_paths,
  };
}

interface PlanDraft {
  planId: string;
  baseHash: string;
  edits: number;
  tasks: PlanTaskItem[];
}

function planWithDraft(plan: PlanSnapshot | null, draft: PlanDraft | null): PlanSnapshot | null {
  if (!plan || !draft || draft.planId !== plan.plan_id || draft.baseHash !== plan.plan_hash) return plan;
  return { ...plan, tasks: draft.tasks, revision: plan.revision + draft.edits, approved: false };
}

function ProjectNavigation({ store, state, workspacePath, onPathChange, pathInputRef, openingWorkspace, onOpenWorkspace,
  onPickWorkspace, onOpenExplorer }: {
  store: StudioStore;
  state: StudioState;
  workspacePath: string;
  onPathChange: (path: string | null) => void;
  pathInputRef: RefObject<HTMLInputElement | null>;
  openingWorkspace: boolean;
  onOpenWorkspace: (path: string) => Promise<void>;
  onPickWorkspace: () => Promise<void>;
  onOpenExplorer: (workspace: WorkspaceRecord) => void;
}) {
  const [storedCollapsedProjects, setCollapsedProjects] = usePreference<string[]>(COLLAPSED_PROJECTS_KEY, []);
  const collapsedProjects = Array.isArray(storedCollapsedProjects) ? storedCollapsedProjects : [];
  const [expandedProjects, setExpandedProjects] = useState<string[]>([]);
  const [archiveOpen, setArchiveOpen] = useState(false);
  const workspaces = useMemo(() => [...state.workspaces].sort((a, b) =>
    Number(b.workspace_id === state.activeWorkspaceId) - Number(a.workspace_id === state.activeWorkspaceId) ||
    (b.last_opened_at ?? "").localeCompare(a.last_opened_at ?? "")), [state.workspaces, state.activeWorkspaceId]);
  const changedAt = (entry: SessionSummary) => entry.updated_at ?? entry.created_at ?? "";
  const archivedSessions = useMemo(() => Object.values(state.sessionsByWorkspace).flat().filter((entry) => entry.archived)
    .sort((a, b) => changedAt(b).localeCompare(changedAt(a))), [state.sessionsByWorkspace]);
  const allProjectsCollapsed = workspaces.length > 0 && workspaces.every((project) => collapsedProjects.includes(project.workspace_id));
  const expand = (id: string) => setCollapsedProjects(collapsedProjects.filter((entry) => entry !== id));
  const toggle = (id: string) => setCollapsedProjects(collapsedProjects.includes(id)
    ? collapsedProjects.filter((entry) => entry !== id) : [...collapsedProjects, id]);
  function newChat(workspaceId = state.activeWorkspaceId) {
    if (!workspaceId) { void onPickWorkspace(); return; }
    expand(workspaceId);
    onPathChange(null);
    void store.createSession(workspaceId);
  }
  function restore(entry: SessionSummary) {
    store.toggleSessionArchive(entry.workspace_id, entry.session_id);
    expand(entry.workspace_id);
    onPathChange(null);
    void store.selectSession(entry.workspace_id, entry.session_id);
  }

  return (
    <aside className="project-sidebar" aria-label="Projects and chats" data-testid="project-sidebar">
      <div className="sidebar-top">
        <button className="sidebar-link" onClick={() => newChat()} title="Start a new chat" type="button">
          <MessageSquarePlus size={17} /><span>New chat</span>
        </button>
      </div>
      <section className="sidebar-section">
        <form className="workspace-open-row" onSubmit={(event) => { event.preventDefault(); void onOpenWorkspace(workspacePath); }}>
          <input ref={pathInputRef} value={workspacePath} onChange={(event) => onPathChange(event.target.value)}
            aria-label="Workspace path" placeholder={WORKSPACE_PATH_EXAMPLE} autoComplete="off" dir="ltr" spellCheck={false} />
          <button type="button" className="frame-icon-button" onClick={() => void onPickWorkspace()} title="Pick workspace folder"
            aria-label="Open workspace" disabled={openingWorkspace}><FolderOpen size={16} /></button>
        </form>
        <div className="sidebar-section-header">
          <span>Projects</span>
          <div className="sidebar-section-actions">
            <button type="button" className="frame-icon-button" onClick={() => setCollapsedProjects(allProjectsCollapsed ? [] : workspaces.map((item) => item.workspace_id))}
              aria-label={allProjectsCollapsed ? "Expand all projects" : "Collapse all projects"}
              title={allProjectsCollapsed ? "Expand all projects" : "Collapse all projects"} disabled={!workspaces.length}>
              {allProjectsCollapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
            </button>
            <button type="button" className="frame-icon-button" onClick={() => newChat()} title="Start a new chat"><MessageSquarePlus size={14} /></button>
          </div>
        </div>
        {workspaces.length ? (
          <div className="project-groups">
            {workspaces.map((project) => {
              const id = project.workspace_id;
              const isActive = id === state.activeWorkspaceId;
              const isCollapsed = collapsedProjects.includes(id);
              const sessionsExpanded = expandedProjects.includes(id);
              const sessions = (state.sessionsByWorkspace[id] ?? []).filter((entry) => !entry.archived)
                .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)) || changedAt(b).localeCompare(changedAt(a)));
              const displayedSessions = sessionsExpanded ? sessions : sessions.slice(0, MAX_VISIBLE_PROJECT_SESSIONS);
              return (
                <section key={id} className={`project-group ${isActive ? "active-project-group" : ""} ${isCollapsed ? "collapsed-project-group" : ""}`}>
                  <div className="project-group-header" title={project.path}>
                    <button className="project-group-main" type="button" aria-label={project.name} aria-current={isActive ? "true" : undefined}
                      aria-expanded={!isCollapsed} onClick={() => {
                        if (isActive) toggle(id);
                        else { onPathChange(null); expand(id); void store.selectWorkspace(id); }
                      }}>
                      <div className="project-group-title">
                        {isCollapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                        <FolderOpen size={15} /><strong dir="auto">{project.name}</strong>
                      </div>
                      <small>{isActive ? state.gitStatus?.branch ?? "active" : formatRelativeDate(project.last_opened_at ?? "")}</small>
                    </button>
                    <div className="project-group-actions">
                      <button type="button" className="frame-icon-button" title={`Explore files in ${project.name}`} onClick={() => onOpenExplorer(project)}>
                        <FolderTree size={14} />
                      </button>
                      <button type="button" className="frame-icon-button" title={`New chat in ${project.name}`} onClick={() => newChat(id)}>
                        <MessageSquarePlus size={14} />
                      </button>
                    </div>
                  </div>
                  {!isCollapsed && (displayedSessions.length ? (
                    <div className="project-session-list" role="list" aria-label={`Chats in ${project.name}`}>
                      {displayedSessions.map((entry) => {
                        const isActiveSession = isActive && entry.session_id === state.activeSessionId;
                        const title = entry.title?.trim() || "New chat";
                        const runStatus = entry.run_status ?? entry.status;
                        return (
                          <div key={entry.session_id} role="listitem" className={`project-session-item ${isActiveSession ? "active-session-item" : ""} ${entry.pinned ? "pinned-session-item" : ""}`}>
                            <button type="button" className="project-session-main" aria-label={title} aria-current={isActiveSession ? "true" : undefined}
                              title={title} onClick={() => {
                                if (isActiveSession) store.setRightDrawerOpen(true);
                                else { onPathChange(null); void store.selectSession(id, entry.session_id); }
                              }}>
                              <span className="project-session-title-wrap">
                                <span className="project-session-title" dir="auto">{truncateLabel(title)}</span>
                                <small className="project-session-workspace">{project.name}</small>
                              </span>
                            </button>
                            <button type="button" className="project-session-pin" title={entry.pinned ? "Unpin chat" : "Pin chat"}
                              aria-label={entry.pinned ? "Unpin chat" : "Pin chat"} aria-pressed={Boolean(entry.pinned)}
                              onClick={() => store.toggleSessionPin(id, entry.session_id)}><Pin size={13} /></button>
                            <button type="button" className="project-session-archive" title="Archive chat" aria-label="Archive chat"
                              onClick={() => store.toggleSessionArchive(id, entry.session_id)}><Trash2 size={13} /></button>
                            <small className="project-session-age">{isActiveRunStatus(runStatus) ? humanizeRuntimeStatus(runStatus!) : formatRelativeDate(changedAt(entry))}</small>
                          </div>
                        );
                      })}
                      {sessions.length > MAX_VISIBLE_PROJECT_SESSIONS && (
                        <button className="project-session-show-more" type="button" aria-expanded={sessionsExpanded}
                          onClick={() => setExpandedProjects((list) => sessionsExpanded ? list.filter((entry) => entry !== id) : [...list, id])}>
                          {sessionsExpanded ? "Show less" : "Show more"}
                        </button>
                      )}
                    </div>
                  ) : <div className="sidebar-empty">No chats yet for this project.</div>)}
                </section>
              );
            })}
          </div>
        ) : <div className="sidebar-empty">Your active workspace will appear here.</div>}
      </section>
      <div className="sidebar-bottom">
        <button className="sidebar-settings" onClick={() => setArchiveOpen((current) => !current)} title="Archived chats" type="button" aria-expanded={archiveOpen}>
          <Archive size={16} /><span>Archive</span>{archivedSessions.length ? <small>{archivedSessions.length}</small> : null}
        </button>
        {archiveOpen && (
          <div className="archive-panel">
            {archivedSessions.length ? archivedSessions.map((entry) => (
              <div className="archive-session-row" key={`${entry.workspace_id}:${entry.session_id}`}>
                <button type="button" className="archive-session-main" onClick={() => restore(entry)} title="Restore and open archived chat">
                  <span>{entry.title || "New chat"}</span>
                  <small>{workspaces.find((project) => project.workspace_id === entry.workspace_id)?.name ?? "Workspace"} ? {formatRelativeDate(changedAt(entry))}</small>
                </button>
                <button type="button" className="frame-icon-button archive-restore-button" onClick={() => restore(entry)} title="Restore chat"><RotateCcw size={13} /></button>
              </div>
            )) : <div className="sidebar-empty archive-empty">No archived chats.</div>}
          </div>
        )}
        <button type="button" className="sidebar-settings" onClick={() => store.setSettingsModalOpen("providers")} title="Settings">
          <Settings size={16} /><span>Settings</span>
        </button>
      </div>
    </aside>
  );
}

const ThreadEntry = memo(function ThreadEntry({ id, role, content, createdAt, agentName, workspacePath, rtlTextMode, onOpenFileReference, streaming = false }: {
  id: string;
  role: AgentRuntimeSession["messages"][number]["role"];
  content: string;
  createdAt?: string;
  agentName: string;
  workspacePath: string;
  rtlTextMode: boolean;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
  streaming?: boolean;
}) {
  return (
    <div className={`thread-entry ${role}`}>
      {role !== "user" && (
        <div className="thread-entry-header"><div className="thread-entry-label">{role === "assistant" ? agentName : "System"}</div></div>
      )}
      <div className={role === "user" ? "thread-entry-bubble user-bubble" : `animated-markdown ${streaming ? "is-streaming" : ""}`}
        data-testid="message-bubble" data-role={role} data-message-id={id} data-streaming={streaming ? "true" : undefined}
        dir={streaming ? "auto" : rtlTextMode ? "rtl" : "auto"}>
        {streaming ? (
          <div className="thread-entry-body markdown-message streaming-message-body"><div className="streaming-message-text">{content}</div></div>
        ) : <MessageMarkdown text={content} workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} />}
      </div>
      {!streaming && (
        <div className="thread-entry-footer"><span>{createdAt ? formatMessageTime(createdAt) : ""}</span><CopyMessageButton text={content} /></div>
      )}
    </div>
  );
});

function ThreadFeed({ session, streamStatus, connectionState, lastEventAt, onOpenActivity, onOpenDiff, onOpenFiles, onOpenApprovals,
  onOpenPreview, onOpenFileReference, rtlTextMode, agentPanel, approvalProps, showInlineApprovals, visible }: {
  session: ProjectedOrchCodeSession | null;
  streamStatus: StreamStatus;
  connectionState: "connected" | "disconnected";
  lastEventAt?: string;
  onOpenActivity: () => void;
  onOpenDiff: () => void;
  onOpenFiles: () => void;
  onOpenApprovals: () => void;
  onOpenPreview: () => void;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
  rtlTextMode: boolean;
  agentPanel: AgentSidePanelModel;
  approvalProps: DecisionCardsProps;
  showInlineApprovals: boolean;
  visible: boolean;
}) {
  const threadFeedRef = useRef<HTMLDivElement>(null);
  const scrollToLatest = useCallback(() => {
    const feed = threadFeedRef.current;
    if (feed) feed.scrollTop = feed.scrollHeight;
  }, []);
  useLayoutEffect(scrollToLatest, [scrollToLatest, session?.messages, session?.streamingText, session?.streamingMessageId]);
  useEffect(() => {
    const feed = threadFeedRef.current;
    if (!feed || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(scrollToLatest);
    observer.observe(feed);
    return () => observer.disconnect();
  }, [scrollToLatest]);

  const entries: ReactNode[] = [];
  if (session) {
    const common = { agentName: session.agentName, workspacePath: session.workspacePath, rtlTextMode, onOpenFileReference };
    const lastUser = session.messages.map((message) => message.role).lastIndexOf("user");
    const tail = session.streamingMessageId === null && session.messages.at(-1)?.role === "assistant" ? session.messages.at(-1) : undefined;
    session.messages.forEach((message, index) => {
      if (message === tail) return;
      entries.push(<ThreadEntry key={`message:${message.id}`} {...common} {...message} />);
      if (index === lastUser) entries.push(<ReasoningTimelineView key="inline-timeline" session={session} mode="inline" onOpenActivity={onOpenActivity} />);
    });
    const inspectOnly = session.runMode === "inspect_only";
    const hasPendingDecision = Boolean(approvalProps.approvals?.length || approvalProps.clarifications.length);
    if (hasPendingDecision || (!inspectOnly && session.previewRecommendation)) {
      entries.push(<PrimaryActionCard key="primary-action" session={session} approvalProps={approvalProps}
        showInlineApprovals={showInlineApprovals} onOpenApprovals={onOpenApprovals} onOpenPreview={onOpenPreview} onOpenActivity={onOpenActivity} />);
    }
    if (!inspectOnly) {
      entries.push(
        <Fragment key="run-detail-cards">
          <RecursiveThoughtChain session={session} onOpenActivity={onOpenActivity} />
          {agentPanel.agents.length > 0 && <InlineAgentOverview agents={agentPanel.agents} onOpenActivity={onOpenActivity} />}
          <InlineActivityFeed items={buildPrimaryActivityItems(session).slice(-4)} />
          <CodeChangesCard session={session} patchStats={getSessionPatchStats(session)} onOpenActivity={onOpenFiles} onOpenDiff={onOpenDiff} />
          <CompactCommandCallout session={session} onOpenActivity={onOpenActivity} />
          {!session.previewRecommendation && <CompactOutcomeCallout session={session} onOpenPreview={onOpenPreview} onOpenFileReference={onOpenFileReference} />}
          <RunResultCard session={session} onOpenPreview={onOpenPreview} />
        </Fragment>,
      );
      if (connectionState === "disconnected") entries.push(<CurrentStepCard key="current-step" session={session}
        currentStep={describeCurrentStep(session, connectionState)} canReconnect={streamStatus === "reconnecting"} onOpenActivity={onOpenActivity} />);
    }
    if (session.streamingMessageId !== null) {
      // The completed message reuses this key and paints its full text in the same commit.
      entries.push(<ThreadEntry key={`message:${session.streamingMessageId}`} {...common}
        id={session.streamingMessageId} role="assistant" content={session.streamingText} streaming />);
    } else if (tail) {
      entries.push(<ThreadEntry key={`message:${tail.id}`} {...common} {...tail} />);
    }
  }

  return (
    <div ref={threadFeedRef} className={`thread-feed ${rtlTextMode ? "rtl-text-mode" : ""}`} data-testid="thread-scroll"
      role="log" aria-label="Conversation" aria-relevant="additions text" hidden={!visible}>
      {session && <SessionTruthStrip session={session} connectionState={connectionState} sseState={streamStatus} lastEventAt={lastEventAt} />}
      {entries}
    </div>
  );
}

interface DecisionCardsProps extends Omit<ApprovalAndClarificationCardsProps, "clarification"> {
  clarifications: PendingClarification[];
}

function DecisionCards({ clarifications, ...props }: DecisionCardsProps) {
  const [first, ...rest] = clarifications;
  return (
    <>
      <ApprovalAndClarificationCards {...props} clarification={first} />
      {rest.map((clarification) => <ApprovalAndClarificationCards key={clarification.clarification_id}
        clarification={clarification} onClarify={props.onClarify} />)}
    </>
  );
}

function PrimaryActionCard({ session, approvalProps, showInlineApprovals, onOpenApprovals, onOpenPreview, onOpenActivity }: {
  session: AgentRuntimeSession;
  approvalProps: DecisionCardsProps;
  showInlineApprovals: boolean;
  onOpenApprovals: () => void;
  onOpenPreview: () => void;
  onOpenActivity: () => void;
}) {
  if (approvalProps.approvals?.length || approvalProps.clarifications.length) {
    return (
      <ActionCard title={approvalProps.clarifications.length ? "Plan clarification needed" : "Review required"}
        message="The run is waiting for your decision." actions={showInlineApprovals
          ? <DecisionCards {...approvalProps} />
          : <button type="button" onClick={onOpenApprovals}>Review pending requests</button>} />
    );
  }
  if (session.nextAction?.kind !== "preview_ready") return null;
  return (
    <ActionCard title="Preview available" message={session.nextAction.message} actions={
      <>
        <button type="button" onClick={onOpenPreview}><Globe size={14} /> Open preview</button>
        <button type="button" onClick={onOpenActivity}>Details</button>
      </>
    } />
  );
}

function RunActivityPanel({ state, session, plan, overall, approvalProps, onEditPlan, onTabChange, onClose }: {
  state: StudioState;
  session: AgentRuntimeSession | null;
  plan: PlanSnapshot | null;
  overall?: VerificationStatus;
  approvalProps: DecisionCardsProps;
  onEditPlan: (edit: PlanEditRequest) => boolean;
  onTabChange: (tab: RightTab) => void;
  onClose: () => void;
}) {
  const id = useId();
  const tab = state.activeRightTab;
  const tabs = [["live", "Live"], ["plan", "Plan & Todo"], ["approvals", "Approvals"], ["trace", "Advanced Trace"]] as const;
  const tools = useMemo(() => toolsFromEvents(state.traceEvents), [state.traceEvents]);
  function navigateTabs(event: KeyboardEvent<HTMLDivElement>) {
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("[role=tab]"));
    const index = buttons.findIndex((button) => button === event.target);
    if (index < 0) return;
    const rtl = getComputedStyle(event.currentTarget).direction === "rtl";
    const delta = event.key === "ArrowRight" ? (rtl ? -1 : 1) : event.key === "ArrowLeft" ? (rtl ? 1 : -1) : 0;
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : delta ? (index + delta + tabs.length) % tabs.length : -1;
    if (next < 0) return;
    event.preventDefault();
    buttons[next]?.focus();
    onTabChange(tabs[next][0]);
  }
  return (
    <aside className="activity-drawer" aria-label="Run activity" data-testid="activity-drawer" onKeyDown={(event) => {
      if (event.key === "Escape" && !event.defaultPrevented) { event.stopPropagation(); onClose(); }
    }}>
      <div className="drawer-header">
        <div><strong>Activity</strong><span>Open details only when you need them.</span></div>
        <button type="button" className="frame-icon-button" onClick={onClose} title="Close activity panel" aria-label="Close run activity" data-testid="close-activity-drawer"><X size={16} /></button>
      </div>
      <div className="act-tabs" role="tablist" aria-label="Run activity" onKeyDown={navigateTabs}>
        {tabs.map(([key, label]) => (
          <button type="button" role="tab" key={key} id={`${id}-${key}`} aria-selected={tab === key} aria-controls={`${id}-panel`}
            tabIndex={tab === key ? 0 : -1} data-testid={`activity-tab-${key}`} onClick={() => onTabChange(key)}>{label}</button>
        ))}
      </div>
      <div className="act-panel" role="tabpanel" id={`${id}-panel`} aria-labelledby={`${id}-${tab}`} tabIndex={0}>
        {tab === "live" && (
          <>
            <DrawerSection title="Reasoning steps">
              {session ? <LiveProgressDrawer session={session} /> : <p className="muted">No active run progress yet.</p>}
            </DrawerSection>
            <LiveActivity tab={tab} onTabChange={onTabChange} runId={state.runId} runStatus={state.runStatus}
              agents={state.agents} events={state.traceEvents} toolExecutions={tools} verificationChecks={state.verifications}
              verificationStatus={overall} stepRationale={state.stepRationale}
              tokenUsage={state.messages.slice().reverse().find((message) => message.run_id === state.runId && message.token_usage)?.token_usage} />
            <DrawerSection title="Session">
              {session ? (
                <dl className="session-details">
                  <dt>ID</dt><dd>{session.id}</dd>
                  <dt>Status</dt><dd>{humanizeRuntimeStatus(session.status)}</dd>
                  <dt>Stage</dt><dd>{humanizeLifecycleStage(session.lifecycleStage)}</dd>
                  <dt>Runtime</dt><dd>{humanizeRuntimeStatus(state.runtimeStatus)}</dd>
                  <dt>SSE</dt><dd>{humanizeRuntimeStatus(state.connectionStatus)}</dd>
                  <dt>Last Event</dt><dd>{formatOptionalTimestamp(state.traceEvents.at(-1)?.created_at)}</dd>
                  <dt>Last Error</dt><dd>{state.connectionError || "none"}</dd>
                </dl>
              ) : <p className="muted">No active session.</p>}
            </DrawerSection>
            <DrawerSection title="Project Knowledge Tree">
              {session?.projectKnowledgeTree ? <ProjectKnowledgeTreePanel session={session} /> : <p className="muted">No Project Knowledge Tree has been reported for this session.</p>}
            </DrawerSection>
          </>
        )}
        {tab === "plan" && <TodoPlanView plan={plan} onEditPlan={onEditPlan} />}
        {tab === "approvals" && <DecisionCards {...approvalProps} />}
        {tab === "trace" && <AdvancedTracingView runId={state.runId} events={state.traceEvents} toolExecutions={tools}
          verificationChecks={state.verifications} tasks={plan?.tasks} />}
      </div>
    </aside>
  );
}

function formatTerminalResult(result: WorkspaceCommandResult) {
  return [
    `$ ${result.command}`, `cwd: ${result.cwd}`,
    `risk: ${result.risk} | status: ${result.status}${result.exit_code === null ? "" : ` | exit ${result.exit_code}`}`,
    result.message, result.stdout, result.stderr,
  ].filter(Boolean).join("\n");
}

function TerminalDrawer({ state, store }: { state: StudioState; store: StudioStore }) {
  const [copyError, setCopyError] = useState<string | null>(null);
  const result = state.terminalResult ? formatTerminalResult(state.terminalResult) : "Nothing has run. Enter a read-only check, such as git status.";
  return (
    <div className="terminal-drawer" role="region" aria-label="Terminal">
      <form className="terminal-controls" onSubmit={(event) => { event.preventDefault(); setCopyError(null); void store.runTerminalCommand(); }}>
        <input aria-label="Terminal command" value={state.terminalCommand} dir="ltr" onChange={(event) => store.setTerminalCommand(event.target.value)} />
        <button type="submit" disabled={state.terminalBusy || !state.terminalCommand.trim() || !state.activeWorkspaceId || state.runtimeStatus !== "connected"}>
          {state.terminalBusy ? "Running?" : "Run classified command"}
        </button>
        {state.terminalResult && <button type="button" onClick={() => {
          void (async () => {
            try { await navigator.clipboard.writeText(result); setCopyError(null); }
            catch { setCopyError("Could not copy terminal output."); }
          })();
        }}><Copy size={14} /> Copy</button>}
      </form>
      {copyError && <p role="alert">{copyError}</p>}
      <pre aria-label="Terminal output" dir="auto" tabIndex={0}>{result}</pre>
    </div>
  );
}

function LivePreviewDrawer({ workspaceId, path, resolvePreviewUrl, onOpenFiles, onClose }: {
  workspaceId: string;
  path: string;
  resolvePreviewUrl: (workspaceId: string, path: string) => Promise<string>;
  onOpenFiles: () => void;
  onClose: () => void;
}) {
  const [result, setResult] = useState<{ url: string } | { error: string } | null>(null);
  useEffect(() => {
    let current = true;
    resolvePreviewUrl(workspaceId, path).then((url) => { if (current) setResult({ url }); },
      (error: unknown) => { if (current) setResult({ error: errorText(error) }); });
    return () => { current = false; };
  }, [workspaceId, path, resolvePreviewUrl]);
  return (
    <aside aria-label="Files and changes">
      <div className="diff-column-header"><code dir="ltr">{path}</code><button type="button" onClick={onOpenFiles}>Files</button>
        <button type="button" onClick={onClose}>Close files and changes</button></div>
      {result ? "url" in result ? <iframe className="hivo-preview-frame" title={`Preview of ${path}`} src={result.url}
        sandbox="" referrerPolicy="no-referrer" /> : <p role="alert">Preview unavailable: {result.error}</p>
        : <p role="status">Starting preview…</p>}
    </aside>
  );
}

function StudioSettings({ store, state, hivoPetVisible, onHivoPetVisibleChange, onApprovalPolicyChange }: {
  store: StudioStore;
  state: StudioState;
  hivoPetVisible: boolean;
  onHivoPetVisibleChange: (visible: boolean) => void;
  onApprovalPolicyChange: (policy: ApprovalPolicy) => void;
}) {
  const tab = state.settingsModalOpen;
  const workspaceId = state.activeWorkspaceId;
  const connected = state.runtimeStatus === "connected";
  const [modelSettings, setModelSettings] = useState<ModelSettings | null>(null);
  const [keysSaved, setKeysSaved] = useState<CloudPreset[]>([]);
  const [memory, setMemory] = useState<ProjectMemoryEntry[]>([]);
  const [memoryRevision, setMemoryRevision] = useState(0);
  const [extrasHost, setExtrasHost] = useState<Element | null>(null);
  const modalHost = useRef<HTMLDivElement>(null);
  const memoryEventSeq = useMemo(() => state.traceEvents.reduce((seq, event) => event.type === "memory.updated" ? Math.max(seq, event.seq) : seq, 0), [state.traceEvents]);

  const open = tab !== null;
  useLayoutEffect(() => {
    // Keep the extra controls inside the settings dialog's focus trap.
    setExtrasHost(open ? modalHost.current?.querySelector(".smm-body") ?? null : null);
  }, [open]);

  useEffect(() => {
    const api = store.getApi();
    if (!open || !connected || !api) return;
    let current = true;
    api.getProviderSettings().then(
      (raw) => { if (current) setModelSettings(modelSettingsFrom(raw)); },
      () => { if (current) setModelSettings(null); },
    );
    getProviderSecretStatus().then((statuses) => {
      if (current) setKeysSaved(CLOUD_PRESETS.filter((preset) => preset !== "local_only" && statuses[preset]));
    }).catch(() => { if (current) setKeysSaved([]); });
    return () => { current = false; };
  }, [open, connected, store]);

  useEffect(() => {
    const api = store.getApi();
    if (tab !== "memory" || !connected || !workspaceId || !api) return;
    let current = true;
    api.listMemory(workspaceId).then((entries) => { if (current) setMemory(entries); })
      .catch(() => { if (current) setMemory([]); });
    return () => { current = false; };
  }, [tab, connected, store, workspaceId, memoryRevision, memoryEventSeq]);

  const onClose = useCallback(() => store.setSettingsModalOpen(null), [store]);
  const runDoctor = useCallback(async () => {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first; the doctor runs inside it.");
    return normalizeDoctorReport(await api.getDoctor());
  }, [store]);
  async function saveSettings(next: StudioModelSettingsUpdate | { cloud_model: string } | { worker_model: string }) {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first.");
    if (!modelSettings) throw new Error("Current settings could not be loaded; reopen this panel and try again.");
    setModelSettings(modelSettingsFrom(await api.saveProviderSettings(next)));
  }
  async function saveKey(preset: CloudPreset, key: string) {
    await saveProviderSecret(preset, key);
    setKeysSaved((current) => current.includes(preset) ? current : [...current, preset]);
  }
  async function withWorkspace(run: (api: HivoApiClient, wid: string) => Promise<unknown>) {
    const api = store.getApi();
    if (!api || !workspaceId || store.getState().activeWorkspaceId !== workspaceId) throw new Error("Select a workspace first.");
    await run(api, workspaceId);
    setMemoryRevision((revision) => revision + 1);
  }
  return (
    <div ref={modalHost} className="orch-settings-host">
      <SettingsAndMemoryModal open={open} tab={tab ?? "providers"} onTabChange={store.setSettingsModalOpen} onClose={onClose}
        onRunDoctor={runDoctor} settings={{ ...(modelSettings ?? DEFAULT_MODEL_SETTINGS), keys_saved: keysSaved }}
        onSaveSettings={saveSettings} onSaveApiKey={saveKey} workspace={state.workspace} approvalPolicy={state.approvalPolicy}
        onApprovalPolicyChange={onApprovalPolicyChange} memory={memory} confirmClearMemory={state.confirmClearMemory}
        onAddMemoryRule={(text) => withWorkspace((api, wid) => api.addUserMemory(wid, { title: truncateLabel(text, 60), content: text, kind: "user_decision" }))}
        onDeleteMemory={(id) => withWorkspace((api, wid) => api.deleteMemory(wid, id))}
        onClearMemory={async () => { await withWorkspace((api, wid) => api.clearMemory(wid)); store.setSettingsModalOpen("memory"); }} />
      {open && extrasHost && createPortal(
        <section className="settings-preferences">
          <h3>Hivo</h3>
          <label className="toggle-setting"><span>Show Hivo pet</span>
            <input type="checkbox" checked={hivoPetVisible} onChange={(event) => onHivoPetVisibleChange(event.target.checked)} />
          </label>
          {tab === "providers" && modelSettings && <ProviderModelDiscovery
            key={`${modelSettings.cloud_preset}:${modelSettings.cloud_base_url}:${modelSettings.ollama_base_url}`}
            store={store} settings={modelSettings} onSelectModel={(kind, model) => saveSettings(kind === "ollama" ? { worker_model: model } : { cloud_model: model })} />}
        </section>, extrasHost,
      )}
    </div>
  );
}

function ProviderModelDiscovery({ store, settings, onSelectModel }: {
  store: StudioStore;
  settings: ModelSettings;
  onSelectModel: (kind: "ollama" | "cloud", model: string) => Promise<void>;
}) {
  const [kind, setKind] = useState<"ollama" | "cloud">("ollama");
  const [models, setModels] = useState<ProviderModelInfo[]>([]);
  const [selected, setSelected] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const cloudPreset = settings.cloud_preset && settings.cloud_preset !== "local_only" ? settings.cloud_preset : null;

  async function discover(provider: typeof kind) {
    if (busy) return;
    const input = provider === "ollama" ? { provider_type: "ollama" as const, base_url: settings.ollama_base_url }
      : cloudPreset && settings.cloud_base_url ? { provider_type: "openai_compatible" as const, base_url: settings.cloud_base_url, preset: cloudPreset } : null;
    if (!input) return;
    setKind(provider);
    setModels([]);
    setSelected("");
    setBusy(true);
    setNotice("Listing models?");
    try {
      const result = await store.probeModels(input);
      const discovered = [...new Map(result.models.map((model) => [model.id, model])).values()];
      const current = provider === "ollama" ? settings.worker_model : settings.cloud_model;
      setModels(discovered);
      setSelected(current && discovered.some((model) => model.id === current) ? current : discovered[0]?.id ?? "");
      setNotice(discovered.length ? null : result.error ?? "No models were returned by the provider.");
    } catch (error) {
      setNotice(errorText(error));
    } finally {
      setBusy(false);
    }
  }
  async function apply() {
    if (!selected || busy) return;
    setBusy(true);
    try {
      await onSelectModel(kind, selected);
      setNotice("Model saved.");
    } catch (error) {
      setNotice(errorText(error));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="settings-preferences">
      <h3>Model discovery</h3>
      <p className="muted">List models from the saved provider settings.</p>
      <div className="settings-actions">
        <button type="button" className="smm-btn" disabled={busy} onClick={() => void discover("ollama")}><RefreshCw size={14} /> Refresh Ollama Models</button>
        <button type="button" className="smm-btn" disabled={busy || !cloudPreset || !settings.cloud_base_url} onClick={() => void discover("cloud")}>Refresh Cloud Models</button>
      </div>
      {models.length > 0 && (
        <div className="settings-actions">
          <label className="smm-field">{kind === "ollama" ? "Ollama models" : "Cloud models"}
            <select value={selected} onChange={(event) => setSelected(event.target.value)} disabled={busy}>
              {models.map((model) => <option value={model.id} key={model.id}>{model.name || model.id}</option>)}
            </select>
          </label>
          <button type="button" className="smm-btn" onClick={() => void apply()} disabled={busy || !selected}>Use selected model</button>
        </div>
      )}
      {notice && <p className="muted" role="status">{notice}</p>}
    </div>
  );
}

function ConfirmationDialog({ title, confirmLabel, children, disabled, busy, onClose, onConfirm }: {
  title: string;
  confirmLabel: string;
  children: ReactNode;
  disabled?: boolean;
  busy?: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const id = useId();
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!dialog) return;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    dialog.querySelector("button")?.focus();
    return () => {
      if (typeof dialog.close === "function" && dialog.open) dialog.close();
      else dialog.removeAttribute("open");
      previous?.focus();
    };
  }, []);
  return (
    <dialog ref={dialogRef} className="settings-modal orch-dialog" aria-labelledby={id} aria-modal="true"
      onCancel={(event) => { event.preventDefault(); if (!busy) onClose(); }}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          if (!busy) onClose();
        }
      }}>
      <h2 id={id}>{title}</h2>
      {children}
      <div className="settings-actions">
        <button type="button" disabled={busy} onClick={onClose}>Cancel</button>
        <button type="button" className="danger-button" onClick={onConfirm} disabled={disabled || busy}>{busy ? "Restoring?" : confirmLabel}</button>
      </div>
    </dialog>
  );
}

function RollbackDialog({ checkpoint, diffs, onClose, onConfirm }: {
  checkpoint: CheckpointRecord;
  diffs: StudioState["diffs"];
  onClose: () => void;
  onConfirm: () => Promise<boolean>;
}) {
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const confirming = useRef(false);
  const summary = checkpointSummary(checkpoint);
  const userEdited = [...new Set([...(summary.user_modified_paths ?? []), ...diffs.filter((diff) => diff.state === "user_modified" || diff.state === "conflict").map((diff) => diff.path)])];
  const needsAcknowledgement = userEdited.length > 0;
  return (
    <ConfirmationDialog title="Restore checkpoint" confirmLabel="Restore checkpoint" onClose={onClose} busy={busy}
      disabled={needsAcknowledgement && !acknowledged} onConfirm={() => {
        if (confirming.current || (needsAcknowledgement && !acknowledged)) return;
        confirming.current = true;
        setBusy(true);
        setFailed(false);
        void onConfirm().then((ok) => { if (!ok) setFailed(true); }, () => setFailed(true)).finally(() => { confirming.current = false; setBusy(false); });
      }}>
      <p>Restore workspace files to ?{summary.label}?? Later agent changes will be undone.</p>
      {Boolean(summary.paths?.length) && <p dir="auto">Affects: {summary.paths?.join(", ")}</p>}
      {needsAcknowledgement && (
        <div className="compact-note">
          <p>These files contain external changes and are protected:</p>
          <ul>{userEdited.map((path) => <li key={path}><code dir="ltr">{path}</code></li>)}</ul>
          <label className="toggle-setting"><span>I understand my external edits listed above may be affected.</span>
            <input type="checkbox" checked={acknowledged} onChange={(event) => setAcknowledged(event.target.checked)} /></label>
        </div>
      )}
      {failed && <p role="alert">The runtime did not restore this checkpoint. Review the current file changes and try again.</p>}
    </ConfirmationDialog>
  );
}

function allowedExternalUrl(target: string) {
  if (!/^https?:\/\//i.test(target) || /[\s\u0000-\u001f\u007f]/.test(target)) return null;
  try {
    const url = new URL(target);
    return (url.protocol === "https:" || (url.protocol === "http:" && url.hostname === "127.0.0.1")) &&
      !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

async function openAllowedExternal(target: string) {
  const url = allowedExternalUrl(target);
  if (!url) throw new Error("Only HTTPS and local preview links without embedded credentials can be opened.");
  await openExternalSafe(url);
}

const APP_COMPAT_CSS = `
.app-shell {
  color-scheme: dark;
  --surface: var(--bg-panel);
  --border: var(--line);
  --accent: var(--primary);
  --studio-success: #86d8a5;
  --studio-warning: #f0bf75;
  --studio-danger: #ff9a94;
}
.app-shell .shell-layout { grid-template-columns: var(--sidebar-width) var(--sidebar-gutter) minmax(0, 1fr) var(--activity-width); }
.app-shell .workspace-canvas { grid-template-rows: minmax(56px, auto) var(--canvas-notes,) minmax(0, 1fr) var(--bottom-row,); }
.canvas-toolbar .primary-toolbar { min-width: 0; }
.canvas-toolbar .primary-toolbar span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.canvas-toolbar .primary-toolbar svg, .orch-run-status { flex: 0 0 auto; }
.canvas-toolbar .orch-command-strip { justify-content: flex-end; flex-wrap: wrap; gap: 2px; }
.orch-command-strip > .frame-icon-button { width: 28px; height: 28px; }
.orch-run-status { text-transform: capitalize; }
.orch-run-status[data-status="running"], .orch-run-status[data-status="pausing"] { color: #87ccef; }
.orch-run-status[data-status="waiting_approval"], .orch-run-status[data-status="waiting_clarification"], .orch-run-status[data-status="paused"] { color: var(--studio-warning); }
.orch-run-status[data-status="verified"], .orch-run-status[data-status="already_verified"] { color: var(--studio-success); }
.orch-run-status[data-status^="failed"] { color: var(--studio-danger); }
.compact-note.orch-notice { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin: 8px 16px 0; }
.orch-notice > span { overflow-wrap: anywhere; }
.orch-notice button { flex-shrink: 0; }
.thread-feed[hidden] { display: none; }
.inline-activity-row > div:last-child { display: grid; gap: 2px; min-width: 0; }
.orch-welcome-draft .hero-copy { justify-items: center; text-align: center; }
.orch-welcome-draft .composer-shell { z-index: 1; }
.hivo-mode-select { width: auto; }
.orch-run-controls { display: inline-flex; gap: 2px; }
.orch-run-controls .composer-chip { padding-inline: 5px; }
.orch-slash-label { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.orch-slash-label small { margin-inline-start: auto; }
.orch-slash-label span, .orch-slash-label small { color: var(--muted); }
.hivo-slash-item .hivo-slash-desc { grid-column: 2; }
.hivo-slash-item.is-disabled { opacity: 1; }
.hivo-slash-item.is-disabled .hivo-slash-cmd, .hivo-slash-item.is-disabled strong { color: var(--muted); }
.hivo-slash-item .hivo-slash-reason { color: var(--studio-warning); }
.orch-slash-empty { padding: 8px; color: var(--muted); }
.app-shell .bottom-drawer { max-height: min(45vh, 430px); overflow: auto; }
.bottom-drawer .fdd-root { block-size: min(32vh, 310px); }
.bottom-drawer .fdd-files { min-height: 100%; height: auto; }
.bottom-drawer .fdd-preview { min-height: 184px; }
.orch-git-diff { margin-top: 8px; }
.orch-git-diff summary { cursor: pointer; color: var(--muted); }
.orch-git-diff pre, .terminal-drawer pre { max-height: 240px; }
.activity-drawer .act-tabs { padding-inline: 0; }
.activity-drawer .act-panel { padding: 10px 0; overflow: visible; }
.activity-drawer .act-panel > section + section { margin-top: 12px; }
.orch-settings-host .smm-backdrop { background: rgba(10, 10, 10, .72); backdrop-filter: blur(8px); }
.orch-settings-host .smm-dialog { width: min(780px, 96vw); border-radius: 20px; box-shadow: var(--shadow); }
.orch-settings-host .smm-badge.smm-tone-ok { color: var(--studio-success); }
.orch-settings-host .smm-badge.smm-tone-warn { color: var(--studio-warning); }
.orch-settings-host .smm-badge.smm-tone-error, .orch-settings-host .smm-error { color: var(--studio-danger); }
.orch-settings-host .toggle-setting input, .orch-dialog .toggle-setting input { width: auto; }
.orch-settings-host .settings-preferences > p { margin: 0; }
.orch-dialog, .workspace-path-dialog.studio-dialog {
  color-scheme: dark; color: var(--text); background: var(--bg-panel); border: 1px solid var(--line); border-radius: 20px;
  width: min(460px, calc(100vw - 36px)); max-height: calc(100vh - 36px); padding: 18px; box-shadow: var(--shadow);
}
.orch-dialog::backdrop, .workspace-path-dialog.studio-dialog::backdrop { background: rgba(10, 10, 10, .72); backdrop-filter: blur(8px); }
.orch-dialog h2, .workspace-path-dialog h2 { margin: 0; }
.orch-dialog p, .workspace-path-dialog p { color: var(--muted); }
.workspace-path-dialog input { margin-top: 5px; }
.workspace-path-dialog .dialog-actions, .orch-dialog .settings-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
@media (max-width: 1050px) {
  .app-shell .shell-layout { grid-template-columns: min(var(--sidebar-width), 34vw) var(--sidebar-gutter) minmax(0, 1fr); }
  .shell-layout > aside.activity-drawer { position: fixed; inset: 44px 0 0 auto; width: min(390px, calc(100vw - 72px)); z-index: 35; }
  .canvas-toolbar { flex-wrap: wrap; gap: 2px 6px; }
  .canvas-toolbar .orch-command-strip { margin-inline-start: auto; }
}
@media (max-width: 560px) {
  .app-shell .shell-layout { grid-template-columns: min(var(--sidebar-width), 36vw) var(--sidebar-gutter) minmax(0, 1fr); }
  .canvas-toolbar, .hero-panel, .hero-panel.session-active { padding-inline: 8px; }
  .composer-input-actions .composer-input-left, .composer-input-actions { flex-wrap: wrap; }
  .composer-input-right { margin-inline-start: auto; }
  .app-shell .bottom-drawer { margin-inline: 4px; padding: 8px; }
}
`;


type ExplorerEntry = { path: string; isDir: boolean };
const EMPTY_FILES: ExplorerEntry[] = [];
const EMPTY_AGENT_PANEL: AgentSidePanelModel = { agents: [], backgroundJobs: [] };

function usePreference<T>(key: string, initialValue: T) {
  const [value, setValue] = useState(() => readStoredJson(key, initialValue));
  useEffect(() => {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* Storage is optional. */ }
  }, [key, value]);
  return [value, setValue] as const;
}

function isSafeRelativeFilePath(path: string) {
  const normalized = path.replaceAll("\\", "/");
  return !/[:\u0000-\u001f\u007f]/.test(normalized) &&
    normalized.split("/").every((part) => part !== "" && part !== "." && part !== "..");
}

async function loadWorkspaceFiles(api: HivoApiClient, workspaceId: string, isCurrent: () => boolean) {
  const files: ExplorerEntry[] = [];
  const seen = new Set<string>();
  const queue = [{ path: "", depth: 0 }];
  while (queue.length && files.length < MAX_TREE_FILES && isCurrent()) {
    const { path: parent, depth } = queue.shift()!;
    const { entries } = await api.listWorkspaceFiles(workspaceId, parent);
    for (const entry of entries) {
      if (files.length >= MAX_TREE_FILES) break;
      const path = (entry.path || (parent ? `${parent}/${entry.name}` : entry.name)).replaceAll("\\", "/");
      if (!isSafeRelativeFilePath(path) || seen.has(path)) continue;
      const isDir = entry.is_dir === true || /^(dir|directory|folder)$/i.test(entry.kind ?? entry.type ?? "");
      if (isDir && SKIPPED_DIRECTORIES.has(entry.name)) continue;
      seen.add(path);
      files.push({ path, isDir });
      if (isDir && depth < MAX_TREE_DEPTH) queue.push({ path, depth: depth + 1 });
    }
  }
  return files;
}

function useWorkspaceFiles(store: StudioStore, workspaceId: string | null, active: boolean, revision: string) {
  const [listing, setListing] = useState<{ workspaceId: string; files: ExplorerEntry[]; error?: string } | null>(null);
  useEffect(() => {
    const api = store.getApi();
    if (!active || !workspaceId || !api) return;
    let current = true;
    loadWorkspaceFiles(api, workspaceId, () => current)
      .then((files) => { if (current) setListing({ workspaceId, files }); })
      .catch((error: unknown) => { if (current) setListing({ workspaceId, files: EMPTY_FILES, error: errorText(error) }); });
    return () => { current = false; };
  }, [store, workspaceId, active, revision]);
  return listing?.workspaceId === workspaceId ? listing : null;
}

function approvalIsCurrent(approval: ApprovalRequestRecord, state: StudioState) {
  return approval.status === "pending" && (state.runId === null || state.runId === approval.run_id);
}

function clarificationIsCurrent(clarification: PendingClarification, state: StudioState) {
  return (!clarification.status || clarification.status === "pending") &&
    (state.runId === null || clarification.run_id === undefined || clarification.run_id === state.runId);
}

function commandAvailability(spec: SlashCommandSpec, state: StudioState) {
  const availability = studioCommandAvailability(spec, state);
  return availability.enabled && spec.command === "/resume" && state.runStatus !== "paused"
    ? { enabled: false as const, disabledReason: "The run is not paused." }
    : availability;
}

function OrchCodeStudioInner() {
  const store = useStudioStoreApi();
  const state = useStudioStore();
  const workspace = state.workspace;
  const workspaceId = state.activeWorkspaceId;
  const runtimeSession = projectStudioStateToOrchCodeSession(state);
  const connected = state.runtimeStatus === "connected";
  const connectionState = state.connectionStatus === "connected" ? "connected" : "disconnected";
  const runActive = isActiveRunStatus(state.runStatus);
  const thinkFirst = state.routingMode === "plan_first";

  const workspaceInputRef = useRef<HTMLInputElement>(null);
  const promptTextareaRef = useRef<HTMLTextAreaElement>(null);
  const routingModeRef = useRef<HTMLSelectElement>(null);
  const accessMenuShellRef = useRef<HTMLDivElement>(null);
  const restoreRoutingMode = useRef<RoutingMode>("auto");
  const workspaceOpening = useRef(false);
  const folderPicking = useRef(false);
  const fileRequest = useRef(0);
  const referenceRequest = useRef(0);
  const resizeCleanup = useRef<(() => void) | null>(null);
  const progressRailCloseTimerRef = useRef<number | null>(null);
  const inFlight = useRef(false);
  const pendingTurn = useRef<{ workspaceId: string; sessionId: string | null; request: SubmitTurnRequest } | null>(null);

  const [workspacePathInput, setWorkspacePathInput] = useState<string | null>(null);
  const [openingWorkspace, setOpeningWorkspace] = useState(false);
  const [prompt, setPrompt] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [sidebarWidth, setSidebarWidth] = usePreference(SIDEBAR_WIDTH_KEY, DEFAULT_SIDEBAR_WIDTH);
  const [composerScale, setComposerScale] = usePreference(COMPOSER_SCALE_KEY, DEFAULT_COMPOSER_SCALE);
  const [rtlTextMode, setRtlTextMode] = usePreference(RTL_TEXT_MODE_KEY, false);
  const [hivoPetVisible, setHivoPetVisible] = usePreference(PET_VISIBLE_KEY, true);
  const [progressRailOpen, setProgressRailOpen] = useState(false);
  const [selectedAgent, setSelectedAgent] = useState<{ sessionId: string; agentId: string } | null>(null);
  const [terminalOpen, setTerminalOpen] = useState(false);
  const [confirmFullAccess, setConfirmFullAccess] = useState(false);
  const [dismissedRollback, setDismissedRollback] = useState<CheckpointRecord | null>(null);
  const [paletteDismissed, setPaletteDismissed] = useState(false);
  const [paletteIndex, setPaletteIndex] = useState(0);
  const [fileSelection, setFileSelection] = useState<{ workspaceId: string; file: FileContentState } | null>(null);
  const [fileReference, setFileReference] = useState<{ workspaceId: string; file: ActiveFileReference } | null>(null);
  const [explorerWorkspaceId, setExplorerWorkspaceId] = useState<string | null>(null);
  const [fileExplorerFilter, setFileExplorerFilter] = useState("");
  const [expandedExplorerDirs, setExpandedExplorerDirs] = useState<string[] | null>(null);
  const [planDraft, setPlanDraft] = useState<(PlanDraft & { sessionId: string | null }) | null>(null);

  const workspacePath = workspacePathInput ?? workspace?.path ?? "";
  const bottomView = state.activeBottomTab !== "Closed" ? state.activeBottomTab : terminalOpen ? "terminal" : null;
  const fileContent = fileSelection?.workspaceId === workspaceId ? fileSelection.file : null;
  const activeFileReference = fileReference?.workspaceId === workspaceId ? fileReference.file : null;
  const fileExplorerProject = workspace && explorerWorkspaceId === workspaceId ? workspace : null;
  const showRightPanel = state.rightDrawerOpen;
  const showInlineApprovals = !showRightPanel || state.activeRightTab !== "approvals";
  const agentBusy = runActive || submitting || state.submitting;
  const hasSessionView = Boolean(runtimeSession?.messages.length || runtimeSession?.streamingMessageId || state.runId || state.runStatus !== "idle" || prompt);
  const activeScale = clampComposerScale(composerScale);
  const effectiveSidebarWidth = sidebarCollapsed ? COLLAPSED_SIDEBAR_WIDTH : clampSidebarWidth(sidebarWidth);
  const shellLayoutStyle = {
    "--sidebar-width": `${effectiveSidebarWidth}px`,
    "--sidebar-gutter": sidebarCollapsed ? "0px" : "10px",
    "--activity-width": showRightPanel ? "minmax(0, 390px)" : "0px",
  } as CSSProperties;
  const agentPanel = useMemo(() => runtimeSession ? buildAgentSidePanel(runtimeSession) : EMPTY_AGENT_PANEL,
    [runtimeSession?.id, runtimeSession?.orchestration, runtimeSession?.agentWorkStatuses, runtimeSession?.backgroundJobs]);
  const selectedAgentId = selectedAgent?.sessionId === runtimeSession?.id ? selectedAgent?.agentId ?? "" : "";
  const agentPanelOpen = Boolean(selectedAgentId && agentPanel.agents.length);
  const railCurrentStep = runtimeSession && hasSessionView ? describeCurrentStep(runtimeSession, connectionState) : null;
  const fileRevision = useMemo(() => state.diffs.map((diff) => `${diff.path}:${diff.state}:${diff.post_sha256 ?? ""}`).join("|"), [state.diffs]);
  const listing = useWorkspaceFiles(store, workspaceId, connected && (bottomView === "files" || Boolean(fileExplorerProject)), fileRevision);
  const files = listing?.files ?? EMPTY_FILES;
  const filePaths = useMemo(() => files.filter((entry) => !entry.isDir).map((entry) => entry.path), [files]);
  const fileExplorerTree = useMemo(() => buildFileExplorerTree(files, fileExplorerFilter), [files, fileExplorerFilter]);
  const defaultExpanded = useMemo(() => defaultExpandedExplorerDirs(files), [files]);
  const scopedPlanDraft = planDraft?.sessionId === state.activeSessionId ? planDraft : null;
  const displayPlan = planWithDraft(state.plan, scopedPlanDraft);
  const overall = state.verificationStatus ?? verificationOverall(state.verifications, state.runStatus);
  const checkpoints = useMemo(() => state.checkpoints.map(checkpointSummary).sort((a, b) => a.created_at.localeCompare(b.created_at)), [state.checkpoints]);
  const approvals = state.approvals.filter((approval) => approvalIsCurrent(approval, state));
  const clarifications = state.clarifications.filter((entry) => clarificationIsCurrent(entry, state));
  const rollbackPreview = bottomView === "diff" && state.rollbackPreview !== dismissedRollback ? state.rollbackPreview : null;
  const error = state.error ?? localError;

  useEffect(() => {
    void store.initialize();
    return () => { store.disconnect(); };
  }, [store]);

  useEffect(() => {
    const textarea = promptTextareaRef.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    const minHeight = Math.round((prompt.trim() ? 46 : 40) * activeScale);
    const maxHeight = Math.round(190 * activeScale);
    textarea.style.height = `${Math.min(Math.max(textarea.scrollHeight, minHeight), maxHeight)}px`;
    textarea.style.overflowY = textarea.scrollHeight > maxHeight ? "auto" : "hidden";
  }, [prompt, activeScale]);

  useEffect(() => {
    if (connected && workspaceId) void store.refreshWorkspaceGit(workspaceId);
  }, [store, connected, workspaceId, fileRevision]);

  useEffect(() => {
    if (state.activeBottomTab !== "Closed") setTerminalOpen(false);
  }, [state.activeBottomTab]);

  useEffect(() => {
    if (!state.rollbackPreview) setDismissedRollback(null);
  }, [state.rollbackPreview]);

  useEffect(() => {
    if (state.composerMenu === "mode") routingModeRef.current?.focus();
    if (state.composerMenu !== "access") return;
    function closeOutside(event: globalThis.PointerEvent) {
      if (event.target instanceof Node && !accessMenuShellRef.current?.contains(event.target)) store.setComposerMenu(null);
    }
    function closeOnEscape(event: globalThis.KeyboardEvent) {
      if (!event.defaultPrevented && event.key === "Escape") store.setComposerMenu(null);
    }
    document.addEventListener("pointerdown", closeOutside);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOutside);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [store, state.composerMenu]);

  useEffect(() => () => {
    resizeCleanup.current?.();
    if (progressRailCloseTimerRef.current !== null) window.clearTimeout(progressRailCloseTimerRef.current);
  }, []);

  function updatePrompt(value: string) {
    setPrompt(value);
    setPaletteIndex(0);
    setPaletteDismissed(false);
  }

  const runCommand = useCallback(async (value: string) => {
    if (value.trim().toLowerCase() === "/rollback") setDismissedRollback(null);
    return store.executeSlashCommand(value);
  }, [store]);
  const paletteId = useId();
  const paletteOpen = isSlashPaletteQuery(prompt) && !paletteDismissed;
  const paletteItems = paletteOpen ? filterSlashCommands(prompt).map((spec) => ({ spec, availability: commandAvailability(spec, state) })) : [];
  const activePaletteIndex = Math.min(paletteIndex, Math.max(0, paletteItems.length - 1));
  const activePaletteItem = paletteItems[activePaletteIndex];
  const activePaletteRef = useRef<HTMLDivElement>(null);
  useEffect(() => { activePaletteRef.current?.scrollIntoView?.({ block: "nearest" }); }, [prompt, activePaletteIndex, paletteOpen]);

  async function executeComposerCommand(command: string) {
    const name = command.trim().toLowerCase().split(/\s+/, 1)[0];
    const spec = SLASH_COMMANDS.find((entry) => entry.command === name);
    if (spec && !commandAvailability(spec, store.getState()).enabled) return;
    const expected = prompt;
    const result = await runCommand(command);
    if (result.ok) {
      setPrompt((current) => current === expected ? "" : current);
      setPaletteIndex(0);
      setPaletteDismissed(false);
    } else if (!result.handled) {
      setLocalError(result.disabledReason ?? "Unknown slash command.");
    }
  }

  async function sendPrompt() {
    const message = prompt.trim();
    if (!message) return;
    if (message.startsWith("/")) {
      if (!paletteOpen) await executeComposerCommand(message);
      else if (activePaletteItem?.availability.enabled) await executeComposerCommand(activePaletteItem.spec.command);
      return;
    }
    const current = store.getState();
    if (!current.activeWorkspaceId || inFlight.current || current.submitting || isActiveRunStatus(current.runStatus)) return;
    const { activeWorkspaceId: wid, activeSessionId: sid, routingMode: mode, approvalPolicy: approval_policy } = current;
    const prior = pendingTurn.current;
    const retry = prior?.workspaceId === wid && prior.sessionId === sid && prior.request.message === message &&
      prior.request.mode === mode && prior.request.approval_policy === approval_policy;
    const request = retry ? prior.request : { client_message_id: defaultClientMessageId(), message, mode, approval_policy };
    pendingTurn.current = { workspaceId: wid, sessionId: sid, request };
    inFlight.current = true;
    setSubmitting(true);
    setLocalError(null);
    const sameChat = () => {
      const next = store.getState();
      return next.activeWorkspaceId === wid && (sid === null || next.activeSessionId === sid);
    };
    try {
      if (await store.submitTurn(request)) {
        pendingTurn.current = null;
        if (sameChat()) setPrompt((value) => value === prompt ? "" : value);
      } else if (sameChat()) {
        // Opening an empty workspace may have created its first chat before the request failed.
        pendingTurn.current = { workspaceId: wid, sessionId: store.getState().activeSessionId, request };
        if (!store.getState().error) setLocalError("Message was not accepted. You can retry.");
      }
    } catch (error) {
      if (sameChat()) {
        pendingTurn.current = { workspaceId: wid, sessionId: store.getState().activeSessionId, request };
        setLocalError(errorText(error));
      }
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  }

  function handlePromptKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (paletteOpen) {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setPaletteDismissed(true);
        return;
      }
      if (event.key === "ArrowUp" || event.key === "ArrowDown") {
        event.preventDefault();
        const count = paletteItems.length;
        if (count) setPaletteIndex((activePaletteIndex + (event.key === "ArrowDown" ? 1 : -1) + count) % count);
        return;
      }
      if ((event.key === "Enter" && !event.shiftKey) || (event.key === "Tab" && !event.shiftKey && activePaletteItem?.availability.enabled)) {
        event.preventDefault();
        if (activePaletteItem?.availability.enabled) void executeComposerCommand(activePaletteItem.spec.command);
        return;
      }
    }
    if ((event.ctrlKey || event.metaKey) && !event.altKey) {
      const scale = event.key === "=" || event.key === "+" ? activeScale + COMPOSER_SCALE_STEP
        : event.key === "-" ? activeScale - COMPOSER_SCALE_STEP : event.key === "0" ? DEFAULT_COMPOSER_SCALE : null;
      if (scale !== null) {
        event.preventDefault();
        setComposerScale(clampComposerScale(scale));
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey) {
      event.preventDefault();
      void sendPrompt();
    }
  }

  async function handleOpenWorkspace(path: string) {
    if (!path.trim() || workspaceOpening.current) return;
    workspaceOpening.current = true;
    setOpeningWorkspace(true);
    setLocalError(null);
    try {
      if (await store.openWorkspace(path)) setWorkspacePathInput(null);
    } catch (error) {
      setLocalError(errorText(error));
    } finally {
      workspaceOpening.current = false;
      setOpeningWorkspace(false);
    }
  }

  async function handlePickWorkspace() {
    if (folderPicking.current || workspaceOpening.current) return;
    folderPicking.current = true;
    try {
      const path = await pickWorkspaceFolder(workspacePath);
      if (path) {
        setWorkspacePathInput(path);
        await handleOpenWorkspace(path);
      }
    } catch (error) {
      setLocalError(errorText(error));
    } finally {
      folderPicking.current = false;
    }
  }

  function handleSidebarResizeStart(event: PointerEvent<HTMLButtonElement>) {
    if (sidebarCollapsed || event.button !== 0) return;
    event.preventDefault();
    resizeCleanup.current?.();
    const startX = event.clientX;
    document.body.classList.add("resizing-sidebar");
    const move = (next: globalThis.PointerEvent) => setSidebarWidth(clampSidebarWidth(effectiveSidebarWidth + next.clientX - startX));
    const stop = () => {
      document.body.classList.remove("resizing-sidebar");
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
      window.removeEventListener("pointercancel", stop);
      resizeCleanup.current = null;
    };
    resizeCleanup.current = stop;
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
    window.addEventListener("pointercancel", stop);
  }

  function handleOpenProjectExplorer(project: WorkspaceRecord) {
    if (fileExplorerProject?.workspace_id === project.workspace_id) {
      setExplorerWorkspaceId(null);
      return;
    }
    setSidebarCollapsed(false);
    setFileExplorerFilter("");
    setExpandedExplorerDirs(null);
    setExplorerWorkspaceId(project.workspace_id);
    void store.selectWorkspace(project.workspace_id);
  }

  const selectPath = useCallback((path: string) => {
    const api = store.getApi();
    const wid = store.getState().activeWorkspaceId;
    if (!api || !wid || !isSafeRelativeFilePath(path)) return;
    const id = ++fileRequest.current;
    const show = (file: FileContentState) => {
      if (id === fileRequest.current && store.getState().activeWorkspaceId === wid) setFileSelection({ workspaceId: wid, file });
    };
    show({ path, content: null, loading: true });
    api.readWorkspaceFile(wid, path)
      .then((result) => show({ path, content: result.content, truncated: result.truncated, error: result.binary ? "Binary file; text preview unavailable." : undefined }))
      .catch((error: unknown) => show({ path, content: null, error: errorText(error) }));
  }, [store]);

  const handleOpenFileReference = useCallback(async (reference: FileReference) => {
    const api = store.getApi();
    const wid = store.getState().activeWorkspaceId;
    if (!api || !wid) { setLocalError("Open a workspace before opening file references."); return; }
    if (!isSafeRelativeFilePath(reference.path)) { setLocalError("This file reference is outside the active workspace."); return; }
    const id = ++referenceRequest.current;
    const line = Number.isSafeInteger(reference.line) ? Math.max(reference.line, 1) : 1;
    const lineEnd = reference.lineEnd && Number.isSafeInteger(reference.lineEnd) ? Math.max(line, reference.lineEnd) : undefined;
    const show = (file: Pick<ActiveFileReference, "status" | "content" | "error">) => {
      if (id === referenceRequest.current && store.getState().activeWorkspaceId === wid) {
        setFileReference({ workspaceId: wid, file: { ...reference, line, lineEnd, ...file } });
      }
    };
    show({ status: "loading", content: "" });
    try {
      const result = await api.readWorkspaceFile(wid, reference.path);
      if (result.binary) throw new Error("Binary file; text preview unavailable.");
      show({ status: "ready", content: result.content ?? "" });
    } catch (error) {
      show({ status: "failed", content: "", error: errorText(error) });
    }
  }, [store]);

  const resolvePreviewUrl = useCallback(async (wid: string, path: string) => {
    const api = store.getApi();
    if (!api || store.getState().activeWorkspaceId !== wid) throw new Error("Connect to the active workspace first.");
    if (!isSafeRelativeFilePath(path)) throw new Error("Choose a workspace-relative preview file.");
    const { url } = await api.getPreviewUrl(wid, path);
    if (api.ownsPreviewUrl(url) && isAllowedPreviewUrl(url)) return url;
    const resolved = new URL(url, `${api.baseUrl}/`);
    if (resolved.origin !== new URL(api.baseUrl).origin || !isAllowedPreviewUrl(resolved.href)) {
      throw new Error("The preview URL is not served by the local runtime.");
    }
    return resolved.href;
  }, [store]);

  const [previewSelection, setPreviewSelection] = useState<{ workspaceId: string; path: string } | null>(null);
  const previewPath = previewSelection?.workspaceId === workspaceId ? previewSelection.path : null;
  const preview = runtimeSession?.previewRecommendation;
  const handleOpenPreview = useCallback(() => {
    if (!preview || !workspaceId) return;
    if (preview.type === "url") {
      void openAllowedExternal(preview.target).catch((error: unknown) => setLocalError(errorText(error)));
      return;
    }
    if (!isSafeRelativeFilePath(preview.target)) { setLocalError("Choose a workspace-relative preview file."); return; }
    setPreviewSelection({ workspaceId, path: preview.target });
    store.setActiveBottomTab("preview");
  }, [store, preview, workspaceId]);

  function editPlan(edit: PlanEditRequest) {
    const current = store.getState();
    const visible = planWithDraft(current.plan, scopedPlanDraft);
    const targetFiles = edit.target_files.map((path) => path.trim());
    const description = edit.description.trim();
    const awaitingApproval = current.approvals.some((approval) => approvalIsCurrent(approval, current) &&
      approval.target_type === "plan" && approval.plan_hash === current.plan?.plan_hash);
    if (current.activeSessionId !== state.activeSessionId || !current.plan || !visible || !awaitingApproval ||
      visible.plan_id !== edit.plan_id || visible.plan_hash !== edit.base_plan_hash || visible.revision !== edit.base_revision ||
      !description || !targetFiles.every(isSafeRelativeFilePath) || !visible.tasks.some((task) => task.task_id === edit.task_id)) return false;
    setPlanDraft({
      sessionId: current.activeSessionId, planId: current.plan.plan_id, baseHash: current.plan.plan_hash,
      edits: visible.revision - current.plan.revision + 1,
      tasks: visible.tasks.map((task) => task.task_id === edit.task_id
        ? { ...task, description, target_files: targetFiles, verification_status: "not_run", verification_detail: null }
        : task),
    });
    return true;
  }

  function decideApproval(approval: ApprovalRequestRecord, decision: "approve" | "reject") {
    const current = store.getState();
    if (current.activeSessionId !== state.activeSessionId || !current.approvals.some((entry) =>
      entry.approval_id === approval.approval_id && entry.plan_hash === approval.plan_hash &&
      entry.workspace_state_hash === approval.workspace_state_hash && approvalIsCurrent(entry, current))) return false;
    const revised = approval.target_type === "plan" && decision === "approve" ? planWithDraft(current.plan, scopedPlanDraft) : null;
    if (decision === "reject" && approval.target_type === "plan") setPlanDraft(null);
    return store.resolveApproval(approval.approval_id, {
      decision, plan_hash: approval.plan_hash, workspace_state_hash: approval.workspace_state_hash,
      ...(revised && revised !== current.plan && approval.plan_hash === revised.plan_hash ? { updated_plan: { tasks: revised.tasks } } : {}),
    });
  }

  const approvalProps = {
    approvals, clarifications,
    onApprove: (approval) => decideApproval(approval, "approve"),
    onReject: (approval) => decideApproval(approval, "reject"),
    onClarify: (id, answers) => {
      const values = Object.values(answers);
      const current = store.getState();
      if (current.activeSessionId !== state.activeSessionId || !current.clarifications.some((entry) =>
        entry.clarification_id === id && clarificationIsCurrent(entry, current))) return false;
      return store.resolveClarification(id, values.length === 1 ? { answer: values[0], answers } : { answers });
    },
  } satisfies DecisionCardsProps;

  const openActivity = useCallback(() => store.setRightDrawerOpen(true), [store]);
  const openDiff = useCallback(() => store.setActiveBottomTab("diff"), [store]);
  const openFiles = useCallback(() => store.setActiveBottomTab("files"), [store]);
  const openApprovals = useCallback(() => store.setActiveRightTab("approvals"), [store]);
  const closeBottom = useCallback(() => {
    setTerminalOpen(false);
    store.setActiveBottomTab("Closed");
  }, [store]);
  function toggleTerminal() {
    if (bottomView === "terminal") setTerminalOpen(false);
    else {
      if (state.activeBottomTab !== "Closed") store.setActiveBottomTab("Closed");
      setTerminalOpen(true);
    }
  }
  function selectAgent(agentId: string) {
    if (runtimeSession) setSelectedAgent({ sessionId: runtimeSession.id, agentId });
  }
  function setPlanMode(enabled: boolean) {
    if (enabled) {
      restoreRoutingMode.current = state.routingMode === "plan_first" ? "auto" : state.routingMode;
      store.setRoutingMode("plan_first");
    } else store.setRoutingMode(restoreRoutingMode.current);
  }
  const requestApprovalPolicy = useCallback((policy: ApprovalPolicy) => {
    if (policy !== "autopilot" || store.getState().approvalPolicy === "autopilot") store.setApprovalPolicy(policy);
    else {
      if (store.getState().composerMenu) store.setComposerMenu(null);
      setConfirmFullAccess(true);
    }
  }, [store]);

  function openProgressRail() {
    if (progressRailCloseTimerRef.current !== null) window.clearTimeout(progressRailCloseTimerRef.current);
    setProgressRailOpen(true);
  }
  function closeProgressRailSoon() {
    if (progressRailCloseTimerRef.current !== null) window.clearTimeout(progressRailCloseTimerRef.current);
    progressRailCloseTimerRef.current = window.setTimeout(() => setProgressRailOpen(false), 180);
  }

  const errorRows = [state.connectionError && state.runtimeStatus === "error", error].filter(Boolean).length;
  const canvasStyle = { "--canvas-notes": errorRows ? `repeat(${errorRows}, auto)` : undefined, "--bottom-row": bottomView ? "auto" : undefined } as CSSProperties;
  const hasPromptDraft = Boolean(prompt.trim());
  const commandDraft = prompt.trimStart().startsWith("/");
  const sendDisabled = !hasPromptDraft || (!commandDraft && (agentBusy || !workspaceId)) ||
    (paletteOpen && !activePaletteItem?.availability.enabled);
  const showWelcome = !runtimeSession?.messages.length && !state.runId && state.runStatus === "idle" && !agentBusy;

  return (
    <div className={`app-shell ${sidebarCollapsed ? "sidebar-collapsed" : ""} ${showRightPanel ? "activity-open" : ""}`} data-testid="studio-shell">
      <style>{APP_COMPAT_CSS + ACTIVITY_CSS}</style>
      <header className="frame-bar">
        <div className="frame-bar-left">
          <button type="button" className="frame-icon-button" onClick={() => setSidebarCollapsed((current) => !current)}
            title="Toggle sidebar" aria-label="Toggle sidebar" aria-expanded={!sidebarCollapsed}>
            <PanelLeft size={16} />
          </button>
          <img className="app-brand-mark" src="/hivo-icon.png" alt="Hivo Studio" />
        </div>
        <div className="frame-bar-right">
          <span className="sidebar-connection" data-status={state.runtimeStatus} title={state.connectionError ?? undefined}>
            {humanizeRuntimeStatus(state.runtimeStatus)}
          </span>
          {state.runtimeStatus === "error" ? (
            <button type="button" className="frame-icon-button" onClick={() => void store.initialize()} aria-label="Reconnect runtime" title="Reconnect runtime">
              <RefreshCw size={15} />
            </button>
          ) : null}
          <button type="button" className="toolbar-button" onClick={() => void runCommand("/models")}>
            <Settings size={15} /><span>Settings</span>
          </button>
          <button type="button" className="toolbar-button" onClick={() => void runCommand("/doctor")}>
            <Stethoscope size={15} /><span>Doctor</span>
          </button>
        </div>
      </header>

      <div className="shell-layout" style={shellLayoutStyle}>
        <ProjectNavigation store={store} state={state} workspacePath={workspacePath} onPathChange={setWorkspacePathInput}
          pathInputRef={workspaceInputRef} openingWorkspace={openingWorkspace} onOpenWorkspace={handleOpenWorkspace}
          onPickWorkspace={handlePickWorkspace} onOpenExplorer={handleOpenProjectExplorer} />

        <button className="sidebar-resizer" onPointerDown={handleSidebarResizeStart} type="button"
          aria-label="Resize sidebar" title="Drag to resize sidebar" tabIndex={sidebarCollapsed ? -1 : 0}
          onKeyDown={(event) => {
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            event.preventDefault();
            setSidebarWidth(clampSidebarWidth(effectiveSidebarWidth + (event.key === "ArrowLeft" ? -16 : 16)));
          }} />

        <main className="workspace-canvas" aria-label="Hivo Studio" style={canvasStyle}>
          <div className="canvas-toolbar" role="toolbar" aria-label="Run and workspace commands">
            <div className="toolbar-group">
              <button type="button" className="toolbar-button primary-toolbar" title={workspace?.path}
                onClick={() => {
                  setSidebarCollapsed(false);
                  if (!workspace) void handlePickWorkspace();
                  else globalThis.requestAnimationFrame(() => { workspaceInputRef.current?.focus(); workspaceInputRef.current?.select(); });
                }}>
                <Code2 size={16} /><span>{workspace?.name ?? "Select workspace"}</span><ChevronDown size={14} />
              </button>
              <span className="sidebar-connection orch-run-status" role="status" data-status={state.runStatus}>
                {state.runStatus.replaceAll("_", " ")}
              </span>
            </div>
            <div className="toolbar-group orch-command-strip">
              {runtimeSession?.swarmState?.nodes.length ? (
                <SwarmDock key={runtimeSession.id} session={runtimeSession} sessionToken="" onSessionUpdate={() => {}}
                  onControlRun={async (action) => { await store.controlRun(action); }} onSelectAgent={selectAgent}
                  onStartNewSession={() => { void store.createSession(); }} />
              ) : agentPanel.agents.length ? (
                <AgentIconRow agents={agentPanel.agents} selectedAgentId={selectedAgentId} panelOpen={agentPanelOpen} onSelectAgent={selectAgent} />
              ) : null}
              <button type="button" className={`frame-icon-button ${showRightPanel ? "active-toggle" : ""}`}
                onClick={() => store.setRightDrawerOpen(!showRightPanel)} aria-pressed={showRightPanel}
                aria-label="Toggle details panel" title="Toggle details panel"><Bot size={16} /></button>
              {TOOLBAR_COMMANDS.map(([command, Icon]) => {
                const spec = SLASH_COMMANDS.find((entry) => entry.command === command)!;
                const availability = commandAvailability(spec, state);
                const label = command === "/models" ? "Settings" : command === "/doctor" ? "Doctor" : spec.label_en;
                const active = command === "/diff" ? bottomView === "diff" : showRightPanel &&
                  ((state.activeRightTab === "plan" && (command === "/plan" || command === "/todo")) ||
                    (state.activeRightTab === "live" && command === "/live") || (state.activeRightTab === "trace" && command === "/trace"));
                return (
                  <button type="button" key={command} className={`frame-icon-button ${active ? "active-toggle" : ""}`}
                    data-command={command} aria-label={label} disabled={!availability.enabled}
                    title={availability.enabled ? `${label}: ${spec.description}` : availability.disabledReason}
                    onClick={() => void runCommand(command)}><Icon size={16} /></button>
                );
              })}
              <button type="button" className={`frame-icon-button ${bottomView === "terminal" ? "active-toggle" : ""}`}
                onClick={toggleTerminal} aria-label="Toggle terminal" title="Toggle terminal" aria-pressed={bottomView === "terminal"}>
                <TerminalSquare size={16} />
              </button>
              <button type="button" className={`frame-icon-button ${fileExplorerProject ? "active-toggle" : ""}`}
                onClick={() => { if (workspace) handleOpenProjectExplorer(workspace); }} title="Explore workspace files"
                aria-label="File Explorer" aria-pressed={Boolean(fileExplorerProject)} disabled={!workspace}>
                <FolderTree size={16} />
              </button>
            </div>
          </div>

          {state.connectionError && state.runtimeStatus === "error" && (
            <div className="compact-note orch-notice"><span>{state.connectionError}</span></div>
          )}
          {error && (
            <div role="alert" className="compact-note orch-notice">
              <span dir="auto">{error}</span>
              <button type="button" className="frame-icon-button" title="Dismiss error" aria-label="Dismiss error"
                onClick={() => { setLocalError(null); if (state.error) store.clearError(); }}><X size={15} /></button>
            </div>
          )}

          <section className={`hero-panel ${hasSessionView ? "session-active" : ""} ${showWelcome && hasSessionView ? "orch-welcome-draft" : ""}`}>
            <div className="hero-copy" data-testid={showWelcome ? "welcome-panel" : undefined}>
              {showWelcome ? (
                <>
                  <img className="hero-brand-mark" src="/hivo-icon.png" alt="" aria-hidden="true" />
                  <h1>Hivo Studio</h1>
                  <p className="hero-slogan">stop paying, stop thinking, stop prompting</p>
                </>
              ) : (
                <p className="hero-eyebrow">{humanSessionStatus(runtimeSession, agentBusy, connectionState)}</p>
              )}
            </div>

            <ThreadFeed key={runtimeSession?.id ?? "welcome"} session={hasSessionView ? runtimeSession : null}
              connectionState={connectionState} streamStatus={state.connectionStatus} lastEventAt={state.traceEvents.at(-1)?.created_at}
              onOpenActivity={openActivity} onOpenDiff={openDiff} onOpenFiles={openFiles} onOpenApprovals={openApprovals}
              onOpenPreview={handleOpenPreview} onOpenFileReference={handleOpenFileReference} rtlTextMode={rtlTextMode}
              agentPanel={agentPanel} approvalProps={approvalProps} showInlineApprovals={showInlineApprovals} visible={hasSessionView} />

            <div className={`composer-shell ${rtlTextMode ? "rtl-text-mode" : ""}`} data-testid="composer" style={{ "--composer-scale": String(activeScale) } as CSSProperties}>
              <div className={`composer-input-frame ${agentBusy ? "is-thinking" : ""}`}>
                {paletteOpen && (
                  <div className="hivo-slash-palette" role="listbox" aria-label="Slash commands" data-testid="slash-palette"
                    id={paletteId} aria-activedescendant={activePaletteItem ? `${paletteId}-${slashItemName(activePaletteItem.spec)}` : undefined}>
                    {paletteItems.length ? paletteItems.map(({ spec, availability }, index) => {
                      const name = slashItemName(spec);
                      const active = index === activePaletteIndex;
                      return (
                        <div key={spec.command} id={`${paletteId}-${name}`} ref={active ? activePaletteRef : undefined}
                          className={`hivo-slash-item ${active ? "is-selected" : ""} ${availability.enabled ? "" : "is-disabled"}`}
                          role="option" aria-selected={active} aria-disabled={!availability.enabled} data-testid={`slash-item-${name}`}
                          data-active={active} data-enabled={availability.enabled} onMouseDown={(event) => event.preventDefault()}
                          onMouseEnter={() => setPaletteIndex(index)} onClick={() => { if (availability.enabled) void executeComposerCommand(spec.command); }}>
                          <span className="hivo-slash-cmd" dir="ltr">{spec.command}</span>
                          <span className="orch-slash-label"><strong>{spec.label_en}</strong> <span lang="ar" dir="rtl">{spec.label_ar}</span>
                            <small data-testid={`slash-item-${name}-badge`}>{availability.enabled ? "Available" : "Disabled"}</small></span>
                          <span className="hivo-slash-desc">{spec.description}</span>
                          {!availability.enabled && <span className="hivo-slash-reason" data-testid={`slash-item-${name}-reason`}>{availability.disabledReason}</span>}
                        </div>
                      );
                    }) : <span className="orch-slash-empty" data-testid="slash-empty">No matching commands</span>}
                  </div>
                )}
                <textarea ref={promptTextareaRef} value={prompt} onChange={(event) => updatePrompt(event.target.value)} onKeyDown={handlePromptKeyDown}
                  placeholder="Ask Hivo to create or edit a project with Ollama..." rows={1} dir={rtlTextMode ? "rtl" : "auto"}
                  data-testid="composer-input" aria-label="Message" aria-expanded={paletteOpen} aria-controls={paletteOpen ? paletteId : undefined}
                  aria-activedescendant={activePaletteItem ? `${paletteId}-${slashItemName(activePaletteItem.spec)}` : undefined} />
                <div className="composer-input-actions">
                  <div className="composer-input-left">
                    <div className="access-menu-shell" ref={accessMenuShellRef}>
                      <button type="button" className={`composer-chip access-chip ${state.approvalPolicy === "autopilot" ? "danger-access-chip" : ""}`}
                        onClick={() => { if (paletteOpen) setPaletteDismissed(true); store.setComposerMenu(state.composerMenu === "access" ? null : "access"); }}
                        data-testid="approval-selector" title={ACCESS_DETAIL[state.approvalPolicy]} aria-label={`Access: ${ACCESS_LABEL[state.approvalPolicy]}`}
                        aria-expanded={state.composerMenu === "access"} disabled={agentBusy}>
                        <ShieldCheck size={14} /><span>{ACCESS_LABEL[state.approvalPolicy]}</span><ChevronDown size={14} />
                      </button>
                      {state.composerMenu === "access" && (
                        <div className="access-menu" aria-label="Approval policies">
                          {APPROVAL_POLICIES.map((policy) => (
                            <button type="button" key={policy} className={`access-option ${state.approvalPolicy === policy ? "selected" : ""}`}
                              onClick={() => requestApprovalPolicy(policy)} aria-pressed={state.approvalPolicy === policy} title={ACCESS_DETAIL[policy]}>
                              <strong>{ACCESS_LABEL[policy]}</strong>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                    <select className="hivo-mode-select" ref={routingModeRef} value={state.routingMode} data-testid="mode-selector"
                      aria-label="Routing mode" title="Routing mode" disabled={agentBusy} onBlur={() => {
                        if (store.getState().composerMenu === "mode") store.setComposerMenu(null);
                      }} onChange={(event) => {
                        const value = event.target.value as RoutingMode;
                        if (value === "plan_first") setPlanMode(true);
                        else store.setRoutingMode(value);
                      }}>
                      {ROUTING_MODES.map((mode) => <option key={mode} value={mode}>{ROUTING_LABEL[mode]}</option>)}
                    </select>
                  </div>
                  <div className="composer-input-right">
                    <button className={`composer-chip ${rtlTextMode ? "active-toggle" : ""}`} onClick={() => setRtlTextMode((current) => !current)}
                      type="button" title="Toggle RTL for Arabic text in the composer and chat messages" aria-pressed={rtlTextMode}>
                      <Languages size={15} /><span>RTL</span>
                    </button>
                    {runActive && (
                      <div className="orch-run-controls" data-testid="run-controls">
                        <button className="composer-chip" type="button"
                          data-testid={state.runStatus === "paused" ? "composer-resume" : "composer-pause"}
                          disabled={state.runStatus !== "running" && state.runStatus !== "paused"}
                          aria-label={state.runStatus === "paused" ? "Resume run" : "Pause run"}
                          title={state.runStatus === "paused" ? "Resume run" : "Pause run"}
                          onClick={() => void runCommand(state.runStatus === "paused" ? "/resume" : "/pause")}>
                          {state.runStatus === "paused" ? <Play size={14} /> : <Pause size={14} />}
                        </button>
                        <button className="composer-chip" type="button" data-testid="composer-cancel" aria-label="Cancel run" title="Cancel run"
                          onClick={() => void runCommand("/cancel")}><Square size={13} /></button>
                      </div>
                    )}
                    <button type="button" className={`send-button ${hasPromptDraft ? "has-draft" : ""} ${agentBusy ? "is-busy" : ""}`}
                      data-testid="composer-send" disabled={sendDisabled} onClick={() => void sendPrompt()} aria-label="Send message"
                      title={!workspaceId && !commandDraft ? "Open a workspace first" : agentBusy && !commandDraft ? "Working on your request" : hasPromptDraft ? "Send message" : "Write a message first"}>
                      {agentBusy && !commandDraft ? <LoaderCircle size={16} className="spin-icon" /> : hasPromptDraft ? <ArrowUp size={16} /> : <Play size={16} />}
                    </button>
                  </div>
                </div>
              </div>
              <div className="composer-footer">
                <button type="button" className="footer-pill" onClick={() => workspace ? openFiles() : void handlePickWorkspace()}>
                  <FolderOpen size={14} /><span>{workspace?.name ?? "Open workspace"}</span>
                </button>
                <button type="button" className="footer-pill" onClick={openActivity}><GitBranch size={14} /><span>Details</span></button>
                <button type="button" className={`footer-pill plan-mode-chip ${thinkFirst ? "active-toggle" : ""}`}
                  onClick={() => setPlanMode(!thinkFirst)} aria-pressed={thinkFirst} disabled={agentBusy}>
                  {thinkFirst ? <ToggleRight size={16} /> : <ToggleLeft size={16} />}<span>Plan mode</span>
                </button>
              </div>
              {!agentBusy && !commandDraft && shouldSuggestPlanMode(prompt, thinkFirst) && (
                <div className="plan-mode-suggestion-row">
                  <button type="button" className="plan-mode-suggestion" onClick={() => setPlanMode(true)}>
                    <Workflow size={14} /><span>Use plan mode</span>
                  </button>
                </div>
              )}
              {agentBusy && <div className="queue-strip"><span className="queue-pill" data-testid="run-status">{state.runStatus === "running" || submitting ? "Working now" : humanizeRuntimeStatus(state.runStatus)}</span></div>}
            </div>

            {showWelcome && !hasPromptDraft && (
              <div className="starter-list">
                {starterPrompts.map((starter) => (
                  <button type="button" key={starter} className="starter-row" onClick={() => { updatePrompt(starter); promptTextareaRef.current?.focus(); }}>
                    <Workflow size={15} /><span>{starter}</span>
                  </button>
                ))}
              </div>
            )}
          </section>

          {bottomView && (
            <section className="bottom-drawer">
              <div className="drawer-header">
                <div>
                  <strong>{bottomView === "terminal" ? "Terminal" : bottomView === "diff" ? "Code review" : bottomView === "preview" ? "Live preview" : "Workspace files"}</strong>
                  <span>{bottomView === "terminal" ? "Run a bounded read-only check on demand." : bottomView === "diff" ? "Compare run changes with the live Git diff." : "Inspect files inside the workspace."}</span>
                </div>
                <button type="button" className="frame-icon-button" onClick={closeBottom} title="Close drawer" aria-label="Close drawer"><X size={16} /></button>
              </div>
              {bottomView === "terminal" ? <TerminalDrawer state={state} store={store} />
                : bottomView === "preview" && previewPath && workspaceId ? (
                  <LivePreviewDrawer key={`${workspaceId}:${previewPath}`} workspaceId={workspaceId} path={previewPath}
                    resolvePreviewUrl={resolvePreviewUrl} onOpenFiles={openFiles} onClose={closeBottom} />
                ) : (
                  <>
                    {bottomView === "files" && listing?.error && <p className="muted">{listing.error}</p>}
                    <FileAndDiffDrawer key={workspaceId} open tab={bottomView === "diff" ? "diff" : "files"}
                      onTabChange={store.setActiveBottomTab} onClose={closeBottom} workspaceId={workspaceId} files={filePaths}
                      selectedPath={fileContent?.path ?? null} onSelectPath={selectPath} fileContent={fileContent}
                      resolvePreviewUrl={resolvePreviewUrl}
                      onOpenExternal={(url) => { void openAllowedExternal(url).catch((err: unknown) => setLocalError(errorText(err))); }}
                      diffs={overall === "already_verified" ? [] : state.diffs} verificationStatus={overall} checks={state.verifications}
                      checkpoints={checkpoints} onRollback={(id) => { void store.rollbackCheckpoint(id, true); }} />
                    {bottomView === "diff" && (
                      <details className="diff-column orch-git-diff">
                        <summary>Git diff{state.gitStatus?.branch ? ` · ${state.gitStatus.branch}` : ""}</summary>
                        <div className="diff-column-header"><span>{state.gitStatus?.is_repo ? "Working tree" : "Workspace Git"}</span>
                          <button type="button" onClick={() => void store.refreshWorkspaceGit()} disabled={!workspaceId || !connected}>Refresh</button>
                        </div>
                        <pre aria-label="Git diff">{state.gitError || state.gitDiff?.diff || (state.gitStatus?.is_repo ? "No Git changes." : "Open a Git workspace to show diff text.")}</pre>
                        {state.gitDiff?.truncated && <p className="muted">Git diff truncated by the runtime.</p>}
                      </details>
                    )}
                  </>
                )}
            </section>
          )}
        </main>

        {agentPanelOpen && (
          <AgentPanelOverlay agents={agentPanel.agents} backgroundJobs={agentPanel.backgroundJobs} selectedAgentId={selectedAgentId}
            onSelectAgent={selectAgent} onOpenDiff={openDiff} onClose={() => setSelectedAgent(null)} />
        )}
        {fileExplorerProject && (
          <FileExplorerPanel project={fileExplorerProject} filter={fileExplorerFilter} onFilterChange={setFileExplorerFilter}
            tree={fileExplorerTree} expandedDirs={expandedExplorerDirs ?? defaultExpanded} error={listing?.error}
            loading={connected && !listing}
            onToggleDir={(path) => setExpandedExplorerDirs((current) => {
              const expanded = current ?? defaultExpanded;
              return expanded.includes(path) ? expanded.filter((entry) => entry !== path) : [...expanded, path];
            })}
            onOpenFile={(path) => void handleOpenFileReference({ path, line: 1 })} onClose={() => setExplorerWorkspaceId(null)} />
        )}
        {activeFileReference && (
          <FileReferencePanel reference={activeFileReference} workspacePath={workspace?.path ?? ""}
            onClose={() => { referenceRequest.current += 1; setFileReference(null); }} />
        )}
        {showRightPanel && (
          <RunActivityPanel state={state} session={runtimeSession} plan={displayPlan} overall={overall}
            approvalProps={approvalProps} onEditPlan={editPlan} onTabChange={store.setActiveRightTab} onClose={() => store.setRightDrawerOpen(false)} />
        )}
      </div>

      {railCurrentStep && (
        <ProgressHoverRail open={progressRailOpen} currentStep={railCurrentStep} items={buildPrimaryActivityItems(runtimeSession!).slice(-12)}
          session={runtimeSession} onMouseEnter={openProgressRail} onMouseLeave={closeProgressRailSoon}
          onOpenPreview={handleOpenPreview} onOpenActivity={openActivity} />
      )}
      <HivoMascot visible={hivoPetVisible} raised={Boolean(bottomView)} />
      <StudioSettings store={store} state={state} hivoPetVisible={hivoPetVisible} onHivoPetVisibleChange={setHivoPetVisible}
        onApprovalPolicyChange={requestApprovalPolicy} />
      {confirmFullAccess && (
        <ConfirmationDialog title="Enable full access?" confirmLabel="Enable full access" onClose={() => setConfirmFullAccess(false)}
          onConfirm={() => { store.setApprovalPolicy("autopilot"); setConfirmFullAccess(false); }}>
          <p>Mini Hivo can change files without routine prompts inside the selected workspace. The workspace fence and runtime safety checks still apply.</p>
        </ConfirmationDialog>
      )}
      {rollbackPreview && (
        <RollbackDialog key={`${state.activeSessionId}:${rollbackPreview.checkpoint_id}`} checkpoint={rollbackPreview} diffs={state.diffs}
          onClose={() => setDismissedRollback(rollbackPreview)} onConfirm={() => {
            const current = store.getState();
            return current.activeSessionId === state.activeSessionId && current.rollbackPreview === rollbackPreview
              ? store.rollbackCheckpoint(rollbackPreview.checkpoint_id, true) : Promise.resolve(false);
          }} />
      )}
    </div>
  );
}


type FileReference = {
  path: string;
  line: number;
  lineEnd?: number;
};

type ActiveFileReference = FileReference & {
  content: string;
  status: "loading" | "ready" | "failed";
  error?: string;
};
type FileTreeNode = {
  key: string;
  name: string;
  path: string;
  isDir: boolean;
  children: FileTreeNode[];
};
const starterPrompts = [
  "Explain this project to me",
  "Analyze the workspace and suggest the safest first change"
];
function DrawerSection({
  title,
  children
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section className="drawer-section">
      <div className="drawer-section-title">{title}</div>
      {children}
    </section>
  );
}
function SessionTruthStrip({
  session,
  connectionState,
  sseState,
  lastEventAt
}: {
  session: AgentRuntimeSession;
  connectionState: "connected" | "disconnected";
  sseState: StreamStatus;
  lastEventAt?: string;
}) {
  const provider = session.providerTelemetry;
  const certification = getProviderCertification(provider);
  const reasoning = getReasoningTraceSummary(session);
  const status = sessionStatusTruth(session);
  return (
    <section className={`thread-status-row ${status.kind}`}>
      <div className="thread-status-head">
        <div className={`thread-status-dot ${status.kind}`} />
        <div>
          <strong>{status.label}</strong>
          <span>{humanizeRuntimeStatus(sseState)}</span>
        </div>
      </div>
      <div className="thread-status-meta">
        <span>Runtime {connectionState === "connected" ? "connected" : "disconnected"}</span>
        <span>SSE {humanizeRuntimeStatus(sseState)}</span>
        <span>Last event {formatOptionalTimestamp(lastEventAt)}</span>
        <span title={session.workspacePath}>Workspace {pathBasename(session.workspacePath)}</span>
        <span>Provider {provider?.activeProviderSource ?? session.activeProviderSource ?? "unknown"}</span>
        <span>Model {certification.authorModel}</span>
        <span>Router {certification.routerModel}</span>
        <span>Certification {certification.status}</span>
        <span>Gates {certification.certifiedGates.join(", ") || "none"}</span>
        <span>Runtime Calls {provider?.providerRequestCount ?? 0}</span>
        <span>Reasoning {provider?.reasoningAttempts ?? 0}</span>
        <span>Repairs {provider?.repairAttempts ?? 0}</span>
        <span>Tools {reasoning.toolRounds}</span>
        <span>Evidence {reasoning.evidenceCount}</span>
        <span>Gain {reasoning.informationGain}</span>
        <span>Stagnant {reasoning.stagnantRounds}</span>
        <span>Omitted {reasoning.contextOmissions}</span>
        <span>Verifier {reasoning.verifierVerdict}</span>
        <span>Final {provider?.finalResponseSource ?? "none"}</span>
        {provider?.lastError ? <span>Error {truncateLabel(provider.lastError, 64)}</span> : null}
        {provider?.lastFailure ? <span title={provider.lastFailure.responseExcerpt}>Failure {describeProviderFailure(provider.lastFailure)}</span> : null}
      </div>
    </section>
  );
}
function CopyMessageButton({ text }: { text: string }) {
  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // Ignore copy failures in passive message actions.
    }
  }

  return (
    <button className="thread-copy-button" onClick={() => void handleCopy()} title="Copy message">
      <Copy size={14} />
    </button>
  );
}

type MarkdownBlock =
  | { type: "code"; language: string; content: string }
  | { type: "text"; lines: string[] };
type ReasoningTimelineViewProps = {
  session: AgentRuntimeSession;

  mode: "inline" | "drawer";
  onOpenActivity?: () => void;
};

function ReasoningTimelineView({ session, mode, onOpenActivity }: ReasoningTimelineViewProps) {
  const timeline = useMemo(() => buildReasoningTimeline(session), [
    session.id,
    session.status,
    session.progressEvents,
    session.reasoningSummaries,
    session.latestDecisionPipeline,
    session.swarmState,
    session.recursiveSwarmRunState,
    session.runSummary
  ]);
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set());
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    setExpandedIds(new Set());
  }, [session.id]);

  useEffect(() => {
    if (!timeline.active) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, [timeline.active]);

  if (!timeline.items.length && session.status !== "running") return null;

  const limit = mode === "drawer" ? 36 : 10;
  const currentId = timeline.current.id;
  const durableItems = timeline.items.filter((item) => item.id !== currentId || item.children.length > 0);
  const flattened = flattenReasoningTimelineItems(durableItems, expandedIds);
  const visibleRows = limitTimelineRows(flattened, limit);
  const hiddenCount = Math.max(0, flattened.length - visibleRows.length);
  const elapsed = timeline.active ? formatElapsedSince(timeline.startedAt, now) : null;

  function toggleRow(itemId: string) {
    setExpandedIds((current) => {
      const next = new Set(current);
      if (next.has(itemId)) next.delete(itemId);
      else next.add(itemId);
      return next;
    });
  }

  return (
    <section className={`reasoning-timeline ${mode}`} aria-label={timeline.title}>
      <header className="reasoning-timeline-header">
        <div className="reasoning-timeline-heading">
          <span className="reasoning-timeline-eyebrow">
            {elapsed ? `Working for ${elapsed}` : timeline.title}
          </span>
          <strong>{timeline.title}</strong>
          <span>{timeline.subtitle}</span>
        </div>
        {mode === "inline" && onOpenActivity ? (
          <button className="activity-link" onClick={onOpenActivity} type="button">Details</button>
        ) : null}
      </header>

      <div className="reasoning-timeline-list">
        {visibleRows.map(({ item, depth }) => (
          <ReasoningTimelineRow
            key={item.id}
            item={item}
            depth={depth}
            expanded={expandedIds.has(item.id)}
            onToggle={() => toggleRow(item.id)}
            arabic={isArabicReasoningSession(session)}
          />
        ))}
        {hiddenCount ? (
          <div className="reasoning-timeline-more">
            +{hiddenCount} {isArabicReasoningSession(session) ? "خطوة مخفية" : "more step(s)"}
          </div>
        ) : null}
        <div className={`reasoning-timeline-current ${timeline.active ? "running" : "completed"}`} aria-live="polite">
          <span className="reasoning-timeline-current-icon"><Bot size={14} /></span>
          <div>
            <strong>{timeline.current.title}</strong>
            <span>{timeline.current.summary}</span>
            {timeline.nextStepTitle ? (
              <small>{isArabicReasoningSession(session) ? "التالي" : "Next"}: {timeline.nextStepTitle}</small>
            ) : null}
          </div>
        </div>
      </div>
    </section>
  );
}

function ReasoningTimelineRow({
  item,
  depth,
  expanded,
  onToggle,
  arabic
}: {
  item: ReasoningTimelineItem;
  depth: number;
  expanded: boolean;
  onToggle: () => void;
  arabic: boolean;
}) {
  const expandable = Boolean(item.children.length || item.facts.length || item.targetFiles.length || item.rationale);
  return (
    <div className={`reasoning-timeline-item ${item.status}`} style={{ "--reasoning-depth": depth } as CSSProperties}>
      <button
        className="reasoning-timeline-row"
        onClick={expandable ? onToggle : undefined}
        type="button"
        disabled={!expandable}
        aria-expanded={expandable ? expanded : undefined}
      >
        {item.children.length ? (
          expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />
        ) : (
          <span className="reasoning-timeline-spacer" />
        )}
        <span className={`reasoning-timeline-status ${item.status}`} />
        <span className="reasoning-timeline-copy">
          <strong>{item.title}</strong>
          <small>{formatReasoningItemMeta(item, arabic)}</small>
        </span>
      </button>
      {expanded ? (
        <div className="reasoning-timeline-detail">
          <p>{item.rationale ?? item.summary}</p>
          <div className="reasoning-timeline-facts">
            {item.facts.map((fact) => <span key={fact}>{fact}</span>)}
            {item.targetFiles.slice(0, 6).map((file) => <span key={file}>{file}</span>)}
            {item.children.length ? (
              <span>{item.children.length} {arabic ? "مهمة فرعية" : "child task(s)"}</span>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function flattenReasoningTimelineItems(
  items: ReasoningTimelineItem[],
  expandedIds: Set<string>,
  depth = 0
): Array<{ item: ReasoningTimelineItem; depth: number }> {
  const result: Array<{ item: ReasoningTimelineItem; depth: number }> = [];
  for (const item of items) {
    result.push({ item, depth });
    if (expandedIds.has(item.id)) {
      result.push(...flattenReasoningTimelineItems(item.children, expandedIds, depth + 1));
    }
  }
  return result;
}

function limitTimelineRows<T>(rows: T[], limit: number) {
  if (rows.length <= limit) return rows;
  return [rows[0]!, ...rows.slice(-(limit - 1))];
}

function formatReasoningItemMeta(item: ReasoningTimelineItem, arabic: boolean) {
  const metrics: string[] = [];
  if (item.subtitle) metrics.push(item.subtitle);
  if (item.thoughtCount) metrics.push(arabic ? `تفكير ${item.thoughtCount} مرة` : `Thought ${item.thoughtCount} time(s)`);
  if (item.fileCount) metrics.push(arabic ? `عرض ${item.fileCount} ملف` : `Viewed ${item.fileCount} file(s)`);
  if (item.commandCount) metrics.push(arabic ? `شغّل ${item.commandCount} أمر` : `Ran ${item.commandCount} command(s)`);
  return metrics.join(" | ") || item.summary;
}

function formatElapsedSince(startedAt: string | undefined, now: number) {
  const parsed = startedAt ? Date.parse(startedAt) : Number.NaN;
  if (!Number.isFinite(parsed)) return "0s";
  const elapsedSeconds = Math.max(0, Math.floor((now - parsed) / 1_000));
  if (elapsedSeconds < 60) return `${elapsedSeconds}s`;
  const minutes = Math.floor(elapsedSeconds / 60);
  return `${minutes}m ${String(elapsedSeconds % 60).padStart(2, "0")}s`;
}
function MessageMarkdown({
  text,
  workspacePath,
  onOpenFileReference
}: {
  text: string;
  workspacePath: string;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  const blocks = parseMarkdownBlocks(text);
  return (
    <div className="thread-entry-body markdown-message">
      {blocks.map((block, index) =>
        block.type === "code"
          ? (
            <div className="message-code-block" key={`code-${index}`}>
              {block.language ? <div className="message-code-language">{block.language}</div> : null}
              <pre><code>{block.content}</code></pre>
            </div>
          )
          : <MarkdownTextBlock block={block} key={`text-${index}`} workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} />
      )}
    </div>
  );
}

function MarkdownTextBlock({
  block,
  workspacePath,
  onOpenFileReference
}: {
  block: Extract<MarkdownBlock, { type: "text" }>;
  workspacePath: string;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  const nodes: ReactNode[] = [];
  let index = 0;
  while (index < block.lines.length) {
    const line = block.lines[index] ?? "";
    if (!line.trim()) {
      index += 1;
      continue;
    }
    if (/^\|.+\|$/.test(line) && block.lines[index + 1]?.includes("---")) {
      const tableLines: string[] = [];
      while (index < block.lines.length && /^\|.+\|$/.test(block.lines[index] ?? "")) {
        tableLines.push(block.lines[index] ?? "");
        index += 1;
      }
      nodes.push(renderMarkdownTable(tableLines, nodes.length, workspacePath, onOpenFileReference));
      continue;
    }
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const level = heading[1]!.length;
      const content = renderInlineMarkdown(heading[2]!, workspacePath, onOpenFileReference);
      nodes.push(level <= 2 ? <h3 key={nodes.length}>{content}</h3> : <h4 key={nodes.length}>{content}</h4>);
      index += 1;
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items: string[] = [];
      while (index < block.lines.length && /^\s*[-*]\s+/.test(block.lines[index] ?? "")) {
        items.push((block.lines[index] ?? "").replace(/^\s*[-*]\s+/, ""));
        index += 1;
      }
      nodes.push(
        <ul key={nodes.length}>
          {items.map((item, itemIndex) => <li key={`${itemIndex}-${item}`}>{renderInlineMarkdown(item, workspacePath, onOpenFileReference)}</li>)}
        </ul>
      );
      continue;
    }
    const paragraph: string[] = [];
    while (
      index < block.lines.length &&
      block.lines[index]?.trim() &&
      !/^(#{1,4})\s+/.test(block.lines[index] ?? "") &&
      !/^\s*[-*]\s+/.test(block.lines[index] ?? "") &&
      !(/^\|.+\|$/.test(block.lines[index] ?? "") && block.lines[index + 1]?.includes("---"))
    ) {
      paragraph.push(block.lines[index] ?? "");
      index += 1;
    }
    nodes.push(<p key={nodes.length}>{renderInlineMarkdown(paragraph.join(" "), workspacePath, onOpenFileReference)}</p>);
  }
  return <>{nodes}</>;
}

function parseMarkdownBlocks(text: string): MarkdownBlock[] {
  const lines = text.split(/\r?\n/);
  const blocks: MarkdownBlock[] = [];
  let textLines: string[] = [];
  let codeLanguage = "";
  let codeLines: string[] | null = null;
  const flushText = () => {
    if (textLines.length) {
      blocks.push({ type: "text", lines: textLines });
      textLines = [];
    }
  };
  for (const line of lines) {
    const fence = line.match(/^```(\w+)?\s*$/);
    if (fence) {
      if (codeLines) {
        blocks.push({ type: "code", language: codeLanguage, content: codeLines.join("\n") });
        codeLines = null;
        codeLanguage = "";
      } else {
        flushText();
        codeLanguage = fence[1] ?? "";
        codeLines = [];
      }
      continue;
    }
    if (codeLines) {
      codeLines.push(line);
    } else {
      textLines.push(line);
    }
  }
  if (codeLines) blocks.push({ type: "code", language: codeLanguage, content: codeLines.join("\n") });
  flushText();
  return blocks;
}

function renderInlineMarkdown(
  text: string,
  workspacePath: string,
  onOpenFileReference: (reference: FileReference) => void | Promise<void>
): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /(\[([^\]]+)\]\(([^)]+)\)|`([^`]+)`|\[((?:[A-Za-z]:)?[^:[\]\n]+\.[A-Za-z0-9]+):(\d+)(?:-(\d+))?\]|\*\*([^*\n]+)\*\*|((?:(?:[A-Za-z]:)?[\\/])?(?:(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+|[A-Za-z0-9_.-]+\.(?:tsx?|jsx?|mjs|cjs|json|md|css|scss|html|py|rs|go|java|cs|cpp|c|h|sql|yaml|yml|toml|sh|ps1)))(?::(\d+)(?:-(\d+))?)?)/g;
  let cursor = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index === undefined) continue;
    if (match.index > cursor) nodes.push(text.slice(cursor, match.index));
    if (match[4]) {
      const inlineFileRef = parseWorkspaceFileHref(match[4], workspacePath);
      nodes.push(
        inlineFileRef
          ? (
            <code key={`code-file-ref-${match.index}`}>
              <MarkdownLink
                href={`hivo-file:${encodeURIComponent(inlineFileRef.path)}:${inlineFileRef.line}${inlineFileRef.lineEnd ? `-${inlineFileRef.lineEnd}` : ""}`}
                label={match[4]}
                workspacePath={workspacePath}
                onOpenFileReference={onOpenFileReference}
              />
            </code>
          )
          : <code key={`code-${match.index}`}>{match[4]}</code>
      );
    } else if (match[5] && match[6]) {
      const reference = {
        path: match[5].trim(),
        line: Number.parseInt(match[6], 10),
        lineEnd: match[7] ? Number.parseInt(match[7], 10) : undefined
      };
      nodes.push(
        <MarkdownLink
          href={`hivo-file:${encodeURIComponent(reference.path)}:${reference.line}${reference.lineEnd ? `-${reference.lineEnd}` : ""}`}
          label={`${reference.path}:${reference.line}${reference.lineEnd ? `-${reference.lineEnd}` : ""}`}
          workspacePath={workspacePath}
          onOpenFileReference={onOpenFileReference}
          key={`file-ref-${match.index}`}
        />
      );
    } else if (match[8]) {
      nodes.push(<strong key={`strong-${match.index}`}>{match[8]}</strong>);
    } else if (match[9]) {
      const label = `${match[9]}${match[10] ? `:${match[10]}${match[11] ? `-${match[11]}` : ""}` : ""}`;
      nodes.push(<MarkdownLink key={`plain-file-ref-${match.index}`} href={label} label={label}
        workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} />);
    } else {
      const label = match[2] ?? "";
      const href = match[3] ?? "";
      nodes.push(<MarkdownLink href={href} label={label} workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} key={`link-${match.index}`} />);
    }
    cursor = match.index + match[0].length;
  }
  if (cursor < text.length) nodes.push(text.slice(cursor));
  return nodes;
}

function MarkdownLink({
  href,
  label,
  workspacePath,
  onOpenFileReference
}: {
  href: string;
  label: string;
  workspacePath: string;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  const externalUrl = allowedExternalUrl(href);
  const fileRef = externalUrl ? null : parseFileRef(href) ?? parseWorkspaceFileHref(href, workspacePath);
  if (!fileRef && !externalUrl) return <span>{label}</span>;
  function handleClick(event: MouseEvent) {
    event.preventDefault();
    if (fileRef) void onOpenFileReference(fileRef);
    else if (externalUrl) void openAllowedExternal(externalUrl).catch(() => {});
  }
  return (
    <a href={externalUrl ?? "#file-reference"} onClick={handleClick} rel="noopener noreferrer" referrerPolicy="no-referrer"
      className={fileRef ? "message-file-ref" : undefined}>{label}</a>
  );
}

function renderMarkdownTable(
  lines: string[],
  key: number,
  workspacePath: string,
  onOpenFileReference: (reference: FileReference) => void | Promise<void>
) {
  const rows = lines
    .filter((line) => !/^\|\s*-+/.test(line))
    .map((line) => line.split("|").slice(1, -1).map((cell) => cell.trim()));
  const [header, ...body] = rows;
  return (
    <div className="message-table-wrap" key={`table-${key}`}>
      <table>
        {header ? <thead><tr>{header.map((cell, index) => <th key={`${index}-${cell}`}>{renderInlineMarkdown(cell, workspacePath, onOpenFileReference)}</th>)}</tr></thead> : null}
        <tbody>
          {body.map((row, rowIndex) => (
            <tr key={`${rowIndex}-${row.join("|")}`}>
              {row.map((cell, cellIndex) => <td key={`${cellIndex}-${cell}`}>{renderInlineMarkdown(cell, workspacePath, onOpenFileReference)}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function parseFileRef(href: string) {
  const scheme = href.startsWith("hivo-file:")
    ? "hivo-file:"
    : href.startsWith("orchcode-file:")
      ? "orchcode-file:"
      : "";
  if (!scheme) return null;
  const rest = href.slice(scheme.length);
  const separator = rest.lastIndexOf(":");
  if (separator <= 0) return null;
  const pathPart = rest.slice(0, separator);
  const linePart = rest.slice(separator + 1);
  const [lineValue, lineEndValue] = linePart.split("-");
  const line = Number.parseInt(lineValue ?? "", 10);
  const lineEnd = lineEndValue ? Number.parseInt(lineEndValue, 10) : undefined;
  if (!Number.isFinite(line)) return null;
  try {
    const path = decodeURIComponent(pathPart).replaceAll("\\", "/");
    return isSafeRelativeFilePath(path) ? { path, line, lineEnd: Number.isFinite(lineEnd) ? lineEnd : undefined } : null;
  } catch {
    return null;
  }
}

function parseWorkspaceFileHref(href: string, workspacePath: string): FileReference | null {
  if (/^(?:https?|mailto|tel):/i.test(href)) return null;
  let decoded: string;
  try {
    decoded = decodeURIComponent(href);
  } catch {
    decoded = href;
  }
  const match = decoded.trim().match(/^(.+?)(?::(\d+)(?:-(\d+))?|#L(\d+)(?:-L?(\d+))?)?$/);
  if (!match) return null;
  let path = (match[1] ?? "").replaceAll("\\", "/").replace(/^\.\//, "");
  const normalizedWorkspace = normalizeWorkspacePath(workspacePath).replaceAll("\\", "/").replace(/\/+$/, "");
  const windowsPath = /^[A-Za-z]:\//.test(normalizedWorkspace);
  const pathUnderRoot = windowsPath ? path.toLowerCase().startsWith(`${normalizedWorkspace.toLowerCase()}/`) : path.startsWith(`${normalizedWorkspace}/`);
  if (normalizedWorkspace && pathUnderRoot) {
    path = path.slice(normalizedWorkspace.length + 1);
  }
  if (!isSafeRelativeFilePath(path) || !looksLikeFilePath(path)) return null;
  const line = Number.parseInt(match[2] ?? match[4] ?? "1", 10);
  const lineEndValue = match[3] ?? match[5];
  const lineEnd = lineEndValue ? Number.parseInt(lineEndValue, 10) : undefined;
  return { path, line, lineEnd };
}

function looksLikeFilePath(targetPath: string) {
  return /(?:^|\/)[A-Za-z0-9_.-]+\.[A-Za-z0-9]+$/.test(targetPath);
}

function FileReferencePanel({
  reference,
  workspacePath,
  onClose
}: {
  reference: ActiveFileReference;
  workspacePath: string;
  onClose: () => void;
}) {
  const lineRefs = useRef<Map<number, HTMLDivElement>>(new Map());
  const lines = reference.content.split(/\r?\n/);
  const lineEnd = reference.lineEnd ?? reference.line;
  useEffect(() => {
    const target = lineRefs.current.get(reference.line);
    target?.scrollIntoView?.({ block: "center" });
  }, [reference.path, reference.line, reference.status]);

  async function handleOpenFile() {
    if (!workspacePath || reference.status !== "ready" || !isSafeRelativeFilePath(reference.path)) return;
    if (isTauriDesktop()) {
      const separator = workspacePath.includes("\\") ? "\\" : "/";
      const root = workspacePath.replace(/[\\/]+$/, "");
      const relative = reference.path.replace(/[\\/]/g, () => separator);
      try { await openExternalSafe(`${root}${separator}${relative}`); return; } catch { /* Copy the reference if the native opener refuses it. */ }
    }
    try { await navigator.clipboard.writeText(`${reference.path}:${reference.line}`); } catch { /* The reference remains visible in the header. */ }
  }

  return (
    <aside className="file-reference-panel">
      <div className="file-reference-backdrop" onClick={onClose} />
      <section className="file-reference-drawer">
        <div className="drawer-header">
          <div>
            <strong>{reference.path}</strong>
            <span>
              {reference.status === "ready"
                ? `Line ${reference.line}${reference.lineEnd ? `-${reference.lineEnd}` : ""}`
                : reference.status === "loading"
                  ? "Loading file preview..."
                  : "Preview failed"}
            </span>
          </div>
          <div className="file-reference-actions">
            <button
              className="vscode-open-button"
              onClick={() => void handleOpenFile()}
              title={isTauriDesktop() ? "Open workspace file" : "Copy file location"}
              disabled={reference.status !== "ready"}
              type="button"
            >
              <Code2 size={15} />
              <span>{isTauriDesktop() ? "Open file" : "Copy location"}</span>
            </button>
            <button className="frame-icon-button" onClick={onClose} title="Close file preview">
              <X size={16} />
            </button>
          </div>
        </div>

        {reference.status === "failed" ? (
          <div className="file-reference-error">{reference.error ?? "Could not open this file reference."}</div>
        ) : reference.status === "loading" ? (
          <div className="file-reference-loading">Opening file inside Hivo...</div>
        ) : (
          <div className="file-reference-code" role="region" aria-label={`${reference.path} preview`}>
            {lines.map((line, index) => {
              const lineNumber = index + 1;
              const highlighted = lineNumber >= reference.line && lineNumber <= lineEnd;
              return (
                <div
                  key={`${reference.path}-${lineNumber}`}
                  ref={(node) => {
                    if (node) lineRefs.current.set(lineNumber, node);
                    else lineRefs.current.delete(lineNumber);
                  }}
                  className={`file-reference-line ${highlighted ? "highlighted" : ""}`}
                >
                  <span className="file-reference-line-number">{lineNumber}</span>
                  <code>{line || " "}</code>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </aside>
  );
}

function FileExplorerPanel({
  project,
  filter,
  onFilterChange,
  tree,
  expandedDirs,
  onToggleDir,
  onOpenFile,
  onClose,
  loading,
  error
}: {
  project: WorkspaceRecord;
  loading?: boolean;
  error?: string;
  filter: string;
  onFilterChange: (value: string) => void;
  tree: FileTreeNode[];
  expandedDirs: string[];
  onToggleDir: (targetPath: string) => void;
  onOpenFile: (targetPath: string) => void;
  onClose: () => void;
}) {
  return (
    <aside className="file-reference-panel">
      <div className="file-reference-backdrop" onClick={onClose} />
      <section className="file-reference-drawer file-explorer-drawer">
        <div className="drawer-header">
          <div>
            <strong>{project.name}</strong>
            <span>{project.path}</span>
          </div>
          <div className="file-reference-actions">
            <button className="frame-icon-button" onClick={onClose} title="Close file explorer" type="button">
              <X size={16} />
            </button>
          </div>
        </div>

        <div className="file-explorer-toolbar">
          <input
            value={filter}
            onChange={(event) => onFilterChange(event.target.value)}
            aria-label="Filter files"
            placeholder="Filter files..."
          />
        </div>

        <div className="file-explorer-tree" role="tree" aria-label={`${project.name} files`}>
          {tree.length ? (
            tree.map((node) => (
              <FileTreeNodeRow
                key={node.key}
                node={node}
                depth={0}
                expandedDirs={expandedDirs}
                onToggleDir={onToggleDir}
                onOpenFile={onOpenFile}
              />
            ))
          ) : (
            <div className="file-reference-loading">{loading ? "Loading workspace files?" : error ?? "No files match this filter."}</div>
          )}
        </div>
      </section>
    </aside>
  );
}

function FileTreeNodeRow({
  node,
  depth,
  expandedDirs,
  onToggleDir,
  onOpenFile
}: {
  node: FileTreeNode;
  depth: number;
  expandedDirs: string[];
  onToggleDir: (targetPath: string) => void;
  onOpenFile: (targetPath: string) => void;
}) {
  const expanded = node.isDir && expandedDirs.includes(node.path);
  return (
    <div className="file-tree-node">
      <button
        className={`file-tree-row ${node.isDir ? "is-directory" : "is-file"}`}
        style={{ paddingLeft: `${12 + depth * 18}px` }}
        onClick={() => (node.isDir ? onToggleDir(node.path) : onOpenFile(node.path))}
        title={node.path}
        type="button"
      >
        {node.isDir ? (expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />) : <span className="file-tree-spacer" />}
        {node.isDir ? <FolderOpen size={14} /> : <FileText size={14} />}
        <span>{node.name}</span>
      </button>
      {node.isDir && expanded
        ? node.children.map((child) => (
          <FileTreeNodeRow
            key={child.key}
            node={child}
            depth={depth + 1}
            expandedDirs={expandedDirs}
            onToggleDir={onToggleDir}
            onOpenFile={onOpenFile}
          />
        ))
        : null}
    </div>
  );
}

function CurrentStepCard({
  session,
  currentStep,
  canReconnect,
  onOpenActivity
}: {
  session: AgentRuntimeSession;
  currentStep: ActivityStreamItem;
  canReconnect: boolean;
  onOpenActivity: () => void;
}) {
  return (
    <section className={`thread-status-row ${currentStep.status}`}>
      <div className="thread-status-head">
        <div className={`thread-status-dot ${currentStep.status}`} />
        <div>
          <strong>{currentStep.title}</strong>
          <span>{currentStep.summary}</span>
        </div>
      </div>
      <div className="thread-status-meta">
        <span>{humanizeRuntimeStatus(session.status)}</span>
        <span>{humanizeLifecycleStage(session.lifecycleStage)}</span>
        <span>{humanizeRunMode(session.runMode)}</span>
        <span>{describeVerificationState(session)}</span>
      </div>
      <div className="command-actions">
        <button onClick={onOpenActivity}>{canReconnect ? "Open details" : "Show details"}</button>
      </div>
    </section>
  );
}
type ThoughtChainStatus = AgentRuntimeSwarmNode["status"];

type ThoughtChainRow = {
  id: string;
  title: string;
  subtitle: string;
  summary: string;
  prompt?: string;
  status: ThoughtChainStatus;
  thoughtCount: number;
  fileNames: string[];
  commandCount: number;
  children: ThoughtChainRow[];
};

function RecursiveThoughtChain({
  session,
  onOpenActivity
}: {
  session: AgentRuntimeSession;
  onOpenActivity: () => void;
}) {
  const activityProjection = getRunActivityProjection(session);
  const rows = useMemo(() => buildThoughtChainRows(session), [
    session.commandExecutions,
    session.commandRequests,
    session.id,
    session.progressEvents,
    session.recursiveSwarmRunState,
    session.status,
    session.swarmState
  ]);
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set());
  if (!rows.length) return null;

  const active = Boolean(activityProjection?.ephemeralStatus)
    || session.status === "running"
    || hasActiveThoughtRows(rows);
  const visibleRows = flattenThoughtRows(rows, expandedIds).slice(0, 14);
  const hiddenCount = Math.max(0, countThoughtRows(rows, 96) - visibleRows.length);
  const liveLabel = activityProjection?.ephemeralStatus?.text ?? (active ? "Thinking..." : "Chain settled.");

  function toggleRow(rowId: string) {
    setExpandedIds((current) => {
      const next = new Set(current);
      if (next.has(rowId)) next.delete(rowId);
      else next.add(rowId);
      return next;
    });
  }

  return (
    <section className="thought-chain-panel" aria-label="Recursive thought and action chain">
      <div className="thought-chain-header">
        <div>
          <strong>Thought chain</strong>
          <span>Recursive parent agents add child tasks, prompts, and actions as they run.</span>
        </div>
        <button className="activity-link" onClick={onOpenActivity} type="button">Details</button>
      </div>
      <div className="thought-chain-list">
        {visibleRows.map(({ row, depth }) => {
          const expanded = expandedIds.has(row.id);
          const hasChildren = row.children.length > 0;
          return (
            <div
              key={row.id}
              className={`thought-chain-node ${row.status}`}
              style={{ "--thought-depth": depth } as CSSProperties}
            >
              <button
                className="thought-chain-row"
                onClick={() => hasChildren ? toggleRow(row.id) : undefined}
                type="button"
                aria-expanded={hasChildren ? expanded : undefined}
              >
                {hasChildren ? (
                  expanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />
                ) : (
                  <span className="thought-chain-spacer" />
                )}
                <span className={`thought-chain-status ${row.status}`} />
                <span className="thought-chain-copy">
                  <strong>{formatThoughtMetricLabel(row)}</strong>
                  <small>{row.subtitle}</small>
                </span>
              </button>
              {expanded ? (
                <div className="thought-chain-detail">
                  <p>{row.summary}</p>
                  {row.prompt ? <pre>{truncateThoughtText(row.prompt, 900)}</pre> : null}
                  <div className="thought-chain-tags">
                    {row.fileNames.slice(0, 4).map((file) => <span key={file}>{file}</span>)}
                    {row.fileNames.length > 4 ? <span>+{row.fileNames.length - 4} file(s)</span> : null}
                    {row.children.length ? <span>{row.children.length} child node(s)</span> : null}
                  </div>
                </div>
              ) : null}
            </div>
          );
        })}
        {hiddenCount ? <div className="thought-chain-more">+{hiddenCount} more node(s) in the tree</div> : null}
        <div className={`thought-chain-live-row ${active ? "running" : "completed"}`}>
          <span><Bot size={14} /></span>
          <small>{liveLabel}</small>
        </div>
      </div>
    </section>
  );
}

function buildThoughtChainRows(session: AgentRuntimeSession): ThoughtChainRow[] {
  const activityProjection = getRunActivityProjection(session);
  if (activityProjection?.durableRows.length) {
    return activityProjection.durableRows.slice(-12).map((row) => ({
      id: `activity:${row.id}`,
      title: row.title,
      subtitle: row.kind.replaceAll("_", " "),
      summary: row.summary,
      status: mapActivityStatusToThoughtStatus(row.status),
      thoughtCount: row.kind === "thought" || row.kind === "split" ? 1 : 0,
      fileNames: [],
      commandCount: row.kind === "command" ? 1 : 0,
      children: []
    }));
  }
  const recursiveTree = session.recursiveSwarmRunState?.tree;
  if (recursiveTree?.nodes?.length) {
    if (recursiveTree.nodes.length > 80) {
      return buildCompactThoughtRowsFromNodes(session, recursiveTree.nodes);
    }
    const byParent = new Map<string, AgentRuntimeSwarmNode[]>();
    const byId = new Map(recursiveTree.nodes.map((node) => [node.id, node]));
    for (const node of recursiveTree.nodes) {
      if (!node.parentId) continue;
      const children = byParent.get(node.parentId) ?? [];
      children.push(node);
      byParent.set(node.parentId, children);
    }
    for (const children of byParent.values()) {
      children.sort(compareThoughtNodes);
    }
    const root = byId.get(recursiveTree.rootId) ?? recursiveTree.nodes[0];
    if (root) {
      return [buildThoughtRowFromNode(session, root, byParent, new Set(), true)];
    }
  }
  const swarm = session.swarmState;
  if (swarm?.nodes.length) {
    if (swarm.nodes.length > 80) {
      return buildCompactThoughtRowsFromNodes(session, swarm.nodes);
    }
    const byParent = new Map<string, AgentRuntimeSwarmNode[]>();
    const byId = new Map(swarm.nodes.map((node) => [node.id, node]));
    for (const node of swarm.nodes) {
      if (!node.parentId) continue;
      const children = byParent.get(node.parentId) ?? [];
      children.push(node);
      byParent.set(node.parentId, children);
    }
    for (const children of byParent.values()) {
      children.sort(compareThoughtNodes);
    }
    const root = byId.get(swarm.rootId) ?? swarm.nodes[0];
    if (root) {
      return [buildThoughtRowFromNode(session, root, byParent, new Set(), true)];
    }
  }
  return session.progressEvents.slice(-8).map((event) => ({
    id: `progress:${event.id}`,
    title: event.taskTitle ?? event.stage.replaceAll("_", " "),
    subtitle: event.agentName ? `${event.agentName} | ${event.stage}` : event.stage.replaceAll("_", " "),
    summary: event.summary,
    status: mapProgressStatusToThoughtStatus(event.status),
    thoughtCount: 1,
    fileNames: event.targetFiles,
    commandCount: /command/i.test(`${event.taskTitle ?? ""} ${event.summary}`) ? 1 : 0,
    children: []
  }));
}

function buildThoughtRowFromNode(
  session: AgentRuntimeSession,
  node: AgentRuntimeSwarmNode,
  byParent: Map<string, AgentRuntimeSwarmNode[]>,
  seen: Set<string>,
  root = false
): ThoughtChainRow {
  if (seen.has(node.id)) {
    return {
      id: node.id,
      title: node.name,
      subtitle: `${node.name} | ${node.role}`,
      summary: "Cycle detected while projecting the recursive chain.",
      status: "blocked",
      thoughtCount: 1,
      fileNames: [],
      commandCount: 0,
      children: []
    };
  }
  const nextSeen = new Set(seen);
  nextSeen.add(node.id);
  const childNodes = byParent.get(node.id) ?? [];
  const children = childNodes.map((child) => buildThoughtRowFromNode(session, child, byParent, nextSeen));
  const descendantRows = collectThoughtDescendants(children);
  const fileNames = uniqueThoughtValues([
    ...node.targetFiles,
    ...node.changedFiles,
    ...node.ownedPaths,
    ...descendantRows.flatMap((row) => row.fileNames)
  ]);
  const directThoughtCount = isThoughtAgentNode(node) ? 1 : 0;
  const thoughtCount = Math.max(1, directThoughtCount + descendantRows.filter((row) => row.thoughtCount > 0).length);
  const commandCount = root ? session.commandRequests.length + session.commandExecutions.length : commandCountForNode(session, node);
  return {
    id: node.id,
    title: node.name,
    subtitle: `${node.name} | ${node.role} | ${humanizeSwarmNodeStatus(node.status)}`,
    summary: node.currentAction ?? node.summary ?? node.objective,
    prompt: node.taskPrompt ?? node.prompt,
    status: node.status,
    thoughtCount,
    fileNames,
    commandCount,
    children
  };
}

function flattenThoughtRows(rows: ThoughtChainRow[], expandedIds: Set<string>, depth = 0): Array<{ row: ThoughtChainRow; depth: number }> {
  const result: Array<{ row: ThoughtChainRow; depth: number }> = [];
  for (const row of rows) {
    result.push({ row, depth });
    if (expandedIds.has(row.id)) {
      result.push(...flattenThoughtRows(row.children, expandedIds, depth + 1));
    }
  }
  return result;
}

function collectThoughtDescendants(rows: ThoughtChainRow[]): ThoughtChainRow[] {
  return rows.flatMap((row) => [row, ...collectThoughtDescendants(row.children)]);
}

function countThoughtRows(rows: ThoughtChainRow[], cap = Number.POSITIVE_INFINITY): number {
  let count = 0;
  const stack = [...rows];
  while (stack.length && count < cap) {
    const row = stack.pop()!;
    count += 1;
    stack.push(...row.children);
  }
  return count;
}

function formatThoughtMetricLabel(row: ThoughtChainRow) {
  const parts = [`Thought ${Math.max(1, row.thoughtCount)} time(s)`];
  if (row.fileNames.length) parts.push(`Viewed ${row.fileNames.length} file(s)`);
  if (row.commandCount) parts.push(`Ran ${row.commandCount} command(s)`);
  return parts.join(", ");
}

function compareThoughtNodes(left: AgentRuntimeSwarmNode, right: AgentRuntimeSwarmNode) {
  return thoughtStatusRank(left.status) - thoughtStatusRank(right.status)
    || thoughtKindRank(left.kind) - thoughtKindRank(right.kind)
    || left.name.localeCompare(right.name)
    || left.id.localeCompare(right.id);
}

function thoughtStatusRank(status: ThoughtChainStatus) {
  if (status === "running") return 0;
  if (status === "queued") return 1;
  if (status === "blocked" || status === "failed") return 2;
  if (status === "idle") return 3;
  return 4;
}

function thoughtKindRank(kind: AgentRuntimeSwarmNode["kind"]) {
  if (kind === "root") return 0;
  if (kind === "group") return 1;
  if (kind === "coordinator" || kind === "splitter") return 2;
  if (kind === "worker" || kind === "specialist" || kind === "executor" || kind === "task_agent") return 3;
  if (kind === "collector" || kind === "aggregator") return 4;
  if (kind === "gate" || kind === "goal_keeper") return 5;
  return 6;
}

function isThoughtAgentNode(node: AgentRuntimeSwarmNode) {
  return node.kind !== "group" && node.kind !== "work_item" && node.kind !== "gate";
}

function commandCountForNode(session: AgentRuntimeSession, node: AgentRuntimeSwarmNode) {
  const needles = [node.id, node.name, node.role, ...node.workItemRefs].filter(Boolean).map((value) => value.toLowerCase());
  if (!needles.length) return 0;
  const records = [...session.commandRequests, ...session.commandExecutions];
  return records.filter((record) => {
    const haystack = [
      "command" in record ? String(record.command) : "",
      "reason" in record ? String(record.reason) : "",
      "message" in record ? String(record.message ?? "") : ""
    ].join(" ").toLowerCase();
    return needles.some((needle) => haystack.includes(needle));
  }).length;
}

function mapProgressStatusToThoughtStatus(status: AgentRuntimeSession["progressEvents"][number]["status"]): ThoughtChainStatus {
  if (status === "completed") return "completed";
  if (status === "blocked") return "blocked";
  if (status === "failed") return "failed";
  if (status === "queued") return "queued";
  return "running";
}

function mapActivityStatusToThoughtStatus(status: NonNullable<NonNullable<AgentRuntimeSession["swarmState"]>["activityProjection"]>["durableRows"][number]["status"]): ThoughtChainStatus {
  if (status === "completed") return "completed";
  if (status === "blocked") return "blocked";
  if (status === "failed") return "failed";
  if (status === "queued") return "queued";
  return "running";
}

function getRunActivityProjection(session: AgentRuntimeSession) {
  return session.swarmState?.activityProjection ?? session.recursiveSwarmRunState?.activityProjection;
}

function hasActiveThoughtRows(rows: ThoughtChainRow[]) {
  const stack = [...rows];
  let visited = 0;
  while (stack.length && visited < 80) {
    const row = stack.pop()!;
    visited += 1;
    if (row.status === "queued" || row.status === "running" || row.status === "idle") return true;
    stack.push(...row.children);
  }
  return false;
}

function buildCompactThoughtRowsFromNodes(session: AgentRuntimeSession, nodes: AgentRuntimeSwarmNode[]): ThoughtChainRow[] {
  const ranked = [...nodes]
    .sort(compareThoughtNodes)
    .slice(0, 12);
  const totalFiles = uniqueThoughtValues(nodes.flatMap((node) => [...node.targetFiles, ...node.changedFiles, ...node.ownedPaths]));
  return ranked.map((node, index) => ({
    id: `compact:${node.id}`,
    title: node.name,
    subtitle: `${node.name} | ${node.role} | ${humanizeSwarmNodeStatus(node.status)}`,
    summary: node.currentAction ?? node.summary ?? node.objective,
    prompt: node.taskPrompt ?? node.prompt,
    status: node.status,
    thoughtCount: index === 0 ? Math.max(1, nodes.filter(isThoughtAgentNode).length) : 1,
    fileNames: index === 0 ? totalFiles : uniqueThoughtValues([...node.targetFiles, ...node.changedFiles, ...node.ownedPaths]),
    commandCount: index === 0 ? session.commandRequests.length + session.commandExecutions.length : commandCountForNode(session, node),
    children: []
  }));
}

function humanizeSwarmNodeStatus(status: ThoughtChainStatus) {
  if (status === "completed") return "Done";
  return status.replaceAll("_", " ");
}

function truncateThoughtText(value: string, max: number) {
  return value.length > max ? `${value.slice(0, max - 3).trimEnd()}...` : value;
}

function uniqueThoughtValues(values: string[]) {
  return [...new Set(values.map((value) => value.trim()).filter(Boolean))];
}

function InlineAgentOverview({
  agents,
  onOpenActivity
}: {
  agents: AgentSidePanelAgentView[];
  onOpenActivity: () => void;
}) {
  const visibleAgents = agents.slice(0, 4);
  const extraCount = Math.max(0, agents.length - visibleAgents.length);
  return (
    <section className="inline-agent-overview">
      <div className="inline-agent-overview-header">
        <strong>Working team</strong>
        <button className="activity-link" onClick={onOpenActivity}>Open side panel</button>
      </div>
      <div className="inline-agent-chip-row">
        {visibleAgents.map((agent) => (
          <div key={agent.id} className={`inline-agent-chip ${agent.status}`}>
            <div className="inline-agent-chip-top">
              <strong>{agent.name}</strong>
              <span>{humanizeAgentStatus(agent.status)}</span>
            </div>
            <small>{agent.currentAction}</small>
          </div>
        ))}
        {extraCount > 0 ? <div className="inline-agent-chip more">+{extraCount} more</div> : null}
      </div>
    </section>
  );
}

function InlineActivityFeed({ items }: { items: ActivityStreamItem[] }) {
  if (!items.length) return null;
  return (
    <section className="inline-activity-feed">
      {items.map((item) => (
        <div key={item.id} className={`inline-activity-row ${item.status}`}>
          <div className={`inline-activity-dot ${item.status}`} />
          <div>
            <strong>{item.title}</strong>
            <span>{item.summary}</span>
          </div>
        </div>
      ))}
    </section>
  );
}
function CompactCommandCallout({
  session,
  onOpenActivity
}: {
  session: AgentRuntimeSession;
  onOpenActivity: () => void;
}) {
  const latestExecution = session.commandExecutions.at(-1);
  const pendingRequest = !latestExecution ? session.commandRequests.at(-1) : null;
  if (!latestExecution && !pendingRequest) return null;

  if (latestExecution) {
    return (
      <section className={`thread-callout ${latestExecution.status === "failed" ? "failed" : "completed"}`}>
        <div className="thread-callout-header">
          <strong>{latestExecution.command}</strong>
          <span>{humanizeCommandResultStatus(latestExecution.status)}{typeof latestExecution.exitCode === "number" ? ` | exit ${latestExecution.exitCode}` : ""}</span>
        </div>
        <p>{latestExecution.diagnosis?.summary ?? latestExecution.message ?? describeCommandExecutionProvenance(latestExecution)}</p>
        {latestExecution.diagnosis?.nextStep ? <small>{latestExecution.diagnosis.nextStep}</small> : null}
      </section>
    );
  }

  return (
    <section className="thread-callout running">
      <div className="thread-callout-header">
        <strong>{pendingRequest?.command}</strong>
        <span>{humanizeCommandRequestStatus(pendingRequest?.status ?? "requested")}</span>
      </div>
      <p>{pendingRequest?.reason}</p>
      <div className="command-actions">
        <button onClick={onOpenActivity}>Show command details</button>
      </div>
    </section>
  );
}

function CompactOutcomeCallout({
  session,
  onOpenPreview,
  onOpenFileReference
}: {
  session: AgentRuntimeSession;
  onOpenPreview: () => void;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  if (session.nextAction?.kind === "preview_ready") {
    return (
      <section className="thread-callout completed">
        <div className="thread-callout-header">
          <strong>Preview available</strong>
          <span>{session.previewRecommendation?.target ?? "Static preview"}</span>
        </div>
        <p>{session.nextAction.message}</p>
        <div className="command-actions">
          <button onClick={onOpenPreview}>Open preview</button>
        </div>
      </section>
    );
  }

  if (session.status === "completed" && session.runSummary?.summary) {
    const latestAssistantMessage = [...session.messages].reverse().find((message) => message.role === "assistant")?.content ?? "";
    if (isProbablyDuplicateOutcomeSummary(session.runSummary.summary, latestAssistantMessage)) {
      return null;
    }
    return (
      <section className="thread-callout completed">
        <div className="thread-callout-header">
          <strong>Completed</strong>
          <span>{describeVerificationState(session)}</span>
        </div>
        <MessageMarkdown text={session.runSummary.summary} workspacePath={session.workspacePath} onOpenFileReference={onOpenFileReference} />
      </section>
    );
  }

  if ((session.status === "blocked" || session.status === "failed") && session.runSummary?.summary) {
    return (
      <section className={`thread-callout ${session.status === "failed" ? "failed" : "blocked"}`}>
        <div className="thread-callout-header">
          <strong>{session.status === "failed" ? "Needs review" : "Needs attention"}</strong>
          <span>{humanizeRuntimeStatus(session.status)}</span>
        </div>
        <p>{session.runSummary.summary}</p>
      </section>
    );
  }

  return null;
}

function isProbablyDuplicateOutcomeSummary(summary: string, latestAssistantMessage: string) {
  const left = normalizeOutcomeSummaryText(summary);
  const right = normalizeOutcomeSummaryText(latestAssistantMessage);
  if (!left || !right) return false;
  if (left === right) return true;
  const sharedPrefixLength = Math.min(180, left.length, right.length);
  if (sharedPrefixLength < 80) return false;
  const leftPrefix = left.slice(0, sharedPrefixLength);
  const rightPrefix = right.slice(0, sharedPrefixLength);
  return left.includes(rightPrefix) || right.includes(leftPrefix);
}

function normalizeOutcomeSummaryText(value: string) {
  return value
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[`*_#|]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

function ProgressHoverRail({
  open,
  currentStep,
  items,
  session,
  onMouseEnter,
  onMouseLeave,
  onOpenPreview,
  onOpenActivity
}: {
  open: boolean;
  currentStep: ActivityStreamItem;
  items: ActivityStreamItem[];
  session: AgentRuntimeSession | null;
  onMouseEnter: () => void;
  onMouseLeave: () => void;
  onOpenPreview: () => void;
  onOpenActivity: () => void;
}) {
  const title = currentStep.status === "completed" ? "Finished" : "Working now";
  const visibleItems = [...items].reverse();
  const nextStep = session ? describeNextProgressStep(session, currentStep) : currentStep.nextStepTitle;
  return (
    <div className="progress-rail-shell">
      <div className="progress-rail-hotzone" aria-hidden="true" onMouseEnter={onMouseEnter} onMouseLeave={onMouseLeave} />
      <aside className={`progress-rail ${open ? "open" : ""}`} onMouseEnter={onMouseEnter} onMouseLeave={onMouseLeave}>
        <div className="progress-rail-header">
          <strong>{title}</strong>
          <span>{currentStep.title}</span>
        </div>
        <p className="progress-rail-summary">{currentStep.summary}</p>
        {nextStep ? <p className="progress-rail-next">{currentStep.nextLabel ?? "Next"}: {nextStep}</p> : null}
        <div className="progress-rail-list">
          {visibleItems.map((item) => (
            <div key={item.id} className={`progress-rail-item ${item.status}`}>
              <span className={`progress-rail-icon ${item.status}`} />
              <div>
                <strong>{item.title}</strong>
                <span>{item.summary}</span>
                {item.targetFiles?.length ? <small>{item.targetFiles.slice(0, 3).join(", ")}</small> : null}
              </div>
            </div>
          ))}
        </div>
        <div className="progress-rail-actions">
          {session?.nextAction?.kind === "preview_ready" ? (
            <button onClick={onOpenPreview}>Open preview</button>
          ) : session?.nextAction?.kind === "approve_commands" ? (
            <button onClick={onOpenActivity}>Review request</button>
          ) : null}
          <button onClick={onOpenActivity}>Show details</button>
        </div>
      </aside>
    </div>
  );
}

function LiveProgressDrawer({
  session
}: {
  session: AgentRuntimeSession;

}) {
  return <ReasoningTimelineView session={session} mode="drawer" />;
}

function AgentIconRow({
  agents,
  selectedAgentId,
  panelOpen,
  onSelectAgent
}: {
  agents: AgentSidePanelAgentView[];
  selectedAgentId: string;
  panelOpen: boolean;
  onSelectAgent: (agentId: string) => void;
}) {
  return (
    <div className="agent-icon-row">
      {agents.map((agent) => (
        <button
          key={agent.id}
          className={`agent-icon-button ${panelOpen && selectedAgentId === agent.id ? "selected" : ""} ${agent.status}`}
          onClick={() => onSelectAgent(agent.id)}
          title={`${agent.name} | ${agent.role} | ${humanizeAgentStatus(agent.status)}`}
          type="button"
        >
          <span className="agent-icon-ring" style={{ "--agent-color": agent.color } as CSSProperties}>
            <Bot size={13} />
          </span>
        </button>
      ))}
    </div>
  );
}

function AgentPanelOverlay({
  agents,
  backgroundJobs,
  selectedAgentId,
  onSelectAgent,
  onOpenDiff,
  onClose
}: {
  agents: AgentSidePanelAgentView[];
  backgroundJobs: AgentRuntimeSession["backgroundJobs"];
  selectedAgentId: string;
  onSelectAgent: (agentId: string) => void;
  onOpenDiff: () => void;
  onClose: () => void;
}) {
  const selectedAgent = agents.find((agent) => agent.id === selectedAgentId) ?? agents[0];
  const updates = selectedAgent ? buildAgentPanelUpdates(selectedAgent) : [];
  return (
    <aside className="agent-panel-overlay">
      <div className="agent-panel-backdrop" onClick={onClose} />
      <section className="activity-drawer agent-side-panel">
      <div className="agent-side-panel-header">
        <div>
          <strong>Agents</strong>
          <span>{agents.length} active worker{agents.length === 1 ? "" : "s"}</span>
        </div>
        <div className="agent-side-panel-actions">
          <button className="activity-link" onClick={onOpenDiff}>Review changes</button>
          <button className="frame-icon-button" onClick={onClose} title="Close agent panel">
            <X size={15} />
          </button>
        </div>
      </div>

      <div className="agent-side-tab-row">
        {agents.map((agent) => (
          <button
            key={agent.id}
            className={`agent-side-tab ${selectedAgent?.id === agent.id ? "selected" : ""} ${agent.status}`}
            onClick={() => onSelectAgent(agent.id)}
            type="button"
            title={`${agent.name} | ${humanizeAgentStatus(agent.status)}`}
          >
            <span className="agent-side-color" style={{ "--agent-color": agent.color } as CSSProperties} />
            <strong>{agent.name}</strong>
          </button>
        ))}
      </div>

      {selectedAgent ? (
        <div className="agent-side-thread">
          <div className="agent-side-summary">
            <strong>{selectedAgent.name}</strong>
            <span>{selectedAgent.role} | {selectedAgent.currentAction}</span>
          </div>
          <div className="agent-side-update-list">
            {updates.map((update) => (
              <div key={update.id} className={`agent-side-update ${update.status}`}>
                <div className={`agent-side-status ${update.status}`} />
                <div>
                  <strong>{update.title}</strong>
                  <span>{update.summary}</span>
                  {update.meta ? <small>{update.meta}</small> : null}
                </div>
              </div>
            ))}
          </div>

          <div className="agent-side-footer">
            <span>{selectedAgent.diffLabel}</span>
            <span>{selectedAgent.commandsRun.length ? `Ran ${selectedAgent.commandsRun.length} command(s)` : "No commands yet"}</span>
          </div>

          <details className="agent-side-details">
            <summary>Show more</summary>
            <div className="agent-side-details-grid">
              <div>
                <strong>Objective</strong>
                <span>{selectedAgent.objective}</span>
              </div>
              <div>
                <strong>Agent trace</strong>
                <span>{selectedAgent.assignedPrompt ?? "Assigned prompt is not reported yet."}</span>
              </div>
              <div>
                <strong>Tasks</strong>
                <span>{selectedAgent.tasks.length ? selectedAgent.tasks.join(" | ") : "Not reported yet."}</span>
              </div>
              <div>
                <strong>Target files</strong>
                <span>{selectedAgent.targetFiles.length ? selectedAgent.targetFiles.join(", ") : "Not reported yet."}</span>
              </div>
              <div>
                <strong>Changed files</strong>
                <span>{selectedAgent.changedFiles.length ? selectedAgent.changedFiles.join(", ") : "Not reported yet."}</span>
              </div>
              <div>
                <strong>Recent actions</strong>
                <span>{selectedAgent.recentActions.length ? selectedAgent.recentActions.join(" | ") : "Not reported yet."}</span>
              </div>
            </div>
          </details>
        </div>
      ) : null}

      {backgroundJobs?.length ? (
        <section className="agent-background-jobs">
          <div className="drawer-section-title">Background jobs</div>
          {backgroundJobs.slice(-4).map((job) => (
            <div key={job.jobId} className="agent-side-update running">
              <div className="agent-side-status running" />
              <div>
                <strong>{job.command}</strong>
                <span>{job.status} | {job.cwd}</span>
              </div>
            </div>
          ))}
        </section>
      ) : null}
      </section>
    </aside>
  );
}
function ProjectKnowledgeTreePanel({ session }: { session: AgentRuntimeSession }) {
  const tree = session.projectKnowledgeTree;
  if (!tree) return null;
  const route = session.latestKnowledgeRoute?.route;
  const plan = session.latestKnowledgeRoute?.plan;
  const nodeById = new Map(tree.nodes.map((node) => [node.nodeId, node]));
  const primaryNode = route ? nodeById.get(route.primaryNode) : undefined;
  const affectedNodes = route?.affectedNodeIds.map((nodeId) => nodeById.get(nodeId)?.scope ?? nodeId).slice(0, 8) ?? [];
  const reviewerNodes = route?.reviewerNodes.map((nodeId) => nodeById.get(nodeId)?.scope ?? nodeId).slice(0, 8) ?? [];
  const rootNode = tree.nodes.find((node) => node.nodeId === tree.rootNodeId);
  const rootChildren = (rootNode?.children ?? []).map((nodeId) => nodeById.get(nodeId)?.scope ?? nodeId).slice(0, 8);
  const targetOwnership = (route?.likelyFiles ?? [])
    .map((file) => tree.ownershipMap?.[file] ?? tree.fileOwnership.find((owner) => owner.path === file))
    .filter((owner): owner is NonNullable<typeof owner> => Boolean(owner))
    .slice(0, 6);
  const reviewChain = session.latestKnowledgeRoute?.reviewChain ?? plan?.requiredReviewChain;
  const branchTargets = session.latestKnowledgeBranchTargets ?? session.latestKnowledgeRoute?.knowledgeBranchTargets ?? plan?.knowledgeBranchTargets ?? [];
  return (
    <div className="proposal-card">
      <strong>{rootNode?.scope ?? "Project Knowledge Tree"}</strong>
      <span>{tree.nodes.length} node(s) | {tree.fileOwnership.length} owned file(s) | memory {tree.memoryFreshness.status}</span>
      <p>{rootNode?.summary}</p>
      <div className="summary-list">
        <div className="summary-line compact">Root children: {rootChildren.join(", ") || "none"}</div>
        <div className="summary-line compact">Tree readiness: {tree.completeness?.status ?? "unknown"}</div>
        <div className="summary-line compact">Orphaned files: {tree.orphanedFiles?.length ? tree.orphanedFiles.slice(0, 4).map((file) => file.path).join(", ") : "none reported"}</div>
      </div>
      {route ? (
        <>
          <div className="summary-list">
            <div className="summary-line compact">Selected node: {primaryNode?.scope ?? route.primaryNode}</div>
            <div className="summary-line compact">Affected nodes: {affectedNodes.join(", ") || "none"}</div>
            <div className="summary-line compact">Reviewer nodes: {reviewerNodes.join(", ") || "root"}</div>
            <div className="summary-line compact">Target files: {route.likelyFiles.slice(0, 8).join(", ") || "none selected"}</div>
            <div className="summary-line compact">Files not to touch: {plan?.filesNotToTouch.slice(0, 8).join(", ") || "none selected"}</div>
            <div className="summary-line compact">Confidence: {Math.round(route.confidence * 100)}% ({route.confidenceLevel ?? "unknown"})</div>
            <div className="summary-line compact">Evidence used: {(session.latestKnowledgeRoute?.evidenceUsed ?? route.evidenceUsed ?? []).slice(0, 4).join("; ") || "none reported"}</div>
            <div className="summary-line compact">State: {plan?.executionState ?? "Execution has not started."}</div>
          </div>
          {reviewChain ? (
            <div className="summary-list">
              <div className="summary-line compact">Leaf review: {reviewChain.leafReview.join(", ") || "none"}</div>
              <div className="summary-line compact">Parent scope review: {reviewChain.parentScopeReview.join(", ") || "root"}</div>
              <div className="summary-line compact">Sibling affected-node review: {reviewChain.siblingAffectedNodeReview.join(", ") || "none"}</div>
              <div className="summary-line compact">Root integration review: {reviewChain.rootIntegrationReview.join(", ") || tree.rootNodeId}</div>
            </div>
          ) : null}
          {route.risks.length ? <p className="muted">Risks: {route.risks.slice(0, 4).join("; ")}</p> : null}
          {branchTargets.length ? (
            <div className="summary-list">
              <div className="summary-line compact">Generated branch targets: {branchTargets.length}</div>
              <div className="summary-line compact">Execution has not started.</div>
              {branchTargets.slice(0, 4).map((target) => (
                <div className="summary-line compact" key={target.targetId}>
                  {target.scope}: {target.status} | owner {nodeById.get(target.primaryOwnerNodeId)?.scope ?? target.primaryOwnerNodeId} | allowed {target.filesAllowed.slice(0, 3).join(", ") || "none"} | forbidden {target.filesForbidden.slice(0, 3).join(", ") || "none"} | reviewers {target.reviewerNodeIds.slice(0, 4).join(", ") || "none"} | blocked {target.blockedReasons.join(", ") || "none"} | confidence {Math.round(target.confidence * 100)}%
                </div>
              ))}
            </div>
          ) : null}
        </>
      ) : (
        <p className="muted">No edit route selected yet.</p>
      )}
      <div className="artifact-grid">
        {(targetOwnership.length ? targetOwnership : tree.fileOwnership.slice(0, 6)).map((owner) => (
          <div className="artifact-tile" key={owner.path}>
            <div className="artifact-title">
              <FileText size={15} />
              <strong>{owner.path}</strong>
              <span>{nodeById.get(owner.primaryOwnerNodeId)?.scope ?? owner.primaryOwnerNodeId}</span>
            </div>
            <p>Reviewers: {owner.reviewerNodeIds.map((nodeId) => nodeById.get(nodeId)?.scope ?? nodeId).join(", ") || "root"}</p>
          </div>
        ))}
      </div>
    </div>
  );
}

function RunResultCard({
  session,
  onOpenPreview
}: {
  session: AgentRuntimeSession;
  onOpenPreview: () => void;
}) {
  const latestExecution = session.commandExecutions.at(-1);
  if (!latestExecution && !session.previewRecommendation) return null;
  return (
    <section className="run-card summary-card">
      <div className="run-card-header">
        <div>
          <strong>Run result</strong>
          <span>
            {latestExecution
              ? `${latestExecution.command} | ${humanizeCommandResultStatus(latestExecution.status)}`
              : session.previewRecommendation?.description ?? "Preview prepared"}
          </span>
        </div>
      </div>
      <div className="summary-list">
        {latestExecution ? (
          <>
            <div className="summary-line compact">Command: {latestExecution.command}</div>
            <div className="summary-line compact">Cwd: {latestExecution.cwd}</div>
            <div className="summary-line compact">Mode: {latestExecution.provenance?.background || latestExecution.backgroundJob ? "Background" : shouldDescribeBackground(latestExecution.command) ? "Background" : "Foreground"}</div>
            <div className="summary-line compact">Status: {humanizeCommandResultStatus(latestExecution.status)}</div>
            {typeof latestExecution.exitCode === "number" ? <div className="summary-line compact">Exit code: {latestExecution.exitCode}</div> : null}
            <div className="summary-line compact">{describeCommandExecutionProvenance(latestExecution)}</div>
            {latestExecution.diagnosis ? <div className="summary-line compact">Diagnosis: {latestExecution.diagnosis.summary}</div> : null}
            {latestExecution.diagnosis?.nextStep ? <div className="summary-line compact">Next step: {latestExecution.diagnosis.nextStep}</div> : null}
            {latestExecution.backgroundJob ? <div className="summary-line compact">Background tracking limited: {latestExecution.backgroundJob.status}</div> : null}
            {latestExecution.message ? <div className="summary-line compact">{latestExecution.message}</div> : null}
          </>
        ) : null}
        {session.previewRecommendation ? (
          <>
            <div className="summary-line compact">Preview target: {session.previewRecommendation.target}</div>
            <div className="summary-line compact">Preview state: Prepared for review only. It does not open until you choose to launch it.</div>
            <div className="command-actions">
              <button onClick={() => onOpenPreview()}>
                <Globe size={14} />
                Open preview
              </button>
            </div>
          </>
        ) : null}
      </div>
    </section>
  );
}
function CodeChangesCard({
  session,
  patchStats,
  onOpenActivity,
  onOpenDiff
}: {
  session: AgentRuntimeSession;
  patchStats: PatchChangeStats[];
  onOpenActivity: () => void;
  onOpenDiff: () => void;
}) {
  if (!session.patchProposals.length && !patchStats.length) return null;
  return (
    <section className="run-card code-changes-card">
      <div className="run-card-header">
        <div>
          <strong>Code changes</strong>
          <span>
            {session.patchProposals.length} proposal(s) | {patchStats.length} file(s) touched
          </span>
        </div>
        <div className="command-actions">
          <button onClick={onOpenDiff}>Review changes</button>
          <button onClick={onOpenActivity}>Open file list</button>
        </div>
      </div>
      <div className="changed-file-list">
        {patchStats.map((file) => (
          <div className="changed-file-row" key={file.path}>
            <span>{file.path}</span>
            <strong>
              +{file.added} -{file.removed}
            </strong>
          </div>
        ))}
      </div>
      <div className="patch-status-line">
        {session.patchProposals.map((proposal) => (
          <span key={proposal.id}>
            {proposal.title}: {humanizePatchStatus(proposal.status)}
          </span>
        ))}
      </div>
    </section>
  );
}
function ActionCard({
  title,
  message,
  actions
}: {
  title: string;
  message: string;
  actions: React.ReactNode;
}) {
  return (
    <div className="action-card">
      <strong>{title}</strong>
      <div className="thread-entry-body">{message}</div>
      <div className="command-actions">{actions}</div>
    </div>
  );
}
function getSessionPatchStats(session: AgentRuntimeSession): PatchChangeStats[] {
  if (session.runSummary?.filesChanged.length) return session.runSummary.filesChanged;
  const progressStats = session.progressEvents.flatMap((event) => event.patchStats ?? []);
  if (progressStats.length) return mergePatchStats(progressStats);
  return mergePatchStats(session.patchProposals.flatMap((proposal) => computePatchStats(proposal.unifiedDiff, proposal.filesChanged)));
}

function computePatchStats(
  unifiedDiff: string,
  filesChanged: Array<{ path: string; changeType: PatchChangeStats["changeType"] }>
): PatchChangeStats[] {
  const stats = new Map<string, PatchChangeStats>();
  for (const file of filesChanged) {
    stats.set(file.path, { path: file.path, added: 0, removed: 0, changeType: file.changeType });
  }
  let currentPath = filesChanged[0]?.path;
  for (const line of unifiedDiff.split("\n")) {
    if (line.startsWith("diff --git ")) {
      const match = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      currentPath = match?.[2] ?? currentPath;
      if (currentPath && !stats.has(currentPath)) {
        stats.set(currentPath, { path: currentPath, added: 0, removed: 0, changeType: "modify" });
      }
      continue;
    }
    if (line.startsWith("+++ b/")) {
      currentPath = line.slice("+++ b/".length);
      if (!stats.has(currentPath)) {
        stats.set(currentPath, { path: currentPath, added: 0, removed: 0, changeType: "modify" });
      }
      continue;
    }
    if (!currentPath) continue;
    const target = stats.get(currentPath) ?? { path: currentPath, added: 0, removed: 0, changeType: "modify" as const };
    if (line.startsWith("+") && !line.startsWith("+++")) target.added = (target.added ?? 0) + 1;
    if (line.startsWith("-") && !line.startsWith("---")) target.removed = (target.removed ?? 0) + 1;
    stats.set(currentPath, target);
  }
  return [...stats.values()];
}

function mergePatchStats(stats: PatchChangeStats[]) {
  const merged = new Map<string, PatchChangeStats>();
  for (const stat of stats) {
    const current = merged.get(stat.path);
    merged.set(stat.path, {
      path: stat.path,
      changeType: stat.changeType,
      added: typeof stat.added === "number" || typeof current?.added === "number" ? (current?.added ?? 0) + (stat.added ?? 0) : undefined,
      removed: typeof stat.removed === "number" || typeof current?.removed === "number" ? (current?.removed ?? 0) + (stat.removed ?? 0) : undefined
    });
  }
  return [...merged.values()];
}

type AgentContractView = {
  id: string;
  name: string;
  role: string;
  status: "idle" | "running" | "completed" | "blocked" | "failed";
  objective: string;
  currentAction: string;
  ownedPaths: string[];
  forbiddenPaths: string[];
  allowedActions: string[];
  stopConditions: string[];
  integrationNotes: string[];
  recentActions: string[];
  changedFiles: string[];
  commandsRun: string[];
  testsRun: string[];
  decisionsMade: string[];
  evidenceRefs: EvidenceRef[];
  riskRefs: AgentRiskRef[];
  workJournal: AgentWorkJournalEntry[];
  riskLevel: "low" | "medium" | "high";
  blockers: string[];
  diffLabel: string;
};

type AgentSidePanelAgentView = {
  id: string;
  name: string;
  role: string;
  color: string;
  status: AgentContractView["status"];
  currentAction: string;
  diffLabel: string;
  updatedAt?: string;
  changedFiles: string[];
  commandsRun: string[];
  recentActions: string[];
  workJournal: AgentWorkJournalEntry[];
  objective: string;
  assignedPrompt?: string;
  tasks: string[];
  targetFiles: string[];
  traceEntries: Array<{
    id: string;
    title: string;
    summary: string;
    meta?: string;
    status: "running" | "completed" | "blocked" | "failed";
  }>;
};

type AgentSidePanelModel = {
  agents: AgentSidePanelAgentView[];
  backgroundJobs: AgentRuntimeSession["backgroundJobs"];
};
function buildAgentSidePanel(session: AgentRuntimeSession): AgentSidePanelModel {
  const workerSpecs = session.orchestration?.assignmentPlan?.workerSpecs ?? [];
  const workOrders = session.orchestration?.workOrders ?? [];
  const artifactHandoffs = session.orchestration?.artifactHandoffs ?? [];
  const contracts = getAgentContracts(session);
  const workers = contracts.filter((agent) => !isCoordinatorLikeAgent(agent.name, agent.role));
  const agents = (workers.length ? workers : contracts).map((agent) => {
    const workerSpec = workerSpecs.find((spec) =>
      spec.roleTitle === agent.role
      || spec.objective === agent.objective
      || spec.id === agent.id
    );
    const workOrder = workOrders.find((order) =>
      order.agentName === agent.name
      || order.dynamicRole === agent.role
      || order.objective === agent.objective
    );
    const handoffs = artifactHandoffs.filter((handoff) =>
      handoff.roleTitle === agent.role
      || handoff.workerId === workerSpec?.id
      || handoff.summary === agent.objective
    );
    return {
      id: agent.id,
      name: prettyAgentName(agent.name),
      role: agent.role,
      color: colorForAgent(agent.id),
      status: agent.status,
      currentAction: agent.currentAction,
      diffLabel: agent.diffLabel,
      updatedAt: agent.workJournal.at(-1)?.timestamp,
      changedFiles: agent.changedFiles,
      commandsRun: agent.commandsRun,
      recentActions: agent.recentActions,
      workJournal: agent.workJournal,
      objective: workOrder?.objective ?? workerSpec?.objective ?? agent.objective,
      assignedPrompt: buildAssignedPrompt(workerSpec, workOrder),
      tasks: workerSpec?.tasks ?? (workOrder ? [workOrder.objective, ...workOrder.acceptanceCriteria] : []),
      targetFiles: workerSpec?.targetFiles ?? workOrder?.requiredArtifacts ?? agent.changedFiles,
      traceEntries: buildAgentTraceEntries(agent, handoffs)
    };
  });
  return {
    agents,
    backgroundJobs: session.backgroundJobs ?? []
  };
}

function getAgentContracts(session: AgentRuntimeSession): AgentContractView[] {
  const agentRuns = session.orchestration?.agentRuns ?? [];
  if (agentRuns.length) {
    return agentRuns.map((agent) => ({
      id: agent.id,
      name: agent.displayName ?? agent.agentName,
      role: agent.roleTitle ?? agent.role,
      status: agent.status,
      objective: agent.objective ?? session.userPrompt,
      currentAction: agent.currentAction ?? agent.currentTask ?? "Not reported yet.",
      ownedPaths: agent.ownedPaths ?? [],
      forbiddenPaths: agent.forbiddenPaths ?? [],
      allowedActions: agent.allowedActions ?? [],
      stopConditions: agent.stopConditions ?? [],
      integrationNotes: agent.integrationNotes ?? [],
      recentActions: agent.recentActions ?? (agent.lastEvent ? [agent.lastEvent] : []),
      changedFiles: agent.changedFiles ?? [],
      commandsRun: agent.commandsRun ?? [],
      testsRun: agent.testsRun ?? [],
      decisionsMade: agent.decisionsMade ?? [],
      evidenceRefs: agent.evidenceRefs ?? [],
      riskRefs: agent.riskRefs ?? [],
      workJournal: agent.workJournal ?? [],
      riskLevel: agent.riskLevel ?? "medium",
      blockers: agent.blockers ?? [],
      diffLabel: formatPatchTotalsLabel(agent.diffStats?.fileCount, agent.diffStats?.additions, agent.diffStats?.deletions)
    }));
  }

  return (session.agentWorkStatuses ?? []).map((status, index) => ({
    id: `${status.agentName}-${index}`,
    name: status.agentName,
    role: status.role,
    status: mapProgressStatusToAgentStatus(status.status),
    objective: status.objective,
    currentAction: status.summary ?? status.taskTitle,
    ownedPaths: [],
    forbiddenPaths: [],
    allowedActions: [],
    stopConditions: [],
    integrationNotes: [],
    recentActions: [status.taskTitle],
    changedFiles: status.targetFiles,
    commandsRun: [],
    testsRun: [],
    decisionsMade: [],
    evidenceRefs: [],
    riskRefs: [],
    workJournal: [],
    riskLevel: "medium",
    blockers: [],
    diffLabel: formatPatchTotalsLabel(status.targetFiles.length)
  }));
}

function prettyAgentName(name: string) {
  return name.replace(/Agent$/, "").replace(/([a-z])([A-Z])/g, "$1 $2");
}

function mapProgressStatusToAgentStatus(status: AgentWorkStatus["status"]): AgentContractView["status"] {
  if (status === "failed") return "failed";
  if (status === "blocked") return "blocked";
  if (status === "completed") return "completed";
  if (status === "running") return "running";
  return "idle";
}

function humanizeRunMode(mode: RunMode | undefined) {
  switch (mode) {
    case "quick_fix":
      return "Quick fix";
    case "normal_run":
      return "Normal run";
    case "inspect_only":
      return "Explain only";
    case "deep_audit":
      return "Deep local run";
    case "soak_mode":
      return "Soak mode";
    case "paranoid_mode":
      return "Paranoid mode";
    default:
      return "Local run";
  }
}

function humanizeAgentStatus(status: AgentContractView["status"]) {
  switch (status) {
    case "idle":
      return "Idle";
    case "running":
      return "Running";
    case "completed":
      return "Done";
    case "blocked":
      return "Needs attention";
    case "failed":
      return "Failed";
  }
}

function buildAgentPanelUpdates(agent: AgentSidePanelAgentView) {
  if (agent.traceEntries.length) {
    return agent.traceEntries.slice(-8).reverse();
  }
  if (agent.workJournal.length) {
    return agent.workJournal.slice(-6).reverse().map((entry) => ({
      id: entry.id,
      title: entry.title,
      summary: entry.summary,
      meta: entry.filePath ? entry.filePath : entry.command ? entry.command : undefined,
      status: mapJournalStatus(entry.status)
    }));
  }

  return agent.recentActions.slice(-4).reverse().map((action, index) => ({
    id: `${agent.id}-recent-${index}`,
    title: action,
    summary: agent.currentAction,
    meta: agent.updatedAt ? formatRelativeDate(agent.updatedAt) : undefined,
    status: agent.status === "failed" ? "failed" : agent.status === "blocked" ? "blocked" : agent.status === "completed" ? "completed" : "running"
  }));
}

function buildAssignedPrompt(workerSpec: WorkerSpec | undefined, workOrder: WorkOrder | undefined) {
  if (!workerSpec && !workOrder) return undefined;
  const parts = [
    workerSpec?.persona,
    workerSpec?.objective,
    ...(workerSpec?.tasks ?? []),
    ...(workOrder?.acceptanceCriteria ?? [])
  ].filter(Boolean);
  return parts.join(" | ");
}

function buildAgentTraceEntries(
  agent: AgentContractView,
  handoffs: Array<NonNullable<NonNullable<AgentRuntimeSession["orchestration"]>["artifactHandoffs"]>[number]>
) {
  const journalEntries = agent.workJournal.map((entry) => ({
    id: entry.id,
    title: entry.title,
    summary: entry.summary,
    meta: entry.filePath ? entry.filePath : entry.command ? entry.command : undefined,
      status: mapJournalStatus(entry.status) as "running" | "completed" | "blocked" | "failed"
    }));
  const handoffEntries = handoffs.flatMap((handoff) =>
    handoff.details.map((detail, index) => ({
      id: `${handoff.id}-${index}`,
      title: handoff.summary,
      summary: detail,
      meta: handoff.patchProposalIds[0] ?? handoff.commandRequestIds[0],
      status: "completed" as const
    }))
  );
  return [...journalEntries, ...handoffEntries];
}

function isCoordinatorLikeAgent(name: string, role: string) {
  return /local run|coordinator|product orchestrator|business orchestrator|engineering orchestrator/i.test(name)
    || /senior coding agent|coordinator|product orchestrator|business orchestrator|engineering orchestrator/i.test(role);
}

function colorForAgent(agentId: string) {
  const palette = ["#5ea2ff", "#ff8a4c", "#67d58c", "#b27dff", "#ff6b6b", "#ffd166", "#6dd3ce"];
  let hash = 0;
  for (const char of agentId) {
    hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  }
  return palette[hash % palette.length]!;
}
function mapJournalStatus(status: AgentWorkJournalEntry["status"] | undefined) {
  if (status === "blocked") return "blocked";
  if (status === "failed") return "failed";
  if (status === "completed") return "completed";
  return "running";
}
function formatPatchTotalsLabel(fileCount?: number, additions?: number, deletions?: number) {
  const filesLabel = typeof fileCount === "number" ? `${fileCount} file(s)` : "File count not reported yet.";
  if (typeof additions === "number" && typeof deletions === "number") {
    return `${filesLabel}, +${additions} -${deletions}`;
  }
  return `${filesLabel}, line diff not reported yet.`;
}

function clampComposerScale(value: number) {
  if (!Number.isFinite(value)) return DEFAULT_COMPOSER_SCALE;
  return Math.min(MAX_COMPOSER_SCALE, Math.max(MIN_COMPOSER_SCALE, Number(value.toFixed(2))));
}

function clampSidebarWidth(value: number) {
  if (!Number.isFinite(value)) return DEFAULT_SIDEBAR_WIDTH;
  return Math.min(MAX_SIDEBAR_WIDTH, Math.max(MIN_SIDEBAR_WIDTH, Math.round(value)));
}
function getProviderCertification(provider: AgentRuntimeSession["providerTelemetry"]) {
  const fallbackModel = provider?.modelName ?? "unknown";
  const certification = provider?.modelCertification;
  const authorModel = certification?.authorModel ?? fallbackModel;
  return {
    authorModel,
    routerModel: certification?.routerModel ?? authorModel,
    verifierModel: certification?.verifierModel ?? fallbackModel,
    status: certification?.status ?? "uncertified",
    reason: certification?.reason,
    certifiedGates: certification?.certifiedGates ?? []
  };
}

function getReasoningTraceSummary(session: AgentRuntimeSession) {
  const trace = session.latestDecisionPipeline?.reasoningTrace;
  const progress = trace?.progress ?? [];
  const contextOmissions = trace?.contextOmissions ?? [];
  const verificationResults = trace?.verificationResults ?? [];
  const indexReadiness = trace?.indexReadiness
    ? `${trace.indexReadiness.before} -> ${trace.indexReadiness.after}`
    : "not checked";
  const budgetLabel = trace?.budget
    ? `${trace.budget.profile}: ${trace.providerCalls}/${trace.budget.maxProviderCalls} calls`
    : "none";
  return {
    toolRounds: trace?.toolRounds ?? 0,
    evidenceCount: trace?.evidenceRefs?.length ?? 0,
    informationGain: progress.reduce((total, entry) => total + (entry.informationGain ?? 0), 0),
    stagnantRounds: progress.filter((entry) => entry.stagnant).length,
    contextOmissions: contextOmissions.reduce((total, entry) => total + (entry.omittedEvidenceIds?.length ?? 0), 0),
    verifierVerdict: verificationResults.at(-1)?.verdict ?? "none",
    indexReadiness,
    budgetLabel
  };
}
export function isTerminalOrOperatorHeldSession(session: Pick<AgentRuntimeSession, "status" | "lifecycleStage">) {
  return session.status === "completed"
    || session.status === "failed"
    || session.status === "failed_provider"
    || session.status === "blocked"
    || session.status === "needs_approval"
    || session.status === "paused"
    || session.status === "pausing"
    || session.status === "expired"
    || session.lifecycleStage === "BLOCKED"
    || session.lifecycleStage === "FAILED"
    || session.lifecycleStage === "DONE";
}
function humanSessionStatus(
  session: AgentRuntimeSession | null,
  agentBusy = false,
  connectionState: "connected" | "disconnected" = "connected"
) {
  if (!session) return "Open a workspace to begin";
  if (connectionState === "disconnected" && session.status === "running") return "Live updates disconnected";
  if (agentBusy && !isTerminalOrOperatorHeldSession(session)) return "Working on your request";

  switch (session.nextAction?.kind) {
    case "clarify_plan":
      return "Plan clarification needed";
    case "confirm_plan":
      return "Plan review required";
    case "confirm_preview":
      return "Preview launch pending";
    case "preview_ready":
      return "Preview available";
    case "approve_commands":
      return "Waiting on command approval";
    default:
      break;
  }

  const restoreDisposition = session.taskState?.restoreState?.disposition;
  if (restoreDisposition === "corrupt") return "Restore history is corrupt";
  if (restoreDisposition === "non_restorable") return "Restore unavailable";
  if (restoreDisposition === "reconciliation_required") return "Manual inspection required";
  if (restoreDisposition === "expired") return "Expired";
  if (session.status === "expired") return "Expired";
  if (session.status === "blocked" || session.lifecycleStage === "BLOCKED") {
    return "Needs attention";
  }
  if (session.status === "paused" || session.status === "pausing") return "Paused at checkpoint";
  if (session.status === "resuming") return "Resuming from checkpoint";
  if (session.status === "needs_approval") return "Waiting for operator review";
  if (session.status === "completed") return "Done";
  if (session.status === "running") return "Working on your request";
  if (session.status === "failed_provider") return "Provider failed";
  if (session.status === "failed") return "Run failed";
  return "Session active";
}
function describeVerificationState(session: AgentRuntimeSession) {
  if (!session.verificationResult) return "No verification record yet.";
  if (session.verificationResult.truthStatus && session.verificationResult.truthStatus !== "verified_passed") {
    const labels = {
      verified_failed: "Verification failed after an executed command.",
      unverified: "Unverified: no completed validation command proves success.",
      not_run_blocked_by_policy: "Unverified: validation was blocked by command policy.",
      not_run_needs_approval: "Unverified: validation needs approval and did not run.",
      not_run_runtime_error: "Unverified: validation did not run because of a runtime error.",
      not_run_missing_command: "Unverified: no validation command was selected."
    } as const;
    return labels[session.verificationResult.truthStatus];
  }
  if (session.verificationResult.truthStatus === "verified_passed") return "Verification passed after an executed validation command.";
  if (session.runToGreen?.status === "blocked" && (session.verificationResult.status === "unavailable" || session.verificationResult.status === "skipped")) {
    return session.runToGreen.blockerReason
      ? `Verification was not started yet: ${session.runToGreen.blockerReason}`
      : "Verification was not started because the run could not continue automatically.";
  }
  if (session.verificationResult.status === "pending" || session.verificationResult.status === "running") return "Verification is still pending.";
  if (session.verificationResult.status === "failed") return "Verification failed; inspect the checks before trusting the output.";
  if (session.verificationResult.status === "unavailable") return "Verification evidence is unavailable; manual inspection is still required.";
  if (session.verificationResult.status === "skipped") return "Verification was skipped; review the reconciliation and diff before trusting the output.";
  return "Verification passed for the recorded checks.";
}
function describeProviderFailure(failure: ProviderFailureDetails) {
  const stage = failure.stage ? ` at ${failure.stage}` : "";
  return `${failure.failureClass}${stage}, ${failure.attempts} attempt${failure.attempts === 1 ? "" : "s"}, ${formatCount(failure.elapsedMs)}ms`;
}
function formatOptionalTimestamp(value: string | undefined) {
  if (!value) return "never";
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return value;
  return date.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit"
  });
}

function formatCount(value: number) {
  return new Intl.NumberFormat().format(value);
}

function sessionStatusTruth(session: AgentRuntimeSession): { label: string; kind: "running" | "completed" | "blocked" | "failed" } {
  if (session.status === "completed") return { label: "Session completed", kind: "completed" };
  if (session.status === "failed_provider") return { label: "Provider failed", kind: "failed" };
  if (session.status === "failed") return { label: "Session failed", kind: "failed" };
  if (session.status === "expired") return { label: "Session expired", kind: "failed" };
  if (session.status === "blocked") return { label: "Session blocked", kind: "blocked" };
  if (session.status === "paused" || session.status === "pausing") return { label: "Session paused", kind: "blocked" };
  if (session.status === "resuming") return { label: "Session resuming", kind: "running" };
  if (session.status === "needs_approval") return { label: "Review required", kind: "blocked" };
  if (session.status === "running") return { label: "Session running", kind: "running" };
  return { label: `Session ${humanizeRuntimeStatus(session.status)}`, kind: "running" };
}

function humanizeRuntimeStatus(status: string) {
  switch (status) {
    case "blocked":
      return "needs attention";
    case "failed_provider":
      return "provider failed";
    case "needs_approval":
      return "waiting for review";
    case "completed":
      return "completed";
    case "running":
      return "running";
    case "pausing":
      return "pausing";
    case "paused":
      return "paused at checkpoint";
    case "resuming":
      return "resuming";
    case "failed":
      return "failed";
    case "expired":
      return "expired";
    case "token_expired":
      return "token expired";
    case "unauthorized":
      return "unauthorized";
    case "reconnecting":
      return "reconnecting";
    case "disconnected":
      return "disconnected";
    case "connected":
      return "connected";
    case "created":
      return "created";
    default:
      return humanizeUiStatus(status);
  }
}

function humanizeLifecycleStage(stage: string) {
  return stage.toLowerCase().replaceAll("_", " ");
}

function humanizePatchStatus(status: string) {
  return status.replaceAll("_", " ");
}

function humanizeCommandRequestStatus(status: string) {
  if (status === "requested") return "requested, not executed";
  if (status === "executing") return "running";
  return humanizeUiStatus(status);
}

function humanizeCommandResultStatus(status: string) {
  return status === "approval_required" ? "approval required" : humanizeUiStatus(status);
}

function humanizeUiStatus(status: string) {
  if (status === "blocked") return "needs attention";
  return status.replaceAll("_", " ");
}
function describeCommandExecutionProvenance(execution: AgentRuntimeSession["commandExecutions"][number]) {
  const approval = execution.provenance?.approvalSource ?? "unknown";
  const policy = execution.provenance?.policyDecision ?? "unknown";
  const detection = execution.provenance?.detectionSource ?? "unknown";
  return `approval: ${approval.replaceAll("_", " ")} | policy: ${policy.replaceAll("_", " ")} | detection: ${detection.replaceAll("_", " ")} | cwd: ${execution.cwd}`;
}
function shouldDescribeBackground(command: string) {
  return /\b(dev|serve|http\.server|vite|next dev|react-scripts start)\b/i.test(command);
}

function readStoredJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}
function HivoMascot({ visible, raised }: { visible: boolean; raised: boolean }) {
  if (!visible) return null;
  return (
    <div className={`hivo-mascot ${raised ? "raised" : ""}`} aria-hidden="true">
      <img src="/hivo-icon.png" alt="" />
    </div>
  );
}
function truncateLabel(value: string, max = 42) {
  return value.length > max ? `${value.slice(0, max - 1)}…` : value;
}

function pathBasename(targetPath: string) {
  const compact = normalizeWorkspacePath(targetPath).replaceAll("\\", "/").replace(/\/$/, "");
  return compact.split("/").pop() || compact;
}

function buildFileExplorerTree(files: ExplorerEntry[], filter: string) {
  const normalizedFilter = filter.trim().toLowerCase();
  const root: FileTreeNode = {
    key: ".",
    name: ".",
    path: ".",
    isDir: true,
    children: []
  };
  const nodeMap = new Map<string, FileTreeNode>([[".", root]]);

  const relevantFiles = files
    .filter((entry) => (normalizedFilter ? entry.path.toLowerCase().includes(normalizedFilter) : true))
    .sort((left, right) => left.path.localeCompare(right.path));

  for (const entry of relevantFiles) {
    const parts = entry.path.split("/").filter(Boolean);
    if (!parts.length) continue;
    let currentPath = ".";
    let parent = root;
    for (let index = 0; index < parts.length; index += 1) {
      const name = parts[index]!;
      const nextPath = currentPath === "." ? name : `${currentPath}/${name}`;
      const isLeaf = index === parts.length - 1;
      let node = nodeMap.get(nextPath);
      if (!node) {
        node = {
          key: nextPath,
          name,
          path: nextPath,
          isDir: isLeaf ? entry.isDir : true,
          children: []
        };
        nodeMap.set(nextPath, node);
        parent.children.push(node);
      }
      if (!isLeaf) node.isDir = true;
      parent = node;
      currentPath = nextPath;
    }
  }

  const sortChildren = (nodes: FileTreeNode[]) => {
    nodes.sort((left, right) => {
      if (left.isDir && !right.isDir) return -1;
      if (!left.isDir && right.isDir) return 1;
      return left.name.localeCompare(right.name);
    });
    for (const node of nodes) {
      if (node.children.length) sortChildren(node.children);
    }
  };

  sortChildren(root.children);
  return root.children;
}

function defaultExpandedExplorerDirs(files: ExplorerEntry[]) {
  const expanded = new Set<string>();
  for (const file of files) {
    const parts = file.path.split("/").filter(Boolean);
    if (parts.length > 1) {
      expanded.add(parts[0]!);
    }
    if (parts.length > 2) {
      expanded.add(`${parts[0]!}/${parts[1]!}`);
    }
  }
  return [...expanded];
}
function shouldSuggestPlanMode(prompt: string, planModeEnabled: boolean) {
  if (planModeEnabled) return false;
  const compact = prompt.trim();
  if (!compact) return false;
  if (compact.length >= 160) return true;
  return /\b(plan|review|analyze|understand|architecture|approach)\b/i.test(compact)
    || /(خطة|حلل|راجع|افهم|معمارية|اقترح)/.test(compact);
}
function formatRelativeDate(value: string) {
  const delta = Date.now() - Date.parse(value);
  if (!Number.isFinite(delta)) return "";
  const minutes = Math.floor(delta / 60000);
  if (minutes < 1) return "now";
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d`;
  const weeks = Math.floor(days / 7);
  if (weeks < 5) return `${weeks}w`;
  const months = Math.floor(days / 30);
  return `${months}mo`;
}

function formatMessageTime(value: string) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "";
  return date.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit"
  });
}
function normalizeWorkspacePath(targetPath: string) {
  return targetPath.startsWith("\\\\?\\") ? targetPath.slice(4) : targetPath;
}

function liveFacts(events: readonly ServerEventEnvelope[]) {
  const agents = new Map<string, RunAgentActivity>();
  let phase: string | undefined;
  let status: string | undefined;
  let rationale: string | undefined;
  let tokenUsage: JsonObject | undefined;
  let verificationStatus: VerificationStatus | undefined;
  for (const { type, payload, run_id } of events) {
    if (type === "run.status") {
      phase = activityString(payload.phase) ?? phase;
      status = activityString(payload.status, payload.run_status) ?? status;
    } else if (type === "step.rationale") {
      rationale = activityString(payload.rationale, payload.summary, payload.text) ?? rationale;
      phase = activityString(payload.phase) ?? phase;
    } else if (type === "agent.status") {
      const agent = activityObject(payload.agent) ?? payload;
      const id = activityString(agent.agent_id);
      const reportedState = agent.state ?? agent.status;
      const state = AGENT_ACTIVITY_STATES.find((value) => value === reportedState) ?? (reportedState === "queued" ? "queued" : undefined);
      if (id && state) {
        agents.set(id, {
          agent_id: id, state, run_id,
          name: activityString(agent.name, agent.label, agent.role) ?? agents.get(id)?.name,
          detail: activityString(agent.detail),
          task_id: activityString(agent.task_id),
        });
      }
    } else if (type === "verification.updated") {
      const verification = activityObject(payload.verification) ?? payload;
      verificationStatus = VERIFICATION_STATUSES.find((value) => value === (verification.verification_status ?? verification.status)) ?? verificationStatus;
    }
    tokenUsage = activityObject(payload.token_usage) ?? activityObject(activityObject(payload.message)?.token_usage) ?? tokenUsage;
  }
  return { agents: [...agents.values()], phase, status, rationale, tokenUsage, verificationStatus };
}

const TOKEN_FIELDS = [
  ["Input", "prompt_tokens", "input_tokens"],
  ["Output", "completion_tokens", "output_tokens"],
  ["Reasoning", "reasoning_tokens"],
  ["Cached", "cached_tokens"],
  ["Total", "total_tokens"],
] as const;

function TokenUsageView({ usage }: { usage: JsonObject | null | undefined }) {
  const reported = TOKEN_FIELDS.flatMap(([label, ...keys]) => {
    const value = keys.map((key) => usage?.[key]).find((item) => typeof item === "number" && Number.isSafeInteger(item) && item >= 0);
    return typeof value === "number" ? [{ label, value }] : [];
  });
  return (
    <section className="act-section" data-testid="activity-token-usage">
      <h4>Reported token usage</h4>
      {reported.length > 0 ? (
        <dl className="act-metrics">
          {reported.map(({ label, value }) => <div key={label}><dt>{label}</dt><dd>{value.toLocaleString()}</dd></div>)}
        </dl>
      ) : <p className="act-empty">No token counts have been reported.</p>}
    </section>
  );
}

function LiveActivity({ runId = null, events = [], agents, phase, runStatus, stepRationale, toolExecutions, verificationStatus, verificationChecks = [], tokenUsage }: ActivityDrawerProps) {
  const runEvents = useMemo(() => eventsForRun(events, runId), [events, runId]);
  const facts = useMemo(() => liveFacts(runEvents), [runEvents]);
  const roster = new Map<string, RunAgentActivity>();
  for (const agent of agents ?? facts.agents) {
    if (agent.run_id === undefined || agent.run_id === runId) roster.set(agent.agent_id, agent);
  }
  const currentAgents = [...roster.values()];
  const active = currentAgents.filter((agent) => agent.state === "active").length;
  const waiting = currentAgents.filter((agent) => agent.state === "waiting").length;
  const queued = currentAgents.filter((agent) => agent.state === "queued").length;
  const tools = (toolExecutions ?? toolsFromEvents(runEvents)).filter((tool) => (
    tool.validated !== false && (tool.run_id === undefined || tool.run_id === runId)
  ));
  const checks = verificationChecks.filter((check) => check.run_id === undefined || check.run_id === runId);
  const currentVerification = verificationStatus ?? facts.verificationStatus;
  const currentPhase = phase ?? facts.phase;
  const currentStatus = runStatus ?? facts.status;
  const rationale = stepRationale ?? facts.rationale;

  return (
    <section className="act-view" aria-label="Live activity" data-testid="live-activity-view">
      <header className="act-view-head">
        <h3>Run phase</h3>
        <p dir="auto" data-testid="activity-phase">{currentPhase ? redactClientSecrets(currentPhase) : "No phase reported"}</p>
        {currentStatus && <p className="act-muted" data-testid="activity-run-status">Status: {redactClientSecrets(currentStatus.replaceAll("_", " "))}</p>}
      </header>
      <section className="act-section">
        <h4>Agents</h4>
        <dl className="act-metrics">
          <div><dt>Active agents</dt><dd className="act-chip" data-status="active" data-testid="active-agents-count">{active}</dd></div>
          <div><dt>Waiting agents</dt><dd className="act-chip" data-status="waiting" data-testid="waiting-agents-count">{waiting}</dd></div>
          {queued > 0 && <div><dt>Queued agents</dt><dd className="act-chip" data-testid="queued-agents-count">{queued}</dd></div>}
        </dl>
        {currentAgents.length > 0 && (
          <ul className="act-rows">
            {currentAgents.map((agent) => (
              <li key={agent.agent_id} className="act-row" data-testid="live-agent">
                <div className="act-status-line"><strong dir="auto">{redactClientSecrets(agent.name ?? agent.agent_id)}</strong>
                  <span className="act-chip" data-status={agent.state}>{agent.state}</span>
                </div>
                {agent.detail && <p className="act-text" dir="auto">{redactClientSecrets(agent.detail)}</p>}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="act-section">
        <h4>Step rationale</h4>
        <p className="act-text" dir="auto" data-testid="activity-step-rationale">{rationale ? redactClientSecrets(rationale) : "No step rationale has been reported."}</p>
      </section>
      <section className="act-section" aria-label="Validated tool calls">
        <h4>Validated tool calls</h4>
        {tools.length > 0 ? (
          <ul className="act-rows">
            {tools.map((tool, index) => (
              <li key={`${tool.seq ?? ""}:${tool.tool_call_id ?? index}`} className="act-row" data-testid="live-tool-call">
                <strong>{redactClientSecrets(tool.toolName)}</strong>
                <dl className="act-facts">
                  <dt>Files</dt><dd className="act-text" dir="ltr">{tool.files?.length ? tool.files.map(redactClientSecrets).join("\n") : "None listed"}</dd>
                  <dt>Outcome</dt><dd className="act-text" dir="auto">{traceText(tool.outcome)}</dd>
                </dl>
              </li>
            ))}
          </ul>
        ) : <p className="act-empty">No validated tool calls have been reported.</p>}
      </section>
      <section className="act-section" aria-label="Verification summary" data-testid="activity-verification-summary">
        <h4>Verification summary</h4>
        {currentVerification && <p className="act-status-line">Overall: <VerificationBadge status={currentVerification} /></p>}
        {checks.length > 0 ? (
          <ul className="act-rows">
            {checks.map((check) => (
              <li key={check.check_id} className="act-row">
                <div className="act-status-line"><strong>{redactClientSecrets(check.name)}</strong><VerificationBadge status={check.status} /></div>
                <p className="act-text" dir="auto">{redactClientSecrets(check.summary)}</p>
              </li>
            ))}
          </ul>
        ) : !currentVerification && <p className="act-empty">No verification results have been reported.</p>}
      </section>
      <TokenUsageView usage={tokenUsage ?? facts.tokenUsage} />
    </section>
  );
}

const ACTIVITY_CSS = `
:where(.activity-drawer, .action-card) {
  --act-bg: var(--oc-surface, var(--surface, Canvas));
  --act-text: var(--oc-text, var(--text, CanvasText));
  --act-muted: var(--oc-text-muted, var(--muted, color-mix(in srgb, var(--act-text) 76%, transparent)));
  --act-line: var(--oc-border, var(--border, color-mix(in srgb, var(--act-text) 24%, transparent)));
  --act-accent: var(--oc-accent, var(--accent, Highlight));
  --act-success: var(--studio-success, var(--act-text));
  --act-warning: var(--studio-warning, var(--act-text));
  --act-danger: var(--studio-danger, var(--act-text));
  --act-wash: var(--oc-accent-soft, color-mix(in srgb, var(--act-accent) 11%, transparent));
}
:where(.activity-drawer, .action-card) :where(h2,h3,h4,p,ol,ul,dl,dd,pre,fieldset) { margin: 0; }
:where(.activity-drawer, .action-card) :where(p,dd,li,legend,code,strong) { overflow-wrap: anywhere; }
:where(.activity-drawer, .action-card) :where(button,select,input,textarea) { font: inherit; color: inherit; }
:where(.activity-drawer, .action-card) :where(button,select,input,textarea,summary,[tabindex]):focus-visible { outline: 2px solid var(--act-accent); outline-offset: 2px; }
:where(.activity-drawer, .action-card) :where(button,select,input,textarea) { accent-color: var(--act-accent); }
:where(.activity-drawer, .action-card) ::selection { background: var(--act-wash); color: var(--act-text); }
.act-drawer-head { display: flex; align-items: center; justify-content: space-between; gap: .75rem; padding: .8rem 1rem .35rem; }
.act-drawer-head h2 { font-size: 1.05rem; font-weight: 650; }
:where(.activity-drawer, .action-card) button { cursor: pointer; border: 1px solid var(--act-line); background: transparent; padding: .38rem .65rem; border-radius: .35rem; }
:where(.activity-drawer, .action-card) button:hover:not(:disabled) { background: var(--act-wash); }
:where(.activity-drawer, .action-card) button:disabled { cursor: default; opacity: .6; }
:where(.activity-drawer, .action-card) .act-close { display: grid; place-items: center; padding: .4rem; border-color: transparent; }
.act-tabs { display: flex; gap: .25rem; flex-wrap: wrap; padding: 0 .75rem; border-block-end: 1px solid var(--act-line); }
.act-tabs button { border: 0; border-block-end: 2px solid transparent; border-radius: .35rem .35rem 0 0; color: var(--act-muted); }
.act-tabs button[aria-selected="true"] { color: var(--act-text); border-block-end-color: var(--act-accent); font-weight: 650; }
.act-panel { flex: 1; min-block-size: 0; padding: 1rem; overflow: auto; overscroll-behavior: contain; scrollbar-color: var(--act-line) transparent; }
.act-view, .act-section, .act-view-head, .act-form { display: grid; align-content: start; gap: .6rem; min-inline-size: 0; }
.act-view { gap: 1.25rem; }
.act-section h3, .act-view-head h3 { font-size: 1rem; }
:where(.activity-drawer, .action-card) h4 { font-size: .875rem; font-weight: 650; }
.act-muted, .act-empty, .act-facts dt { color: var(--act-muted); }
.act-facts { display: grid; grid-template-columns: minmax(0, 7rem) minmax(0, 1fr); align-items: baseline; gap: .35rem .75rem; }
.act-status-line, .act-metrics, .act-actions, .act-chips, .act-filters { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem .7rem; }
.act-metrics div { display: flex; gap: .5rem; align-items: center; }
.act-metrics dd, .act-seq { font-variant-numeric: tabular-nums; }
.act-chips, .act-rows { list-style: none; padding: 0; }
.act-criteria { padding-inline-start: 1.25rem; }
.act-chip { display: inline-block; max-inline-size: 100%; padding: 0 .45rem; border: 1px solid var(--act-line); border-radius: .4rem; font-size: .8rem; }
.act-chip:is([data-status="active"],[data-status="running"]) { background: var(--act-wash); border-color: var(--act-accent); }
.act-chip:is([data-status="approved"],[data-status="already_verified"],[data-status="verified_passed"]) { color: var(--act-success); }
.act-chip:is([data-status="waiting"],[data-status="verification_unavailable"]) { color: var(--act-warning); border-style: dashed; }
.act-chip:is([data-status="failed"],[data-status="verified_failed"]) { color: var(--act-danger); }
.act-row { display: grid; gap: .4rem; padding: .65rem 0; border-block-start: 1px solid var(--act-line); }
.act-task-id { font-size: .76rem; font-weight: 400; }
.act-text, .act-exact, .act-code { white-space: pre-wrap; overflow-wrap: anywhere; }
.act-code { margin-block: .35rem; padding: .5rem .65rem; border-radius: .35rem; background: color-mix(in srgb, var(--act-text) 5%, var(--act-bg)); font-size: .8rem; }
.act-seq { color: var(--act-muted); }
.act-editor { border-block: 1px solid var(--act-line); padding: .55rem 0; }
.act-editor[open] > * + * { margin-block-start: .55rem; }
:where(.activity-drawer, .action-card) summary { cursor: pointer; }
.act-notice { padding: .55rem .65rem; border: 1px solid var(--act-line); border-radius: .35rem; background: var(--act-wash); }
.act-form > label, .act-field { display: grid; gap: .3rem; min-inline-size: 0; }
.act-form :where(textarea,input[type="text"]), .act-field :where(input,select) { box-sizing: border-box; inline-size: 100%; min-inline-size: 0; border: 1px solid var(--act-line); border-radius: .35rem; padding: .4rem .55rem; background: var(--act-bg); caret-color: var(--act-accent); }
.act-form textarea { resize: vertical; }
.act-actions .act-primary { border-color: var(--act-accent); background: var(--act-wash); font-weight: 600; }
.act-question { display: grid; gap: .3rem; min-inline-size: 0; border: 1px solid var(--act-line); border-radius: .35rem; padding: .35rem .65rem .65rem; }
.act-question legend { max-inline-size: 100%; font-weight: 600; }
.act-choice { display: flex; align-items: baseline; gap: .45rem; cursor: pointer; }
.act-choice input { margin-inline: 0; }
.act-filters { align-items: end; }
.act-filters .act-field { flex: 1 1 10rem; }
@media (max-width: 27rem) {
  .act-facts { grid-template-columns: minmax(0, 6rem) minmax(0, 1fr); }
  .act-tabs button { padding-inline: .5rem; }
}
`;
