import { AlertTriangle, MessageSquarePlus } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type {
  AgentRuntimeSession,
  AgentRuntimeSwarmMessage,
  AgentRuntimeSwarmNode,
  AgentRuntimeSwarmNodeStatus,
  AgentRuntimeSwarmState,
  ToolCall
} from "@hivo/protocol";
import { sendRuntimeAgentMessage } from "../../lib/agentRuntime";
import { inspectNodeStats, isMessageableNode, STATUS_COLORS, STATUS_LABELS } from "./swarmLayout";

const ORCHESTRATOR_DESCRIPTION = "Root orchestrator coordinating scoped plan tasks and verification gates.";
const SPECIALIST_DESCRIPTION = "Specialized planning / adversarial review sub-agent.";
const WORKER_DESCRIPTION = "Fenced Mini Hivo worker — writes strictly inside assigned target files.";
const KIND_DESCRIPTIONS: Partial<Record<AgentRuntimeSwarmNode["kind"], string>> = {
  coordinator: ORCHESTRATOR_DESCRIPTION,
  root: ORCHESTRATOR_DESCRIPTION,
  gate: "Independent deterministic verification gate.",
  specialist: SPECIALIST_DESCRIPTION,
  splitter: SPECIALIST_DESCRIPTION,
  goal_keeper: SPECIALIST_DESCRIPTION,
  worker: WORKER_DESCRIPTION,
  executor: WORKER_DESCRIPTION,
  repair_agent: WORKER_DESCRIPTION,
  task_agent: WORKER_DESCRIPTION
};
const GENERIC_AGENT_DESCRIPTION = "Mini Hivo runtime agent — inspect target files, live status, and verification gates above.";

/** The read-only footer describes what this kind of node does, because a coordinator, a gate and a worker do different jobs. */
function describeAgentKind(kind: AgentRuntimeSwarmNode["kind"]) {
  return KIND_DESCRIPTIONS[kind] ?? GENERIC_AGENT_DESCRIPTION;
}

/** The live action, or for a finished node how it ended: its summary, else the last tool call it completed. */
function describeAction(node: AgentRuntimeSwarmNode, toolCalls: readonly ToolCall[]) {
  const live = node.currentAction?.trim();
  if (live) return live;
  if (node.status === "completed") {
    const summary = node.summary?.trim();
    if (summary) return summary;
    const lastTool = toolCalls.filter((call) => call.status === "success" && node.evidenceRefs.includes(call.id)).at(-1);
    if (lastTool) return `Completed ${lastTool.toolName}${lastTool.inputSummary ? ` ${lastTool.inputSummary}` : ""}`;
  }
  return "Not reported yet.";
}

