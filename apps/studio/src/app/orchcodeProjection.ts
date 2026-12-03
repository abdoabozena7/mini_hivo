import type {
  AccessProfile, AgentLifecycleStage, AgentPlan, AgentRun, AgentRunStatus, AgentRuntimeActivityProjection,
  AgentRuntimeSession, AgentRuntimeSwarmNode, AgentRuntimeSwarmNodeKind, AgentRuntimeSwarmNodeStatus,
  AgentRuntimeSwarmState, AgentWorkStatus, ApprovalRecord, Artifact, CommandRequest, DecisionPipelineStageRecord,
  DecisionPipelineState, OrchestrationState, PatchChangeStats, PatchProposal, PatchProposalStatus, PreviewRecommendation,
  QueryUnderstanding, ReasoningEvidenceRef, ReasoningStep, ReasoningToolRequest, ReasoningToolResult, ReasoningTurnTrace,
  ReasoningVerificationResult, RunMode, RunPhase, RunSummary, RuntimeExecutionMode, RuntimeMessage, RuntimeProgressEvent,
  RuntimeProgressStatus, RuntimeSessionStatus, RuntimeTaskPhase, RuntimeTaskState, RuntimeTaskTransition, SessionNextAction,
  Task, TaskGraph, TaskNode, ToolCall, TurnUnderstanding, ValidationTruthStatus, VerificationCheckStatus,
  VerificationResult, WorkOrder,
} from "@hivo/protocol";
import { accessProfileDefaults, declaredAccessPolicyForProfile, trustProfileFromAccessProfile } from "@hivo/protocol";
import type { AgentActivity, ClarificationRecord } from "../api/client";
import type { RationaleStep, StudioState, ToolRecord } from "../store/studioStore";
import type {
  ApprovalPolicy, ApprovalRequestRecord, ChatMessage, FileDiffRecord, PlanSnapshot, PlanTaskItem, RoutingMode, RunStatus,
  VerificationCheckRecord, VerificationStatus,
} from "../protocol/types";

/** Id of the root node of the projected swarm graph. */
export const ORCHESTRATOR_NODE_ID = "orchestrator";

const EPOCH = "1970-01-01T00:00:00.000Z";
const SWARM_CAPACITY = 64;
const SWARM_CHECK_ID = "local_swarm_5layer";
const AGENT_NAME = "Hivo";
const MAX_REASONING_SUMMARIES = 24;
const NONE: readonly never[] = Object.freeze([]);

export type ProjectionState = Pick<StudioState, "activeSessionId"> & Partial<Pick<StudioState,
  | "workspace" | "session" | "messages" | "streamingDraft" | "draftMessage" | "plan" | "diffs" | "approvals"
  | "clarifications" | "checkpoints" | "verifications" | "verificationStatus" | "agents" | "toolRecords"
  | "rationaleSteps" | "stepRationale" | "runStatus" | "runId" | "routingMode" | "approvalPolicy">>;

/** The state a projection depends on; two equal inputs always project to equal sessions. */
export interface ProjectionInput {
  sessionId: string;
  workspace: Pick<NonNullable<StudioState["workspace"]>, "path" | "name"> | null;
  session: Pick<NonNullable<StudioState["session"]>, "title" | "created_at" | "updated_at"> | null;
  messages: readonly ChatMessage[];
  plan: PlanSnapshot | null;
  diffs: readonly FileDiffRecord[];
  approvals: readonly ApprovalRequestRecord[];
  clarifications: readonly ClarificationRecord[];
  checkpoints: ReadonlyArray<{ checkpoint_id: string; label?: string; created_at?: string }>;
  verifications: readonly VerificationCheckRecord[];
  verificationStatus: VerificationStatus | null;
  agents: readonly AgentActivity[];
  toolRecords: readonly ToolRecord[];
  rationaleSteps: readonly RationaleStep[];
  stepRationale: string | null;
  runStatus: RunStatus;
  runId: string | null;
  routingMode: RoutingMode;
  approvalPolicy: ApprovalPolicy;
}

export interface StreamingDraft {
  streamingMessageId: string | null;
  streamingText: string;
}

/** The session plus the in-flight assistant draft, which is kept out of the canonical `messages`. */
export type ProjectedOrchCodeSession = AgentRuntimeSession & StreamingDraft;

const NO_STREAM: StreamingDraft = Object.freeze({ streamingMessageId: null, streamingText: "" });

/** Maps a Mini Hivo run status onto the OrchCode session status vocabulary. */
export function runtimeStatusFromRunStatus(status: RunStatus | null | undefined): RuntimeSessionStatus {
  switch (status) {
    case "running": return "running";
    case "pausing": return "pausing";
    case "paused": return "paused";
    case "waiting_approval": return "needs_approval";
    case "waiting_clarification": return "blocked";
    case "verified": case "already_verified": case "completed": return "completed";
    case "failed_provider": return "failed_provider";
    case "failed": case "cancelled": return "failed";
    default: return "created";
  }
}

export function selectProjectionInput(state: ProjectionState): ProjectionInput | null {
  if (!state.activeSessionId) return null;
  return {
    sessionId: state.activeSessionId,
    workspace: state.workspace ?? null,
    session: state.session ?? null,
    messages: state.messages ?? NONE,
    plan: state.plan ?? null,
    diffs: state.diffs ?? NONE,
    approvals: state.approvals ?? NONE,
    clarifications: state.clarifications ?? NONE,
    checkpoints: state.checkpoints ?? NONE,
    verifications: state.verifications ?? NONE,
    verificationStatus: state.verificationStatus ?? null,
    agents: state.agents ?? NONE,
    toolRecords: state.toolRecords ?? NONE,
    rationaleSteps: state.rationaleSteps ?? NONE,
    stepRationale: state.stepRationale ?? null,
    runStatus: state.runStatus ?? "idle",
    runId: state.runId ?? null,
    routingMode: state.routingMode ?? "auto",
    approvalPolicy: state.approvalPolicy ?? "auto_safe",
  };
}

/** The assistant text still streaming, or none once the canonical message with the same id has arrived. */
export function selectStreamingDraft(
  state: Pick<ProjectionState, "activeSessionId" | "messages" | "streamingDraft" | "draftMessage">,
): StreamingDraft {
  const draft = state.streamingDraft;
  if (!draft || (state.draftMessage && state.draftMessage.session_id !== state.activeSessionId)) return NO_STREAM;
  if ((state.messages ?? NONE).some((message) => message.message_id === draft.messageId)) return NO_STREAM;
  return { streamingMessageId: draft.messageId, streamingText: draft.content };
}

let cachedInput: readonly unknown[] | null = null;
let cachedSession: AgentRuntimeSession | null = null;
let cachedResult: ProjectedOrchCodeSession | null = null;

/**
 * Deterministically projects the active chat of the Studio store into an OrchCode runtime session, or null without one.
 * Equal inputs return the same object, so React consumers keep stable references while only the stream text changes.
 */
export function projectStudioStateToOrchCodeSession(state: ProjectionState): ProjectedOrchCodeSession | null {
  const input = selectProjectionInput(state);
  if (!input) return null;
  const key = Object.values(input);
  if (!cachedInput || !cachedSession || key.length !== cachedInput.length || key.some((value, index) => !Object.is(value, cachedInput?.[index]))) {
    const session = projectSessionViewToOrchCodeSession(input);
    cachedInput = key;
    cachedSession = session;
    cachedResult = null;
  }
  const stream = selectStreamingDraft(state);
  if (cachedResult?.streamingMessageId !== stream.streamingMessageId || cachedResult?.streamingText !== stream.streamingText) {
    cachedResult = { ...cachedSession, ...stream };
  }
  return cachedResult;
}

