import { EVENT_TYPES } from "../protocol/types";
import type {
  AgentActivityState, ApprovalRequestRecord, ChatMessage, FileDiffRecord, JsonObject, JsonValue,
  PlanSnapshot, ProjectMemoryEntry, RunStatus, ServerEventEnvelope, SubmitTurnRequest,
  VerificationCheckRecord, WorkspaceRecord,
} from "../protocol/types";
import { getRuntimeConnection, normalizeRuntimeUrl } from "./tauriBridge";
import type { RuntimeConnection } from "./tauriBridge";

export interface HealthReport {
  status?: string;
  ok?: boolean;
  protocol_version?: string;
  pid?: number;
  started_at?: string;
}

export interface DoctorCheck {
  status: string;
  detail?: string | null;
  provider?: string | null;
  base_url?: string | null;
  models?: string[];
}

export interface DoctorReport extends HealthReport {
  cloud_planner: DoctorCheck;
  ollama: DoctorCheck;
  docker: DoctorCheck;
  chromium: DoctorCheck;
  checked_at?: string;
}

export type ProviderSettings = JsonObject;

export interface WorkspaceFileEntry {
  name: string;
  path: string;
  kind?: string;
  type?: string;
  is_dir?: boolean;
  size?: number | null;
  size_bytes?: number | null;
}

export interface WorkspaceFileResult {
  path: string;
  content: string | null;
  binary?: boolean;
  size?: number;
  truncated?: boolean;
  sha256?: string;
  encoding?: string;
}

export interface WorkspaceFilesResult {
  path?: string;
  entries: WorkspaceFileEntry[];
}

export interface PreviewResult {
  url: string;
  expires_at?: string;
}

export interface GitStatusResult {
  is_repo: boolean;
  branch: string | null;
  status_text: string;
  changed_files: string[];
}

export interface GitDiffResult {
  is_repo: boolean;
  diff: string;
  truncated: boolean;
}

export type WorkspaceCommandRisk = "safe" | "medium" | "dangerous";
export type WorkspaceCommandStatus = "completed" | "failed" | "blocked";

export interface WorkspaceCommandResult {
  command: string;
  cwd: string;
  risk: WorkspaceCommandRisk;
  status: WorkspaceCommandStatus;
  exit_code: number | null;
  stdout: string;
  stderr: string;
  message: string;
}

export type ProbeProviderType = "ollama" | "openai_compatible";

export interface ProbeProviderModelsInput {
  provider_type: ProbeProviderType;
  base_url: string;
  preset?: string;
  api_key?: string;
  selected_model?: string;
}

export interface ProviderModelInfo {
  id: string;
  name: string;
  provider_id: string;
  is_local: boolean;
  supports_tools?: boolean;
}

export interface ProviderModelProbe {
  valid: boolean;
  provider_type: string;
  base_url: string;
  models: ProviderModelInfo[];
  error: string | null;
}

export interface UserMemoryInput {
  title: string;
  content: string;
  kind?: string;
  source_path?: string | null;
}

export interface SessionSummary {
  session_id: string;
  workspace_id: string;
  title?: string | null;
  created_at?: string;
  updated_at?: string;
  run_id?: string | null;
  active_run_id?: string | null;
  run_status?: RunStatus;
  status?: RunStatus;
  pinned?: boolean;
  archived?: boolean;
}

export interface ClarificationRecord {
  clarification_id: string;
  run_id?: string;
  question?: string;
  prompt?: string;
  summary?: string;
  questions?: JsonValue[];
  options?: string[];
  status?: string;
  created_at?: string;
  response?: JsonValue;
}

export interface CheckpointRecord {
  checkpoint_id: string;
  run_id?: string;
  label?: string;
  summary?: string;
  created_at?: string;
  paths?: string[];
  files?: string[];
  target_files?: string[];
  user_modified_paths?: string[];
  restored?: boolean;
}