export function SwarmOverview({
  session,
  swarm,
  nodes,
  selectedId,
  onSelect,
  onStartNewSession
}: {
  session: AgentRuntimeSession;
  swarm: AgentRuntimeSwarmState;
  nodes: AgentRuntimeSwarmNode[];
  selectedId: string;
  onSelect: (id: string) => void;
  onStartNewSession?: () => void;
}) {
  const projection = swarm.activityProjection ?? session.recursiveSwarmRunState?.activityProjection;
  const activityRows = projection?.durableRows.slice(-12).reverse() ?? [];
  const counters = projection?.counters ?? {
    thoughts: 0,
    filesViewed: 0,
    commandsRun: 0,
    agentsActive: swarm.activeAgentCount,
    agentsDone: swarm.statusCounts.completed ?? 0,
    agentsFailed: (swarm.statusCounts.failed ?? 0) + (swarm.statusCounts.blocked ?? 0)
  };
  const attention = intentAttentionForSession(session);

  return (
    <div className="swarm-overview">
      {attention ? (
        <section className="swarm-attention-card" aria-live="polite">
          <div className="swarm-attention-heading">
            <span><AlertTriangle size={16} /></span>
            <div>
              <strong>{attention.title}</strong>
              <p>{attention.summary}</p>
            </div>
          </div>
          {attention.errors.length ? (
            <ul>
              {attention.errors.slice(0, 3).map((error, idx) => <li key={`${idx}-${error}`}>{error}</li>)}
            </ul>
          ) : null}
          <div className="swarm-attention-actions">
            {onStartNewSession ? (
              <button className="swarm-primary-action" onClick={onStartNewSession} type="button">Start new run</button>
            ) : null}
            {attention.errors.length > 3 ? (
              <details>
                <summary>Show all {attention.errors.length} errors</summary>
                <ul>{attention.errors.slice(3).map((error, idx) => <li key={`${idx + 3}-${error}`}>{error}</li>)}</ul>
              </details>
            ) : null}
          </div>
        </section>
      ) : null}

      <section className="swarm-overview-stats" aria-label="Run summary">
        <SwarmStat label="Agents" value={swarm.effectiveTotalLogicalAgents} detail={`${swarm.maxSupportedLogicalAgents} capacity`} />
        <SwarmStat label="Active" value={counters.agentsActive} detail="working now" tone="running" />
        <SwarmStat label="Done" value={counters.agentsDone} detail="completed" tone="completed" />
        <SwarmStat label="Needs review" value={counters.agentsFailed} detail="blocked or failed" tone="blocked" />
      </section>

      <div className="swarm-overview-columns">
        <section className="swarm-activity-panel" aria-label="Activity">
          <header>
            <div>
              <strong>Activity</strong>
              <span>Important events stay here; live status changes in place.</span>
            </div>
            {projection?.ephemeralStatus ? (
              <span className={`swarm-ephemeral-status ${projection.ephemeralStatus.phase}`} aria-live="polite">
                {projection.ephemeralStatus.text}
              </span>
            ) : null}
          </header>
          <div className="swarm-activity-rows">
            {activityRows.length ? activityRows.map((row) => (
              <div className="swarm-activity-row" key={row.id}>
                <span className="swarm-activity-dot" data-status={row.status} />
                <div>
                  <strong>{row.title}</strong>
                  <span>{row.summary}</span>
                </div>
                <time>{formatActivityTime(row.createdAt)}</time>
              </div>
            )) : (
              <div className="swarm-activity-empty">No durable activity yet.</div>
            )}
          </div>
        </section>

        <VirtualizedSwarmList nodes={nodes} selectedId={selectedId} onSelect={onSelect} />
      </div>
    </div>
  );
}

export function SwarmStat({ label, value, detail, tone }: { label: string; value: number; detail: string; tone?: AgentRuntimeSwarmNodeStatus }) {
  return (
    <div className={`swarm-stat-card ${tone ? `tone-${tone}` : ""}`}>
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{detail}</small>
    </div>
  );
}

function intentAttentionForSession(session: AgentRuntimeSession) {
  const contractStatus = session.intent_contract_status ?? session.intentContract?.status;
  const blocked = contractStatus === "invalid" || session.status === "blocked" || session.lifecycleStage === "BLOCKED";
  if (!blocked) return null;
  const metadataErrors = session.intentContract?.metadata_json?.validation_errors;
  const errors = Array.isArray(metadataErrors)
    ? metadataErrors.filter((value): value is string => typeof value === "string" && Boolean(value.trim()))
    : [];
  return {
    title: contractStatus === "invalid" ? "Intent contract invalid" : "Session blocked",
    summary: contractStatus === "invalid"
      ? "This run used an incomplete provider contract. Start a new run to use the repaired compiler."
      : session.runSummary?.summary ?? "The run needs attention before it can continue.",
    errors
  };
}

function formatActivityTime(value: string) {
  const timestamp = Date.parse(value);
  if (!Number.isFinite(timestamp)) return "";
  return new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(timestamp);
}

