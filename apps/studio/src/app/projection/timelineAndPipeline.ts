import type {
  AgentLifecycleStage, DecisionPipelineStageRecord, DecisionPipelineState, PatchProposal, QueryUnderstanding,
  ReasoningEvidenceRef, ReasoningStep, ReasoningToolRequest, ReasoningToolResult, ReasoningTurnTrace,
  ReasoningVerificationResult, RunPhase, RunSummary, RuntimeProgressEvent, RuntimeProgressStatus, RuntimeTaskPhase,
  RuntimeTaskState, RuntimeTaskTransition, ToolCall, TurnUnderstanding,
} from "@hivo/protocol";
import type { ToolRecord } from "../../store/studioStore";
import {
  checkStatusOf, earliest, firstLine, isFailedStatus, isFinishedStatus, needsUser, plural, projectVerification, taskPhase,
} from "./core";
import type { ProjectionContext } from "./types";

// ---------------------------------------------------------------------------------------------------------------------
// Tools and rationale
// ---------------------------------------------------------------------------------------------------------------------

type ToolKind = ReasoningToolRequest["kind"];

export function toolKindOf(tool: string): ToolKind {
  const name = tool.toLowerCase();
  if (name === "list_files") return "list_files";
  if (name === "search_code" || name === "grep" || name === "search") return "repository_search";
  if (name.startsWith("read")) return "read_file";
  if (name === "code_intel") return "semantic_search";
  if (/(^|_)(run|exec|command|process|shell)(_|$)/.test(name)) return "run_command";
  if (/(write|edit|patch|delete|replace|create)/.test(name)) return "propose_patch";
  return "analyze_project";
}

export const isViewKind = (kind: ToolKind) => kind === "read_file" || kind === "list_files" || kind === "repository_search" || kind === "semantic_search";

function evidenceSource(kind: ToolKind): ReasoningEvidenceRef["sourceType"] {
  if (kind === "list_files") return "workspace_listing";
  if (kind === "run_command") return "command_result";
  if (kind === "propose_patch") return "patch_validation";
  return "workspace_file";
}

export const toolLabel = (tool: ToolRecord) => `${tool.tool}${tool.path ? ` ${tool.path}` : ""}`;

export function toolSummary(tool: ToolRecord): string {
  if (tool.status === "failed") return `${toolLabel(tool)} failed${tool.error_code ? ` (${tool.error_code})` : ""}.`;
  return `${toolLabel(tool)} ${tool.status === "running" ? "is running" : "completed"}.`;
}

const timeAt = (value: string | null) => {
  const time = value ? Date.parse(value) : Number.NaN;
  return Number.isFinite(time) ? time : Number.NEGATIVE_INFINITY;
};

export function projectToolCalls(ctx: ProjectionContext): ToolCall[] {
  return ctx.input.toolRecords.map((tool) => ({
    id: tool.tool_call_id,
    sessionId: ctx.sessionId,
    toolName: tool.tool,
    status: tool.status === "running" ? "running" : tool.status === "failed" ? "error" : "success",
    ...(tool.path ? { inputSummary: tool.path } : {}),
    ...(tool.error_code ? { outputSummary: tool.error_code } : {}),
    createdAt: tool.started_at ?? tool.completed_at ?? ctx.createdAt,
  }));
}

