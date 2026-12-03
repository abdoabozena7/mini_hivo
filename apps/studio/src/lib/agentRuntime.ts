import type {
  AccessProfile, AgentRuntimeSession, AgentScopedMessageResponse, AppEvent, CreateRuntimeSessionResponse,
  FactoryApprovalDecisionRequest, PatchApprovalResponse, PatchProposal, RecursiveBranchExecutionStartRequest,
  ReportCommandResultRequest, ReportPatchApplyResultRequest, RuntimeExecutionMode, RuntimeTurnResponse, SafetySettings,
} from "@hivo/protocol";
import { HivoApiError, requireActiveHivoClient } from "../api/client";
import type { HivoApiClient, SessionSnapshot, SessionStreamHandle, SessionSummary, StreamStatus } from "../api/client";
import { forgetWebBootstrap } from "../api/tauriBridge";
import { projectSessionViewToOrchCodeSession, runtimeStatusFromRunStatus, selectProjectionInput } from "../app/orchcodeProjection";
import { emptySessionView, viewFromEvent, viewFromSnapshot } from "../store/studioStore";
import type { SessionView } from "../store/studioStore";
import type { ApprovalPolicy, RoutingMode, ServerEventEnvelope, WorkspaceRecord } from "../protocol/types";

export type RuntimeHealth = {
  status: "ok";
  mode: "real_provider";
  startedAt: string;
};

export class RuntimeUnavailableError extends Error {
  readonly code = "runtime_unavailable";

  constructor(message = "Mini Hivo runtime disconnected. Restart Mini Hivo Studio, then retry.") {
    super(message);
    this.name = "RuntimeUnavailableError";
  }
}

export type RuntimeAuthFailureCode = "unauthorized" | "token_expired";

export class RuntimeHttpError extends Error {
  readonly status: number;
  readonly code?: RuntimeAuthFailureCode | "runtime_request_failed";

  constructor(message: string, status: number, code?: RuntimeAuthFailureCode | "runtime_request_failed") {
    super(message);
    this.name = "RuntimeHttpError";
    this.status = status;
    this.code = code;
  }
}

export type RuntimeEventConnectionStatus =
  | "connecting"
  | "connected"
  | "disconnected"
  | "reconnecting"
  | "unauthorized"
  | "token_expired";

export type RuntimeEventSubscriptionState = {
  status: RuntimeEventConnectionStatus;
  connected: boolean;
  disconnected: boolean;
  reconnecting: boolean;
  unauthorized: boolean;
  tokenExpired: boolean;
  lastEventAt?: string;
  lastError?: string;
  retryAttempt: number;
  nextRetryAt?: string;
};

export type RuntimeEventHandlers = {
  onEvent?: (event: AppEvent) => void;
  onSession?: (session: AgentRuntimeSession) => void;
  onStateChange?: (state: RuntimeEventSubscriptionState) => void;
  onReconnect?: (state: RuntimeEventSubscriptionState) => void;
  onError?: (state: RuntimeEventSubscriptionState) => void;
};

export type CreateRuntimeSessionInput = {
  workspacePath: string;
  trustProfile?: "strict_gated" | "trusted_internal";
  providerConfig?: AgentRuntimeSession["providerConfig"];
  activeProviderSource?: AgentRuntimeSession["activeProviderSource"];
  sessionToken?: string;
  sessionTokenExpiresAt?: string;
  executionMode: RuntimeExecutionMode;
  accessProfile?: AccessProfile;
  thinkFirst?: boolean;
  userPrompt: string;
  safetySettings?: Partial<SafetySettings>;
};

export type RuntimeTurnOptions = {
  mode?: RoutingMode;
  approvalPolicy?: ApprovalPolicy;
  clientMessageId?: string;
};

// Session tokens are an OrchCode concept. The Mini Hivo runtime has one process-wide token that the shared client already
// holds, so every `sessionToken` parameter below is accepted for call-site compatibility and ignored.

const NETWORK_FAILURE = /fetch|network|load failed/i;

function bodyCode(body: unknown): string | undefined {
  const code = body !== null && typeof body === "object" ? (body as Record<string, unknown>).code : undefined;
  return typeof code === "string" ? code : undefined;
}

