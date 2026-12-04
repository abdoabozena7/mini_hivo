import type { AccessProfile, AgentRuntimeSession, RuntimeMessage, RuntimeSessionStatus } from "@hivo/protocol";
import type { AgentActivity, ClarificationRecord, WorkspaceCommandResult } from "../../api/client";
import type { RationaleStep, StudioState, ToolRecord } from "../../store/studioStore";
import type {
  ApprovalPolicy, ApprovalRequestRecord, ChatMessage, FileDiffRecord, JsonObject, PlanSnapshot, PlanTaskItem, RoutingMode,
  RunStatus, VerificationCheckRecord, VerificationStatus,
} from "../../protocol/types";

/** Id of the root node of the projected swarm graph. */
export const ORCHESTRATOR_NODE_ID = "orchestrator";

export type ProjectionState = Pick<StudioState, "activeSessionId"> & Partial<Pick<StudioState,
  | "workspace" | "session" | "messages" | "streamingDraft" | "draftMessage" | "plan" | "diffs" | "runModifiedFiles" | "approvals"
  | "clarifications" | "checkpoints" | "verifications" | "verificationStatus" | "agents" | "toolRecords"
  | "rationaleSteps" | "stepRationale" | "runStatus" | "runId" | "routingMode" | "approvalPolicy" | "terminalResult" | "terminalSessionId">>;

/** The state a projection depends on; two equal inputs always project to equal sessions. */
export interface ProjectionInput {
  sessionId: string;
  workspace: Pick<NonNullable<StudioState["workspace"]>, "path" | "name"> | null;
  session: Pick<NonNullable<StudioState["session"]>, "title" | "created_at" | "updated_at"> | null;
  messages: readonly ChatMessage[];
  plan: PlanSnapshot | null;
  diffs: readonly FileDiffRecord[];
  runModifiedFiles: readonly string[] | null;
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
  /** The last command run from the terminal of this workspace, which the store clears when the workspace changes. */
  terminalResult: WorkspaceCommandResult | null;
}

export interface StreamingDraft {
  streamingMessageId: string | null;
  streamingText: string;
}

/** A projected message that carries the token usage the provider reported for it, which the OrchCode message type lacks. */
export type ProjectedMessage = RuntimeMessage & { tokenUsage?: JsonObject };

/** The OrchCode session plus what only Mini Hivo reports: the token usage the provider counted over the whole run. */
export type ProjectedSession = Omit<AgentRuntimeSession, "messages"> & {
  messages: ProjectedMessage[];
  tokenUsage?: JsonObject;
};

/** The session plus the in-flight assistant draft, which is kept out of the canonical `messages`. */
export type ProjectedOrchCodeSession = ProjectedSession & StreamingDraft;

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
  /** Subset of `landed` produced by the current run (never credits a read-only follow-up with prior session diffs). */
  runLanded: readonly FileDiffRecord[];
  previewPath: string | undefined;
  swarmCheck: VerificationCheckRecord | undefined;
  /** The reported agents of this run other than the orchestrator, which every run reports as a placeholder. */
  workers: readonly AgentActivity[];
  /** Whether the assistant's reply to the latest user message is already in the thread. */
  answered: boolean;
  runKey: string;
}