/** Builds the reasoning trace: each rationale becomes a step and every tool call joins the latest step that preceded it. */
function projectReasoningTrace(ctx: ProjectionContext, understanding: TurnUnderstanding): ReasoningTurnTrace | undefined {
  const { rationaleSteps, toolRecords } = ctx.input;
  const steps: ReasoningStep[] = rationaleSteps.map((step) => ({
    id: step.id, kind: "tool_batch", rationale: step.summary, toolRequests: [], missingFacts: [], successCriteria: [],
  }));
  for (const tool of toolRecords) {
    const started = timeAt(tool.started_at ?? tool.completed_at);
    let owner = steps[0];
    rationaleSteps.forEach((step, index) => { if (timeAt(step.created_at) <= started) owner = steps[index]; });
    owner?.toolRequests.push({
      id: tool.tool_call_id, kind: toolKindOf(tool.tool), reason: owner.rationale, ...(tool.path ? { path: tool.path } : {}),
    });
  }
  const finished = toolRecords.filter((tool) => tool.status !== "running");
  const toolResults: ReasoningToolResult[] = finished.map((tool) => {
    const kind = toolKindOf(tool.tool);
    const createdAt = tool.completed_at ?? tool.started_at ?? ctx.updatedAt;
    return {
      requestId: tool.tool_call_id,
      kind,
      status: tool.status === "failed" ? "failed" : "success",
      summary: toolSummary(tool),
      evidenceRefs: tool.path ? [{
        id: `${tool.tool_call_id}:evidence`, sourceType: evidenceSource(kind), summary: toolSummary(tool), path: tool.path, createdAt,
      }] : [],
      ...(tool.error_code ? { error: tool.error_code } : {}),
      createdAt,
    };
  });
  const verificationResults = projectVerificationResults(ctx);
  if (!steps.length && !toolResults.length && !verificationResults.length) return undefined;
  return {
    id: `trace:${ctx.runKey}`,
    understanding,
    steps,
    toolResults,
    evidenceRefs: toolResults.flatMap((result) => result.evidenceRefs),
    budget: { profile: ctx.input.routingMode === "chat" ? "conversation" : "action", maxProviderCalls: 0, maxToolRounds: 0, maxRepairAttempts: 0, maxElapsedMs: 0 },
    providerCalls: 0,
    reasoningAttempts: 0,
    repairAttempts: 0,
    toolRounds: steps.filter((step) => step.toolRequests.length > 0).length,
    verificationResults,
    contextOmissions: [],
    stageBudgets: [],
    progress: [],
    repairErrors: [],
    providerRequestRefs: [],
    startedAt: earliest([...toolRecords.map((tool) => tool.started_at), ...rationaleSteps.map((step) => step.created_at)]) ?? ctx.createdAt,
    ...(isFinishedStatus(ctx.status) ? { completedAt: ctx.updatedAt } : {}),
  };
}

function projectVerificationResults(ctx: ProjectionContext): ReasoningVerificationResult[] {
  return ctx.checks.flatMap((check): ReasoningVerificationResult[] => {
    const status = checkStatusOf(check.status);
    if (status === "running" || status === "not_run") return [];
    return [{
      verdict: status === "passed" ? "pass" : status === "failed" ? "fail" : "needs_more_evidence",
      rationale: check.summary || check.name,
      supportedClaims: status === "passed" ? [check.name] : [],
      unsupportedClaims: status === "failed" ? [check.name] : [],
      missingFacts: status === "unavailable" ? [check.name] : [],
      evidenceRefs: [...check.artifacts],
      createdAt: ctx.updatedAt,
    }];
  });
}

// ---------------------------------------------------------------------------------------------------------------------
// Understanding and decision pipeline
// ---------------------------------------------------------------------------------------------------------------------

type Route = QueryUnderstanding["route"];

function routeOf(ctx: ProjectionContext): Route {
  const { routingMode, plan } = ctx.input;
  const { diffs, approvals } = ctx;
  if (routingMode === "chat") return "chat";
  if (routingMode === "inspect") return "inspect_explain";
  if (routingMode === "single_file") return "simple_run";
  if (routingMode === "hybrid" || routingMode === "swarm" || routingMode === "plan_first") return "orchestrated_run";
  return plan || diffs.length || approvals.length ? (ctx.tasks.length > 1 ? "orchestrated_run" : "simple_run") : "chat";
}

const INTENT_BY_ROUTE: Record<Route, QueryUnderstanding["intentKind"]> = {
  chat: "direct_conversation", inspect_explain: "workspace_question", simple_run: "run_request",
  orchestrated_run: "run_request", recursive_factory: "run_request", swarm_readonly: "workspace_question",
};