export function VirtualizedSwarmList({
  nodes,
  selectedId,
  onSelect
}: {
  nodes: AgentRuntimeSwarmNode[];
  selectedId: string;
  onSelect: (id: string) => void;
}) {
  const rowHeight = 42;
  const viewportHeight = 168;
  const [scrollTop, setScrollTop] = useState(0);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const maxScrollTop = Math.max(0, nodes.length * rowHeight - viewportHeight);
  const effectiveScrollTop = Math.min(scrollTop, maxScrollTop);

  useEffect(() => {
    if (scrollTop > maxScrollTop) {
      setScrollTop(maxScrollTop);
      if (scrollRef.current) {
        scrollRef.current.scrollTop = maxScrollTop;
      }
    }
  }, [maxScrollTop, scrollTop]);

  const start = Math.max(0, Math.floor(effectiveScrollTop / rowHeight) - 2);
  const visible = nodes.slice(start, start + Math.ceil(viewportHeight / rowHeight) + 4);
  return (
    <section className="swarm-agent-list" aria-label="Virtualized agent list">
      <header><strong>Agents</strong><span>{nodes.length} matching</span></header>
      <div ref={scrollRef} className="swarm-agent-list-scroll" onScroll={(event) => setScrollTop(event.currentTarget.scrollTop)}>
        <div style={{ height: nodes.length * rowHeight, position: "relative" }}>
          <div style={{ position: "absolute", top: 0, left: 0, right: 0, transform: `translateY(${start * rowHeight}px)` }}>
            {visible.map((node) => (
              <button
                className={`swarm-agent-list-row ${selectedId === node.id ? "selected" : ""}`}
                key={node.id}
                onClick={() => onSelect(node.id)}
                style={{ height: rowHeight }}
                type="button"
              >
                <span className="swarm-list-status" style={{ backgroundColor: STATUS_COLORS[node.status] ?? "#8f8f8f" }} />
                <span className="swarm-list-copy"><strong>{node.name}</strong><small>{node.role}</small></span>
                <span className="swarm-list-state">{STATUS_LABELS[node.status] ?? node.status}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </section>
  );
}

export function SwarmAgentInspector({
  session,
  node,
  swarm,
  sessionToken,
  onSessionUpdate
}: {
  session: AgentRuntimeSession;
  node?: AgentRuntimeSwarmNode;
  swarm: AgentRuntimeSwarmState;
  sessionToken: string;
  onSessionUpdate: (session: AgentRuntimeSession) => void;
}) {
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const sendInFlightRef = useRef(false);
  const activeSessionIdRef = useRef(session.id);
  activeSessionIdRef.current = session.id;
  const isRecursiveFactory = swarm.source === "recursive_factory";
  const canMessage = Boolean(isRecursiveFactory && node && isMessageableNode(node));
  const messages = useMemo(
    () => node && canMessage ? swarm.messages.filter((message) => message.agentId === node.id).slice(-20) : [],
    [canMessage, node, swarm.messages]
  );
  const stats = useMemo(() => node ? inspectNodeStats(swarm, node.id) : undefined, [node, swarm]);
  // Work items are plan task ids such as "file-1"; the inspector shows the titles a person can read.
  const taskTitles = useMemo(() => new Map((session.tasks ?? []).map((task) => [task.id, task.title])), [session.tasks]);

  useEffect(() => {
    setDraft("");
    setError("");
  }, [node?.id, session.id]);

  if (!node) {
    return (
      <aside className="swarm-agent-inspector">
        <strong>No node selected</strong>
      </aside>
    );
  }
  const selectedNode = node;

  async function sendMessage() {
    const text = draft.trim();
    if (!text || busy || sendInFlightRef.current || !canMessage) return;
    const targetSessionId = session.id;
    const targetNodeId = selectedNode.id;
    sendInFlightRef.current = true;
    setBusy(true);
    setError("");
    try {
      const response = await sendRuntimeAgentMessage(targetSessionId, targetNodeId, text, sessionToken);
      if (activeSessionIdRef.current !== targetSessionId) return;
      onSessionUpdate(response.session);
      setDraft("");
    } catch (sendError) {
      if (activeSessionIdRef.current === targetSessionId) {
        setError(sendError instanceof Error ? sendError.message : String(sendError));
      }
    } finally {
      sendInFlightRef.current = false;
      setBusy(false);
    }
  }

  return (
    <aside className="swarm-agent-inspector">
      <div className="swarm-inspector-scroll">
        <div className="swarm-agent-title">
          <span style={{ "--swarm-node-color": STATUS_COLORS[node.status] ?? "#8f8f8f" } as CSSProperties} />
          <div>
            <strong>{node.name}</strong>
            <small>{node.role} | {node.kind.replaceAll("_", " ")} | {STATUS_LABELS[node.status] ?? node.status}</small>
          </div>
        </div>
        <div className="swarm-agent-summary">
          <strong>Objective</strong>
          <span>{node.objective}</span>
        </div>
        {node.originalGoal ? (
          <details className="swarm-agent-summary goal">
            <summary>Original Goal</summary>
            <span>{node.originalGoal}</span>
          </details>
        ) : null}
        {node.taskPrompt ? (
          <details className="swarm-agent-detail">
            <summary>Task Prompt ({node.taskPrompt.length} chars)</summary>
            <pre className="swarm-agent-pre">{node.taskPrompt}</pre>
          </details>
        ) : null}
        <div className="swarm-agent-grid">
          <div><strong>Action</strong><span>{describeAction(node, session.toolCalls ?? [])}</span></div>
          <div><strong>Summary</strong><span>{node.summary ?? node.output ?? "Not reported yet."}</span></div>
          {node.depth !== undefined ? <div><strong>Depth</strong><span>Level {node.depth}</span></div> : null}
          {node.complexity !== undefined ? (
            <div><strong>Complexity</strong><span>{node.complexity}/10 {node.complexity >= 5 ? "(needs split)" : "(executable)"}</span></div>
          ) : null}
          {node.complexityRationale ? <div><strong>Why</strong><span>{node.complexityRationale}</span></div> : null}
          <div><strong>Children</strong><span>{stats ? `${stats.directChildren} direct | ${stats.agentCount} agent(s) | ${stats.workItemCount} work item(s)` : "None"}</span></div>
          <div><strong>Work items</strong><span>{node.workItemRefs.length ? node.workItemRefs.slice(0, 8).map((ref) => taskTitles.get(ref) ?? ref).join(", ") : "None"}</span></div>
          <div><strong>Artifacts</strong><span>{node.artifactRefs.length ? node.artifactRefs.slice(0, 8).join(", ") : "None"}</span></div>
          <div><strong>Target files</strong><span>{node.targetFiles.length ? node.targetFiles.slice(0, 8).join(", ") : "None"}</span></div>
          <div><strong>Changed files</strong><span>{node.changedFiles.length ? node.changedFiles.slice(0, 8).join(", ") : "None"}</span></div>
        </div>
      </div>

      {canMessage ? (
        <section className="swarm-agent-chat">
          <div className="swarm-agent-chat-header">
            <strong>Scoped steer</strong>
            <small>{node.status === "running" || node.status === "queued" ? "Recorded for the next safe runtime step" : "Read-only provider answer from recorded context"}</small>
          </div>
          <div className="swarm-agent-messages">
            {messages.length ? messages.map((message) => (
              <SwarmMessageBubble key={message.id} message={message} />
            )) : (
              <span className="swarm-agent-empty">No scoped messages yet.</span>
            )}
          </div>
          <div className="swarm-agent-composer">
            <textarea
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              placeholder={`Message ${node.name}`}
            />
            <button className="send-button has-draft" onClick={sendMessage} disabled={!draft.trim() || busy} title="Send scoped steer" type="button">
              <MessageSquarePlus size={15} />
            </button>
          </div>
          {error ? <div className="swarm-agent-error">{error}</div> : null}
        </section>
      ) : !isRecursiveFactory ? (
        <section className="swarm-agent-chat compact">
          <div className="swarm-agent-chat-header">
            <strong>Worker status</strong>
            <small>{describeAgentKind(node.kind)}</small>
          </div>
        </section>
      ) : (
        <section className="swarm-agent-chat compact">
          <div className="swarm-agent-chat-header">
            <strong>Runtime record</strong>
            <small>This node summarizes persisted runtime state; select a real agent node to send a scoped steer.</small>
          </div>
        </section>
      )}
    </aside>
  );
}

export function SwarmMessageBubble({ message }: { message: AgentRuntimeSwarmMessage }) {
  return (
    <div className={`swarm-message-bubble ${message.role}`}>
      <strong>{message.role === "user" ? "You" : message.role === "agent" ? "Agent" : "System"}</strong>
      <span>{message.content}</span>
      {message.error ? <small>{message.error}</small> : null}
    </div>
  );
}
