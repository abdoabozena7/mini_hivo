import {
  Archive, ArrowUp, Bot, ChevronDown, ChevronRight, ClipboardList, Code2, Copy, Diff, FileText,
  FolderOpen, FolderTree, GitBranch, Languages, ListTodo, LoaderCircle, MessageSquarePlus, PanelLeft,
  Pause, Pin, Play, RefreshCw, RotateCcw, Settings, ShieldCheck, Square, Stethoscope, TerminalSquare,
  ToggleLeft, ToggleRight, Trash2, Workflow, X,
} from "lucide-react";
import { Fragment, memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties, KeyboardEvent, PointerEvent, ReactNode, RefObject } from "react";
import type { AgentRuntimeSession } from "@hivo/protocol";
import type { CheckpointRecord, ClarificationSubmission, SessionSummary, StreamStatus } from "../api/client";
import { WORKSPACE_PATH_EXAMPLE, pickWorkspaceFolder } from "../api/tauriBridge";
import { readClarificationQuestions } from "../features/activity/ApprovalAndClarificationCards";
import type { PlanEditRequest } from "../features/activity/TodoPlanView";
import { defaultClientMessageId } from "../features/chat/Composer";
import { filterSlashCommands, isSlashPaletteQuery, slashItemName } from "../features/chat/SlashPalette";
import { FileAndDiffDrawer, isAllowedPreviewUrl } from "../features/files/FileAndDiffDrawer";
import type { FileContentState } from "../features/files/FileAndDiffDrawer";
import { APPROVAL_POLICIES, ROUTING_MODES, SLASH_COMMANDS } from "../protocol/types";
import type {
  ApprovalPolicy, ApprovalRequestRecord, RoutingMode, SubmitTurnRequest, WorkspaceRecord,
} from "../protocol/types";
import { StudioProvider, isActiveRunStatus, useStudioStore, useStudioStoreApi } from "../store/studioStore";
import type { StudioState, StudioStore } from "../store/studioStore";
import { buildPrimaryActivityItems, describeCurrentStep } from "./activityStream";
import { projectStudioStateToOrchCodeSession } from "./orchcodeProjection";
import type { ProjectedOrchCodeSession } from "./orchcodeProjection";
import { SwarmDock } from "./SwarmDock";
import {
  approvalIsCurrent, buildAgentSidePanel, buildFileExplorerTree, checkpointSummary, clampComposerScale,
  clampSidebarWidth, clarificationIsCurrent, COLLAPSED_SIDEBAR_WIDTH, commandAvailability,
  COMPOSER_SCALE_STEP, DEFAULT_COMPOSER_SCALE, DEFAULT_SIDEBAR_WIDTH, defaultExpandedExplorerDirs,
  EMPTY_AGENT_PANEL, EMPTY_FILES, errorText, formatMessageTime, formatRelativeDate, formatTerminalResult,
  getSessionPatchStats, humanizeRuntimeStatus, humanSessionStatus, openAllowedExternal, planWithDraft,
  shouldSuggestPlanMode, starterPrompts, truncateLabel, verificationOverall,
} from "./helpers/orchcodeUiHelpers";
import type { ActiveFileReference, AgentSidePanelModel, FileReference, PlanDraft } from "./helpers/orchcodeUiHelpers";
import { isSafeRelativeFilePath, usePreference, useWorkspaceFiles } from "./hooks";
import { CopyMessageButton, MessageMarkdown } from "./cards/OrchCodeMarkdown";
import {
  CodeChangesCard, CompactCommandCallout, CompactOutcomeCallout, CurrentStepCard,
  InlineAgentOverview, PrimaryActionCard, ReasoningTimelineView, RecursiveThoughtChain, RunResultCard,
  SessionTruthStrip,
} from "./cards/OrchCodeRunCards";
import type { DecisionCardsProps } from "./cards/OrchCodeRunCards";
import {
  AgentIconRow, AgentPanelOverlay, ConfirmationDialog, FileExplorerPanel, FileReferencePanel,
  LivePreviewDrawer, ProgressHoverRail, RollbackDialog, RunActivityPanel, StudioSettings,
} from "./overlays/OrchCodeOverlays";
import { ACTIVITY_CSS, APP_COMPAT_CSS } from "./appCompatCss";

export { isTerminalOrOperatorHeldSession } from "./helpers/orchcodeUiHelpers";