export interface AgentActivity {
  agent_id: string;
  name?: string;
  role?: string;
  state: AgentActivityState;
  task_id?: string | null;
  detail?: string | null;
  updated_at?: string;
  // Raw `agent.status` fields kept alongside the normalized state so the swarm projection can rebuild the agent tree.
  id?: string;
  label?: string;
  status?: AgentActivityState;
  run_id?: string | null;
  parent_id?: string | null;
  depth?: number;
  kind?: string;
  target_files?: string[];
  changed_files?: string[];
  current_action?: string | null;
  summary?: string | null;
}

export interface SnapshotRun {
  run_id: string;
  status: RunStatus;
  verification_status?: VerificationCheckRecord["status"];
}

interface SnapshotAgent extends Omit<AgentActivity, "state"> {
  state?: AgentActivityState;
  status?: AgentActivityState;
  label?: string;
}

export interface SessionSnapshot {
  session?: SessionSummary;
  workspace_id?: string;
  session_id?: string;
  title?: string | null;
  run_id?: string | null;
  run_status?: RunStatus;
  status?: RunStatus;
  run?: SnapshotRun | null;
  messages?: ChatMessage[];
  plan?: PlanSnapshot | null;
  diffs?: FileDiffRecord[];
  approvals?: ApprovalRequestRecord[];
  clarifications?: ClarificationRecord[];
  checkpoints?: CheckpointRecord[];
  verifications?: VerificationCheckRecord[];
  verification?: VerificationCheckRecord[];
  agents?: AgentActivity[];
  active_agents?: SnapshotAgent[];
  trace_events?: ServerEventEnvelope[];
  last_event_seq?: number;
  last_seq?: number;
  seq?: number;
}

export type RunControlAction = "pause" | "resume" | "cancel";
export type ApprovalDecision = "approve" | "reject";

export interface ApprovalResolution {
  decision: ApprovalDecision;
  plan_hash?: string | null;
  workspace_state_hash?: string | null;
  updated_plan?: { tasks: PlanSnapshot["tasks"] };
}

export interface ClarificationSubmission {
  answer?: string;
  answers?: JsonObject;
}

export interface TurnAccepted {
  run_id: string;
  session_id?: string;
  deduplicated?: boolean;
  status?: RunStatus;
  run_status?: RunStatus;
  message?: ChatMessage;
}

export type StreamStatus = "connecting" | "connected" | "reconnecting" | "disconnected" | "error";

export interface SessionStreamPreference {
  lastSeq?: number;
  signal?: AbortSignal;
  onStatus?: (status: StreamStatus) => void;
  onError?: (error: unknown) => void;
  retryBaseMs?: number;
  maxRetryMs?: number;
  workspaceId?: string;
}

export interface SessionStreamOptions extends SessionStreamPreference {
  onEvent: (event: ServerEventEnvelope) => void;
}

export type SessionStreamHandle = (() => void) & {
  close: () => void;
  abort: () => void;
  done: Promise<void>;
};

export class HivoApiError extends Error {
  readonly status: number;
  readonly body: unknown;

  constructor(status: number, body: unknown, fallback: string) {
    const record = recordOf(body);
    super(typeof record?.detail === "string" ? record.detail
      : typeof record?.message === "string" ? record.message
      : typeof record?.error === "string" ? record.error : fallback);
    this.name = "HivoApiError";
    this.status = status;
    this.body = body;
  }
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : null;
}

const eventTypes = new Set<string>(EVENT_TYPES);

