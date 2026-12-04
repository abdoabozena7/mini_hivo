import type {
  AgentPlan, Artifact, CommandExecutionRecord, CommandRequest, PatchChangeStats, PatchProposal, PatchProposalStatus,
  PreviewRecommendation, RunMode, RunSummary, RuntimeExecutionMode, SessionNextAction, Task,
} from "@hivo/protocol";
import { declaredAccessPolicyForProfile, trustProfileFromAccessProfile } from "@hivo/protocol";
import type { ChatMessage, FileDiffRecord, RoutingMode } from "../../protocol/types";
import { isTerminalRunStatus } from "../../store/studioStore";
import {
  AGENT_NAME, MAX_REASONING_SUMMARIES, NONE, buildContext, checkStatusOf, isFailedStatus, needsUser, plural, projectVerification,
  runTokenUsage, summaryText, taskPhase, unique,
} from "./core";
import { projectAgents, projectOrchestration, projectSwarm } from "./swarmGraph";
import {
  lifecycleStageFor, projectDecisionPipeline, projectProgress, projectRunPhases, projectTaskState, projectToolCalls,
  projectUnderstanding,
} from "./timelineAndPipeline";
import type {
  ProjectedMessage, ProjectedOrchCodeSession, ProjectedSession, ProjectionContext, ProjectionInput, ProjectionState, StreamingDraft,
} from "./types";

const NO_STREAM: StreamingDraft = Object.freeze({ streamingMessageId: null, streamingText: "" });

export function selectProjectionInput(state: ProjectionState): ProjectionInput | null {
  if (!state.activeSessionId) return null;
  const terminalMatchesSession = state.terminalSessionId === undefined || state.terminalSessionId === state.activeSessionId;
  return {
    sessionId: state.activeSessionId,
    workspace: state.workspace ?? null,
    session: state.session ?? null,
    messages: state.messages ?? NONE,
    plan: state.plan ?? null,
    diffs: state.diffs ?? NONE,
    runModifiedFiles: state.runModifiedFiles ?? null,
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
    terminalResult: terminalMatchesSession ? (state.terminalResult ?? null) : null,
  };
}

/** The assistant draft disappears when the canonical message arrives or the run ends. */
export function selectStreamingDraft(
  state: Pick<ProjectionState, "activeSessionId" | "messages" | "streamingDraft" | "draftMessage" | "runStatus">,
): StreamingDraft {
  const draft = state.streamingDraft;
  if (!draft || isTerminalRunStatus(state.runStatus) || (state.draftMessage && state.draftMessage.session_id !== state.activeSessionId)) return NO_STREAM;
  if ((state.messages ?? NONE).some((message) => message.message_id === draft.messageId)) return NO_STREAM;
  return { streamingMessageId: draft.messageId, streamingText: draft.content };
}

// ---------------------------------------------------------------------------------------------------------------------
// Plan, tasks, messages and artifacts
// ---------------------------------------------------------------------------------------------------------------------

function projectPlan(ctx: ProjectionContext): AgentPlan | undefined {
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

function projectTasks(ctx: ProjectionContext): Task[] {
  return ctx.tasks.map((task) => {
    const phase = taskPhase(task);
    return {
      id: task.task_id, sessionId: ctx.sessionId, title: task.title,
      status: phase === "done" ? "done" : phase === "active" ? "in_progress" : phase === "pending" ? "todo" : "blocked",
      createdAt: ctx.createdAt,
    };
  });
}

function projectMessages(messages: readonly ChatMessage[]): ProjectedMessage[] {
  return messages.flatMap((message): ProjectedMessage[] => message.role === "user" || message.role === "assistant"
    ? [{
      id: message.message_id, role: message.role, content: message.content, createdAt: message.created_at,
      // Only what the provider reported; a message without a usage record stays without one.
      ...(message.token_usage ? { tokenUsage: message.token_usage } : {}),
    }] : []);
}

/** The command the user last ran from this workspace's terminal. The runtime stamps no time on it, so it takes the session's. */
function projectCommandExecutions(ctx: ProjectionContext): CommandExecutionRecord[] {
  const result = ctx.input.terminalResult;
  if (!result) return [];
  const blocked = result.status === "blocked";
  return [{
    id: `terminal:${ctx.sessionId}`,
    sessionId: ctx.sessionId,
    autoRun: false,
    command: result.command,
    cwd: result.cwd,
    risk: result.risk,
    status: result.status,
    ...(result.exit_code === null ? {} : { exitCode: result.exit_code }),
    stdout: result.stdout,
    stderr: result.stderr,
    ...(result.message ? { message: result.message } : {}),
    provenance: {
      source: "user", trigger: "manual", requestedBy: "user", executionAuthority: "runtime", detectionSource: "policy",
      approvalSource: blocked ? "denied" : "manual", policyDecision: blocked ? "deny" : "allow",
    },
    createdAt: ctx.updatedAt,
  }];
}

function projectArtifacts(ctx: ProjectionContext): Artifact[] {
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

// ---------------------------------------------------------------------------------------------------------------------
// File changes, next action and run summary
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

function projectPatchProposals(ctx: ProjectionContext): PatchProposal[] {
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
    const targetFiles = approval.target_files ?? [];
    proposals.push({
      id: approval.approval_id,
      sessionId: ctx.sessionId,
      title: approval.summary || `${kind.label} ${plural(targetFiles.length, "file")}`,
      summary: approval.summary,
      riskLevel: kind.risk,
      filesChanged: targetFiles.map((path) => ({ path, changeType: kind.changeType, explanation: kind.label })),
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

function projectNextAction(ctx: ProjectionContext): { nextAction?: SessionNextAction; preview?: PreviewRecommendation } {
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

function projectRunSummary(ctx: ProjectionContext, proposals: readonly PatchProposal[], nextAction: SessionNextAction | undefined): RunSummary | undefined {
  if (ctx.input.runId === null && ctx.status === "created") return undefined;
  const status: RunSummary["status"] = ctx.status === "completed" ? "completed"
    : isFailedStatus(ctx.status) ? "failed"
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

/** Projects a session view (from the store or a snapshot) into a complete OrchCode runtime session. */
export function projectSessionViewToOrchCodeSession(input: ProjectionInput): ProjectedSession {
  const ctx = buildContext(input);
  const understanding = projectUnderstanding(ctx);
  const proposals = projectPatchProposals(ctx);
  const { nextAction, preview } = projectNextAction(ctx);
  const runSummary = projectRunSummary(ctx, proposals, nextAction);
  const swarm = projectSwarm(ctx);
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
  const tokenUsage = runTokenUsage(input.messages, input.runId);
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
    commandExecutions: projectCommandExecutions(ctx),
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
    ...(tokenUsage ? { tokenUsage } : {}),
    createdAt: ctx.createdAt,
    updatedAt: ctx.updatedAt,
  };
}

let cachedInput: readonly unknown[] | null = null;
let cachedSession: ProjectedSession | null = null;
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