const MAX_VISIBLE_PROJECT_SESSIONS = 5;
const MAX_RECENT_TURNS = 8;
const ACTIVE_RUN_PROMPT_ERROR = "Wait for the current step to finish, resolve the pending gate, or cancel/pause first.";
const COMPOSER_SCALE_KEY = "hivo.composerScale";
const RTL_TEXT_MODE_KEY = "hivo.rtlTextMode";
const SIDEBAR_WIDTH_KEY = "hivo.sidebarWidth";
const COLLAPSED_PROJECTS_KEY = "hivo.collapsedProjects";
const PET_VISIBLE_KEY = "hivo.petVisible";

const TOOLBAR_ICONS = {
  "/plan": ClipboardList, "/todo": ListTodo, "/diff": Diff, "/trace": GitBranch,
  "/live": Workflow, "/pause": Pause, "/rollback": RotateCcw,
  "/memory": FileText, "/doctor": Stethoscope, "/models": Settings,
};

function canRetryRun(status: StudioState["runStatus"]) {
  return !isActiveRunStatus(status) && (status === "failed" || status === "failed_provider" || status === "cancelled");
}

function lastUserRequest(messages: StudioState["messages"]) {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (messages[index].role === "user") return messages[index].content.trim();
  }
  return "";
}

function getComposerClarification(state: StudioState) {
  if (state.runStatus !== "waiting_clarification") return null;
  const pending = state.clarifications.filter((entry) => clarificationIsCurrent(entry, state));
  return pending.length === 1 && readClarificationQuestions(pending[0])?.length === 1 ? pending[0] : null;
}

function clarificationKey(state: StudioState, id: string) {
  return JSON.stringify([state.activeWorkspaceId, state.activeSessionId, state.runId, id]);
}

type ClarificationReply = { key: string; status: "submitting" | "submitted" };

type WorkspaceFileSelection = { workspaceId: string; path: string };

function useWorkspaceFileContent(store: StudioStore, selection: WorkspaceFileSelection | null, revision: string): FileContentState | null {
  const request = useMemo(() => selection && { selection, revision }, [selection, revision]);
  const [result, setResult] = useState<{ request: NonNullable<typeof request>; file: FileContentState } | null>(null);

  useEffect(() => {
    if (!request) return;
    const { workspaceId, path } = request.selection;
    let current = true;
    function publish(file: FileContentState) {
      if (current && request && store.getState().activeWorkspaceId === workspaceId) setResult({ request, file });
    }
    void (async () => {
      try {
        const api = store.getApi();
        if (!api) throw new Error("Connect to the active workspace first.");
        const file = await api.readWorkspaceFile(workspaceId, path);
        publish(file.binary ? { path, content: null, error: "Binary file; text preview unavailable." }
          : { path, content: file.content, truncated: file.truncated });
      } catch (error) {
        publish({ path, content: null, error: errorText(error) });
      }
    })();
    return () => { current = false; };
  }, [store, request]);

  if (!request) return null;
  return result?.request === request ? result.file : { path: request.selection.path, content: null, loading: true };
}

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

function isComposerSlashCommand(draft: string): boolean {
  if (!draft.startsWith("/")) return false;
  const [firstToken] = draft.toLowerCase().split(/\s+/, 1);
  return /^\/[\p{L}\p{M}\p{N}_-]+$/u.test(draft) || SLASH_COMMANDS.some(({ command }) => command === firstToken);
}

export interface AppProps {
  store?: StudioStore;
}