// ---------------------------------------------------------------------------------------------------------------------
// Shared context
// ---------------------------------------------------------------------------------------------------------------------

type CheckStatus = VerificationCheckStatus;

interface Context {
  input: ProjectionInput;
  sessionId: string;
  status: RuntimeSessionStatus;
  createdAt: string;
  updatedAt: string;
  userPrompt: string;
  arabic: boolean;
  accessProfile: AccessProfile;
  tasks: readonly PlanTaskItem[];
  checks: readonly VerificationCheckRecord[];
  diffs: readonly FileDiffRecord[];
  approvals: readonly ApprovalRequestRecord[];
  overall: VerificationStatus | null;
  pendingApprovals: readonly ApprovalRequestRecord[];
  pendingClarification: ClarificationRecord | undefined;
  landed: readonly FileDiffRecord[];
  previewPath: string | undefined;
  swarmCheck: VerificationCheckRecord | undefined;
  runKey: string;
}

const hasArabic = (value: string) => /[\u0600-\u06ff]/.test(value);
const unique = <T>(values: readonly T[]): T[] => [...new Set(values)];
const truncate = (value: string, limit: number) => value.length > limit ? `${value.slice(0, limit - 1)}…` : value;
const firstLine = (value: string) => value.split(/\r?\n/, 1)[0].trim();
const plural = (count: number, noun: string) => `${count} ${noun}${count === 1 ? "" : "s"}`;

function latest(values: ReadonlyArray<string | null | undefined>): string | undefined {
  let best: string | undefined;
  let bestTime = Number.NEGATIVE_INFINITY;
  for (const value of values) {
    const time = value ? Date.parse(value) : Number.NaN;
    if (Number.isFinite(time) && time > bestTime) { best = value ?? undefined; bestTime = time; }
  }
  return best;
}

function earliest(values: ReadonlyArray<string | null | undefined>): string | undefined {
  let best: string | undefined;
  let bestTime = Number.POSITIVE_INFINITY;
  for (const value of values) {
    const time = value ? Date.parse(value) : Number.NaN;
    if (Number.isFinite(time) && time < bestTime) { best = value ?? undefined; bestTime = time; }
  }
  return best;
}

const CHECK_STATUS: Record<VerificationStatus, CheckStatus> = {
  not_run: "not_run", running: "running", verified_passed: "passed", already_verified: "passed",
  verified_failed: "failed", verification_unavailable: "unavailable",
};
const checkStatusOf = (status: string): CheckStatus => CHECK_STATUS[status as VerificationStatus] ?? "unavailable";

/** Run-level verification wins; otherwise the checks decide, failures before gaps before pending work. */
function overallVerification(input: ProjectionInput, checks: readonly VerificationCheckRecord[]): VerificationStatus | null {
  if (input.verificationStatus) return input.verificationStatus;
  if (input.runStatus === "already_verified") return "already_verified";
  const statuses = checks.map((check) => check.status);
  if (!statuses.length) return null;
  if (statuses.includes("verified_failed")) return "verified_failed";
  if (statuses.includes("verification_unavailable")) return "verification_unavailable";
  if (statuses.includes("running")) return "running";
  if (statuses.includes("not_run")) return "not_run";
  return statuses.every((status) => status === "already_verified") ? "already_verified" : "verified_passed";
}

const ACCESS_PROFILES: Record<ApprovalPolicy, AccessProfile> = {
  plan_approval: "default_permissions", auto_safe: "auto_review", autopilot: "bounded_autonomy",
};

// The projection must not crash on a sparse record, so each wire record gets its required fields filled in once.
const sanitizeTask = (task: PlanTaskItem): PlanTaskItem => ({
  ...task, title: task.title ?? task.task_id, description: task.description ?? "", target_files: task.target_files ?? [],
  depends_on: task.depends_on ?? [], acceptance_criteria: task.acceptance_criteria ?? [], status: task.status ?? "pending",
  verification_status: task.verification_status ?? "not_run", verification_detail: task.verification_detail ?? null,
});
const sanitizeDiff = (diff: FileDiffRecord): FileDiffRecord => ({
  ...diff, state: diff.state ?? "proposed", change_type: diff.change_type ?? "modified", unified_diff: diff.unified_diff ?? null,
});
const sanitizeApproval = (approval: ApprovalRequestRecord): ApprovalRequestRecord => ({
  ...approval, summary: approval.summary ?? "", target_files: approval.target_files ?? [], status: approval.status ?? "",
});
// A status the projection does not know is a gap in the evidence, never a pass.
const sanitizeCheck = (check: VerificationCheckRecord): VerificationCheckRecord => ({
  ...check, name: check.name ?? check.check_id, summary: check.summary ?? "", artifacts: check.artifacts ?? [],
  status: check.status === undefined ? "not_run" : Object.hasOwn(CHECK_STATUS, check.status) ? check.status : "verification_unavailable",
});

function buildContext(input: ProjectionInput): Context {
  const status = runtimeStatusFromRunStatus(input.runStatus);
  const userMessages = input.messages.filter((message) => message.role === "user");
  const currentRunPrompt = userMessages.filter((message) => message.run_id === input.runId && input.runId !== null).at(-1);
  const userPrompt = (currentRunPrompt ?? userMessages.at(-1))?.content ?? "";
  const diffs = input.diffs.map(sanitizeDiff);
  const agents = input.agents.filter((agent) => !input.runId || !agent.run_id || agent.run_id === input.runId);
  const approvals = input.approvals.map(sanitizeApproval);
  const checks = input.verifications.map(sanitizeCheck);
  const toolTimes = input.toolRecords.flatMap((tool) => [tool.started_at, tool.completed_at]);
  const createdAt = earliest([input.session?.created_at, input.messages[0]?.created_at]) ?? EPOCH;
  const updatedAt = latest([
    input.session?.updated_at, input.messages.at(-1)?.created_at, ...toolTimes,
    ...input.rationaleSteps.map((step) => step.created_at), ...agents.map((agent) => agent.updated_at),
    ...approvals.map((approval) => approval.decided_at ?? approval.created_at),
    ...input.checkpoints.map((checkpoint) => checkpoint.created_at),
  ]) ?? createdAt;
  const landed = diffs.filter((diff) => diff.state === "written" || diff.state === "verified");
  const html = landed.filter((diff) => diff.change_type !== "deleted" && /\.html?$/i.test(diff.path)).map((diff) => diff.path);
  return {
    input: { ...input, agents },
    sessionId: input.sessionId,
    status,
    createdAt,
    updatedAt: latest([createdAt, updatedAt]) ?? createdAt,
    userPrompt,
    arabic: hasArabic(userPrompt),
    accessProfile: ACCESS_PROFILES[input.approvalPolicy] ?? "default_permissions",
    tasks: (input.plan?.tasks ?? NONE).map(sanitizeTask),
    checks,
    diffs,
    approvals,
    overall: overallVerification(input, checks),
    pendingApprovals: approvals.filter((approval) => approval.status === "pending"),
    pendingClarification: input.clarifications.find((entry) => entry.status === "pending"),
    landed,
    previewPath: html.find((path) => /(^|\/)index\.html?$/i.test(path)) ?? html[0],
    swarmCheck: checks.find((check) => check.check_id === SWARM_CHECK_ID),
    runKey: input.runId ?? input.sessionId,
  };
}

const needsUser = (status: RuntimeSessionStatus) => status === "needs_approval" || status === "blocked";