function toRuntimeError(error: unknown): Error {
  if (error instanceof RuntimeUnavailableError || error instanceof RuntimeHttpError) return error;
  if (error instanceof HivoApiError) {
    if (error.status === 401) forgetWebBootstrap();
    const code = error.status === 401
      ? (bodyCode(error.body) === "token_expired" ? "token_expired" : "unauthorized")
      : "runtime_request_failed";
    return new RuntimeHttpError(error.message, error.status, code);
  }
  if ((error instanceof TypeError && NETWORK_FAILURE.test(error.message)) ||
      (error instanceof DOMException && error.name === "AbortError")) {
    return new RuntimeUnavailableError();
  }
  return error instanceof Error ? error : new Error(String(error));
}

/** Runs one request on the shared client, reporting transport failures and HTTP errors as runtime errors. */
export async function withRuntimeClient<T>(run: (client: HivoApiClient) => Promise<T>): Promise<T> {
  let client: HivoApiClient;
  try {
    client = await requireActiveHivoClient();
  } catch (error) {
    throw new RuntimeUnavailableError(error instanceof Error ? `Mini Hivo runtime is unavailable: ${error.message}` : undefined);
  }
  try {
    return await run(client);
  } catch (error) {
    throw toRuntimeError(error);
  }
}

function unsupported(feature: string): never {
  throw new RuntimeHttpError(`${feature} is not supported by the Mini Hivo runtime.`, 501, "runtime_request_failed");
}

const validTime = (value: string | undefined) => value && Number.isFinite(Date.parse(value)) ? value : undefined;
const firstHealthyAt = new WeakMap<HivoApiClient, string>();

export async function checkRuntimeHealth(timeoutMs = 2500): Promise<RuntimeHealth> {
  return withRuntimeClient(async (client) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      const health = await Promise.race([
        client.getHealth(),
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new RuntimeUnavailableError("Mini Hivo runtime disconnected. The health check timed out.")), timeoutMs);
        }),
      ]);
      if (health.ok === false || (health.ok !== true && health.status !== "ok")) {
        throw new RuntimeUnavailableError("Mini Hivo runtime disconnected. /api/health did not report an ok runtime.");
      }
      if (!firstHealthyAt.has(client)) firstHealthyAt.set(client, new Date().toISOString());
      return {
        status: "ok",
        mode: "real_provider",
        startedAt: validTime(health.started_at) ?? validTime(client.startedAt) ?? firstHealthyAt.get(client) as string,
      };
    } finally {
      clearTimeout(timer);
    }
  });
}

export async function assertRuntimeAvailable() {
  return checkRuntimeHealth();
}

// ---------------------------------------------------------------------------------------------------------------------
// Sessions
// ---------------------------------------------------------------------------------------------------------------------

interface SessionDefaults {
  mode: RoutingMode;
  approvalPolicy: ApprovalPolicy;
}

const sessionDefaults = new Map<string, SessionDefaults>();
const workspaces = new Map<string, WorkspaceRecord>();

const MODE_BY_EXECUTION: Record<RuntimeExecutionMode, RoutingMode> = {
  auto_mode: "auto", simple_mode: "single_file", orchestrated_mode: "hybrid", recursive_factory: "swarm",
};

const POLICY_BY_ACCESS: Record<AccessProfile, ApprovalPolicy> = {
  default_permissions: "plan_approval", custom_config: "plan_approval", auto_review: "auto_safe",
  bounded_autonomy: "autopilot", full_access: "autopilot",
};

const newId = () => globalThis.crypto.randomUUID();

