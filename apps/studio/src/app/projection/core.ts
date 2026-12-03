import type { AccessProfile, RuntimeSessionStatus, ValidationTruthStatus, VerificationCheckStatus, VerificationResult } from "@hivo/protocol";
import type {
  ApprovalPolicy, ApprovalRequestRecord, FileDiffRecord, PlanTaskItem, RunStatus, VerificationCheckRecord, VerificationStatus,
} from "../../protocol/types";
import type { ProjectionContext, ProjectionInput } from "./types";

export const EPOCH = "1970-01-01T00:00:00.000Z";
export const SWARM_CAPACITY = 64;
export const SWARM_CHECK_ID = "local_swarm_5layer";
export const AGENT_NAME = "Hivo";
export const MAX_REASONING_SUMMARIES = 24;
export const NONE: readonly never[] = Object.freeze([]);

export const hasArabic = (value: string) => /[\u0600-\u06ff]/.test(value);
export const unique = <T>(values: readonly T[]): T[] => [...new Set(values)];
export const truncate = (value: string, limit: number) => value.length > limit ? `${value.slice(0, limit - 1)}…` : value;
export const firstLine = (value: string) => value.split(/\r?\n/, 1)[0].trim();
export const plural = (count: number, noun: string) => `${count} ${noun}${count === 1 ? "" : "s"}`;
export const sum = (values: ReadonlyArray<number | undefined>) => values.reduce<number>((total, value) => total + (value ?? 0), 0);

export function latest(values: ReadonlyArray<string | null | undefined>): string | undefined {
  let best: string | undefined;
  let bestTime = Number.NEGATIVE_INFINITY;
  for (const value of values) {
    const time = value ? Date.parse(value) : Number.NaN;
    if (Number.isFinite(time) && time > bestTime) { best = value ?? undefined; bestTime = time; }
  }
  return best;
}

export function earliest(values: ReadonlyArray<string | null | undefined>): string | undefined {
  let best: string | undefined;
  let bestTime = Number.POSITIVE_INFINITY;
  for (const value of values) {
    const time = value ? Date.parse(value) : Number.NaN;
    if (Number.isFinite(time) && time < bestTime) { best = value ?? undefined; bestTime = time; }
  }
  return best;
}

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

export const needsUser = (status: RuntimeSessionStatus) => status === "needs_approval" || status === "blocked";
export const isFailedStatus = (status: RuntimeSessionStatus): status is "failed" | "failed_provider" => status === "failed" || status === "failed_provider";
export const isFinishedStatus = (status: RuntimeSessionStatus): status is "completed" | "failed" | "failed_provider" => status === "completed" || isFailedStatus(status);

// ---------------------------------------------------------------------------------------------------------------------
// Verification status
// ---------------------------------------------------------------------------------------------------------------------

export const CHECK_STATUS: Record<VerificationStatus, VerificationCheckStatus> = {
  not_run: "not_run", running: "running", verified_passed: "passed", already_verified: "passed",
  verified_failed: "failed", verification_unavailable: "unavailable",
};
export const checkStatusOf = (status: string): VerificationCheckStatus => CHECK_STATUS[status as VerificationStatus] ?? "unavailable";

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

const TRUTH_STATUS: Record<VerificationStatus, ValidationTruthStatus | undefined> = {
  not_run: "unverified", running: undefined, verified_passed: "verified_passed", already_verified: "verified_passed",
  verified_failed: "verified_failed", verification_unavailable: "unverified",
};

export function projectVerification(ctx: ProjectionContext): VerificationResult | undefined {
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

export function summaryText(ctx: ProjectionContext): string {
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

// ---------------------------------------------------------------------------------------------------------------------
// Plan tasks
// ---------------------------------------------------------------------------------------------------------------------

export type TaskPhase = "done" | "active" | "blocked" | "failed" | "pending";

export function taskPhase(task: PlanTaskItem): TaskPhase {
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

// ---------------------------------------------------------------------------------------------------------------------
// Sparse wire records
// ---------------------------------------------------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------------------------------------------------
// Preview candidates
// ---------------------------------------------------------------------------------------------------------------------

/** The landed HTML file worth previewing; a deleted file is never a candidate, and `index.html` wins. */
function previewPathOf(landed: readonly FileDiffRecord[]): string | undefined {
  const html = landed.filter((diff) => diff.change_type !== "deleted" && /\.html?$/i.test(diff.path)).map((diff) => diff.path);
  return html.find((path) => /(^|\/)index\.html?$/i.test(path)) ?? html[0];
}

// ---------------------------------------------------------------------------------------------------------------------
// Context
// ---------------------------------------------------------------------------------------------------------------------

export function buildContext(input: ProjectionInput): ProjectionContext {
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
    previewPath: previewPathOf(landed),
    swarmCheck: checks.find((check) => check.check_id === SWARM_CHECK_ID),
    runKey: input.runId ?? input.sessionId,
  };
}