// ---------------------------------------------------------------------------------------------------------------------
// Tools and rationale
// ---------------------------------------------------------------------------------------------------------------------

type ToolKind = ReasoningToolRequest["kind"];

function toolKindOf(tool: string): ToolKind {
  const name = tool.toLowerCase();
  if (name === "list_files") return "list_files";
  if (name === "search_code" || name === "grep" || name === "search") return "repository_search";
  if (name.startsWith("read")) return "read_file";
  if (name === "code_intel") return "semantic_search";
  if (/(^|_)(run|exec|command|process|shell)(_|$)/.test(name)) return "run_command";
  if (/(write|edit|patch|delete|replace|create)/.test(name)) return "propose_patch";
  return "analyze_project";
}

const isViewKind = (kind: ToolKind) => kind === "read_file" || kind === "list_files" || kind === "repository_search" || kind === "semantic_search";

function evidenceSource(kind: ToolKind): ReasoningEvidenceRef["sourceType"] {
  if (kind === "list_files") return "workspace_listing";
  if (kind === "run_command") return "command_result";
  if (kind === "propose_patch") return "patch_validation";
  return "workspace_file";
}

const toolLabel = (tool: ToolRecord) => `${tool.tool}${tool.path ? ` ${tool.path}` : ""}`;

function toolSummary(tool: ToolRecord): string {
  if (tool.status === "failed") return `${toolLabel(tool)} failed${tool.error_code ? ` (${tool.error_code})` : ""}.`;
  return `${toolLabel(tool)} ${tool.status === "running" ? "is running" : "completed"}.`;
}

const timeAt = (value: string | null) => {
  const time = value ? Date.parse(value) : Number.NaN;
  return Number.isFinite(time) ? time : Number.NEGATIVE_INFINITY;
};

/** Builds the reasoning trace: each rationale becomes a step and every tool call joins the latest step that preceded it. */
function projectReasoningTrace(ctx: Context, understanding: TurnUnderstanding): ReasoningTurnTrace | undefined {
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
    ...(ctx.status === "completed" || ctx.status === "failed" || ctx.status === "failed_provider" ? { completedAt: ctx.updatedAt } : {}),
  };
}

