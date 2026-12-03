export const PROTOCOL_VERSION = "1.0.0" as const;
export type ProtocolVersion = typeof PROTOCOL_VERSION;

// The parity test reads these arrays as JSON literals.
export const RUN_STATUSES = [
  "idle", "running", "pausing", "paused", "waiting_clarification", "waiting_approval",
  "completed", "verified", "already_verified", "cancelled", "failed", "failed_provider"
] as const;
export type RunStatus = (typeof RUN_STATUSES)[number];

export const ROUTING_MODES = ["auto", "chat", "inspect", "single_file", "hybrid", "swarm", "plan_first"] as const;
export type RoutingMode = (typeof ROUTING_MODES)[number];

export const APPROVAL_POLICIES = ["auto_safe", "plan_approval", "autopilot"] as const;
export type ApprovalPolicy = (typeof APPROVAL_POLICIES)[number];

export const DIFF_FILE_STATES = ["proposed", "written", "verified", "user_modified", "conflict"] as const;
export type DiffFileState = (typeof DIFF_FILE_STATES)[number];

export const VERIFICATION_STATUSES = [
  "not_run", "running", "verified_passed", "already_verified", "verified_failed", "verification_unavailable"
] as const;
export type VerificationStatus = (typeof VERIFICATION_STATUSES)[number];

export const AGENT_ACTIVITY_STATES = ["active", "waiting", "completed", "failed", "cancelled"] as const;
export type AgentActivityState = (typeof AGENT_ACTIVITY_STATES)[number];

export const APPROVAL_TARGET_TYPES = ["plan", "install", "delete", "scope_expansion", "overwrite"] as const;
export type ApprovalTargetType = (typeof APPROVAL_TARGET_TYPES)[number];

export const EVENT_TYPES = [
  "session.snapshot", "message.created", "message.delta", "message.completed", "step.rationale",
  "plan.updated", "agent.status", "tool.started", "tool.completed", "approval.requested",
  "approval.resolved", "clarification.requested", "clarification.resolved", "file.diff.updated",
  "checkpoint.created", "checkpoint.restored", "verification.updated", "memory.updated",
  "run.status"
] as const;
export type EventType = (typeof EVENT_TYPES)[number];

export type MessageRole = "user" | "assistant" | "system" | "tool";
export type JsonValue = null | boolean | number | string | JsonValue[] | JsonObject;
export type JsonObject = { [key: string]: JsonValue };

export interface SlashCommandSpec {
  command: string;
  label_en: string;
  label_ar: string;
  category: string;
  requires_active_workspace: boolean;
  requires_active_run: boolean;
  requires_checkpoint: boolean;
  description: string;
}

export const SLASH_COMMANDS = [
  {
    "command": "/plan",
    "label_en": "Plan",
    "label_ar": "الخطة",
    "category": "planning",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Open the current plan."
  },
  {
    "command": "/todo",
    "label_en": "Tasks",
    "label_ar": "المهام",
    "category": "planning",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Show the plan tasks and their verification status."
  },
  {
    "command": "/diff",
    "label_en": "Changes",
    "label_ar": "التغييرات",
    "category": "workspace",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Review file changes and conflicts."
  },
  {
    "command": "/live",
    "label_en": "Live activity",
    "label_ar": "النشاط المباشر",
    "category": "run",
    "requires_active_workspace": true,
    "requires_active_run": true,
    "requires_checkpoint": false,
    "description": "Show activity for the active run."
  },
  {
    "command": "/trace",
    "label_en": "Run trace",
    "label_ar": "تتبّع التشغيل",
    "category": "run",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Inspect recorded decisions and tool activity."
  },
  {
    "command": "/pause",
    "label_en": "Pause",
    "label_ar": "إيقاف مؤقت",
    "category": "run",
    "requires_active_workspace": true,
    "requires_active_run": true,
    "requires_checkpoint": false,
    "description": "Request a pause at the next safe point."
  },
  {
    "command": "/resume",
    "label_en": "Resume",
    "label_ar": "استئناف",
    "category": "run",
    "requires_active_workspace": true,
    "requires_active_run": true,
    "requires_checkpoint": false,
    "description": "Resume a paused run after revalidation."
  },
  {
    "command": "/cancel",
    "label_en": "Cancel run",
    "label_ar": "إلغاء التشغيل",
    "category": "run",
    "requires_active_workspace": true,
    "requires_active_run": true,
    "requires_checkpoint": false,
    "description": "Request cancellation of the active run."
  },
  {
    "command": "/rollback",
    "label_en": "Restore checkpoint",
    "label_ar": "استعادة نقطة تحقق",
    "category": "workspace",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": true,
    "description": "Review a checkpoint before restoring it."
  },
  {
    "command": "/memory",
    "label_en": "Project memory",
    "label_ar": "ذاكرة المشروع",
    "category": "workspace",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Inspect verified project memory."
  },
  {
    "command": "/models",
    "label_en": "Models",
    "label_ar": "النماذج",
    "category": "settings",
    "requires_active_workspace": false,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Open model and provider settings."
  },
  {
    "command": "/doctor",
    "label_en": "Diagnostics",
    "label_ar": "التشخيص",
    "category": "settings",
    "requires_active_workspace": false,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Open local health diagnostics."
  },
  {
    "command": "/mode",
    "label_en": "Routing mode",
    "label_ar": "وضع التوجيه",
    "category": "settings",
    "requires_active_workspace": false,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Choose the routing mode for the next turn."
  },
  {
    "command": "/access",
    "label_en": "Workspace access",
    "label_ar": "صلاحيات مساحة العمل",
    "category": "settings",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Review workspace access and approval policy."
  },
  {
    "command": "/new",
    "label_en": "New chat",
    "label_ar": "محادثة جديدة",
    "category": "session",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Start a chat in the selected workspace."
  },
  {
    "command": "/clear-memory",
    "label_en": "Clear project memory",
    "label_ar": "مسح ذاكرة المشروع",
    "category": "workspace",
    "requires_active_workspace": true,
    "requires_active_run": false,
    "requires_checkpoint": false,
    "description": "Review and confirm removal of workspace memory."
  }
] as const satisfies readonly SlashCommandSpec[];

