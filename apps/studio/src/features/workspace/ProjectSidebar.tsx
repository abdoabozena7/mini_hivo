import { useId, useRef, useState } from "react";
import "../../styles/studio.css";
import type { CSSProperties, FormEvent, KeyboardEvent, PointerEvent } from "react";
import { Archive, ChevronDown, ChevronRight, FolderOpen, MessageSquarePlus, Pin, RotateCcw, Settings } from "lucide-react";
import { pickWorkspaceFolder } from "../../api/tauriBridge";
import type { SessionSummary, StreamStatus } from "../../api/client";
import { useStudioActions, useStudioStore } from "../../store/studioStore";

const CONNECTION_LABELS: Record<StreamStatus, string> = {
  connecting: "Connecting to runtime",
  connected: "Runtime connected",
  reconnecting: "Reconnecting to runtime",
  disconnected: "Runtime offline",
  error: "Connection unavailable",
};

const sessionTitle = (session: SessionSummary) => session.title?.trim() || "New chat";
const recent = (session: SessionSummary) => session.updated_at ?? session.created_at ?? "";
const byRecent = (first: SessionSummary, second: SessionSummary) => recent(second).localeCompare(recent(first));

function SessionRow({ session, current, onOpen, onPin, onArchive }: {
  session: SessionSummary;
  current: boolean;
  onOpen: () => void;
  onPin: () => void;
  onArchive: () => void;
}) {
  const title = sessionTitle(session);
  return (
    <li className={`project-session-item${current ? " active-session-item" : ""}${session.pinned ? " pinned-session-item" : ""}`}>
      <button type="button" className="project-session-main" aria-current={current ? "page" : undefined} onClick={onOpen} title={title}>
        <bdi dir="auto" className="project-session-title">{title}</bdi>
      </button>
      <button type="button" className="project-session-pin frame-icon-button" aria-pressed={session.pinned ?? false}
        aria-label={`${session.pinned ? "Unpin" : "Pin"} ${title}`} title={session.pinned ? "Unpin chat" : "Pin chat"} onClick={onPin}>
        <Pin size={14} aria-hidden="true" />
      </button>
      <button type="button" className="project-session-archive frame-icon-button" aria-label={`Archive ${title}`} title="Archive chat" onClick={onArchive}>
        <Archive size={14} aria-hidden="true" />
      </button>
    </li>
  );
}