function parseEnvelope(data: string, id: string, type: string): ServerEventEnvelope | null {
  let value: unknown;
  try { value = JSON.parse(data); } catch { return null; }
  const envelope = recordOf(value);
  if (!envelope) return null;
  const eventType = envelope.type ?? type;
  const seq = envelope.seq ?? (/^\d+$/.test(id) ? Number(id) : undefined);
  if (
    typeof eventType !== "string" || !eventTypes.has(eventType) ||
    typeof seq !== "number" || !Number.isSafeInteger(seq) || seq < 0 ||
    typeof envelope.workspace_id !== "string" || typeof envelope.session_id !== "string" ||
    !recordOf(envelope.payload)
  ) return null;
  return {
    event_id: typeof envelope.event_id === "string" ? envelope.event_id : id,
    workspace_id: envelope.workspace_id,
    session_id: envelope.session_id,
    run_id: typeof envelope.run_id === "string" ? envelope.run_id : null,
    seq,
    type: eventType as ServerEventEnvelope["type"],
    ephemeral: envelope.ephemeral === true,
    created_at: typeof envelope.created_at === "string" ? envelope.created_at : "",
    payload: envelope.payload as JsonObject,
  };
}

function frameReader(dispatch: (frame: ServerEventEnvelope) => void): (text: string) => void {
  let pending = "";
  let afterCR = false;
  let id = "";
  let type = "";
  let data: string[] = [];
  const readLine = (line: string) => {
    if (!line) {
      if (data.length) {
        const event = parseEnvelope(data.join("\n"), id, type);
        if (event) dispatch(event);
      }
      id = "";
      type = "";
      data = [];
      return;
    }
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    let value = colon < 0 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "data") data.push(value);
    else if (field === "event") type = value;
    else if (field === "id" && !value.includes("\0")) id = value;
  };
  return (text) => {
    let start = 0;
    for (let index = 0; index < text.length; index++) {
      const character = text[index];
      if (afterCR) {
        afterCR = false;
        if (character === "\n") { start = index + 1; continue; }
      }
      if (character !== "\n" && character !== "\r") continue;
      readLine(pending + text.slice(start, index));
      pending = "";
      start = index + 1;
      afterCR = character === "\r";
    }
    pending += text.slice(start);
  };
}

function sleepUntilRetry(delay: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) { resolve(); return; }
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    const timer = setTimeout(done, delay);
    signal.addEventListener("abort", done, { once: true });
  });
}

const segment = encodeURIComponent;
const workspacePath = (workspaceId: string) => `/api/workspaces/${segment(workspaceId)}`;
const sessionPath = (sessionId: string) => `/api/sessions/${segment(sessionId)}`;
const query = (name: string, value: string) => `?${new URLSearchParams({ [name]: value })}`;

function listFrom<T>(value: T[] | Record<string, T[]>, key: string): T[] {
  return Array.isArray(value) ? value : value[key] ?? [];
}

const stringOr = (value: unknown, fallback: string): string => typeof value === "string" ? value : fallback;

// The workspace endpoints below are newer than the rest of the API, so every response is normalized instead of trusted.
function normalizeGitStatus(value: unknown): GitStatusResult {
  const raw = recordOf(value);
  return {
    is_repo: raw?.is_repo === true,
    branch: typeof raw?.branch === "string" && raw.branch ? raw.branch : null,
    status_text: stringOr(raw?.status_text, ""),
    changed_files: Array.isArray(raw?.changed_files)
      ? raw.changed_files.filter((file): file is string => typeof file === "string") : [],
  };
}

function normalizeGitDiff(value: unknown): GitDiffResult {
  const raw = recordOf(value);
  return { is_repo: raw?.is_repo === true, diff: stringOr(raw?.diff, ""), truncated: raw?.truncated === true };
}

const COMMAND_RISKS: readonly WorkspaceCommandRisk[] = ["safe", "medium", "dangerous"];
const COMMAND_STATUSES: readonly WorkspaceCommandStatus[] = ["completed", "failed", "blocked"];

