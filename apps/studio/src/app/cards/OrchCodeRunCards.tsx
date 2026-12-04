import { Bot, ChevronDown, ChevronRight, FileText, Globe, RotateCcw } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type { CSSProperties } from "react";
import type { AgentRuntimeSession, PatchChangeStats } from "@hivo/protocol";
import type { StreamStatus } from "../../api/client";
import type { ActivityDrawerProps, RunAgentActivity } from "../../features/activity/ActivityDrawer";
import {
  eventsForRun, redactClientSecrets, toolsFromEvents, traceText,
} from "../../features/activity/AdvancedTracingView";
import { ApprovalAndClarificationCards } from "../../features/activity/ApprovalAndClarificationCards";
import type {
  ApprovalAndClarificationCardsProps, PendingClarification,
} from "../../features/activity/ApprovalAndClarificationCards";
import { VerificationBadge } from "../../features/activity/TodoPlanView";
import type { JsonObject, RunStatus } from "../../protocol/types";
import type { ActivityStreamItem } from "../activityStream";
import { buildReasoningTimeline, isArabicReasoningSession } from "../reasoningTimeline";
import type { ReasoningTimelineItem } from "../reasoningTimeline";
import {
  buildThoughtChainRows, countThoughtRows, describeCommandExecutionProvenance, describeProviderFailure,
  describeVerificationState, flattenReasoningTimelineItems, flattenThoughtRows, formatElapsedSince,
  formatOptionalTimestamp, formatReasoningItemMeta, formatThoughtMetricLabel, getProviderCertification,
  getReasoningTraceSummary, getRunActivityProjection, hasActiveThoughtRows, humanizeAgentStatus,
  humanizeCommandRequestStatus, humanizeCommandResultStatus, humanizeLifecycleStage, humanizePatchStatus,
  humanizeRunMode, humanizeRuntimeStatus, isProbablyDuplicateOutcomeSummary, limitTimelineRows,
  liveFacts, pathBasename, sessionStatusTruth, shouldDescribeBackground, truncateLabel,
  truncateThoughtText,
} from "../helpers/orchcodeUiHelpers";
import type { AgentSidePanelAgentView, FileReference } from "../helpers/orchcodeUiHelpers";
import { MessageMarkdown } from "./OrchCodeMarkdown";

export interface DecisionCardsProps extends Omit<ApprovalAndClarificationCardsProps, "clarification"> {
  clarifications: PendingClarification[];
}

export function DecisionCards({ clarifications, ...props }: DecisionCardsProps) {
  const [first, ...rest] = clarifications;
  return (
    <>
      <ApprovalAndClarificationCards {...props} clarification={first} />
      {rest.map((clarification) => <ApprovalAndClarificationCards key={clarification.clarification_id}
        clarification={clarification} onClarify={props.onClarify} clarificationProgress={props.clarificationProgress} />)}
    </>
  );
}

export function PrimaryActionCard({ session, approvalProps, showInlineApprovals, onOpenApprovals, onOpenPreview, onOpenActivity }: {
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
          : <button type="button" className="primary-button" onClick={onOpenApprovals}>Review pending requests</button>} />
    );
  }
  if (session.nextAction?.kind !== "preview_ready") return null;
  return (
    <ActionCard title="Preview available" message={session.nextAction.message} actions={
      <>
        <button type="button" className="primary-button" onClick={onOpenPreview}><Globe size={14} /> Open preview</button>
        <button type="button" className="orch-button" onClick={onOpenActivity}>Details</button>
      </>
    } />
  );
}