export interface SlashCommandState {
  hasActiveWorkspace: boolean;
  hasActiveRun: boolean;
  hasCheckpoint: boolean;
}

export type SlashCommandAvailability =
  | { enabled: true }
  | { enabled: false; disabledReason: string };

/** UI availability only; sending a command still requires server-side authorization. */
export function evaluateSlashCommandAvailability(
  cmd: SlashCommandSpec,
  state: SlashCommandState,
): SlashCommandAvailability {
  if (cmd.requires_active_workspace && !state.hasActiveWorkspace) {
    return { enabled: false, disabledReason: "Select a workspace first." };
  }
  if (cmd.requires_active_run && !state.hasActiveRun) {
    return { enabled: false, disabledReason: "No active run." };
  }
  if (cmd.requires_checkpoint && !state.hasCheckpoint) {
    return { enabled: false, disabledReason: "No checkpoint is available." };
  }
  return { enabled: true };
}

export interface HandshakeInfo {
  protocol_version: ProtocolVersion;
  port: number;
  pid: number;
  started_at: string;
  auth_token: string;
}

export interface WorkspaceRecord {
  workspace_id: string;
  name: string;
  path: string;
  created_at: string;
  last_opened_at: string | null;
  available: boolean;
}

export interface ChatMessage {
  message_id: string;
  workspace_id: string;
  session_id: string;
  run_id: string | null;
  role: MessageRole;
  content: string;
  client_message_id: string | null;
  token_usage: JsonObject | null;
  created_at: string;
}

export interface PlanTaskItem {
  task_id: string;
  title: string;
  description: string;
  target_files: string[];
  depends_on: string[];
  acceptance_criteria: string[];
  status: string;
  verification_status: VerificationStatus;
  verification_detail: string | null;
}

export interface PlanSnapshot {
  plan_id: string;
  goal: string;
  tasks: PlanTaskItem[];
  plan_hash: string;
  workspace_state_hash: string;
  revision: number;
  approved: boolean;
}

export interface ApprovalRequestRecord {
  approval_id: string;
  workspace_id: string;
  session_id: string;
  run_id: string;
  target_type: ApprovalTargetType;
  summary: string;
  target_files: string[];
  command: string | null;
  plan_hash: string | null;
  workspace_state_hash: string | null;
  status: string;
  decided_by: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface FileDiffRecord {
  path: string;
  state: DiffFileState;
  change_type: string;
  unified_diff: string | null;
  pre_sha256: string | null;
  post_sha256: string | null;
  verified: boolean;
}

export interface VerificationCheckRecord {
  check_id: string;
  kind: string;
  name: string;
  status: VerificationStatus;
  summary: string;
  details: string | JsonObject | null;
  artifacts: string[];
}

export interface ProjectMemoryEntry {
  memory_id: string;
  workspace_id: string;
  kind: string;
  title: string;
  content: string;
  source_type: string;
  source_path: string | null;
  source_sha256: string | null;
  verified: boolean;
  stale: boolean;
  created_at: string;
  updated_at: string;
}

export interface ServerEventEnvelope {
  event_id: string;
  workspace_id: string;
  session_id: string;
  run_id: string | null;
  seq: number;
  type: EventType;
  ephemeral: boolean;
  created_at: string;
  payload: JsonObject;
}

export interface SubmitTurnRequest {
  client_message_id: string;
  message: string;
  mode: RoutingMode;
  approval_policy: ApprovalPolicy;
}