export async function createRuntimeSession(input: CreateRuntimeSessionInput): Promise<CreateRuntimeSessionResponse> {
  await assertRuntimeAvailable();
  return withRuntimeClient(async (client) => {
    const workspace = await client.openWorkspace(input.workspacePath);
    workspaces.set(workspace.workspace_id, workspace);
    const title = input.userPrompt.split(/\r?\n/, 1)[0].trim().slice(0, 100);
    const session = await client.createSession(workspace.workspace_id, title || undefined);
    if (!session.session_id) throw new RuntimeHttpError("The runtime did not return a chat id.", 502, "runtime_request_failed");
    sessionDefaults.set(session.session_id, {
      mode: input.thinkFirst ? "plan_first" : MODE_BY_EXECUTION[input.executionMode] ?? "auto",
      approvalPolicy: POLICY_BY_ACCESS[input.accessProfile ?? "default_permissions"] ?? "plan_approval",
    });
    return { sessionId: session.session_id, status: "created" };
  });
}

export async function runRuntimeTurn(
  sessionId: string, message: string, _sessionToken?: string, options: RuntimeTurnOptions = {},
): Promise<RuntimeTurnResponse> {
  await assertRuntimeAvailable();
  const defaults = sessionDefaults.get(sessionId);
  return withRuntimeClient(async (client) => {
    const accepted = await client.submitTurn(sessionId, {
      client_message_id: options.clientMessageId ?? newId(),
      message,
      mode: options.mode ?? defaults?.mode ?? "auto",
      approval_policy: options.approvalPolicy ?? defaults?.approvalPolicy ?? "auto_safe",
    });
    return { sessionId, status: runtimeStatusFromRunStatus(accepted.run_status ?? accepted.status ?? "running") };
  });
}

export async function pauseRuntimeSession(sessionId: string, _sessionToken?: string): Promise<AgentRuntimeSession> {
  await withRuntimeClient((client) => client.controlRun(sessionId, "pause"));
  return getRuntimeSession(sessionId);
}

export async function resumeRuntimeSession(sessionId: string, _message = "continue", _sessionToken?: string) {
  const result = await withRuntimeClient((client) => client.controlRun(sessionId, "resume"));
  return { sessionId, status: runtimeStatusFromRunStatus(result?.run_status ?? result?.status ?? "running") };
}

export async function sendRuntimeAgentMessage(
  _sessionId: string, _agentId: string, _message: string, _sessionToken?: string,
): Promise<AgentScopedMessageResponse> {
  return unsupported("Messaging an individual agent");
}

async function resolveWorkspace(client: HivoApiClient, workspaceId: string): Promise<WorkspaceRecord | null> {
  const known = workspaces.get(workspaceId);
  if (known) return known;
  for (const workspace of await client.listWorkspaces()) workspaces.set(workspace.workspace_id, workspace);
  return workspaces.get(workspaceId) ?? null;
}

interface ProjectionSource {
  workspaceId: string;
  view: SessionView;
  workspace: WorkspaceRecord | null;
  summary: SessionSummary | null;
}

function projectSource(sessionId: string, source: ProjectionSource): AgentRuntimeSession {
  const defaults = sessionDefaults.get(sessionId);
  const input = selectProjectionInput({
    ...source.view,
    activeSessionId: sessionId,
    workspace: source.workspace,
    session: source.summary,
    routingMode: defaults?.mode ?? "auto",
    approvalPolicy: defaults?.approvalPolicy ?? "auto_safe",
  });
  if (!input) throw new RuntimeHttpError("The runtime session could not be projected.", 502, "runtime_request_failed");
  return projectSessionViewToOrchCodeSession(input);
}

async function loadSource(client: HivoApiClient, sessionId: string, snapshot: SessionSnapshot): Promise<ProjectionSource> {
  const summary = snapshot.session ?? null;
  const workspaceId = summary?.workspace_id ?? snapshot.workspace_id;
  if (!workspaceId) throw new RuntimeHttpError("The runtime session did not identify its workspace.", 502, "runtime_request_failed");
  const view = viewFromSnapshot(emptySessionView(), snapshot, workspaceId, sessionId);
  if (!view) throw new RuntimeHttpError("The runtime returned a different chat than requested.", 502, "runtime_request_failed");
  return { workspaceId, view, workspace: await resolveWorkspace(client, workspaceId), summary };
}

export async function getRuntimeSession(sessionId: string, _sessionToken?: string): Promise<AgentRuntimeSession> {
  return withRuntimeClient(async (client) => {
    const snapshot = await client.getSessionSnapshot(sessionId);
    return projectSource(sessionId, await loadSource(client, sessionId, snapshot));
  });
}

