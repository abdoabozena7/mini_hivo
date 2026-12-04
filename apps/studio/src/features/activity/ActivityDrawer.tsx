import { useId, useMemo } from "react";
import type { KeyboardEvent } from "react";
import { X } from "lucide-react";
import { ACTIVITY_CSS } from "../../app/appCompatCss";
import { AGENT_ACTIVITY_STATES, VERIFICATION_STATUSES } from "../../protocol/types";
import type { AgentActivityState, JsonObject, RunStatus, ServerEventEnvelope, VerificationStatus } from "../../protocol/types";
import { AdvancedTracingView, activityObject, activityString, eventsForRun, redactClientSecrets, toolsFromEvents, traceText } from "./AdvancedTracingView";
import type { AdvancedTracingViewProps } from "./AdvancedTracingView";
import { ApprovalAndClarificationCards } from "./ApprovalAndClarificationCards";
import type { ApprovalAndClarificationCardsProps, PendingClarification } from "./ApprovalAndClarificationCards";
import { TodoPlanView, VerificationBadge } from "./TodoPlanView";
import type { TodoPlanViewProps } from "./TodoPlanView";

const ACTIVITY_TABS = [
  { id: "live", label: "Live", commands: ["/live"] },
  { id: "plan", label: "Plan & Todo", commands: ["/plan", "/todo"] },
  { id: "approvals", label: "Approvals", commands: [] },
  { id: "trace", label: "Advanced Trace", commands: ["/trace"] },
] as const;
export type ActivityTab = (typeof ACTIVITY_TABS)[number]["id"];

export function activityTabForCommand(command: string): ActivityTab | undefined {
  const [name] = command.trim().toLowerCase().split(/\s+/, 1);
  return ACTIVITY_TABS.find((tab) => tab.commands.some((alias) => alias === name))?.id;
}

export interface RunAgentActivity {
  agent_id: string;
  state: AgentActivityState | "queued";
  name?: string;
  task_id?: string | null;
  detail?: string | null;
  run_id?: string | null;
}

export interface ActivityDrawerProps extends TodoPlanViewProps, ApprovalAndClarificationCardsProps,
  Omit<AdvancedTracingViewProps, "runId" | "tasks"> {
  open?: boolean;
  tab: ActivityTab;
  /** Use the same view transition for toolbar and activityTabForCommand results. */
  onTabChange: (tab: ActivityTab) => void;
  onClose?: () => void;
  runId?: string | null;
  runStatus?: RunStatus | null;
  agents?: readonly RunAgentActivity[];
  clarifications?: readonly PendingClarification[];
  phase?: string | null;
  stepRationale?: string | null;
  verificationStatus?: VerificationStatus | null;
  tokenUsage?: JsonObject | null;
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

export function ActivityDrawer(props: ActivityDrawerProps) {
  const { open = true, tab, onTabChange, onClose, runId = null, plan, onEditPlan, events, toolExecutions, mutations,
    verificationChecks, approvals, clarification, clarifications, onApprove, onReject, onClarify, stoppingBoundary, remediation } = props;
  const id = useId();
  if (!open) return null;
  const scopedToRun = (item: PendingClarification) => runId === null || item.run_id === undefined || item.run_id === runId;
  // Legacy hosts can send file diffs here; those are not durable journal records.
  const journalEntries = mutations?.filter((entry) => entry.change_type === undefined || entry.state === undefined ||
    entry.mutation_id !== undefined || entry.journal_id !== undefined || entry.ordinal !== undefined);
  const pendingClarification = clarification === undefined
    ? clarifications?.find((item) => scopedToRun(item) && (item.status === undefined || item.status === "pending"))
    : clarification && scopedToRun(clarification) ? clarification : null;

  function navigateTabs(event: KeyboardEvent<HTMLDivElement>) {
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("[role=tab]"));
    const index = buttons.findIndex((button) => button === event.target);
    if (index < 0) return;
    const rtl = getComputedStyle(event.currentTarget).direction === "rtl";
    const delta = event.key === "ArrowRight" ? (rtl ? -1 : 1) : event.key === "ArrowLeft" ? (rtl ? 1 : -1) : 0;
    const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1
      : delta ? (index + delta + buttons.length) % buttons.length : -1;
    if (next < 0) return;
    event.preventDefault();
    buttons[next]?.focus();
    onTabChange(ACTIVITY_TABS[next].id);
  }

  return (
    <aside className="act-drawer" aria-labelledby={`${id}-title`} data-testid="activity-drawer"
      onKeyDown={(event) => { if (!event.defaultPrevented && event.key === "Escape") onClose?.(); }}>
      <style>{ACTIVITY_CSS}</style>
      <header className="act-drawer-head">
        <h2 id={`${id}-title`}>Run activity</h2>
        {onClose && <button type="button" className="frame-icon-button" onClick={onClose} aria-label="Close run activity" data-testid="close-activity-drawer"><X size={18} aria-hidden="true" /></button>}
      </header>
      <div className="act-tabs" role="tablist" aria-label="Run activity" onKeyDown={navigateTabs}>
        {ACTIVITY_TABS.map((entry) => (
          <button key={entry.id} id={`${id}-tab-${entry.id}`} type="button" role="tab" data-testid={`activity-tab-${entry.id}`}
            aria-selected={tab === entry.id} aria-controls={`${id}-panel`} tabIndex={tab === entry.id ? 0 : -1}
            onClick={() => onTabChange(entry.id)}>
            {entry.label}
          </button>
        ))}
      </div>
      <div className="act-panel" id={`${id}-panel`} role="tabpanel" aria-labelledby={`${id}-tab-${tab}`} tabIndex={0}>
        {tab === "live" && <LiveActivity {...props} />}
        {tab === "plan" && <TodoPlanView plan={plan} onEditPlan={onEditPlan} />}
        {tab === "approvals" && (
          <ApprovalAndClarificationCards
            approvals={approvals?.filter((approval) => runId === null || approval.run_id === runId)}
            clarification={pendingClarification}
            onApprove={onApprove} onReject={onReject} onClarify={onClarify}
          />
        )}
        {tab === "trace" && (
          <AdvancedTracingView runId={runId} events={events} toolExecutions={toolExecutions} mutations={journalEntries?.length ? journalEntries : undefined}
            verificationChecks={verificationChecks} tasks={plan?.tasks} stoppingBoundary={stoppingBoundary} remediation={remediation} />
        )}
      </div>
    </aside>
  );
}

export default ActivityDrawer;
