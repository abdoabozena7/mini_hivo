import {
  Activity,
  ChevronRight,
  LayoutDashboard,
  Map as MapIcon,
  Maximize2,
  Pause,
  Play,
  Search,
  Workflow,
  X,
  ZoomIn,
  ZoomOut
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type {
  AgentRuntimeSession,
  AgentRuntimeSwarmNodeStatus,
  AgentRuntimeSwarmState
} from "@hivo/protocol";
import { getRuntimeSession, pauseRuntimeSession, resumeRuntimeSession } from "../lib/agentRuntime";
import { SwarmAgentInspector, SwarmOverview } from "./swarm/SwarmInspectorAndOverview";
import { SwarmEdgeCanvas, SwarmMinimap, SwarmRadialNode } from "./swarm/SwarmMapCanvas";
import {
  clampZoom,
  compareSwarmNodes,
  computePathIds,
  emptySwarmLayout,
  filterSourceNodes,
  isMessageableNode,
  isNodeVisible,
  layoutSwarm,
  nextVisibleNodeId,
  prepareSwarmForGraph,
  STATUS_COLORS,
  STATUS_LABELS,
  type Viewport
} from "./swarm/swarmLayout";

export type SwarmDockProps = {
  session: AgentRuntimeSession | null;
  sessionToken: string;
  onSessionUpdate: (session: AgentRuntimeSession) => void;
  onSelectAgent?: (agentId: string) => void;
  onStartNewSession?: () => void;
  onControlRun?: (action: "pause" | "resume" | "cancel") => Promise<boolean | void> | boolean | void;
};

export function SwarmDock({ session, sessionToken, onSessionUpdate, onSelectAgent, onStartNewSession, onControlRun }: SwarmDockProps) {
  const swarm = session?.swarmState;
  const [open, setOpen] = useState(false);
  const totalAgents = Math.max(0, swarm?.effectiveTotalLogicalAgents ?? 0);
  const running = swarm?.activeAgentCount ?? 0;
  const blocked = (swarm?.statusCounts.blocked ?? 0) + (swarm?.statusCounts.failed ?? 0);

  useEffect(() => {
    if (!swarm && open) setOpen(false);
  }, [open, swarm]);

  return (
    <>
      {!swarm ? null : totalAgents <= 0 ? (
        <MiniSwarmChip onClick={() => setOpen(true)} />
      ) : (
        <button
          className={`swarm-dock-chip ${open ? "active-toggle" : ""}`}
          onClick={() => setOpen(true)}
          type="button"
          title="Open swarm dock"
        >
          <span className="swarm-chip-mark">
            <Workflow size={15} />
          </span>
          <span className="swarm-chip-copy">
            <strong>{totalAgents} agents{swarm.source === "recursive_factory" ? " (recursive)" : ""}</strong>
            <small>{running} active{blocked ? ` | ${blocked} needs review` : ""}</small>
          </span>
          <ChevronRight size={14} />
        </button>
      )}
      {open && swarm ? (
        <SwarmDockModal
          session={session}
          swarm={swarm}
          sessionToken={sessionToken}
          onClose={() => setOpen(false)}
          onSessionUpdate={onSessionUpdate}
          onSelectAgent={onSelectAgent}
          onStartNewSession={onStartNewSession}
          onControlRun={onControlRun}
        />
      ) : null}
    </>
  );
}

function SwarmDockModal({
  session,
  swarm,
  sessionToken,
  onClose,
  onSessionUpdate,
  onSelectAgent,
  onStartNewSession,
  onControlRun
}: {
  session: AgentRuntimeSession;
  swarm: AgentRuntimeSwarmState;
  sessionToken: string;
  onClose: () => void;
  onSessionUpdate: (session: AgentRuntimeSession) => void;
  onSelectAgent?: (agentId: string) => void;
  onStartNewSession?: () => void;
  onControlRun?: (action: "pause" | "resume" | "cancel") => Promise<boolean | void> | boolean | void;
}) {
  const [view, setView] = useState<"overview" | "map">("overview");
  const [selectedId, setSelectedId] = useState(swarm.rootId);
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [zoom, setZoom] = useState(0.78);
  const [viewport, setViewport] = useState<Viewport>({ x: 0, y: 0, w: 0, h: 0 });
  const [statusFilter, setStatusFilter] = useState<AgentRuntimeSwarmNodeStatus | "all">("all");
  const [query, setQuery] = useState("");
  const [animationRun, setAnimationRun] = useState(0);
  const [controlBusy, setControlBusy] = useState(false);
  const [controlError, setControlError] = useState("");
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const initialFitRef = useRef(false);
  const fitTimeoutRef = useRef<number | null>(null);
  const controlInFlightRef = useRef(false);
  const activeSessionIdRef = useRef(session.id);
  activeSessionIdRef.current = session.id;
  const rootIdRef = useRef(swarm.rootId);
  rootIdRef.current = swarm.rootId;

  const graphSwarm = useMemo(
    () => view === "map" ? prepareSwarmForGraph(swarm, selectedId, query, statusFilter) : swarm,
    [query, selectedId, statusFilter, swarm, view]
  );
  const listNodes = useMemo(
    () => [...filterSourceNodes(swarm.nodes, swarm.rootId, query, statusFilter)].sort(compareSwarmNodes),
    [query, statusFilter, swarm.nodes, swarm.rootId]
  );

  const layout = useMemo(
    () => view === "map" ? layoutSwarm(graphSwarm, collapsed, query, statusFilter, { skipFilter: true }) : emptySwarmLayout(),
    [graphSwarm, collapsed, query, statusFilter, view]
  );
  const selected = layout.nodes.find((node) => node.sourceId === selectedId)?.node
    ?? swarm.nodes.find((node) => node.id === selectedId)
    ?? swarm.nodes[0];
  const activeId = hoverId ?? selectedId;
  const pathIds = useMemo(() => computePathIds(layout, activeId), [layout, activeId]);

  const updateViewport = useCallback(() => {
    const element = scrollerRef.current;
    if (!element) return;
    setViewport({
      x: element.scrollLeft / zoom,
      y: element.scrollTop / zoom,
      w: element.clientWidth / zoom,
      h: element.clientHeight / zoom
    });
  }, [zoom]);

  useEffect(() => {
    if (view !== "map") return;
    updateViewport();
    const element = scrollerRef.current;
    if (!element) return;
    const observer = new ResizeObserver(updateViewport);
    observer.observe(element);
    element.addEventListener("scroll", updateViewport, { passive: true });
    return () => {
      observer.disconnect();
      element.removeEventListener("scroll", updateViewport);
    };
  }, [view, zoom, updateViewport]);

  useEffect(() => {
    updateViewport();
  }, [layout.width, layout.height, updateViewport]);

  useEffect(() => {
    if (view !== "map") return;
    if (layout.nodes.some((node) => node.sourceId === selectedId)) return;
    setSelectedId(layout.nodes[0]?.sourceId ?? swarm.rootId);
  }, [layout.nodes, selectedId, swarm.rootId, view]);

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
        return;
      }
      if (view !== "map") return;
      const tag = (event.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        setZoom((current) => clampZoom(current + 0.12));
      } else if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        setZoom((current) => clampZoom(current - 0.12));
      } else if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        event.preventDefault();
        setSelectedId((current) => nextVisibleNodeId(layout.nodes, current, 1));
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        event.preventDefault();
        setSelectedId((current) => nextVisibleNodeId(layout.nodes, current, -1));
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [layout.nodes, onClose, view]);

  const fitToScreen = useCallback(() => {
    const element = scrollerRef.current;
    if (!element) return;
    const nextZoom = clampZoom(Math.min(element.clientWidth / Math.max(layout.width + 32, 1), element.clientHeight / Math.max(layout.height + 32, 1)));
    setZoom(nextZoom);
    if (fitTimeoutRef.current !== null) {
      window.clearTimeout(fitTimeoutRef.current);
    }
    fitTimeoutRef.current = window.setTimeout(() => {
      fitTimeoutRef.current = null;
      const currentElement = scrollerRef.current;
      if (!currentElement) return;
      currentElement.scrollLeft = Math.max(0, layout.centerX * nextZoom - currentElement.clientWidth / 2);
      currentElement.scrollTop = Math.max(0, layout.centerY * nextZoom - currentElement.clientHeight / 2);
      updateViewport();
    }, 0);
  }, [layout.centerX, layout.centerY, layout.height, layout.width, updateViewport]);

  useEffect(() => {
    return () => {
      if (fitTimeoutRef.current !== null) {
        window.clearTimeout(fitTimeoutRef.current);
        fitTimeoutRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (view !== "map" || initialFitRef.current || !layout.nodes.length) return;
    initialFitRef.current = true;
    const timerId = window.setTimeout(fitToScreen, 0);
    return () => window.clearTimeout(timerId);
  }, [fitToScreen, layout.nodes.length, view]);

  useEffect(() => {
    setSelectedId(rootIdRef.current);
    setHoverId(null);
    setCollapsed(new Set());
    setControlError("");
    initialFitRef.current = false;
  }, [session.id]);

  const toggleCollapse = useCallback((nodeId: string) => {
    setCollapsed((current) => {
      const next = new Set(current);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return next;
    });
  }, []);

  const runtimeStatus = session.recursiveSwarmRunState?.runtimeStatus;
  const isPaused = runtimeStatus === "paused" || session.status === "paused";
  const isPausing = runtimeStatus === "pausing" || session.status === "pausing";
  const canPause = !isPaused && !isPausing && (
    runtimeStatus === "running"
    || runtimeStatus === "resuming"
    || session.status === "running"
  );
  const canResume = isPaused;
  const displayRuntimeStatus = runtimeStatus ?? (
    session.status === "running" || session.status === "pausing" || session.status === "paused"
      ? session.status
      : undefined
  );
  const handleRunControl = useCallback(async (action: "pause" | "resume") => {
    if (controlInFlightRef.current) return;
    const targetSessionId = session.id;
    controlInFlightRef.current = true;
    setControlBusy(true);
    setControlError("");
    try {
      if (onControlRun) {
        const ok = await onControlRun(action);
        if (activeSessionIdRef.current !== targetSessionId) return;
        if (ok === false) {
          setControlError("Control request could not be applied.");
        }
      } else if (action === "pause") {
        const updated = await pauseRuntimeSession(targetSessionId, sessionToken || undefined);
        if (activeSessionIdRef.current === targetSessionId) {
          onSessionUpdate(updated);
        }
      } else {
        await resumeRuntimeSession(targetSessionId, "continue", sessionToken || undefined);
        const updated = await getRuntimeSession(targetSessionId, sessionToken || undefined);
        if (activeSessionIdRef.current === targetSessionId) {
          onSessionUpdate(updated);
        }
      }
    } catch (controlErr) {
      if (activeSessionIdRef.current === targetSessionId) {
        setControlError(controlErr instanceof Error ? controlErr.message : String(controlErr));
      }
    } finally {
      controlInFlightRef.current = false;
      setControlBusy(false);
    }
  }, [onControlRun, onSessionUpdate, session.id, sessionToken]);

  return (
    <div
      className="swarm-modal-backdrop"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section className="swarm-modal" role="dialog" aria-modal="true" aria-label="Swarm dock">
        <header className="swarm-modal-header">
          <div>
            <strong>Run overview</strong>
            <span>
              {swarm.effectiveTotalLogicalAgents} agent(s) | {swarm.source.replaceAll("_", " ")}
              {swarm.source === "recursive_factory" ? " | recursive tree" : ""}
              {graphSwarm.nodes.length < swarm.nodes.length ? ` | clustered ${graphSwarm.nodes.length}/${swarm.nodes.length}` : ""}
            </span>
          </div>
          <div className="swarm-modal-actions">
            {displayRuntimeStatus ? (
              <span className={`swarm-runtime-status ${displayRuntimeStatus}`} aria-live="polite">{displayRuntimeStatus}</span>
            ) : null}
            {canPause ? (
              <button className="frame-icon-button" disabled={controlBusy} onClick={() => void handleRunControl("pause")} title="Pause run" type="button">
                <Pause size={15} />
              </button>
            ) : null}
            {canResume ? (
              <button className="frame-icon-button" disabled={controlBusy} onClick={() => void handleRunControl("resume")} title="Resume run" type="button">
                <Play size={15} />
              </button>
            ) : null}
            <div className="swarm-view-switcher" role="tablist" aria-label="Swarm view">
              <button className={view === "overview" ? "selected" : ""} onClick={() => setView("overview")} role="tab" aria-selected={view === "overview"} type="button">
                <LayoutDashboard size={14} /> Overview
              </button>
              <button className={view === "map" ? "selected" : ""} onClick={() => setView("map")} role="tab" aria-selected={view === "map"} type="button">
                <MapIcon size={14} /> Map
              </button>
            </div>
            <div className="swarm-search">
              <Search size={14} />
              <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Find agents or files" />
            </div>
            <select value={statusFilter} onChange={(event) => setStatusFilter(event.target.value as AgentRuntimeSwarmNodeStatus | "all")}>
              <option value="all">All status</option>
              {Object.entries(STATUS_LABELS).map(([status, label]) => (
                <option key={status} value={status}>{label}</option>
              ))}
            </select>
            {view === "map" ? (
              <>
                <button className="frame-icon-button" onClick={() => setZoom((current) => clampZoom(current - 0.12))} title="Zoom out" type="button">
                  <ZoomOut size={15} />
                </button>
                <button className="frame-icon-button" onClick={() => setZoom((current) => clampZoom(current + 0.12))} title="Zoom in" type="button">
                  <ZoomIn size={15} />
                </button>
                <button className="frame-icon-button" onClick={fitToScreen} title="Fit map" type="button">
                  <Maximize2 size={15} />
                </button>
                <button className="frame-icon-button" onClick={() => setAnimationRun((current) => current + 1)} title="Replay map animation" type="button">
                  <Activity size={15} />
                </button>
              </>
            ) : null}
            <button className="frame-icon-button" onClick={onClose} title="Close swarm dock" type="button">
              <X size={16} />
            </button>
          </div>
        </header>

        {controlError ? (
          <div className="swarm-agent-error" role="alert">{controlError}</div>
        ) : null}

        <div className="swarm-status-strip">
          {Object.entries(STATUS_LABELS).map(([status, label]) => (
            <button
              key={status}
              className={`swarm-status-pill ${statusFilter === status ? "selected" : ""}`}
              onClick={() => setStatusFilter((current) => current === status ? "all" : status as AgentRuntimeSwarmNodeStatus)}
              style={{ "--swarm-status-color": STATUS_COLORS[status as AgentRuntimeSwarmNodeStatus] } as CSSProperties}
              type="button"
            >
              <span />
              {label}
              <strong>{swarm.statusCounts[status as AgentRuntimeSwarmNodeStatus]}</strong>
            </button>
          ))}
        </div>

        <div className="swarm-modal-body">
          {view === "overview" ? (
            <SwarmOverview
              session={session}
              swarm={swarm}
              nodes={listNodes}
              selectedId={selectedId}
              onSelect={(id) => {
                setSelectedId(id);
                const node = swarm.nodes.find((candidate) => candidate.id === id);
                if (node && isMessageableNode(node)) onSelectAgent?.(id);
              }}
              onStartNewSession={onStartNewSession}
            />
          ) : (
            <div className="swarm-graph-shell swarm-map-shell">
              <div className="swarm-map-toolbar">
                <strong>Agent map</strong>
                <span>{graphSwarm.nodes.length < swarm.nodes.length ? `Clustered ${graphSwarm.nodes.length} of ${swarm.nodes.length}` : `${graphSwarm.nodes.length} nodes`}</span>
              </div>
              <div ref={scrollerRef} className="swarm-graph-scroll">
                <div className="swarm-graph-stage" style={{ width: layout.width * zoom, height: layout.height * zoom }}>
                  <div className="swarm-graph-world" style={{ width: layout.width, height: layout.height, transform: `scale(${zoom})` }}>
                    <SwarmEdgeCanvas layout={layout} viewport={viewport} selectedId={selectedId} hoverId={hoverId} pathIds={pathIds} zoom={zoom} />
                    {layout.nodes
                      .filter((node) => isNodeVisible(node, viewport))
                      .map((node) => (
                        <SwarmRadialNode
                          key={`${animationRun}:${node.id}`}
                          layoutNode={node}
                          selected={selectedId === node.sourceId}
                          onSelect={() => {
                            setSelectedId(node.sourceId);
                            if (isMessageableNode(node.node)) onSelectAgent?.(node.sourceId);
                          }}
                          onHover={setHoverId}
                          onToggleCollapse={toggleCollapse}
                          onPath={pathIds.has(node.id)}
                          zoom={zoom}
                        />
                      ))}
                  </div>
                </div>
              </div>
              <SwarmMinimap layout={layout} viewport={viewport} pathIds={pathIds} onJump={(x, y) => {
                const element = scrollerRef.current;
                if (!element) return;
                element.scrollLeft = Math.max(0, x * zoom - element.clientWidth / 2);
                element.scrollTop = Math.max(0, y * zoom - element.clientHeight / 2);
                updateViewport();
              }} />
            </div>
          )}

          <SwarmAgentInspector
            session={session}
            node={selected}
            swarm={swarm}
            sessionToken={sessionToken}
            onSessionUpdate={onSessionUpdate}
          />
        </div>
      </section>
    </div>
  );
}

function MiniSwarmChip({ onClick }: { onClick: () => void }) {
  return (
    <button className="swarm-dock-chip mini" onClick={onClick} type="button" title="Open swarm dock (new)">
      <span className="swarm-chip-mark">
        <Workflow size={15} />
      </span>
      <span className="swarm-chip-copy">
        <strong>Swarm ready</strong>
        <small>Click to expand</small>
      </span>
      <ChevronRight size={14} />
    </button>
  );
}