// ---------------------------------------------------------------------------------------------------------------------
// Decisions that exist only in the OrchCode runtime, or that the Mini Hivo runtime performs itself
// ---------------------------------------------------------------------------------------------------------------------

export async function decideRuntimeProductSpec(
  _sessionId: string, _decision: FactoryApprovalDecisionRequest, _sessionToken?: string,
): Promise<AgentRuntimeSession> {
  return unsupported("Product specification decisions");
}

export async function decideRuntimeTechnicalPlan(
  _sessionId: string, _decision: FactoryApprovalDecisionRequest, _sessionToken?: string,
): Promise<AgentRuntimeSession> {
  return unsupported("Technical plan decisions");
}

export async function startRuntimeRecursiveBranchExecution(
  _sessionId: string, _request: RecursiveBranchExecutionStartRequest, _sessionToken?: string,
): Promise<AgentRuntimeSession> {
  return unsupported("Recursive branch execution");
}

// A "patch" id is the id of a pending approval; the runtime writes the files itself once it is approved.
async function decidePatch(sessionId: string, patchId: string, decision: "approve" | "reject"): Promise<PatchApprovalResponse> {
  return withRuntimeClient(async (client) => {
    const record = await client.resolveApproval(sessionId, patchId, decision);
    const changeType = record.target_type === "delete" ? "delete" : "modify";
    const proposal: PatchProposal = {
      id: record.approval_id ?? patchId,
      sessionId,
      title: record.summary || "Approval",
      summary: record.summary ?? "",
      riskLevel: changeType === "delete" ? "high" : "medium",
      filesChanged: (record.target_files ?? []).map((path) => ({ path, changeType, explanation: record.target_type })),
      unifiedDiff: "",
      requiresApproval: true,
      status: decision === "approve" ? "approved" : "rejected",
      approvalId: patchId,
      createdAt: record.created_at,
    };
    return {
      proposal,
      applied: false,
      message: decision === "approve" ? "Approved. The runtime applies the change itself." : "Rejected. The runtime will stop this run.",
    };
  });
}

export function approveRuntimePatch(sessionId: string, patchId: string, _sessionToken?: string): Promise<PatchApprovalResponse> {
  return decidePatch(sessionId, patchId, "approve");
}

export function rejectRuntimePatch(sessionId: string, patchId: string, _sessionToken?: string): Promise<PatchApprovalResponse> {
  return decidePatch(sessionId, patchId, "reject");
}

// The runtime is the only writer of patches and commands, so there is no second authority to report results to.
export async function reportRuntimePatchApplyResult(
  sessionId: string, _patchId: string, _result: ReportPatchApplyResultRequest, _sessionToken?: string,
): Promise<AgentRuntimeSession> {
  return getRuntimeSession(sessionId);
}

export async function reportRuntimeCommandResult(
  sessionId: string, _requestId: string, _result: ReportCommandResultRequest, _sessionToken?: string,
): Promise<AgentRuntimeSession> {
  return getRuntimeSession(sessionId);
}

// ---------------------------------------------------------------------------------------------------------------------
// Live events
// ---------------------------------------------------------------------------------------------------------------------

const TERMINAL_RUN_STATUSES: ReadonlySet<string> = new Set([
  "verified", "already_verified", "completed", "failed", "failed_provider", "cancelled",
]);

function appEventsFor(event: ServerEventEnvelope, session: AgentRuntimeSession): AppEvent[] {
  if (event.type === "step.rationale") {
    const summary = [event.payload.summary, event.payload.rationale, event.payload.text].find((value) => typeof value === "string");
    return typeof summary === "string" ? [{
      type: "runtime.progress.updated",
      sessionId: session.id,
      progress: {
        id: `rationale:${event.event_id || event.seq}`, sessionId: session.id, stage: "working", taskTitle: "Reasoning",
        summary, status: "running", targetFiles: [], createdAt: event.created_at,
      },
    }] : [];
  }
  if (event.type === "run.status") {
    const status = event.payload.status ?? event.payload.run_status;
    const summary = session.runSummary;
    if (typeof status === "string" && TERMINAL_RUN_STATUSES.has(status) &&
      (summary?.status === "completed" || summary?.status === "failed")) {
      return [{ type: "runtime.run.completed", sessionId: session.id, summary }];
    }
  }
  if (event.type === "verification.updated" && session.verificationResult) {
    return [{ type: `runtime.verification.${session.verificationResult.status}`, sessionId: session.id, verification: session.verificationResult } as AppEvent];
  }
  return [];
}