export function DrawerSection({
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

export function SessionTruthStrip({ session, connectionState, sseState, lastEventAt, runStatus }: {
  session: AgentRuntimeSession;
  connectionState: StreamStatus;
  sseState: StreamStatus;
  lastEventAt?: string;
  runStatus?: RunStatus;
}) {
  const provider = session.providerTelemetry;
  const certification = getProviderCertification(provider);
  const reasoning = getReasoningTraceSummary(session);
  const trace = session.latestDecisionPipeline?.reasoningTrace;
  const status = runStatus === "cancelled" ? { label: "Run cancelled", kind: "blocked" } : sessionStatusTruth(session);
  const verdict = session.verificationResult?.status ?? reasoning.verifierVerdict;
  return (
    <section className={`thread-status-row ${status.kind}`}>
      <div className="thread-status-head">
        <div className={`thread-status-dot ${status.kind}`} />
        <strong>{status.label}</strong>
      </div>
      <div className="thread-status-meta">
        <span>Runtime {humanizeRuntimeStatus(connectionState)}</span>
        <span>SSE {humanizeRuntimeStatus(sseState)}</span>
        <span>Last event {formatOptionalTimestamp(lastEventAt)}</span>
        <span>Certification {certification.status}</span>
        <span>Verifier {humanizeRuntimeStatus(verdict)}</span>
      </div>
      <details className="truth-strip-more">
        <summary>Telemetry</summary>
        <div className="thread-status-meta truth-strip-counters">
          <span title={session.workspacePath}>Workspace {pathBasename(session.workspacePath)}</span>
          <span>Provider {provider?.activeProviderSource ?? session.activeProviderSource ?? "unknown"}</span>
          <span>Model {certification.authorModel}</span>
          <span>Router {certification.routerModel}</span>
          <span>Gates {certification.certifiedGates.join(", ") || "none"}</span>
          <span>Runtime Calls {provider?.providerRequestCount ?? "not reported"}</span>
          <span>Reasoning {provider?.reasoningAttempts ?? "not reported"}</span>
          <span>Repairs {provider?.repairAttempts ?? "not reported"}</span>
          <span>Tools {trace ? reasoning.toolRounds : "not reported"}</span>
          <span>Evidence {trace ? reasoning.evidenceCount : "not reported"}</span>
          <span>Gain {trace ? reasoning.informationGain : "not reported"}</span>
          <span>Stagnant {trace ? reasoning.stagnantRounds : "not reported"}</span>
          <span>Omitted {trace ? reasoning.contextOmissions : "not reported"}</span>
          <span>Final {provider?.finalResponseSource ?? "none"}</span>
          {provider?.lastError ? <span>Error {truncateLabel(provider.lastError, 64)}</span> : null}
          {provider?.lastFailure ? <span title={provider.lastFailure.responseExcerpt}>Failure {describeProviderFailure(provider.lastFailure)}</span> : null}
        </div>
      </details>
    </section>
  );
}

type ReasoningTimelineViewProps = {
  session: AgentRuntimeSession;

  mode: "inline" | "drawer";
  onOpenActivity?: () => void;
};

export function ReasoningTimelineView({ session, mode, onOpenActivity }: ReasoningTimelineViewProps) {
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

export function CurrentStepCard({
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
        <button type="button" className="orch-button" onClick={onOpenActivity}>{canReconnect ? "Open details" : "Show details"}</button>
      </div>
    </section>
  );
}

export function RecursiveThoughtChain({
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

export function InlineAgentOverview({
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

export function InlineActivityFeed({ items }: { items: ActivityStreamItem[] }) {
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

export function CompactCommandCallout({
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
        <button type="button" className="orch-button" onClick={onOpenActivity}>Show command details</button>
      </div>
    </section>
  );
}

export function CompactOutcomeCallout({ session, runStatus, showPreviewAction = true, onOpenPreview, onOpenFileReference, onRetry, retryDisabled }: {
  session: AgentRuntimeSession;
  runStatus?: RunStatus;
  showPreviewAction?: boolean;
  onOpenPreview: () => void;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
  onRetry?: () => void;
  retryDisabled?: boolean;
}) {
  const cancelled = runStatus === "cancelled";
  const failed = session.status === "failed" || session.status === "failed_provider";
  if (cancelled || failed || session.status === "blocked") {
    return (
      <section className={`thread-callout ${failed && !cancelled ? "failed" : "blocked"}`}>
        <div className="thread-callout-header">
          <strong>{cancelled ? "Run cancelled" : failed ? "Needs review" : "Needs attention"}</strong>
          <span>{humanizeRuntimeStatus(cancelled ? "cancelled" : session.status)}</span>
        </div>
        <p>{session.runSummary?.summary ?? (cancelled ? "The run was cancelled." : failed ? "The run could not complete." : "The run needs your input.")}</p>
        {onRetry && <div className="command-actions">
          <button type="button" className="primary-button" onClick={onRetry} disabled={retryDisabled}><RotateCcw size={14} /> Retry last request</button>
        </div>}
      </section>
    );
  }

  if (showPreviewAction && session.nextAction?.kind === "preview_ready") {
    return (
      <section className="thread-callout completed">
        <div className="thread-callout-header">
          <strong>Preview available</strong>
          <span>{session.previewRecommendation?.target ?? "Static preview"}</span>
        </div>
        <p>{session.nextAction.message}</p>
        <div className="command-actions">
          <button type="button" className="primary-button" onClick={onOpenPreview}>Open preview</button>
        </div>
      </section>
    );
  }

  if (session.status === "completed" && session.runSummary?.summary) {
    const latestAssistantMessage = [...session.messages].reverse().find((message) => message.role === "assistant")?.content ?? "";
    if (isProbablyDuplicateOutcomeSummary(session.runSummary.summary, latestAssistantMessage)) return null;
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

  return null;
}

export function ProjectKnowledgeTreePanel({ session }: { session: AgentRuntimeSession }) {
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

export function RunResultCard({ session, onOpenPreview, showPreviewAction = true }: {
  session: AgentRuntimeSession;
  onOpenPreview: () => void;
  showPreviewAction?: boolean;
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
            {showPreviewAction && <div className="command-actions">
              <button type="button" className="primary-button" onClick={onOpenPreview}>
                <Globe size={14} />
                Open preview
              </button>
            </div>}
          </>
        ) : null}
      </div>
    </section>
  );
}

export function CodeChangesCard({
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
          <button type="button" className="orch-button" onClick={onOpenDiff}>Review changes</button>
          <button type="button" className="orch-button" onClick={onOpenActivity}>Open file list</button>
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

export function ActionCard({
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

const TOKEN_FIELDS = [
  ["Input", "prompt_tokens", "input_tokens"],
  ["Output", "completion_tokens", "output_tokens"],
  ["Reasoning", "reasoning_tokens"],
  ["Cached", "cached_tokens"],
  ["Total", "total_tokens"],
] as const;

export function TokenUsageView({ usage }: { usage: JsonObject | null | undefined }) {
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

export function LiveActivity({ runId = null, events = [], agents, phase, runStatus, stepRationale, toolExecutions, verificationStatus, verificationChecks = [], tokenUsage }: ActivityDrawerProps) {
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