export function App({ store }: AppProps = {}) {
  return <StudioProvider store={store}><OrchCodeStudioInner /></StudioProvider>;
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
              const activeSession = isActive ? sessions.find((entry) => entry.session_id === state.activeSessionId) : undefined;
              if (activeSession && !displayedSessions.includes(activeSession)) displayedSessions[MAX_VISIBLE_PROJECT_SESSIONS - 1] = activeSession;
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

function threadScrollPosition(feed: HTMLDivElement) {
  return { top: feed.scrollTop, nearBottom: feed.scrollHeight - feed.scrollTop - feed.clientHeight < 140 };
}

function ThreadFeed({ session, streamStatus, runtimeStatus, runStatus, lastEventAt, onOpenActivity, onOpenDiff, onOpenFiles, onOpenApprovals,
  onOpenPreview, onOpenFileReference, onRetry, retryDisabled, rtlTextMode, agentPanel, approvalProps, showInlineApprovals, visible, submissionCount }: {
  session: ProjectedOrchCodeSession | null;
  streamStatus: StreamStatus;
  runtimeStatus: StreamStatus;
  runStatus: StudioState["runStatus"];
  lastEventAt?: string;
  onOpenActivity: () => void;
  onOpenDiff: () => void;
  onOpenFiles: () => void;
  onOpenApprovals: () => void;
  onOpenPreview: () => void;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
  onRetry?: () => void;
  retryDisabled: boolean;
  rtlTextMode: boolean;
  agentPanel: AgentSidePanelModel;
  approvalProps: DecisionCardsProps;
  showInlineApprovals: boolean;
  visible: boolean;
  submissionCount: number;
}) {
  const threadFeedRef = useRef<HTMLDivElement>(null);
  const previousSubmission = useRef(submissionCount);
  const previousScroll = useRef({ top: 0, nearBottom: true });
  const scrollToLatest = useCallback((force = false) => {
    const feed = threadFeedRef.current;
    if (!feed || feed.hidden) return;
    const current = threadScrollPosition(feed);
    // Content can grow before this callback runs; keep following if the user hasn't moved away.
    if (force || current.nearBottom || (previousScroll.current.nearBottom && previousScroll.current.top === current.top)) {
      feed.scrollTop = feed.scrollHeight;
    }
    previousScroll.current = threadScrollPosition(feed);
  }, []);
  useLayoutEffect(() => {
    const newTurn = previousSubmission.current !== submissionCount;
    previousSubmission.current = submissionCount;
    scrollToLatest(newTurn);
  }, [scrollToLatest, session?.messages, session?.streamingText, session?.streamingMessageId, submissionCount, visible]);
  useEffect(() => {
    const feed = threadFeedRef.current;
    if (!feed || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => scrollToLatest());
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
    const previewReady = session.nextAction?.kind === "preview_ready";
    const showPrimaryAction = hasPendingDecision || (!inspectOnly && previewReady);
    const showOutcome = !hasPendingDecision && (
      session.status !== "completed" || !session.messages.some((message) => message.role === "assistant") ||
      (previewReady && !showPrimaryAction)
    );
    const hasInlineCommand = session.commandExecutions.length > 0 || session.commandRequests.length > 0;
    if (showPrimaryAction) {
      entries.push(<PrimaryActionCard key="primary-action" session={session} approvalProps={approvalProps}
        showInlineApprovals={showInlineApprovals} onOpenApprovals={onOpenApprovals} onOpenPreview={onOpenPreview} onOpenActivity={onOpenActivity} />);
    }
    if (!inspectOnly) {
      entries.push(
        <Fragment key="run-detail-cards">
          {!session.swarmState?.nodes.length && <RecursiveThoughtChain session={session} onOpenActivity={onOpenActivity} />}
          {!session.swarmState?.nodes.length && agentPanel.agents.length > 0 && <InlineAgentOverview agents={agentPanel.agents} onOpenActivity={onOpenActivity} />}
          <CodeChangesCard session={session} patchStats={getSessionPatchStats(session)} onOpenActivity={onOpenFiles} onOpenDiff={onOpenDiff} />
          <CompactCommandCallout session={session} onOpenActivity={onOpenActivity} />
        </Fragment>,
      );
    }
    if (showOutcome) entries.push(<CompactOutcomeCallout key="outcome" session={session} runStatus={runStatus} showPreviewAction={!showPrimaryAction}
      onOpenPreview={onOpenPreview} onOpenFileReference={onOpenFileReference} onRetry={onRetry} retryDisabled={retryDisabled} />);
    if (!inspectOnly && !hasInlineCommand) {
      entries.push(<RunResultCard key="run-result" session={session} onOpenPreview={onOpenPreview} showPreviewAction={!showPrimaryAction && !previewReady} />);
    }
    if (!inspectOnly && streamStatus !== "connected") {
      entries.push(<CurrentStepCard key="current-step" session={session}
        currentStep={describeCurrentStep(session, "disconnected")} canReconnect={streamStatus === "reconnecting"} onOpenActivity={onOpenActivity} />);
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
      role="log" aria-label="Conversation" aria-relevant="additions text" hidden={!visible}
      onScroll={(event) => { previousScroll.current = threadScrollPosition(event.currentTarget); }}>
      {session && <SessionTruthStrip session={session} connectionState={runtimeStatus} sseState={streamStatus} lastEventAt={lastEventAt} runStatus={runStatus} />}
      {entries}
    </div>
  );
}

function TerminalDrawer({ state, store }: { state: StudioState; store: StudioStore }) {
  const [copyError, setCopyError] = useState<string | null>(null);
  const result = state.terminalResult ? formatTerminalResult(state.terminalResult) : "Nothing has run. Enter a read-only check, such as git status.";
  return (
    <div className="terminal-drawer" role="region" aria-label="Terminal">
      <form className="terminal-controls" onSubmit={(event) => { event.preventDefault(); setCopyError(null); void store.runTerminalCommand(); }}>
        <input className="orch-input" aria-label="Terminal command" value={state.terminalCommand} dir="ltr" onChange={(event) => store.setTerminalCommand(event.target.value)} />
        <button type="submit" className="primary-button" disabled={state.terminalBusy || !state.terminalCommand.trim() || !state.activeWorkspaceId || state.runtimeStatus !== "connected"}>
          {state.terminalBusy ? "Running?" : "Run classified command"}
        </button>
        {state.terminalResult && <button type="button" className="pill-button" onClick={() => {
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
  const clarificationReplyRef = useRef<ClarificationReply | null>(null);
  const resizeCleanup = useRef<(() => void) | null>(null);
  const progressRailCloseTimerRef = useRef<number | null>(null);
  const inFlight = useRef(false);
  const pendingTurn = useRef(new Map<string, string>());

  const [workspacePathInput, setWorkspacePathInput] = useState<string | null>(null);
  const [openingWorkspace, setOpeningWorkspace] = useState(false);
  const [prompt, setPrompt] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submissionCount, setSubmissionCount] = useState(0);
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
  const [clarificationReply, setClarificationReply] = useState<ClarificationReply | null>(null);
  const [fileSelection, setFileSelection] = useState<WorkspaceFileSelection | null>(null);
  const [fileReference, setFileReference] = useState<(WorkspaceFileSelection & FileReference) | null>(null);
  const [rollbackRevision, setRollbackRevision] = useState(0);
  const [explorerWorkspaceId, setExplorerWorkspaceId] = useState<string | null>(null);
  const [fileExplorerFilter, setFileExplorerFilter] = useState("");
  const [expandedExplorerDirs, setExpandedExplorerDirs] = useState<string[] | null>(null);
  const [planDraft, setPlanDraft] = useState<(PlanDraft & { sessionId: string | null }) | null>(null);

  const workspacePath = workspacePathInput ?? workspace?.path ?? "";
  const bottomView = state.activeBottomTab !== "Closed" ? state.activeBottomTab : terminalOpen ? "terminal" : null;
  const activeReference = fileReference?.workspaceId === workspaceId ? fileReference : null;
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
  const workspaceFileRevision = "workspaceFileRevision" in state ? state.workspaceFileRevision : null;
  const lastRestoreEvent = useMemo(() => state.traceEvents.reduce<string | null>((latest, event) =>
    event.type === "checkpoint.restored" ? event.event_id : latest, null), [state.traceEvents]);
  const fileRevision = useMemo(() => JSON.stringify([
    workspaceFileRevision, rollbackRevision, lastRestoreEvent, state.checkpoints.filter((checkpoint) => checkpoint.restored).length,
    state.diffs.map((diff) => [diff.path, diff.state, diff.change_type, diff.post_sha256 ?? diff.unified_diff]),
  ]), [workspaceFileRevision, rollbackRevision, lastRestoreEvent, state.checkpoints, state.diffs]);
  const fileContent = useWorkspaceFileContent(store, bottomView === "files" && fileSelection?.workspaceId === workspaceId ? fileSelection : null, fileRevision);
  const referencedContent = useWorkspaceFileContent(store, activeReference, fileRevision);
  const activeFileReference: ActiveFileReference | null = activeReference && referencedContent ? {
    path: activeReference.path, line: activeReference.line, lineEnd: activeReference.lineEnd,
    status: referencedContent.loading ? "loading" : referencedContent.error ? "failed" : "ready",
    content: referencedContent.content ?? "", error: referencedContent.error ?? undefined,
  } : null;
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
  const composerClarification = getComposerClarification(state);
  const replyStatus = composerClarification && clarificationReply?.key === clarificationKey(state, composerClarification.clarification_id)
    ? clarificationReply.status : undefined;
  const rollbackPreview = bottomView === "diff" && state.rollbackPreview !== dismissedRollback ? state.rollbackPreview : null;
  const error = localError ?? (rollbackPreview ? null : state.error);

  useEffect(() => {
    void store.initialize();
    return () => { store.disconnect(); };
  }, [store]);

  useLayoutEffect(() => {
    if (state.routingMode !== "plan_first") restoreRoutingMode.current = state.routingMode;
  }, [state.routingMode]);

  useEffect(() => {
    if (localError !== ACTIVE_RUN_PROMPT_ERROR) return;
    const timer = window.setTimeout(() => setLocalError((current) => current === ACTIVE_RUN_PROMPT_ERROR ? null : current), 4200);
    return () => window.clearTimeout(timer);
  }, [localError]);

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
  const slashDraft = !composerClarification && isComposerSlashCommand(prompt.trim());
  const paletteOpen = !composerClarification && isSlashPaletteQuery(prompt) && (prompt === "/" || slashDraft) && !paletteDismissed;
  const commandDraft = slashDraft || paletteOpen;
  const paletteItems = paletteOpen ? filterSlashCommands(prompt).map((spec) => ({ spec, availability: commandAvailability(spec, state) })) : [];
  const activePaletteIndex = Math.min(paletteIndex, Math.max(0, paletteItems.length - 1));
  const activePaletteItem = paletteItems[activePaletteIndex];
  const activePaletteRef = useRef<HTMLDivElement>(null);
  useEffect(() => { activePaletteRef.current?.scrollIntoView?.({ block: "nearest" }); }, [prompt, activePaletteIndex, paletteOpen]);

  async function executeComposerCommand(command: string) {
    const expected = prompt;
    setLocalError(null);
    const result = await runCommand(command);
    if (result.ok) {
      setPrompt((current) => current === expected ? "" : current);
      setPaletteIndex(0);
      setPaletteDismissed(false);
    } else if (!result.handled) {
      setLocalError(result.disabledReason ?? "Unknown slash command.");
    }
  }

  async function submitGateAnswer(id: string, answer: ClarificationSubmission | string) {
    const current = store.getState();
    const key = clarificationKey(current, id);
    if (key !== clarificationKey(state, id) || !current.clarifications.some((entry) =>
      entry.clarification_id === id && clarificationIsCurrent(entry, current))) return false;
    if (getComposerClarification(current)?.clarification_id !== id) return store.resolveClarification(id, answer);
    if (clarificationReplyRef.current?.key === key) return false;

    const pending: ClarificationReply = { key, status: "submitting" };
    clarificationReplyRef.current = pending;
    setClarificationReply(pending);
    let accepted = false;
    try {
      accepted = await store.resolveClarification(id, answer);
      return accepted;
    } finally {
      if (clarificationReplyRef.current === pending) {
        const result: ClarificationReply | null = accepted ? { key, status: "submitted" } : null;
        clarificationReplyRef.current = result;
        setClarificationReply(result);
      }
    }
  }

  async function sendPrompt() {
    const message = prompt.trim();
    if (!message) return;
    const current = store.getState();
    const clarification = getComposerClarification(current);
    if (clarification) {
      const id = clarification.clarification_id;
      const replyKey = clarificationKey(current, id);
      if (replyKey !== clarificationKey(state, id) || clarificationReplyRef.current?.key === replyKey) return;
      const sameChat = () => store.getState().activeSessionId === current.activeSessionId &&
        store.getState().activeWorkspaceId === current.activeWorkspaceId;
      setLocalError(null);
      try {
        const accepted = await submitGateAnswer(id, message);
        if (accepted && sameChat()) setPrompt((draft) => draft === prompt ? "" : draft);
        else if (!accepted && sameChat() && !store.getState().error) setLocalError("The answer was not accepted. You can try again.");
      } catch (error) {
        if (sameChat()) setLocalError(errorText(error));
      }
      return;
    }
    if (commandDraft) {
      if (!paletteOpen) await executeComposerCommand(message);
      else if (activePaletteItem?.availability.enabled) await executeComposerCommand(activePaletteItem.spec.command);
      return;
    }
    if (isActiveRunStatus(current.runStatus)) { setLocalError(ACTIVE_RUN_PROMPT_ERROR); return; }
    await submitChatTurn(message, prompt);
  }

  function retryLastRequest() {
    const current = store.getState();
    if (current.activeWorkspaceId !== workspaceId || current.activeSessionId !== state.activeSessionId || !canRetryRun(current.runStatus)) return;
    const message = lastUserRequest(current.messages);
    if (message) void submitChatTurn(message);
  }

  async function submitChatTurn(message: string, draftToClear?: string) {
    const current = store.getState();
    if (!current.activeWorkspaceId || isActiveRunStatus(current.runStatus) || inFlight.current || current.submitting) return;
    const { activeWorkspaceId: wid, activeSessionId: sid, routingMode: mode, approvalPolicy: approval_policy } = current;
    const signatureFor = (sessionId: string | null) => JSON.stringify([wid, sessionId, message, mode, approval_policy]);
    const signature = signatureFor(sid);
    const recent = pendingTurn.current;
    const client_message_id = recent.get(signature) ?? defaultClientMessageId();
    recent.delete(signature);
    recent.set(signature, client_message_id);
    const oldest = recent.keys().next().value;
    if (recent.size > MAX_RECENT_TURNS && oldest !== undefined) recent.delete(oldest);
    const request: SubmitTurnRequest = { client_message_id, message, mode, approval_policy };
    inFlight.current = true;
    setSubmitting(true);
    setSubmissionCount((count) => count + 1);
    setLocalError(null);
    const sameChat = () => {
      const next = store.getState();
      return next.activeWorkspaceId === wid && (sid === null || next.activeSessionId === sid);
    };
    let accepted = false;
    try {
      accepted = await store.submitTurn(request);
      if (accepted) {
        recent.clear();
        if (sameChat() && draftToClear !== undefined) setPrompt((value) => value === draftToClear ? "" : value);
      } else if (sameChat() && !store.getState().error) {
        setLocalError("Message was not accepted. You can retry.");
      }
    } catch (error) {
      if (sameChat()) setLocalError(errorText(error));
    } finally {
      const createdSessionId = store.getState().activeSessionId;
      if (!accepted && sid === null && createdSessionId && sameChat()) {
        // The store may have created the chat before the first turn failed.
        recent.delete(signature);
        recent.set(signatureFor(createdSessionId), client_message_id);
      }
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
      window.removeEventListener("blur", stop);
      resizeCleanup.current = null;
    };
    resizeCleanup.current = stop;
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
    window.addEventListener("pointercancel", stop);
    window.addEventListener("blur", stop);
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
    const workspaceId = store.getState().activeWorkspaceId;
    if (workspaceId && isSafeRelativeFilePath(path)) setFileSelection({ workspaceId, path });
  }, [store]);

  const handleOpenFileReference = useCallback((reference: FileReference) => {
    const workspaceId = store.getState().activeWorkspaceId;
    if (!store.getApi() || !workspaceId) { setLocalError("Open a workspace before opening file references."); return; }
    if (!isSafeRelativeFilePath(reference.path)) { setLocalError("This file reference is outside the active workspace."); return; }
    const line = Number.isSafeInteger(reference.line) ? Math.max(reference.line, 1) : 1;
    const lineEnd = reference.lineEnd && Number.isSafeInteger(reference.lineEnd) ? Math.max(line, reference.lineEnd) : undefined;
    setFileReference({ workspaceId, path: reference.path, line, lineEnd });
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
      return submitGateAnswer(id, values.length === 1 ? { answer: values[0], answers } : { answers });
    },
    clarificationProgress: composerClarification && replyStatus
      ? { id: composerClarification.clarification_id, status: replyStatus } : undefined,
  } satisfies DecisionCardsProps;

  async function restoreCheckpoint(id: string) {
    const restored = await store.rollbackCheckpoint(id, true);
    if (restored && store.getState().activeWorkspaceId === workspaceId) setRollbackRevision((revision) => revision + 1);
    return restored;
  }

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
    store.setRoutingMode(enabled ? "plan_first" : restoreRoutingMode.current);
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
  const sendBusy = composerClarification ? replyStatus === "submitting" : agentBusy && !commandDraft;
  const sendLabel = composerClarification ? "Send answer" : "Send message";
  const sendDisabled = !hasPromptDraft || (composerClarification ? Boolean(replyStatus)
    : (!commandDraft && (agentBusy || !workspaceId)) || (paletteOpen && !activePaletteItem?.availability.enabled));
  const retryAvailable = canRetryRun(state.runStatus) && Boolean(lastUserRequest(state.messages));
  const mascotObscured = Boolean(bottomView || showRightPanel || fileExplorerProject || activeFileReference ||
    agentPanelOpen || progressRailOpen || state.settingsModalOpen || confirmFullAccess);
  const showWelcome = !runtimeSession?.messages.length && !state.runId && state.runStatus === "idle" && !agentBusy;

  function toolbarCommand(command: keyof typeof TOOLBAR_ICONS) {
    const Icon = TOOLBAR_ICONS[command];
    const spec = SLASH_COMMANDS.find((entry) => entry.command === command)!;
    const availability = commandAvailability(spec, state);
    const label = command === "/models" ? "Settings" : command === "/doctor" ? "Doctor" : spec.label_en;
    const active = command === "/diff" ? bottomView === "diff" : showRightPanel &&
      ((state.activeRightTab === "plan" && (command === "/plan" || command === "/todo")) ||
        (state.activeRightTab === "live" && command === "/live") || (state.activeRightTab === "trace" && command === "/trace"));
    return (
      <button type="button" key={command} className={`frame-icon-button toolbar-command ${active ? "active-toggle" : ""}`}
        data-command={command} aria-label={label} disabled={!availability.enabled}
        title={availability.enabled ? `${label}: ${spec.description}` : availability.disabledReason}
        onClick={() => void runCommand(command)}><Icon size={16} /></button>
    );
  }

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
            <div className="toolbar-group toolbar-context">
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
              {runtimeSession?.swarmState?.nodes.length ? (
                <SwarmDock key={runtimeSession.id} session={runtimeSession} sessionToken="" onSessionUpdate={() => {}}
                  onControlRun={async (action) => { await store.controlRun(action); }} onSelectAgent={selectAgent}
                  onStartNewSession={() => { void store.createSession(); }} />
              ) : agentPanel.agents.length ? (
                <AgentIconRow agents={agentPanel.agents} selectedAgentId={selectedAgentId} panelOpen={agentPanelOpen} onSelectAgent={selectAgent} />
              ) : null}
            </div>
            <div className="orch-command-strip">
              <div className="toolbar-group toolbar-cluster" role="group" aria-label="Workspace and inspection">
                {toolbarCommand("/plan")}
                {toolbarCommand("/todo")}
                {toolbarCommand("/diff")}
                <button type="button" className={`frame-icon-button toolbar-command ${fileExplorerProject ? "active-toggle" : ""}`}
                  onClick={() => { if (workspace) handleOpenProjectExplorer(workspace); }} title="Explore workspace files"
                  aria-label="File Explorer" aria-pressed={Boolean(fileExplorerProject)} disabled={!workspace}>
                  <FolderTree size={16} />
                </button>
                <button type="button" className={`frame-icon-button toolbar-command ${bottomView === "terminal" ? "active-toggle" : ""}`}
                  onClick={toggleTerminal} aria-label="Toggle terminal" title="Toggle terminal" aria-pressed={bottomView === "terminal"}>
                  <TerminalSquare size={16} />
                </button>
                {toolbarCommand("/trace")}
                <button type="button" className={`frame-icon-button toolbar-command ${showRightPanel ? "active-toggle" : ""}`}
                  onClick={() => store.setRightDrawerOpen(!showRightPanel)} aria-pressed={showRightPanel}
                  aria-label="Toggle details panel" title="Toggle details panel"><Bot size={16} /></button>
              </div>
              <div className="toolbar-group toolbar-cluster toolbar-recovery" role="group" aria-label="Run and recovery">
                <span className="toolbar-divider" aria-hidden="true" />
                {toolbarCommand("/live")}
                {toolbarCommand("/pause")}
                {toolbarCommand("/rollback")}
              </div>
              <div className="toolbar-group toolbar-cluster" role="group" aria-label="Project and system">
                <span className="toolbar-divider" aria-hidden="true" />
                {toolbarCommand("/memory")}
                {toolbarCommand("/doctor")}
                {toolbarCommand("/models")}
              </div>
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
                  {!hasSessionView && !workspaceId && <button type="button" className="primary-button welcome-workspace-button"
                    onClick={handlePickWorkspace} disabled={openingWorkspace}><FolderOpen size={16} /> Open workspace folder</button>}
                </>
              ) : (
                <p className="hero-eyebrow">{humanSessionStatus(runtimeSession, agentBusy, connectionState)}</p>
              )}
            </div>

            <ThreadFeed key={runtimeSession?.id ?? "welcome"} session={hasSessionView ? runtimeSession : null}
              runtimeStatus={state.runtimeStatus} runStatus={state.runStatus} streamStatus={state.connectionStatus} lastEventAt={state.traceEvents.at(-1)?.created_at}
              onOpenActivity={openActivity} onOpenDiff={openDiff} onOpenFiles={openFiles} onOpenApprovals={openApprovals}
              onOpenPreview={handleOpenPreview} onOpenFileReference={handleOpenFileReference} rtlTextMode={rtlTextMode}
              agentPanel={agentPanel} approvalProps={approvalProps} showInlineApprovals={showInlineApprovals} visible={hasSessionView}
              submissionCount={submissionCount} onRetry={retryAvailable ? retryLastRequest : undefined} retryDisabled={agentBusy} />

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
                  placeholder={composerClarification ? "Reply to Hivo's question above (or pick an option)..." : "Ask Hivo to create or edit a project with Ollama..."} rows={1} dir={rtlTextMode ? "rtl" : "auto"}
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
                    <button type="button" className={`send-button ${hasPromptDraft ? "has-draft" : ""} ${sendBusy ? "is-busy" : ""}`}
                      data-testid="composer-send" disabled={sendDisabled} onClick={() => void sendPrompt()} aria-label={sendLabel}
                      title={composerClarification ? (replyStatus === "submitted" ? "Answer sent" : sendBusy ? "Sending answer" : hasPromptDraft ? sendLabel : "Write an answer first")
                        : !workspaceId && !commandDraft ? "Open a workspace first" : sendBusy ? "Working on your request" : hasPromptDraft ? sendLabel : "Write a message first"}>
                      {sendBusy ? <LoaderCircle size={16} className="spin-icon" /> : hasPromptDraft ? <ArrowUp size={16} /> : <Play size={16} />}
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
                    resolvePreviewUrl={resolvePreviewUrl} fileRevision={fileRevision} onOpenFiles={openFiles} onClose={closeBottom} />
                ) : (
                  <>
                    {bottomView === "files" && listing?.error && <p className="muted">{listing.error}</p>}
                    <FileAndDiffDrawer key={workspaceId} open tab={bottomView === "diff" ? "diff" : "files"}
                      onTabChange={store.setActiveBottomTab} onClose={closeBottom} workspaceId={workspaceId} files={filePaths}
                      selectedPath={fileContent?.path ?? null} onSelectPath={selectPath} fileContent={fileContent}
                      resolvePreviewUrl={resolvePreviewUrl} fileRevision={fileRevision}
                      onOpenExternal={(url) => { void openAllowedExternal(url).catch((err: unknown) => setLocalError(errorText(err))); }}
                      diffs={overall === "already_verified" ? [] : state.diffs} verificationStatus={overall} checks={state.verifications}
                      checkpoints={checkpoints} onRollback={(id) => { void restoreCheckpoint(id); }} />
                    {bottomView === "diff" && (
                      <details className="diff-column orch-git-diff">
                        <summary>Git diff{state.gitStatus?.branch ? ` · ${state.gitStatus.branch}` : ""}</summary>
                        <div className="diff-column-header"><span>{state.gitStatus?.is_repo ? "Working tree" : "Workspace Git"}</span>
                          <button type="button" className="orch-button" onClick={() => void store.refreshWorkspaceGit()} disabled={!workspaceId || !connected}>Refresh</button>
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
            onClose={() => setFileReference(null)} />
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
      <HivoMascot visible={hivoPetVisible} drawerOpen={Boolean(bottomView)} obscured={mascotObscured} />
      <StudioSettings store={store} state={state} hivoPetVisible={hivoPetVisible} onHivoPetVisibleChange={setHivoPetVisible}
        onApprovalPolicyChange={requestApprovalPolicy} />
      {confirmFullAccess && (
        <ConfirmationDialog title="Enable full access?" confirmLabel="Enable full access" onClose={() => setConfirmFullAccess(false)}
          onConfirm={() => { store.setApprovalPolicy("autopilot"); setConfirmFullAccess(false); }}>
          <p>Mini Hivo can change files without routine prompts inside the selected workspace. The workspace fence and runtime safety checks still apply.</p>
        </ConfirmationDialog>
      )}
      {rollbackPreview && (
        <RollbackDialog key={`${state.activeSessionId}:${rollbackPreview.checkpoint_id}`} checkpoint={rollbackPreview} diffs={state.diffs} error={state.error}
          onClose={() => setDismissedRollback(rollbackPreview)} onConfirm={() => {
            const current = store.getState();
            return current.activeSessionId === state.activeSessionId && current.rollbackPreview === rollbackPreview
              ? restoreCheckpoint(rollbackPreview.checkpoint_id) : Promise.resolve(false);
          }} />
      )}
    </div>
  );
}

function HivoMascot({ visible, drawerOpen, obscured }: { visible: boolean; drawerOpen: boolean; obscured: boolean }) {
  if (!visible) return null;
  return (
    <div className={`hivo-mascot ${drawerOpen ? "raised" : ""}`} data-obscured={obscured} aria-hidden="true">
      <img src="/hivo-icon.png" alt="" />
    </div>
  );
}