/**
 * Follows a chat over the shared client and re-projects it after every change. Events that arrive together produce one
 * `onSession` call, so a long replay does not rebuild the session once per frame.
 */
export function subscribeRuntimeEvents(sessionId: string, _sessionToken: string | undefined, handlers: RuntimeEventHandlers): () => void {
  let stopped = false;
  let stream: SessionStreamHandle | null = null;
  let source: ProjectionSource | null = null;
  let pending: ServerEventEnvelope[] = [];
  let scheduled = false;
  let retryAttempt = 0;
  let lastEventAt: string | undefined;
  let lastError: string | undefined;
  let authFailure = false;
  let reconnecting = false;

  const emitState = (status: RuntimeEventConnectionStatus): RuntimeEventSubscriptionState => {
    const state: RuntimeEventSubscriptionState = {
      status,
      connected: status === "connected",
      disconnected: status === "disconnected" || status === "unauthorized" || status === "token_expired",
      reconnecting: status === "reconnecting",
      unauthorized: status === "unauthorized",
      tokenExpired: status === "token_expired",
      lastEventAt,
      lastError,
      retryAttempt,
    };
    handlers.onStateChange?.(state);
    return state;
  };

  const noteFailure = (error: unknown) => {
    const failure = toRuntimeError(error);
    authFailure = failure instanceof RuntimeHttpError && failure.status === 401;
    lastError = failure.message;
  };

  const flush = () => {
    scheduled = false;
    if (stopped || !source) return;
    const events = pending;
    pending = [];
    const session = projectSource(sessionId, source);
    handlers.onSession?.(session);
    handlers.onEvent?.({ type: "runtime.session.updated", session });
    for (const event of events) for (const appEvent of appEventsFor(event, session)) handlers.onEvent?.(appEvent);
  };

  emitState("connecting");
  void (async () => {
    try {
      const client = await requireActiveHivoClient();
      const snapshot = await client.getSessionSnapshot(sessionId);
      if (stopped) return;
      const loaded = await loadSource(client, sessionId, snapshot);
      if (stopped) return;
      source = loaded;
      flush();
      // Replay from the start so tool and rationale history is rebuilt; events the snapshot covers only extend the trace.
      stream = client.connectSessionStream(sessionId, {
        workspaceId: loaded.workspaceId,
        lastSeq: 0,
        onEvent: (event) => {
          if (stopped || !source) return;
          lastEventAt = new Date().toISOString();
          const next = viewFromEvent(source.view, event);
          if (!next) return;
          source = { ...source, view: next };
          pending.push(event);
          if (!scheduled) {
            scheduled = true;
            queueMicrotask(flush);
          }
        },
        onStatus: (status: StreamStatus) => {
          if (stopped) return;
          if (status === "connected") {
            lastError = undefined;
            const state = emitState("connected");
            if (reconnecting) handlers.onReconnect?.(state);
            reconnecting = false;
            retryAttempt = 0;
          } else if (status === "reconnecting") {
            reconnecting = true;
            retryAttempt += 1;
            handlers.onError?.(emitState("reconnecting"));
          } else if (status === "error") {
            handlers.onError?.(emitState(authFailure ? "unauthorized" : "disconnected"));
          } else {
            emitState(status);
          }
        },
        onError: (error) => {
          if (!stopped) noteFailure(error);
        },
      });
    } catch (error) {
      if (stopped) return;
      noteFailure(error);
      handlers.onError?.(emitState(authFailure ? "unauthorized" : "disconnected"));
    }
  })();

  return () => {
    stopped = true;
    stream?.close();
    stream = null;
    emitState("disconnected");
  };
}