function riskOf(ctx: ProjectionContext): "low" | "medium" | "high" {
  const kinds = ctx.approvals.map((approval) => approval.target_type);
  if (kinds.includes("delete")) return "high";
  if (kinds.includes("overwrite") || kinds.includes("scope_expansion") || kinds.includes("install")) return "medium";
  return "low";
}

export function projectUnderstanding(ctx: ProjectionContext): TurnUnderstanding {
  const route = routeOf(ctx);
  return {
    originalRequest: ctx.userPrompt,
    cleanedRequest: ctx.userPrompt.trim(),
    language: ctx.arabic ? "arabic" : "english",
    intentKind: INTENT_BY_ROUTE[route],
    route,
    needsWorkspace: route !== "chat",
    goal: ctx.input.plan?.goal || firstLine(ctx.userPrompt),
    ambiguities: ctx.input.clarifications.filter((entry) => entry.status === "pending").flatMap((entry) => entry.question ?? entry.prompt ?? []),
    requiredEvidence: [],
    risk: riskOf(ctx),
    confidence: "medium",
    rationale: `Handled in ${ctx.input.routingMode.replace(/_/g, " ")} mode by the Mini Hivo runtime.`,
  };
}

export function projectDecisionPipeline(
  ctx: ProjectionContext, understanding: TurnUnderstanding, runSummary: RunSummary | undefined,
): DecisionPipelineState | undefined {
  if (!ctx.userPrompt) return undefined;
  const route = understanding.route;
  const done = isFinishedStatus(ctx.status);
  // The assistant's reply already carries the answer, so repeating the run summary here would only echo it.
  const answerNote = ctx.status === "completed" && ctx.answered ? "Answered in the assistant's reply." : undefined;
  const stage = (name: DecisionPipelineStageRecord["stage"], status: DecisionPipelineStageRecord["status"], detail: string): DecisionPipelineStageRecord =>
    ({ stage: name, status, source: "deterministic", detail, updatedAt: ctx.updatedAt });
  const stages = [
    stage("route", "completed", `Routed as ${route.replace(/_/g, " ")}.`),
    stage("reason", ctx.status === "created" ? "pending" : done ? "completed" : needsUser(ctx.status) ? "blocked" : "running",
      ctx.input.rationaleSteps.at(-1)?.summary ?? "Working on the request."),
    ...(ctx.checks.length ? [stage("verify", ctx.overall === "running" ? "running" : "completed", `Verification: ${ctx.overall ?? "not run"}.`)] : []),
    ...(done ? [stage("decide", "completed", answerNote ?? runSummary?.summary ?? "The run finished.")] : []),
  ];
  const query: QueryUnderstanding = {
    originalRequest: understanding.originalRequest,
    cleanedRequest: understanding.cleanedRequest,
    intentKind: understanding.intentKind,
    route,
    archetype: ctx.input.routingMode,
    requiredFacets: [],
    missingFacts: understanding.ambiguities,
    risk: understanding.risk,
    confidence: understanding.confidence,
    rationale: understanding.rationale,
    source: "local_guard",
  };
  const trace = projectReasoningTrace(ctx, understanding);
  const outcome: DecisionPipelineState["outcome"] = ctx.status === "completed" && runSummary
    ? { action: "ANSWER", reason: answerNote ?? runSummary.summary, confidence: "high", createdAt: ctx.updatedAt }
    : ctx.pendingClarification
      ? { action: "FOLLOW_UP", reason: ctx.pendingClarification.question ?? "More information is needed.", confidence: "medium", createdAt: ctx.updatedAt }
      : undefined;
  return {
    id: `pipeline:${ctx.runKey}`,
    version: 2,
    query,
    stages,
    callBudget: { maxProviderCalls: 0, maxRepairAttempts: 0, maxEscalationHops: 0 },
    turnUnderstanding: understanding,
    ...(trace ? { reasoningTrace: trace } : {}),
    ...(outcome ? { outcome } : {}),
    reasoningAttempts: 0,
    repairAttempts: 0,
    providerRequestRefs: [],
    finalResponseSource: ctx.input.messages.some((message) => message.role === "assistant") ? "provider" : "none",
    createdAt: ctx.createdAt,
    updatedAt: ctx.updatedAt,
  };
}