function projectVerificationResults(ctx: Context): ReasoningVerificationResult[] {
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

function routeOf(ctx: Context): Route {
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

function riskOf(ctx: Context): "low" | "medium" | "high" {
  const kinds = ctx.approvals.map((approval) => approval.target_type);
  if (kinds.includes("delete")) return "high";
  if (kinds.includes("overwrite") || kinds.includes("scope_expansion") || kinds.includes("install")) return "medium";
  return "low";
}

function projectUnderstanding(ctx: Context): TurnUnderstanding {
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

function projectDecisionPipeline(ctx: Context, understanding: TurnUnderstanding, runSummary: RunSummary | undefined): DecisionPipelineState | undefined {
  if (!ctx.userPrompt) return undefined;
  const route = understanding.route;
  const done = ctx.status === "completed" || ctx.status === "failed" || ctx.status === "failed_provider";
  const stage = (name: DecisionPipelineStageRecord["stage"], status: DecisionPipelineStageRecord["status"], detail: string): DecisionPipelineStageRecord =>
    ({ stage: name, status, source: "deterministic", detail, updatedAt: ctx.updatedAt });
  const stages = [
    stage("route", "completed", `Routed as ${route.replace(/_/g, " ")}.`),
    stage("reason", ctx.status === "created" ? "pending" : done ? "completed" : needsUser(ctx.status) ? "blocked" : "running",
      ctx.input.rationaleSteps.at(-1)?.summary ?? "Working on the request."),
    ...(ctx.checks.length ? [stage("verify", ctx.overall === "running" ? "running" : "completed", `Verification: ${ctx.overall ?? "not run"}.`)] : []),
    ...(done ? [stage("decide", "completed", runSummary?.summary ?? "The run finished.")] : []),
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
    ? { action: "ANSWER", reason: runSummary.summary, confidence: "high", createdAt: ctx.updatedAt }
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
// Plan, tasks, tool calls
// ---------------------------------------------------------------------------------------------------------------------

type TaskPhase = "done" | "active" | "blocked" | "failed" | "pending";

function taskPhase(task: PlanTaskItem): TaskPhase {
  if (task.verification_status === "verified_passed" || task.verification_status === "already_verified") return "done";
  if (task.verification_status === "verified_failed") return "failed";
  switch (task.status.toLowerCase()) {
    case "done": case "completed": case "complete": case "verified": return "done";
    case "in_progress": case "running": case "active": return "active";
    case "blocked": return "blocked";
    case "failed": case "error": return "failed";
    default: return "pending";
  }
}

function projectPlan(ctx: Context): AgentPlan | undefined {
  const { plan } = ctx.input;
  if (!plan) return undefined;
  return {
    summary: plan.goal ?? "",
    steps: ctx.tasks.map((task) => {
      const phase = taskPhase(task);
      return {
        id: task.task_id, title: task.title, detail: task.description,
        status: phase === "done" ? "completed" : phase === "active" ? "in_progress" : "pending",
      };
    }),
    acceptanceCriteria: unique(ctx.tasks.flatMap((task) => task.acceptance_criteria)),
    risks: [],
  };
}

function projectTasks(ctx: Context): Task[] {
  return ctx.tasks.map((task) => {
    const phase = taskPhase(task);
    return {
      id: task.task_id, sessionId: ctx.sessionId, title: task.title,
      status: phase === "done" ? "done" : phase === "active" ? "in_progress" : phase === "pending" ? "todo" : "blocked",
      createdAt: ctx.createdAt,
    };
  });
}

function projectToolCalls(ctx: Context): ToolCall[] {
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

// ---------------------------------------------------------------------------------------------------------------------
// File changes, approvals and verification
// ---------------------------------------------------------------------------------------------------------------------

function changeTypeOf(kind: string): PatchChangeStats["changeType"] {
  const value = kind.toLowerCase();
  if (/^(add|creat|new)/.test(value)) return "create";
  if (/^(delet|remov)/.test(value)) return "delete";
  return "modify";
}

function patchStats(diff: FileDiffRecord): PatchChangeStats {
  const changeType = changeTypeOf(diff.change_type);
  if (diff.unified_diff === null) return { path: diff.path, changeType };
  let added = 0;
  let removed = 0;
  for (const line of diff.unified_diff.split("\n")) {
    if (line.startsWith("+") && !line.startsWith("+++")) added += 1;
    else if (line.startsWith("-") && !line.startsWith("---")) removed += 1;
  }
  return { path: diff.path, added, removed, changeType };
}

function aggregateDiffStatus(diffs: readonly FileDiffRecord[]): PatchProposalStatus {
  if (diffs.some((diff) => diff.state === "conflict")) return "apply_failed";
  const applied = diffs.filter((diff) => diff.state === "written" || diff.state === "verified" || diff.state === "user_modified");
  if (applied.length === diffs.length) return "applied";
  return applied.length ? "apply_started" : "proposed";
}

const FILE_APPROVALS: Record<string, { changeType: PatchChangeStats["changeType"]; risk: PatchProposal["riskLevel"]; label: string }> = {
  delete: { changeType: "delete", risk: "high", label: "Delete" },
  overwrite: { changeType: "modify", risk: "medium", label: "Overwrite" },
  scope_expansion: { changeType: "create", risk: "medium", label: "Extend scope to" },
};

function projectPatchProposals(ctx: Context): PatchProposal[] {
  const { diffs } = ctx;
  const proposals: PatchProposal[] = [];
  if (diffs.length) {
    const stats = diffs.map(patchStats);
    const status = aggregateDiffStatus(diffs);
    const risk: PatchProposal["riskLevel"] = stats.some((stat) => stat.changeType === "delete") ? "high"
      : stats.some((stat) => stat.changeType === "modify") ? "medium" : "low";
    proposals.push({
      id: `patch:${ctx.runKey}`,
      sessionId: ctx.sessionId,
      title: `Changes to ${plural(diffs.length, "file")}`,
      summary: diffs.map((diff) => `${diff.path} (${diff.state.replace(/_/g, " ")})`).join(", "),
      riskLevel: risk,
      filesChanged: diffs.map((diff, index) => ({
        path: diff.path, changeType: stats[index].changeType, explanation: `${diff.change_type} · ${diff.state.replace(/_/g, " ")}`,
      })),
      unifiedDiff: diffs.map((diff) => diff.unified_diff).filter((diff): diff is string => Boolean(diff)).join("\n"),
      requiresApproval: false,
      status,
      lastStatusAt: ctx.updatedAt,
      ...(status === "applied" ? { appliedAt: ctx.updatedAt } : {}),
      createdAt: ctx.createdAt,
    });
  }
  for (const approval of ctx.pendingApprovals) {
    const kind = FILE_APPROVALS[approval.target_type];
    if (!kind) continue;
    proposals.push({
      id: approval.approval_id,
      sessionId: ctx.sessionId,
      title: approval.summary || `${kind.label} ${plural(approval.target_files.length, "file")}`,
      summary: approval.summary,
      riskLevel: kind.risk,
      filesChanged: approval.target_files.map((path) => ({ path, changeType: kind.changeType, explanation: kind.label })),
      unifiedDiff: "",
      requiresApproval: true,
      status: "proposed",
      approvalId: approval.approval_id,
      lastStatusAt: approval.created_at,
      createdAt: approval.created_at,
    });
  }
  return proposals;
}

const TRUTH_STATUS: Record<VerificationStatus, ValidationTruthStatus | undefined> = {
  not_run: "unverified", running: undefined, verified_passed: "verified_passed", already_verified: "verified_passed",
  verified_failed: "verified_failed", verification_unavailable: "unverified",
};

function projectVerification(ctx: Context): VerificationResult | undefined {
  const { overall, checks } = ctx;
  if (overall === null || (overall === "not_run" && !checks.length)) return undefined;
  const passed = checks.filter((check) => checkStatusOf(check.status) === "passed").length;
  const problems = checks.filter((check) => ["failed", "unavailable"].includes(checkStatusOf(check.status))).map((check) => check.name);
  const summary = !checks.length
    ? (overall === "already_verified" ? "The requested behavior was already verified; nothing needed to change." : `Verification is ${overall.replace(/_/g, " ")}.`)
    : `${passed} of ${plural(checks.length, "check")} passed${problems.length ? `; needs attention: ${problems.join(", ")}` : ""}.`;
  const truthStatus = TRUTH_STATUS[overall];
  return {
    id: `verification:${ctx.runKey}`,
    sessionId: ctx.sessionId,
    status: CHECK_STATUS[overall],
    ...(truthStatus ? { truthStatus } : {}),
    checks: checks.map((check) => ({
      id: check.check_id, label: check.name, name: check.name, status: checkStatusOf(check.status),
      detail: check.summary, summary: check.summary,
    })),
    summary,
    createdAt: ctx.createdAt,
    updatedAt: ctx.updatedAt,
  };
}

function projectNextAction(ctx: Context): { nextAction?: SessionNextAction; preview?: PreviewRecommendation } {
  const clarification = ctx.pendingClarification;
  if (clarification) {
    return {
      nextAction: {
        kind: "clarify_plan",
        message: clarification.question ?? clarification.prompt ?? clarification.summary ?? "More information is needed.",
        options: (clarification.options ?? []).map((option, index) => ({
          id: `${clarification.clarification_id}:${index + 1}`, label: option, prompt: option,
        })),
        allowCustom: true,
      },
    };
  }
  const approval = ctx.pendingApprovals[0];
  if (approval) return { nextAction: { kind: "confirm_plan", message: approval.summary || "Review and approve the pending change." } };
  if (ctx.previewPath) {
    const preview: PreviewRecommendation = { type: "file", target: ctx.previewPath, description: "HTML artifact ready to preview." };
    return { nextAction: { kind: "preview_ready", message: "HTML artifact ready to preview.", preview }, preview };
  }
  return {};
}

function summaryText(ctx: Context): string {
  const files = ctx.landed.map((diff) => diff.path);
  const problems = ctx.checks.filter((check) => checkStatusOf(check.status) === "failed").map((check) => check.name);
  const passed = ctx.checks.filter((check) => checkStatusOf(check.status) === "passed").length;
  const written = files.length ? ` ${plural(files.length, "file")} written (${truncate(files.join(", "), 120)}).` : "";
  switch (ctx.input.runStatus) {
    case "already_verified": return "Already verified: the requested behavior was present, so no files were changed.";
    case "verified": case "completed":
      return `Completed${written}${ctx.checks.length ? ` ${passed} of ${plural(ctx.checks.length, "check")} passed.` : ""}`.trim();
    case "cancelled": return `Run cancelled at a safe boundary.${written}`;
    case "failed_provider": return "The model provider failed during the run.";
    case "failed": return `Run failed${problems.length ? `: ${problems.join(", ")} did not pass` : ""}.${written}`;
    case "waiting_approval": return `Waiting for approval: ${ctx.pendingApprovals[0]?.summary ?? "review the pending change"}`;
    case "waiting_clarification": return `Waiting for your answer: ${ctx.pendingClarification?.question ?? "more information is needed"}`;
    case "paused": case "pausing": return "Run paused at the next safe point.";
    default: return "Run in progress.";
  }
}

function projectRunSummary(ctx: Context, proposals: readonly PatchProposal[], nextAction: SessionNextAction | undefined): RunSummary | undefined {
  if (ctx.input.runId === null && ctx.status === "created") return undefined;
  const status: RunSummary["status"] = ctx.status === "completed" ? "completed"
    : ctx.status === "failed" || ctx.status === "failed_provider" ? "failed"
      : needsUser(ctx.status) ? "blocked" : "pending";
  const gates = ctx.checks.flatMap((check): RunSummary["gates"] => {
    const result = checkStatusOf(check.status);
    if (result === "running" || result === "not_run") return [];
    return [{ name: check.name, status: result === "passed" ? "passed" : result === "failed" ? "failed" : "blocked", notes: check.summary ? [check.summary] : [] }];
  });
  return {
    status,
    summary: summaryText(ctx),
    filesChanged: ctx.diffs.filter((diff) => diff.state !== "conflict" && diff.state !== "proposed").map(patchStats),
    appliedPatchIds: proposals.filter((proposal) => proposal.status === "applied").map((proposal) => proposal.id),
    proposedPatchIds: proposals.filter((proposal) => proposal.status !== "applied").map((proposal) => proposal.id),
    commandResults: [],
    gates,
    ...(nextAction ? { nextAction: nextAction.message } : {}),
    createdAt: ctx.updatedAt,
  };
}

// ---------------------------------------------------------------------------------------------------------------------
// Agents and swarm
// ---------------------------------------------------------------------------------------------------------------------

type NodeStatus = AgentRuntimeSwarmNodeStatus;

const SWARM_KINDS: ReadonlySet<string> = new Set<AgentRuntimeSwarmNodeKind>([
  "root", "group", "coordinator", "worker", "specialist", "work_item", "gate", "aggregator", "splitter", "executor",
  "goal_keeper", "collector", "task_agent", "repair_agent",
]);
const NON_AGENT_KINDS: ReadonlySet<AgentRuntimeSwarmNodeKind> = new Set(["group", "work_item"]);

// Roles of the local 5-layer swarm, mapped onto the kinds the dock knows how to draw.
const ROLE_KINDS: Record<string, AgentRuntimeSwarmNodeKind> = {
  topology_planner: "splitter", interface_architect: "specialist", spec_checklist: "goal_keeper", leaf_builder: "executor",
  adversarial_falsifier: "gate", function_falsifier: "gate", integration_verifier: "gate", failure_arbitrator: "aggregator",
  browser_interaction_author: "specialist", root_cause_diagnostician: "specialist", diagnostic_repair: "repair_agent",
};

interface SwarmStage {
  id: string;
  label: string;
  kind: AgentRuntimeSwarmNodeKind;
  parent: string;
  depth: number;
  roles: readonly string[];
  layers: readonly string[];
}

// Mirrors the stage nodes the local swarm reports live, so a recorded run without them can be rebuilt from its check.
const SWARM_STAGES: readonly SwarmStage[] = [
  { id: "swarm:planner", label: "Layer 1 · Decomposer", kind: "specialist", parent: ORCHESTRATOR_NODE_ID, depth: 1,
    roles: ["topology_planner", "interface_architect", "spec_checklist"], layers: [] },
  { id: "swarm:worker", label: "Layer 2 · Worker", kind: "worker", parent: "swarm:planner", depth: 2,
    roles: ["leaf_builder", "diagnostic_repair"], layers: ["layer1_syntax", "layer2_linker"] },
  { id: "swarm:falsifier", label: "Layer 3 · Falsifier", kind: "specialist", parent: ORCHESTRATOR_NODE_ID, depth: 1,
    roles: ["adversarial_falsifier", "function_falsifier", "failure_arbitrator", "root_cause_diagnostician"], layers: ["layer4_falsifier"] },
  { id: "swarm:integration", label: "Layer 4.5 · Integration", kind: "gate", parent: ORCHESTRATOR_NODE_ID, depth: 1,
    roles: ["integration_verifier"], layers: ["layer4_5_integration"] },
  { id: "swarm:verifier", label: "Layer 5 · Verifier", kind: "gate", parent: ORCHESTRATOR_NODE_ID, depth: 1,
    roles: ["browser_interaction_author"], layers: ["layer3_sandbox", "layer5_browser"] },
];

function numberRecord(value: unknown): Record<string, number> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value).filter((entry): entry is [string, number] => Number.isFinite(entry[1])));
}

function checkDetails(check: VerificationCheckRecord | undefined): { roleCalls: Record<string, number>; layerCatches: Record<string, number> } {
  const details = check?.details;
  const record = details !== null && typeof details === "object" && !Array.isArray(details) ? details : {};
  return { roleCalls: numberRecord(record.role_calls), layerCatches: numberRecord(record.layer_catches) };
}

const sum = (values: ReadonlyArray<number | undefined>) => values.reduce<number>((total, value) => total + (value ?? 0), 0);

function agentNodeStatus(agent: AgentActivity, ctx: Context): NodeStatus {
  switch (agent.state) {
    case "active": return "running";
    case "waiting": return needsUser(ctx.status) ? "blocked" : "queued";
    case "completed": return "completed";
    default: return "failed";
  }
}

function runNodeStatus(ctx: Context): NodeStatus {
  switch (ctx.status) {
    case "running": return "running";
    case "pausing": case "paused": return "queued";
    case "needs_approval": case "blocked": return "blocked";
    case "completed": return "completed";
    case "failed": case "failed_provider": return "failed";
    default: return "idle";
  }
}

function nodeKindOf(agent: AgentActivity): { kind: AgentRuntimeSwarmNodeKind; nodeKind?: string } {
  const raw = agent.kind ?? agent.role;
  if (raw && SWARM_KINDS.has(raw)) return { kind: raw as AgentRuntimeSwarmNodeKind };
  const mapped = raw ? ROLE_KINDS[raw] : undefined;
  if (mapped) return { kind: mapped, nodeKind: raw };
  const fallback = agent.agent_id.startsWith("worker") ? "worker" : "specialist";
  return raw ? { kind: fallback, nodeKind: raw } : { kind: fallback };
}

const humanize = (value: string) => value.replace(/[_:]+/g, " ").trim();

function makeNode(
  node: Pick<AgentRuntimeSwarmNode, "id" | "kind" | "name" | "role" | "status" | "objective" | "updatedAt"> & Partial<AgentRuntimeSwarmNode>,
): AgentRuntimeSwarmNode {
  return {
    ownedPaths: [], targetFiles: [], changedFiles: [], artifactRefs: [], workItemRefs: [], evidenceRefs: [], riskRefs: [], ...node,
  };
}

/** Rebuilds the agent tree: the orchestrator at the root, reported agents below it, and 5-layer stages the run recorded. */
function projectSwarm(ctx: Context, runSummary: RunSummary | undefined): AgentRuntimeSwarmState | undefined {
  const { agents, toolRecords, rationaleSteps } = ctx.input;
  if (!agents.length && !ctx.tasks.length && !ctx.swarmCheck) return undefined;
  const toolsByAgent = new Map<string, ToolRecord[]>();
  for (const tool of toolRecords) {
    if (tool.agent_id) toolsByAgent.set(tool.agent_id, [...(toolsByAgent.get(tool.agent_id) ?? []), tool]);
  }
  const currentAction = (agentId: string) => {
    const running = toolsByAgent.get(agentId)?.filter((tool) => tool.status === "running").at(-1);
    return running ? `Running ${toolLabel(running)}` : undefined;
  };
  const metricsFor = (agentId: string): AgentRuntimeSwarmNode["metrics"] | undefined => {
    const tools = toolsByAgent.get(agentId);
    if (!tools?.length) return undefined;
    return { completedWorkItemCount: tools.filter((tool) => tool.status === "completed").length, failureCount: tools.filter((tool) => tool.status === "failed").length };
  };

  const rootAgent = agents.find((agent) => agent.agent_id === ORCHESTRATOR_NODE_ID);
  const goal = ctx.input.plan?.goal || firstLine(ctx.userPrompt) || "Coordinate the run.";
  const lastRationale = rationaleSteps.at(-1)?.summary ?? ctx.input.stepRationale ?? undefined;
  const rootAction = rootAgent?.current_action || currentAction(ORCHESTRATOR_NODE_ID) || (ctx.status === "running" ? lastRationale : undefined);
  const rootSummary = rootAgent?.summary || runSummary?.summary;
  const root = makeNode({
    id: ORCHESTRATOR_NODE_ID,
    kind: "coordinator",
    name: "Orchestrator",
    role: "Planner",
    status: rootAgent ? agentNodeStatus(rootAgent, ctx) : runNodeStatus(ctx),
    objective: goal,
    depth: 0,
    ...(rootAction ? { currentAction: rootAction } : {}),
    ...(rootSummary ? { summary: rootSummary } : {}),
    ...(ctx.userPrompt ? { taskPrompt: ctx.userPrompt, originalGoal: ctx.userPrompt } : {}),
    targetFiles: unique(ctx.tasks.flatMap((task) => task.target_files)),
    changedFiles: ctx.landed.map((diff) => diff.path),
    workItemRefs: ctx.tasks.map((task) => task.task_id),
    ...(ctx.tasks.length ? { metrics: {
      completedWorkItemCount: ctx.tasks.filter((task) => taskPhase(task) === "done").length,
      failureCount: ctx.tasks.filter((task) => taskPhase(task) === "failed").length,
    } } : {}),
    updatedAt: rootAgent?.updated_at ?? ctx.updatedAt,
  });

  const reported = agents.filter((agent) => agent.agent_id !== ORCHESTRATOR_NODE_ID);
  const ids = new Set([ORCHESTRATOR_NODE_ID, ...reported.map((agent) => agent.agent_id)]);
  const parents = new Map(reported.map((agent) => [
    agent.agent_id,
    agent.parent_id && agent.parent_id !== agent.agent_id && ids.has(agent.parent_id) ? agent.parent_id : ORCHESTRATOR_NODE_ID,
  ]));
  // A malformed report must not produce a cycle the dock could never reach from the root.
  for (const agent of reported) {
    const seen = new Set([agent.agent_id]);
    for (let cursor = parents.get(agent.agent_id); cursor && cursor !== ORCHESTRATOR_NODE_ID; cursor = parents.get(cursor)) {
      if (seen.has(cursor)) { parents.set(agent.agent_id, ORCHESTRATOR_NODE_ID); break; }
      seen.add(cursor);
    }
  }
  const depths = new Map<string, number>([[ORCHESTRATOR_NODE_ID, 0]]);
  const depthOf = (id: string): number => {
    const known = depths.get(id);
    if (known !== undefined) return known;
    const agent = reported.find((entry) => entry.agent_id === id);
    const depth = agent?.depth ?? depthOf(parents.get(id) ?? ORCHESTRATOR_NODE_ID) + 1;
    depths.set(id, depth);
    return depth;
  };
  const nodes: AgentRuntimeSwarmNode[] = [root, ...reported.map((agent) => {
    const { kind, nodeKind } = nodeKindOf(agent);
    const action = agent.current_action ?? currentAction(agent.agent_id);
    const metrics = metricsFor(agent.agent_id);
    return makeNode({
      id: agent.agent_id,
      parentId: parents.get(agent.agent_id) ?? ORCHESTRATOR_NODE_ID,
      kind,
      ...(nodeKind ? { nodeKind } : {}),
      name: agent.name ?? agent.label ?? agent.agent_id,
      role: agent.role ?? "agent",
      status: agentNodeStatus(agent, ctx),
      objective: agent.summary ?? agent.current_action ?? agent.detail ?? agent.label ?? agent.agent_id,
      ...(action ? { currentAction: action } : {}),
      ...(agent.summary ? { summary: agent.summary } : {}),
      depth: depthOf(agent.agent_id),
      targetFiles: agent.target_files ?? [],
      evidenceRefs: (toolsByAgent.get(agent.agent_id) ?? []).map((tool) => tool.tool_call_id),
      ...(metrics ? { metrics } : {}),
      updatedAt: agent.updated_at ?? ctx.updatedAt,
    });
  })];
  if (ctx.swarmCheck) addSwarmStages(ctx, nodes);

  const statusCounts: Record<NodeStatus, number> = { idle: 0, queued: 0, running: 0, completed: 0, blocked: 0, failed: 0 };
  for (const node of nodes) statusCounts[node.status] += 1;
  const agentNodes = nodes.filter((node) => !NON_AGENT_KINDS.has(node.kind));
  const count = (...statuses: NodeStatus[]) => agentNodes.filter((node) => statuses.includes(node.status)).length;
  const { roleCalls, layerCatches } = checkDetails(ctx.swarmCheck);
  const viewed = unique(toolRecords.filter((tool) => isViewKind(toolKindOf(tool.tool)) && tool.path).map((tool) => tool.path as string));
  return {
    schemaVersion: 1,
    rootId: ORCHESTRATOR_NODE_ID,
    sessionId: ctx.sessionId,
    generatedAt: ctx.updatedAt,
    ...(ctx.input.runId ? { swarmRunId: ctx.input.runId } : {}),
    source: ctx.swarmCheck ? (reported.length ? "mixed" : "provider_backed_swarm") : "orchestration",
    maxSupportedLogicalAgents: Math.max(SWARM_CAPACITY, agentNodes.length),
    effectiveTotalLogicalAgents: agentNodes.length,
    activeAgentCount: count("running"),
    statusCounts,
    activityProjection: projectActivity(ctx, nodes, {
      thoughts: rationaleSteps.length + sum(Object.values(roleCalls)),
      filesViewed: viewed.length,
      commandsRun: toolRecords.filter((tool) => toolKindOf(tool.tool) === "run_command").length,
      agentsActive: count("running"),
      agentsDone: count("completed"),
      agentsFailed: count("failed", "blocked"),
    }),
    ...(ctx.swarmCheck ? { metrics: { ...Object.fromEntries(Object.entries(roleCalls).map(([role, calls]) => [`role:${role}`, calls])),
      ...Object.fromEntries(Object.entries(layerCatches).map(([layer, catches]) => [`catch:${layer}`, catches])) } } : {}),
    nodes,
    messages: [],
  };
}

/** Adds the 5-layer stage nodes the check proves ran but no agent report described, and enriches the ones that exist. */
function addSwarmStages(ctx: Context, nodes: AgentRuntimeSwarmNode[]): void {
  const { roleCalls, layerCatches } = checkDetails(ctx.swarmCheck);
  const modules = ctx.swarmCheck?.artifacts ?? [];
  const byId = new Map(nodes.map((node) => [node.id, node]));
  for (const stage of SWARM_STAGES) {
    const calls = sum(stage.roles.map((role) => roleCalls[role]));
    const catches = sum(stage.layers.map((layer) => layerCatches[layer]));
    if (!calls && !catches) continue;
    const metrics = { completedWorkItemCount: calls, failureCount: catches };
    const existing = nodes.filter((node) => node.id === stage.id || node.id.startsWith(`${stage.id}:`));
    if (stage.id !== "swarm:worker") {
      const node = byId.get(stage.id);
      if (node) { node.metrics = { ...node.metrics, ...metrics }; continue; }
    } else if (existing.length) continue;
    const parentId = byId.has(stage.parent) ? stage.parent : ORCHESTRATOR_NODE_ID;
    const depth = parentId === ORCHESTRATOR_NODE_ID ? 1 : stage.depth;
    const created = stage.id === "swarm:worker" && modules.length
      ? modules.map((path) => ({ id: `swarm:worker:${path}`, targetFiles: [path] }))
      : [{ id: stage.id, targetFiles: [] as string[] }];
    for (const entry of created) {
      const node = makeNode({
        id: entry.id, parentId, kind: stage.kind, nodeKind: stage.id.replace("swarm:", ""), name: stage.label,
        role: stage.kind === "worker" ? "worker" : stage.kind, status: "completed",
        objective: `${stage.label}: ${stage.roles.filter((role) => roleCalls[role]).map(humanize).join(", ") || "layer checks"}.`,
        summary: calls ? `${plural(calls, "role call")}${catches ? `, ${plural(catches, "defect")} caught` : ""}.` : `${plural(catches, "defect")} caught.`,
        depth, targetFiles: entry.targetFiles, ...(created.length === 1 ? { metrics } : {}), updatedAt: ctx.updatedAt,
      });
      nodes.push(node);
      byId.set(node.id, node);
    }
  }
}

function projectActivity(
  ctx: Context, nodes: readonly AgentRuntimeSwarmNode[], counters: AgentRuntimeActivityProjection["counters"],
): AgentRuntimeActivityProjection {
  type Row = AgentRuntimeActivityProjection["durableRows"][number];
  const rowStatus = (status: NodeStatus): Row["status"] => status === "idle" ? "queued" : status;
  const rows: Row[] = [];
  for (const node of nodes) {
    if (node.id === ORCHESTRATOR_NODE_ID || (!node.summary && node.status !== "failed")) continue;
    const kind: Row["kind"] = node.kind === "splitter" || node.id === "swarm:planner" ? "split" : node.kind === "gate" ? "validation"
      : node.targetFiles.length ? "file" : "thought";
    rows.push({ id: `agent:${node.id}`, kind, title: node.name, summary: node.summary ?? node.objective, status: rowStatus(node.status), nodeId: node.id, createdAt: node.updatedAt });
  }
  for (const diff of ctx.diffs) {
    rows.push({ id: `file:${diff.path}`, kind: "file", title: diff.path, summary: `${diff.change_type} · ${diff.state.replace(/_/g, " ")}`,
      status: diff.state === "conflict" ? "failed" : diff.state === "proposed" ? "queued" : "completed", createdAt: ctx.updatedAt });
  }
  for (const check of ctx.checks) {
    const status = checkStatusOf(check.status);
    rows.push({ id: `check:${check.check_id}`, kind: "validation", title: check.name, summary: check.summary,
      status: status === "passed" ? "completed" : status === "failed" ? "failed" : status === "running" ? "running" : "blocked", createdAt: ctx.updatedAt });
  }
  for (const checkpoint of ctx.input.checkpoints) {
    rows.push({ id: `checkpoint:${checkpoint.checkpoint_id}`, kind: "checkpoint", title: "Checkpoint", summary: checkpoint.label ?? checkpoint.checkpoint_id,
      status: "completed", createdAt: checkpoint.created_at ?? ctx.updatedAt });
  }
  for (const approval of ctx.pendingApprovals) {
    rows.push({ id: `approval:${approval.approval_id}`, kind: "blocker", title: "Approval needed", summary: approval.summary, status: "blocked", createdAt: approval.created_at });
  }
  if (ctx.status === "failed" || ctx.status === "failed_provider") {
    rows.push({ id: `error:${ctx.runKey}`, kind: "error", title: "Run failed", summary: summaryText(ctx), status: "failed", createdAt: ctx.updatedAt });
  }
  const running = ctx.input.toolRecords.filter((tool) => tool.status === "running").at(-1);
  const verifying = ctx.overall === "running";
  const phase: NonNullable<AgentRuntimeActivityProjection["ephemeralStatus"]>["phase"] | undefined = ctx.status !== "running" ? undefined
    : verifying ? "collecting"
      : running ? (isViewKind(toolKindOf(running.tool)) ? "syncing" : "executing")
        : "thinking";
  const text = verifying ? "Verifying the result" : running ? `Running ${toolLabel(running)}`
    : ctx.input.rationaleSteps.at(-1)?.summary ?? ctx.input.stepRationale ?? "Working on the request";
  return {
    durableRows: rows.sort((left, right) => Date.parse(left.createdAt) - Date.parse(right.createdAt) || 0),
    ephemeralStatus: phase ? {
      text: truncate(text, 160), phase,
      ...(running?.agent_id && nodes.some((node) => node.id === running.agent_id) ? { nodeId: running.agent_id } : {}),
      updatedAt: ctx.updatedAt,
    } : null,
    counters,
  };
}

function agentRunStatus(status: NodeStatus): AgentRunStatus {
  return status === "queued" ? "idle" : status;
}

function progressStatus(status: NodeStatus): RuntimeProgressStatus {
  return status === "idle" ? "queued" : status;
}

function projectAgents(ctx: Context, swarm: AgentRuntimeSwarmState | undefined, stage: AgentLifecycleStage): {
  agentRuns: AgentRun[]; statuses: AgentWorkStatus[];
} {
  if (!swarm) return { agentRuns: [], statuses: [] };
  const used = new Set<string>();
  const agentRuns: AgentRun[] = [];
  const statuses: AgentWorkStatus[] = [];
  for (const node of swarm.nodes) {
    if (node.id === ORCHESTRATOR_NODE_ID || NON_AGENT_KINDS.has(node.kind)) continue;
    const name = used.has(node.name) ? `${node.name} (${node.id})` : node.name;
    used.add(name);
    const tools = ctx.input.toolRecords.filter((tool) => tool.agent_id === node.id);
    agentRuns.push({
      id: node.id,
      sessionId: ctx.sessionId,
      agentName: name,
      displayName: name,
      role: node.role,
      roleTitle: node.role,
      lifecycleStage: stage,
      objective: node.objective,
      ownedPaths: node.ownedPaths,
      ...(node.currentAction ? { currentAction: node.currentAction } : {}),
      recentActions: tools.slice(-5).map(toolLabel),
      changedFiles: node.changedFiles,
      status: agentRunStatus(node.status),
      ...(tools.at(-1) ? { lastEvent: toolSummary(tools.at(-1) as ToolRecord) } : {}),
      startedAt: earliest([...tools.map((tool) => tool.started_at), node.updatedAt]) ?? ctx.createdAt,
      ...(node.status === "completed" || node.status === "failed" ? { completedAt: node.updatedAt } : {}),
    });
    statuses.push({
      agentName: name,
      role: node.role,
      taskTitle: node.currentAction ?? node.name,
      objective: node.objective,
      status: progressStatus(node.status),
      targetFiles: node.targetFiles,
      ...(node.summary ? { summary: node.summary } : {}),
      updatedAt: node.updatedAt,
    });
  }
  return { agentRuns, statuses };
}

function projectOrchestration(ctx: Context, agentRuns: AgentRun[]): OrchestrationState | undefined {
  if (!agentRuns.length && !ctx.tasks.length && !ctx.approvals.length) return undefined;
  const owners = agentRuns.filter((agent) => ["worker", "executor"].includes(agent.role));
  const owner = owners.length === 1 ? owners[0] : undefined;
  const workOrders: WorkOrder[] = ctx.tasks.map((task) => ({
    id: task.task_id,
    sessionId: ctx.sessionId,
    agentName: owner?.agentName ?? "Worker",
    dynamicRole: owner?.role ?? "Worker",
    objective: task.description || task.title,
    acceptanceCriteria: [...task.acceptance_criteria],
    requiredArtifacts: [...task.target_files],
    allowedTools: [],
    dependsOn: [...task.depends_on],
  }));
  const taskGraph: TaskGraph | undefined = ctx.tasks.length ? {
    sessionId: ctx.sessionId,
    nodes: ctx.tasks.map((task): TaskNode => {
      const phase = taskPhase(task);
      return {
        id: task.task_id, title: task.title, description: task.description, assignedAgent: owner?.agentName ?? "Worker",
        status: phase === "done" ? "completed" : phase === "active" ? "running" : phase === "pending" ? "pending" : phase,
        dependsOn: [...task.depends_on], fileLocks: [...task.target_files], expectedOutput: task.acceptance_criteria.join("; "),
        riskLevel: "low",
      };
    }),
    edges: ctx.tasks.flatMap((task) => task.depends_on.map((from) => ({ from, to: task.task_id }))),
  } : undefined;
  const decided = ctx.approvals.filter((approval) => approval.status === "approved" || approval.status === "rejected");
  return {
    ...(taskGraph ? { taskGraph } : {}),
    agentRuns,
    workerOutputs: [],
    securityReviews: [],
    reviewerSummaries: [],
    orchestrationEvents: [],
    approvalDecisions: decided.map((approval): ApprovalRecord => ({
      id: approval.approval_id,
      sessionId: ctx.sessionId,
      targetType: approval.target_type === "plan" ? "technical_plan" : approval.target_type === "install" ? "command" : "patch",
      targetId: approval.approval_id,
      decision: approval.status === "approved" ? "approved" : "rejected",
      createdAt: approval.decided_at ?? approval.created_at,
    })),
    safetySettings: accessProfileDefaults(ctx.accessProfile),
    lockedFiles: {},
    selectedWorkerAgents: owners.map((agent) => agent.agentName),
    mandatoryGateAgents: [],
    workOrders,
    qualityGateResults: [],
    retryCount: 0,
  };
}

// ---------------------------------------------------------------------------------------------------------------------
// Progress, phases and task state
// ---------------------------------------------------------------------------------------------------------------------

function projectProgress(ctx: Context): RuntimeProgressEvent[] {
  const events: RuntimeProgressEvent[] = [];
  const event = (id: string, stage: RuntimeProgressEvent["stage"], taskTitle: string, summary: string,
    status: RuntimeProgressStatus, createdAt: string, extra: Partial<RuntimeProgressEvent> = {}) => {
    events.push({ id, sessionId: ctx.sessionId, stage, taskTitle, summary, status, targetFiles: [], createdAt, ...extra });
  };
  const failedRun = ctx.status === "failed" || ctx.status === "failed_provider";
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

function projectRunPhases(ctx: Context, runSummary: RunSummary | undefined): RunPhase[] {
  if (ctx.status === "created" && !ctx.input.runId) return [];
  const finished = ctx.status === "completed" || ctx.status === "failed" || ctx.status === "failed_provider";
  const failed = ctx.status === "failed" || ctx.status === "failed_provider";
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

function taskPhaseFor(ctx: Context): RuntimeTaskPhase {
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

function lifecycleStageFor(ctx: Context): AgentLifecycleStage {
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

function projectTaskState(ctx: Context, proposals: readonly PatchProposal[]): RuntimeTaskState {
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
    ...(ctx.status === "failed" || ctx.status === "failed_provider" ? [transition("session.failed", "Run failed.")] : []),
  ];
  const lastVerification = ctx.overall ? ({ verified_passed: "passed", already_verified: "passed", verified_failed: "failed", verification_unavailable: "unavailable", running: "running", not_run: "not_run" } as const)[ctx.overall] : undefined;
  return {
    version: 1,
    phase,
    pendingCommandIds: [],
    completedCommandIds: [],
    failedCommandIds: [],
    ...(lastVerification ? { lastVerificationStatus: lastVerification } : {}),
    ...(ctx.status === "completed" || ctx.status === "failed" || ctx.status === "failed_provider" ? { finalStatus: ctx.status } : {}),
    transitions,
  };
}

// ---------------------------------------------------------------------------------------------------------------------
// Session
// ---------------------------------------------------------------------------------------------------------------------

const RUN_MODES: Record<RoutingMode, RunMode> = {
  auto: "normal_run", chat: "inspect_only", inspect: "inspect_only", single_file: "quick_fix",
  hybrid: "normal_run", swarm: "normal_run", plan_first: "normal_run",
};

const EXECUTION_MODES: Record<RoutingMode, RuntimeExecutionMode> = {
  auto: "auto_mode", chat: "simple_mode", inspect: "simple_mode", single_file: "simple_mode",
  hybrid: "orchestrated_mode", swarm: "orchestrated_mode", plan_first: "orchestrated_mode",
};

function projectMessages(messages: readonly ChatMessage[]): RuntimeMessage[] {
  return messages.flatMap((message): RuntimeMessage[] => message.role === "user" || message.role === "assistant"
    ? [{ id: message.message_id, role: message.role, content: message.content, createdAt: message.created_at }] : []);
}

function projectArtifacts(ctx: Context): Artifact[] {
  return [
    ...ctx.diffs.map((diff): Artifact => ({
      id: `diff:${diff.path}`, sessionId: ctx.sessionId, type: "diff", title: diff.path,
      summary: `${diff.change_type} · ${diff.state.replace(/_/g, " ")}`, payload: { ...diff }, createdAt: ctx.updatedAt,
    })),
    ...ctx.checks.map((check): Artifact => ({
      id: `verification:${check.check_id}`, sessionId: ctx.sessionId, type: "verification", title: check.name,
      summary: check.summary, payload: { ...check }, createdAt: ctx.updatedAt,
    })),
  ];
}

/** Projects a session view (from the store or a snapshot) into a complete OrchCode runtime session. */
export function projectSessionViewToOrchCodeSession(input: ProjectionInput): AgentRuntimeSession {
  const ctx = buildContext(input);
  const understanding = projectUnderstanding(ctx);
  const proposals = projectPatchProposals(ctx);
  const { nextAction, preview } = projectNextAction(ctx);
  const runSummary = projectRunSummary(ctx, proposals, nextAction);
  const swarm = projectSwarm(ctx, runSummary);
  const lifecycleStage = lifecycleStageFor(ctx);
  const { agentRuns, statuses } = projectAgents(ctx, swarm, lifecycleStage);
  const orchestration = projectOrchestration(ctx, agentRuns);
  const pipeline = projectDecisionPipeline(ctx, understanding, runSummary);
  const verification = projectVerification(ctx);
  const plan = projectPlan(ctx);
  const summaries = unique([...input.rationaleSteps.map((step) => step.summary), ...(input.stepRationale ? [input.stepRationale] : [])])
    .slice(-MAX_REASONING_SUMMARIES);
  const commandRequests: CommandRequest[] = [];
  const phases = projectRunPhases(ctx, runSummary);
  const trust = trustProfileFromAccessProfile(ctx.accessProfile);
  return {
    id: ctx.sessionId,
    workspacePath: input.workspace?.path ?? "",
    mode: "real_provider",
    responseLanguage: ctx.arabic ? "ar" : "en",
    trustProfile: trust,
    activeProviderSource: "runtime_default",
    ...(pipeline ? { latestDecisionPipeline: pipeline } : {}),
    executionMode: EXECUTION_MODES[input.routingMode],
    accessProfile: ctx.accessProfile,
    declaredAccess: declaredAccessPolicyForProfile(ctx.accessProfile),
    runMode: RUN_MODES[input.routingMode],
    runPhases: phases,
    decisionLedger: [],
    thinkFirst: input.routingMode === "plan_first",
    userPrompt: ctx.userPrompt,
    agentName: AGENT_NAME,
    status: ctx.status,
    lifecycleStage,
    taskState: projectTaskState(ctx, proposals),
    messages: projectMessages(input.messages),
    ...(plan ? { plan } : {}),
    tasks: projectTasks(ctx),
    toolCalls: projectToolCalls(ctx),
    toolIntents: [],
    artifacts: projectArtifacts(ctx),
    patchProposals: proposals,
    commandRequests,
    commandExecutions: [],
    backgroundJobs: [],
    reasoningSummaries: summaries,
    progressEvents: projectProgress(ctx),
    agentWorkStatuses: statuses,
    ...(swarm ? { swarmState: swarm } : {}),
    ...(runSummary ? { runSummary } : {}),
    ...(verification ? { verificationResult: verification } : {}),
    ...(nextAction ? { nextAction } : {}),
    ...(preview ? { previewRecommendation: preview } : {}),
    ...(orchestration ? { orchestration } : {}),
    createdAt: ctx.createdAt,
    updatedAt: ctx.updatedAt,
  };
}