export function ProjectSidebar() {
  const state = useStudioStore();
  const actions = useStudioActions();
  const [path, setPath] = useState("");
  const [width, setWidth] = useState<number | null>(null);
  const drag = useRef<{ pointer: number; x: number; width: number } | null>(null);
  const panel = useRef<HTMLElement>(null);
  const [pending, setPending] = useState(false);
  const [pickerError, setPickerError] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const [archiveOpen, setArchiveOpen] = useState(false);
  const inFlight = useRef(false);
  const projectHeading = useId();
  const archivePanel = useId();
  const archives = state.workspaces.flatMap((workspace) =>
    (state.sessionsByWorkspace[workspace.workspace_id] ?? []).filter((session) => session.archived).map((session) => ({ session, workspace })),
  ).sort((first, second) => byRecent(first.session, second.session));

  async function open(pathToOpen?: string) {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setPickerError(null);
    actions.clearError();
    try {
      const folder = pathToOpen ?? await pickWorkspaceFolder(path);
      if (!folder?.trim()) return;
      setPath(folder);
      const workspace = await actions.openWorkspace(folder);
      if (workspace) {
        setCollapsed((prior) => {
          const next = new Set(prior);
          next.delete(workspace.workspace_id);
          return next;
        });
        setPath("");
      }
    } catch (error) {
      setPickerError(error instanceof Error ? error.message : String(error));
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  const submitPath = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (path.trim()) void open(path);
  };
  const chooseProject = (workspaceId: string) => {
    setCollapsed((prior) => {
      const next = new Set(prior);
      if (next.has(workspaceId) || state.workspace_id !== workspaceId) next.delete(workspaceId);
      else next.add(workspaceId);
      return next;
    });
    if (state.workspace_id !== workspaceId) void actions.selectWorkspace(workspaceId);
  };
  const newChat = async (workspaceId: string) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    try {
      const session = await actions.createSession(workspaceId);
      if (session) setCollapsed((prior) => {
        const next = new Set(prior);
        next.delete(workspaceId);
        return next;
      });
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  };
  const resize = (pixels: number) => {
    const available = panel.current?.parentElement?.clientWidth ?? 1_000;
    setWidth(Math.round(Math.min(Math.max(190, available * .42), 440, Math.max(190, pixels))));
  };
  const startResize = (event: PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || !panel.current) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { pointer: event.pointerId, x: event.clientX, width: panel.current.getBoundingClientRect().width };
  };
  const moveResize = (event: PointerEvent<HTMLDivElement>) => {
    const initial = drag.current;
    if (initial?.pointer === event.pointerId) resize(initial.width + event.clientX - initial.x);
  };
  const keyboardResize = (event: KeyboardEvent<HTMLDivElement>) => {
    const step = event.shiftKey ? 32 : 12;
    const current = panel.current?.getBoundingClientRect().width ?? 254;
    if (event.key === "ArrowLeft") resize(current - step);
    else if (event.key === "ArrowRight") resize(current + step);
    else if (event.key === "Home") resize(190);
    else if (event.key === "End") resize(440);
    else return;
    event.preventDefault();
  };
  const connection = state.connectionStatus;
  const waitingForRuntime = state.runtimeStatus === "connecting";

  return (
    <aside ref={panel} className="project-sidebar" aria-label="Projects and chats" data-testid="project-sidebar"
      style={width === null ? undefined : { "--studio-user-sidebar-width": `${width}px` } as CSSProperties}>
      <div className="project-sidebar-grip" role="separator" aria-label="Resize project sidebar" aria-orientation="vertical"
        aria-valuemin={190} aria-valuemax={440} aria-valuenow={width ?? 254} tabIndex={0}
        onPointerDown={startResize} onPointerMove={moveResize} onLostPointerCapture={() => { drag.current = null; }}
        onKeyDown={keyboardResize} onDoubleClick={() => setWidth(null)} />
      <div className="sidebar-top">
        <button type="button" className="sidebar-link sidebar-new-chat" onClick={() => state.workspace_id && void newChat(state.workspace_id)}
          disabled={pending || !state.workspace?.available} title={state.workspace ? "Start a new chat" : "Open a workspace to start a chat"}>
          <MessageSquarePlus size={17} aria-hidden="true" /> <span>New Chat</span>
        </button>
        <form className="workspace-open-row" aria-busy={pending} onSubmit={submitPath}>
          <input type="text" dir="ltr" aria-label="Workspace path" placeholder="Folder path" autoComplete="off" spellCheck={false}
            value={path} onChange={(event) => setPath(event.currentTarget.value)} />
          {path.trim() && <button className="workspace-path-submit" type="submit" disabled={pending || waitingForRuntime}>Open path</button>}
          <button type="button" className="frame-icon-button workspace-picker" aria-label="Open workspace"
            title="Pick workspace folder" aria-disabled={pending || waitingForRuntime} disabled={waitingForRuntime} onClick={() => void open()}>
            <FolderOpen size={16} aria-hidden="true" />
          </button>
        </form>
        {pickerError && <p className="sidebar-error" role="alert" dir="auto">{pickerError}</p>}
      </div>

      <section className="sidebar-section" aria-labelledby={projectHeading}>
        <div className="sidebar-section-header">
          <h2 id={projectHeading}>Projects</h2>
          {state.workspaces.length > 1 && <button className="frame-icon-button" type="button"
            aria-label={collapsed.size === state.workspaces.length ? "Expand all projects" : "Collapse all projects"}
            onClick={() => setCollapsed(collapsed.size === state.workspaces.length ? new Set() : new Set(state.workspaces.map((workspace) => workspace.workspace_id)))}>
            {collapsed.size === state.workspaces.length ? <ChevronRight size={16} aria-hidden="true" /> : <ChevronDown size={16} aria-hidden="true" />}
          </button>}
        </div>
        <div className="project-groups">
          {!state.workspaces.length && <p className="sidebar-empty">Open a workspace to see its chats here.</p>}
          {state.workspaces.map((workspace) => {
            const id = workspace.workspace_id;
            const isActive = state.workspace_id === id;
            const isCollapsed = collapsed.has(id);
            const sessions = (state.sessionsByWorkspace[id] ?? []).filter((session) => !session.archived)
              .sort((first, second) => Number(Boolean(second.pinned)) - Number(Boolean(first.pinned)) || byRecent(first, second));
            const activeRuns = state.activeRunCounts[id] ?? 0;
            return (
              <section key={id} className={`project-group${isActive ? " active-project-group" : ""}`} aria-label={workspace.name}>
                <div className="project-group-header">
                  <button type="button" className="project-group-main" aria-expanded={!isCollapsed} aria-current={isActive ? "true" : undefined}
                    title={workspace.path} onClick={() => chooseProject(id)}>
                    {isCollapsed ? <ChevronRight size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}
                    <FolderOpen size={15} aria-hidden="true" />
                    <bdi dir="auto" className="project-group-title">{workspace.name}</bdi>
                  </button>
                  {activeRuns > 0 && <span className="project-run-badge" aria-label={`${activeRuns} active ${activeRuns === 1 ? "run" : "runs"}`} title={`${activeRuns} active ${activeRuns === 1 ? "run" : "runs"}`}>
                    <span className="connection-dot" aria-hidden="true" />{activeRuns}
                  </span>}
                  <button type="button" className="frame-icon-button project-new-chat" disabled={!workspace.available || pending}
                    aria-label={`New chat in ${workspace.name}`} title="New chat in this project" onClick={() => void newChat(id)}>
                    <MessageSquarePlus size={15} aria-hidden="true" />
                  </button>
                </div>
                {!workspace.available && <p className="project-unavailable">Folder unavailable</p>}
                {!isCollapsed && (sessions.length ? (
                  <ul className="project-session-list" aria-label={`Chats in ${workspace.name}`}>
                    {sessions.map((session) => <SessionRow key={session.session_id} session={session}
                      current={isActive && state.session_id === session.session_id}
                      onOpen={() => void actions.selectSession(id, session.session_id)}
                      onPin={() => actions.toggleSessionPin(id, session.session_id)}
                      onArchive={() => actions.toggleSessionArchive(id, session.session_id)} />)}
                  </ul>
                ) : <p className="sidebar-empty project-empty">No chats in this project yet.</p>)}
              </section>
            );
          })}
        </div>
      </section>

      <div className="sidebar-bottom">
        <button className="sidebar-settings" type="button" aria-expanded={archiveOpen} aria-controls={archivePanel} onClick={() => setArchiveOpen((current) => !current)}>
          <Archive size={16} aria-hidden="true" /> <span>Archive</span>{archives.length > 0 && <small>{archives.length}</small>}
        </button>
        {archiveOpen && <div id={archivePanel} className="archive-panel">
          {archives.length ? archives.map(({ session, workspace }) => (
            <button type="button" className="archive-session-main" key={`${workspace.workspace_id}:${session.session_id}`}
              aria-label={`Restore ${sessionTitle(session)}`} title="Restore and open chat" onClick={() => {
                actions.toggleSessionArchive(workspace.workspace_id, session.session_id);
                void actions.selectSession(workspace.workspace_id, session.session_id);
              }}>
              <span><bdi dir="auto">{sessionTitle(session)}</bdi><small><bdi dir="auto">{workspace.name}</bdi></small></span>
              <RotateCcw size={14} aria-hidden="true" />
            </button>
          )) : <p className="sidebar-empty">No archived chats.</p>}
        </div>}
        <button className="sidebar-settings" type="button" aria-label="Provider settings" onClick={() => actions.setSettingsModalOpen("providers")}>
          <Settings size={16} aria-hidden="true" /> <span>Settings</span>
        </button>
        <div className="sidebar-connection" data-status={connection} title={state.connectionError ?? CONNECTION_LABELS[connection]}>
          <span className="connection-dot" aria-hidden="true" />
          <span role="status">{CONNECTION_LABELS[connection]}</span>
          {(connection === "error" || connection === "disconnected") && (
            <button type="button" className="frame-icon-button" aria-label="Reconnect runtime" title="Reconnect runtime" onClick={() => void actions.connect()}>
              <RotateCcw size={13} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>
    </aside>
  );
}

export default ProjectSidebar;