// ---------------------------------------------------------------------------------------------------------------------
// Progress, phases and task state
// ---------------------------------------------------------------------------------------------------------------------

export function projectProgress(ctx: ProjectionContext): RuntimeProgressEvent[] {
  const events: RuntimeProgressEvent[] = [];
  const event = (id: string, stage: RuntimeProgressEvent["stage"], taskTitle: string, summary: string,
    status: RuntimeProgressStatus, createdAt: string, extra: Partial<RuntimeProgressEvent> = {}) => {
    events.push({ id, sessionId: ctx.sessionId, stage, taskTitle, summary, status, targetFiles: [], createdAt, ...extra });
  };
  const failedRun = isFailedStatus(ctx.status);
  for (const task of ctx.tasks) {
    const phase = taskPhase(task);
    // A task that never started in a failed run is stuck behind the failure, not still queued.
    const status: RuntimeProgressStatus = phase === "done" ? "completed" : phase === "active" ? "running"
      : phase === "pending" ? (failedRun ? "blocked" : "queued") : phase;
    event(`task:${task.task_id}`, phase === "done" ? "completed" : phase === "pending" ? "planning" : phase === "blocked" ? "blocked" : "working",
      task.title, task.description || task.verification_detail || task.title, status, ctx.updatedAt, { targetFiles: [...task.target_files] });
  }
  for (const tool of ctx.input.toolRecords) {
    if (tool.status !== "running") continue;
    const agent = ctx.input.agents.find((entry) => entry.agent_id === tool.agent_id);
    event(`tool:${tool.tool_call_id}`, "working", toolLabel(tool), toolSummary(tool), "running", tool.started_at ?? ctx.updatedAt, {
      targetFiles: tool.path ? [tool.path] : [], ...(tool.agent_id ? { agentName: agent?.name ?? agent?.label ?? tool.agent_id } : {}),
      ...(agent?.role ? { role: agent.role } : {}),
    });
  }
  return events;
}

function phaseStatus(done: boolean, active: boolean, failed = false): RunPhase["status"] {
  return failed ? "failed" : done ? "completed" : active ? "active" : "pending";
}

export function projectRunPhases(ctx: ProjectionContext, runSummary: RunSummary | undefined): RunPhase[] {
  if (ctx.status === "created" && !ctx.input.runId) return [];
  const finished = isFinishedStatus(ctx.status);
  const failed = isFailedStatus(ctx.status);
  const touched = ctx.input.toolRecords.length > 0 || ctx.tasks.length > 0 || finished;
  const verified = ctx.overall === "verified_passed" || ctx.overall === "already_verified";
  const changed = ctx.diffs.length > 0;
  const stageOf = (id: RunPhase["id"], status: RunPhase["status"], summary: string): RunPhase => ({ id, status, summary });
  return [
    stageOf("inspect_workspace", phaseStatus(touched, ctx.status === "running"), touched ? "Workspace inspected." : "Inspecting the workspace."),
    stageOf("build_repo_map", phaseStatus(touched, false), touched ? "Targets identified." : "Targets not identified yet."),
    stageOf("split_agents", phaseStatus(ctx.tasks.length > 0 || ctx.input.agents.length > 0, false), ctx.tasks.length ? `${plural(ctx.tasks.length, "task")} planned.` : "No plan reported yet."),
    stageOf("agents_running", phaseStatus(finished || ctx.landed.length > 0, ctx.input.agents.some((agent) => agent.state === "active"), failed && !ctx.landed.length),
      ctx.input.agents.length ? `${plural(ctx.input.agents.length, "agent")} reported.` : "Execution has not been reported yet."),
    stageOf("integrate_changes", phaseStatus(ctx.landed.length > 0, changed, ctx.diffs.some((diff) => diff.state === "conflict")),
      changed ? `${plural(ctx.diffs.length, "file")} changed.` : "No file changes reported."),
    stageOf("run_verification", phaseStatus(verified, ctx.overall === "running", ctx.overall === "verified_failed"),
      ctx.checks.length ? projectVerification(ctx)?.summary ?? "" : "Verification has not been reported yet."),
    stageOf("review_final_diff", phaseStatus(finished && ctx.status !== "failed_provider", ctx.status === "needs_approval"),
      ctx.status === "needs_approval" ? "Waiting for your approval." : "No review pending."),
    stageOf("final_report", phaseStatus(finished, false, failed), runSummary?.summary ?? "Final report is not ready yet."),
  ];
}