function normalizeCommandResult(value: unknown, requested: string): WorkspaceCommandResult {
  const raw = recordOf(value);
  const exitCode = typeof raw?.exit_code === "number" && Number.isSafeInteger(raw.exit_code) ? raw.exit_code : null;
  return {
    command: stringOr(raw?.command, requested),
    cwd: stringOr(raw?.cwd, ""),
    risk: COMMAND_RISKS.find((risk) => risk === raw?.risk) ?? "medium",
    status: COMMAND_STATUSES.find((status) => status === raw?.status) ?? (exitCode === 0 ? "completed" : "failed"),
    exit_code: exitCode,
    stdout: stringOr(raw?.stdout, ""),
    stderr: stringOr(raw?.stderr, ""),
    message: stringOr(raw?.message, raw ? "" : "The runtime returned an unreadable command result."),
  };
}

function normalizeProbeModel(entry: unknown, providerType: string): ProviderModelInfo[] {
  const local = providerType === "ollama";
  if (typeof entry === "string") return entry ? [{ id: entry, name: entry, provider_id: providerType, is_local: local }] : [];
  const raw = recordOf(entry);
  const id = typeof raw?.id === "string" && raw.id ? raw.id : stringOr(raw?.name, "");
  if (!raw || !id) return [];
  return [{
    id,
    name: typeof raw.name === "string" && raw.name ? raw.name : id,
    provider_id: typeof raw.provider_id === "string" && raw.provider_id ? raw.provider_id : providerType,
    is_local: typeof raw.is_local === "boolean" ? raw.is_local : local,
    ...(typeof raw.supports_tools === "boolean" ? { supports_tools: raw.supports_tools } : {}),
  }];
}

function normalizeModelProbe(value: unknown, input: ProbeProviderModelsInput): ProviderModelProbe {
  const raw = recordOf(value);
  const providerType = typeof raw?.provider_type === "string" && raw.provider_type ? raw.provider_type : input.provider_type;
  return {
    valid: raw?.valid === true,
    provider_type: providerType,
    base_url: typeof raw?.base_url === "string" && raw.base_url ? raw.base_url : input.base_url,
    models: Array.isArray(raw?.models) ? raw.models.flatMap((entry) => normalizeProbeModel(entry, providerType)) : [],
    error: typeof raw?.error === "string" && raw.error ? raw.error : raw ? null : "The runtime returned an unreadable model list.",
  };
}

const MAX_PREVIEW_URLS = 12;

export class HivoApiClient {
  readonly baseUrl: string;
  /** When the runtime process started, if the connection handshake reported it. */
  readonly startedAt: string | undefined;
  private readonly authToken: string;
  private readonly fetcher: typeof fetch;
  private readonly previewUrls = new Set<string>();
  private readonly workspaceListings = new Map<string, { started: number; response: Promise<WorkspaceFileEntry[]> }>();

  constructor(connection: RuntimeConnection, fetcher?: typeof fetch);
  constructor(baseUrl: string, authToken?: string, fetcher?: typeof fetch);
  constructor(connection: string | RuntimeConnection, authOrFetch?: string | typeof fetch, fetcher?: typeof fetch) {
    this.baseUrl = normalizeRuntimeUrl(typeof connection === "string" ? connection : connection.baseUrl);
    this.startedAt = typeof connection === "string" ? undefined : connection.startedAt;
    this.authToken = typeof connection === "string" ? (typeof authOrFetch === "string" ? authOrFetch : "") : connection.authToken;
    this.fetcher = (typeof authOrFetch === "function" ? authOrFetch : fetcher) ?? ((input, init) => fetch(input, init));
  }

  private headers(accept: string): Headers {
    return new Headers({ Accept: accept, "x-hivo-auth-token": this.authToken });
  }

