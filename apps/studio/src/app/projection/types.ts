import type { AccessProfile, AgentRuntimeSession, RuntimeSessionStatus } from "@hivo/protocol";
import type { AgentActivity, ClarificationRecord } from "../../api/client";
import type { RationaleStep, StudioState, ToolRecord } from "../../store/studioStore";
import type {
  ApprovalPolicy, ApprovalRequestRecord, ChatMessage, FileDiffRecord, PlanSnapshot, PlanTaskItem, RoutingMode, RunStatus,
  VerificationCheckRecord, VerificationStatus,
} from "../../protocol/types";

/** Id of the root node of the projected swarm graph. */
export const ORCHESTRATOR_NODE_ID = "orchestrator";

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

/** Everything the projection stages derive once from the input and then share. */
export interface ProjectionContext {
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