function taskPhaseFor(ctx: ProjectionContext): RuntimeTaskPhase {
  switch (ctx.status) {
    case "completed": return "completed";
    case "failed": case "failed_provider": return ctx.overall === "verified_failed" ? "verification_failed" : "failed";
    case "needs_approval": return "awaiting_patch_approval";
    case "created": return "created";
    default: break;
  }
  if (ctx.overall === "running") return "verification_pending";
  if (ctx.overall === "verified_passed") return "verification_passed";
  if (ctx.landed.length) return "patch_applied";
  return ctx.input.plan ? "planning" : "created";
}

export function lifecycleStageFor(ctx: ProjectionContext): AgentLifecycleStage {
  switch (ctx.status) {
    case "completed": return "DONE";
    case "failed": case "failed_provider": return "FAILED";
    case "blocked": return "BLOCKED";
    case "needs_approval": return "APPROVAL";
    case "created": return "INTAKE";
    default: break;
  }
  if (ctx.overall === "running") return "POST_VERIFY";
  if (ctx.landed.length) return "APPLY";
  if (ctx.input.plan) return "EXECUTION_DRAFT";
  return ctx.input.toolRecords.length || ctx.input.agents.length ? "CONTEXT_GATHER" : "THINK";
}

export function projectTaskState(ctx: ProjectionContext, proposals: readonly PatchProposal[]): RuntimeTaskState {
  const phase = taskPhaseFor(ctx);
  const transition = (type: RuntimeTaskTransition["type"], detail: string): RuntimeTaskTransition =>
    ({ id: `transition:${ctx.runKey}:${type}`, phase, type, detail, createdAt: ctx.updatedAt });
  const diffProposal = proposals.find((proposal) => proposal.id === `patch:${ctx.runKey}`);
  const verification = ctx.overall && ctx.overall !== "not_run"
    ? ({ running: "verification.running", verified_passed: "verification.passed", already_verified: "verification.passed",
      verified_failed: "verification.failed", verification_unavailable: "verification.unavailable" } as const)[ctx.overall]
    : undefined;
  const transitions: RuntimeTaskTransition[] = [
    ...(ctx.input.session?.created_at ? [{ id: `transition:${ctx.sessionId}:created`, phase: "created" as const, type: "session.created" as const, detail: "Chat opened.", createdAt: ctx.createdAt }] : []),
    ...(ctx.input.plan ? [transition("plan.updated", `Plan: ${ctx.input.plan.goal}`)] : []),
    ...(diffProposal ? [transition(diffProposal.status === "applied" ? "patch.applied" : diffProposal.status === "apply_failed" ? "patch.apply_failed" : "patch.proposed", diffProposal.title)] : []),
    ...(verification ? [transition(verification, projectVerification(ctx)?.summary ?? "Verification updated.")] : []),
    ...(ctx.status === "completed" ? [transition("session.completed", "Run completed.")] : []),
    ...(isFailedStatus(ctx.status) ? [transition("session.failed", "Run failed.")] : []),
  ];
  const lastVerification = ctx.overall ? ({ verified_passed: "passed", already_verified: "passed", verified_failed: "failed", verification_unavailable: "unavailable", running: "running", not_run: "not_run" } as const)[ctx.overall] : undefined;
  return {
    version: 1,
    phase,
    pendingCommandIds: [],
    completedCommandIds: [],
    failedCommandIds: [],
    ...(lastVerification ? { lastVerificationStatus: lastVerification } : {}),
    ...(isFinishedStatus(ctx.status) ? { finalStatus: ctx.status } : {}),
    transitions,
  };
}