  private async request<T>(path: string, method = "GET", body?: unknown): Promise<T> {
    const headers = this.headers("application/json");
    if (body !== undefined) headers.set("Content-Type", "application/json");
    const response = await this.fetcher(`${this.baseUrl}${path}`, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store", credentials: "omit", redirect: "error",
    });
    const text = await response.text();
    let result: unknown;
    if (text) {
      try { result = JSON.parse(text); }
      catch {
        if (response.ok) throw new Error("The local runtime returned an invalid JSON response.");
      }
    }
    if (!response.ok) throw new HivoApiError(response.status, result, `Runtime request failed (HTTP ${response.status}).`);
    return result as T;
  }

  getHealth(): Promise<HealthReport> { return this.request("/api/health"); }
  getDoctor(): Promise<DoctorReport> { return this.request("/api/doctor"); }
  doctor(): Promise<DoctorReport> { return this.getDoctor(); }
  getProviderSettings(): Promise<ProviderSettings> { return this.request("/api/settings/providers"); }
  saveProviderSettings(settings: ProviderSettings): Promise<ProviderSettings> {
    const body: ProviderSettings = {};
    for (const key of ["cloud_preset", "ollama_base_url", "worker_model", "cloud_base_url", "cloud_model"]) {
      if (typeof settings[key] === "string") body[key] = settings[key];
    }
    if (typeof settings.mode === "string" && !("keys_saved" in settings && "cloud_preset" in body)) body.mode = settings.mode;
    for (const key of ["cloud_planner", "ollama"]) {
      const config = recordOf(settings[key]);
      if (!config || ("keys_saved" in settings && key === "cloud_planner")) continue;
      const next: JsonObject = {};
      if (typeof config.base_url === "string" && !(key === "ollama" && "ollama_base_url" in body)) next.base_url = config.base_url;
      if (typeof config.model === "string" && !(key === "ollama" && "worker_model" in body)) next.model = config.model;
      body[key] = next;
    }
    return this.request("/api/settings/providers", "POST", body);
  }
  async probeProviderModels(input: ProbeProviderModelsInput): Promise<ProviderModelProbe> {
    const body: Record<string, string> = { provider_type: input.provider_type, base_url: input.base_url };
    for (const key of ["preset", "api_key", "selected_model"] as const) {
      const value = input[key];
      if (typeof value === "string" && value !== "") body[key] = value;
    }
    try {
      return normalizeModelProbe(await this.request<unknown>("/api/settings/models", "POST", body), input);
    } catch (error) {
      if (!(error instanceof HivoApiError) || error.status !== 404) throw error;
      return this.probeModelsWithoutEndpoint(input);
    }
  }
  // Runtimes without /api/settings/models can only describe their configured Ollama worker, through the doctor report.
  private async probeModelsWithoutEndpoint(input: ProbeProviderModelsInput): Promise<ProviderModelProbe> {
    if (input.provider_type !== "ollama") {
      return {
        valid: false, provider_type: input.provider_type, base_url: input.base_url, models: [],
        error: "This runtime cannot list models for OpenAI-compatible providers.",
      };
    }
    const ollama = (await this.doctor()).ollama as Partial<DoctorCheck> | undefined;
    const reachable = ollama?.status === "ok" || ollama?.status === "warn";
    return {
      valid: reachable, provider_type: "ollama", base_url: input.base_url,
      models: (ollama?.models ?? []).flatMap((name) => normalizeProbeModel(name, "ollama")),
      error: reachable ? null : ollama?.detail ?? "Ollama is not reachable.",
    };
  }
  async listWorkspaces(): Promise<WorkspaceRecord[]> {
    return listFrom(await this.request("/api/workspaces"), "workspaces");
  }
  openWorkspace(path: string): Promise<WorkspaceRecord> {
    return this.request("/api/workspaces", "POST", { path });
  }
  async listWorkspaceFiles(workspaceId: string, path = ""): Promise<WorkspaceFilesResult> {
    const directory = path.replace(/\\/g, "/").replace(/^\.\//, "").replace(/\/+$/, "");
    let listing = this.workspaceListings.get(workspaceId);
    if (!directory || !listing || Date.now() - listing.started > 2_000) {
      const response = this.request<{ files: WorkspaceFileEntry[] }>(`${workspacePath(workspaceId)}/files`).then(({ files }) => files);
      listing = { started: Date.now(), response };
      this.workspaceListings.set(workspaceId, listing);
      void response.catch(() => {
        if (this.workspaceListings.get(workspaceId)?.response === response) this.workspaceListings.delete(workspaceId);
      });
    }
    const prefix = directory ? `${directory}/` : "";
    const entries = (await listing.response).filter((entry) => entry.path.startsWith(prefix) &&
      Boolean(entry.path.slice(prefix.length)) && !entry.path.slice(prefix.length).includes("/"));
    return { entries, path: directory };
  }
  readWorkspaceFile(workspaceId: string, path: string): Promise<WorkspaceFileResult> {
    return this.request(`${workspacePath(workspaceId)}/file${query("path", path)}`);
  }
  async getGitStatus(workspaceId: string): Promise<GitStatusResult> {
    return normalizeGitStatus(await this.request<unknown>(`${workspacePath(workspaceId)}/git-status`));
  }
  async getGitDiff(workspaceId: string): Promise<GitDiffResult> {
    return normalizeGitDiff(await this.request<unknown>(`${workspacePath(workspaceId)}/git-diff`));
  }
  async runWorkspaceCommand(
    workspaceId: string, command: string, safetySettings?: Record<string, unknown>,
  ): Promise<WorkspaceCommandResult> {
    const body: Record<string, unknown> = { command };
    if (safetySettings) body.safety_settings = safetySettings;
    return normalizeCommandResult(await this.request<unknown>(`${workspacePath(workspaceId)}/command`, "POST", body), command);
  }
  async getPreviewUrl(workspaceId: string, path = "index.html"): Promise<PreviewResult> {
    const parts = (path || "index.html").replace(/\\/g, "/").split("/");
    if (parts.some((part) => !part || part === "." || part === "..")) throw new Error("Choose a workspace-relative preview file.");
    const response = await this.fetcher(`${this.baseUrl}${workspacePath(workspaceId)}/preview/${parts.map(segment).join("/")}`, {
      headers: this.headers("text/html,image/svg+xml"), cache: "no-store", credentials: "omit", redirect: "error",
    });
    if (!response.ok) {
      let body: unknown;
      try { body = await response.json(); } catch { /* The HTTP status still describes the failure. */ }
      throw new HivoApiError(response.status, body, `Preview unavailable (HTTP ${response.status}).`);
    }
    const mime = response.headers.get("Content-Type")?.split(";", 1)[0].trim().toLowerCase();
    const document = await response.text();
    if (mime !== "text/html" && mime !== "image/svg+xml") throw new Error("This file cannot be shown in a browser preview.");
    // Blob responses cannot carry the runtime's CSP header. Keep workspace markup inert and never put the auth token in a URL.
    const policy = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; object-src 'none'">`;
    const body = mime === "image/svg+xml" ? `<img alt="Workspace SVG preview" src="data:image/svg+xml,${encodeURIComponent(document)}">` : document;
    const url = URL.createObjectURL(new Blob([`<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">${policy}${body}`], { type: "text/html;charset=utf-8" }));
    this.previewUrls.add(url);
    // The newest previews stay valid; only the oldest fall out of the cache.
    for (const stale of [...this.previewUrls].slice(0, -MAX_PREVIEW_URLS)) this.releasePreviewUrl(stale);
    return { url };
  }
  ownsPreviewUrl(url: string): boolean { return this.previewUrls.has(url); }
  /** Revokes one preview this client created, such as the one a newer preview replaced; any other URL is left alone. */
  revokePreviewUrl(url: string): boolean {
    if (!this.previewUrls.has(url)) return false;
    this.releasePreviewUrl(url);
    return true;
  }
  /** Revokes every preview this client created except those in `keep`, so a preview still on screen stays valid. */
  clearPreviewUrls(keep?: string | Iterable<string>): number {
    const active = new Set(typeof keep === "string" ? [keep] : keep);
    let revoked = 0;
    for (const url of [...this.previewUrls]) {
      if (active.has(url)) continue;
      this.releasePreviewUrl(url);
      revoked += 1;
    }
    return revoked;
  }
  private releasePreviewUrl(url: string): void {
    this.previewUrls.delete(url);
    if (typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(url);
  }
  async listMemory(workspaceId: string): Promise<ProjectMemoryEntry[]> {
    return listFrom(await this.request(`${workspacePath(workspaceId)}/memory`), "memory");
  }
  addUserMemory(workspaceId: string, input: UserMemoryInput): Promise<ProjectMemoryEntry> {
    return this.request(`${workspacePath(workspaceId)}/memory`, "POST", input);
  }
  deleteMemory(workspaceId: string, memoryId: string): Promise<{ deleted: number }> {
    return this.request(`${workspacePath(workspaceId)}/memory/${segment(memoryId)}`, "DELETE");
  }
  clearMemory(workspaceId: string): Promise<{ deleted: number }> {
    return this.request(`${workspacePath(workspaceId)}/memory`, "DELETE");
  }
  async listSessions(workspaceId: string): Promise<SessionSummary[]> {
    return listFrom(await this.request(`${workspacePath(workspaceId)}/sessions`), "sessions");
  }
  createSession(workspaceId: string, title?: string): Promise<SessionSummary> {
    return this.request(`${workspacePath(workspaceId)}/sessions`, "POST", title ? { title } : {});
  }
  getSessionSnapshot(sessionId: string): Promise<SessionSnapshot> {
    return this.request(sessionPath(sessionId));
  }
  submitTurn(sessionId: string, turn: SubmitTurnRequest): Promise<TurnAccepted> {
    return this.request(`${sessionPath(sessionId)}/turns`, "POST", turn);
  }
  controlRun(sessionId: string, action: RunControlAction): Promise<TurnAccepted> {
    return this.request(`${sessionPath(sessionId)}/control`, "POST", { action });
  }
  resolveApproval(sessionId: string, approvalId: string, resolution: ApprovalResolution | ApprovalDecision): Promise<ApprovalRequestRecord> {
    return this.request(`${sessionPath(sessionId)}/approvals/${segment(approvalId)}`, "POST",
      typeof resolution === "string" ? { decision: resolution } : resolution);
  }
  submitClarification(sessionId: string, clarificationId: string, submission: ClarificationSubmission | string): Promise<ClarificationRecord> {
    return this.request(`${sessionPath(sessionId)}/clarifications`, "POST", {
      ...(typeof submission === "string" ? { answer: submission } : submission), clarification_id: clarificationId,
    });
  }
  rollbackCheckpoint(sessionId: string, checkpointId: string): Promise<CheckpointRecord> {
    return this.request(`${sessionPath(sessionId)}/rollback`, "POST", { checkpoint_id: checkpointId });
  }

  connectSessionStream(sessionId: string, options: SessionStreamOptions): SessionStreamHandle;
  connectSessionStream(sessionId: string, onEvent: SessionStreamOptions["onEvent"], options?: SessionStreamPreference): SessionStreamHandle;
  connectSessionStream(
    sessionId: string,
    handler: SessionStreamOptions | SessionStreamOptions["onEvent"],
    preferences: SessionStreamPreference = {},
  ): SessionStreamHandle {
    const options = typeof handler === "function" ? { ...preferences, onEvent: handler } : handler;
    const controller = new AbortController();
    const { signal } = controller;
    const close = () => controller.abort();
    if (options.signal?.aborted) close();
    else options.signal?.addEventListener("abort", close, { once: true });
    const initialSeq = options.lastSeq ?? 0;
    let lastSeq = Number.isSafeInteger(initialSeq) && initialSeq >= 0 ? initialSeq : 0;
    const base = Math.max(1, options.retryBaseMs ?? 400);
    const limit = Math.max(base, options.maxRetryMs ?? 8_000);
    let retryDelay = base;
    const done = (async () => {
      if (!signal.aborted) options.onStatus?.("connecting");
      while (!signal.aborted) {
        try {
          const headers = this.headers("text/event-stream");
          headers.set("Last-Event-ID", String(lastSeq));
          const response = await this.fetcher(`${this.baseUrl}${sessionPath(sessionId)}/events`, {
            signal, headers, cache: "no-store", credentials: "omit", redirect: "error",
          });
          if (!response.ok) {
            await response.body?.cancel();
            throw new HivoApiError(response.status, undefined, `Live stream failed (HTTP ${response.status}).`);
          }
          if (!response.body || !response.headers.get("Content-Type")?.toLowerCase().startsWith("text/event-stream")) {
            await response.body?.cancel();
            throw new Error("The local runtime did not return an event stream.");
          }
          if (signal.aborted) { await response.body.cancel(); break; }
          const reader = response.body.getReader();
          const stopReading = () => { void reader.cancel().catch(() => undefined); };
          signal.addEventListener("abort", stopReading, { once: true });
          const decoder = new TextDecoder("utf-8", { fatal: false });
          const read = frameReader((event) => {
            if (signal.aborted || event.session_id !== sessionId ||
              (options.workspaceId && event.workspace_id !== options.workspaceId)) return;
            if (!event.ephemeral && event.seq <= lastSeq) return;
            if (!event.ephemeral) lastSeq = event.seq;
            retryDelay = base;
            options.onEvent(event);
          });
          try {
            options.onStatus?.("connected");
            while (!signal.aborted) {
              const chunk = await reader.read();
              if (chunk.done) { if (!signal.aborted) read(decoder.decode()); break; }
              read(decoder.decode(chunk.value, { stream: true }));
            }
          } finally {
            signal.removeEventListener("abort", stopReading);
            await reader.cancel().catch(() => undefined);
            reader.releaseLock();
          }
        } catch (error) {
          if (signal.aborted) break;
          options.onError?.(error);
          if (error instanceof HivoApiError && error.status >= 400 && error.status < 500 &&
              error.status !== 408 && error.status !== 429) {
            options.onStatus?.("error");
            return;
          }
        }
        if (signal.aborted) break;
        options.onStatus?.("reconnecting");
        await sleepUntilRetry(retryDelay, signal);
        retryDelay = Math.min(limit, retryDelay * 2);
      }
      options.onStatus?.("disconnected");
    })().finally(() => options.signal?.removeEventListener("abort", close));
    return Object.assign(close, { close, abort: close, done });
  }
}

export { HivoApiClient as HivoDesktopClient };

// One runtime client is shared by the store and the OrchCode-compatible adapters in lib/, so both talk to the same
// authenticated service and never keep a second copy of session state.
let activeClient: HivoApiClient | null = null;
let activeWorkspaceId: string | null = null;
let pendingClient: Promise<HivoApiClient> | null = null;

export function setActiveHivoClient(client: HivoApiClient | null): void {
  activeClient = client;
  if (client === null) activeWorkspaceId = null;
}

export function getActiveHivoClient(): HivoApiClient | null {
  return activeClient;
}

/** The workspace the shared client is currently operating on, for adapters whose callers pass no workspace id. */
export function setActiveHivoWorkspaceId(workspaceId: string | null): void {
  activeWorkspaceId = workspaceId;
}

export function getActiveHivoWorkspaceId(): string | null {
  return activeWorkspaceId;
}

/** Returns the shared client, connecting through the bridge when no store has registered one yet. */
export function requireActiveHivoClient(): Promise<HivoApiClient> {
  if (activeClient) return Promise.resolve(activeClient);
  pendingClient ??= getRuntimeConnection()
    .then((connection) => {
      activeClient ??= new HivoApiClient(connection);
      return activeClient;
    })
    .finally(() => { pendingClient = null; });
  return pendingClient;
}
