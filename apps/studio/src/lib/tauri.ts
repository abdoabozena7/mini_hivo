import type {
  AgentRuntimeSession, AgentStatus, CommandResult, FileEntry, GitStatus, ModelInfo, ModelProviderConfig, ModelProviderType,
  SafetySettings, Task, WorkspaceInfo,
} from "@hivo/protocol";
import type { AppEvent } from "@hivo/protocol";
import { getActiveHivoWorkspaceId, setActiveHivoWorkspaceId } from "../api/client";
import type { HivoApiClient, ProbeProviderModelsInput, ProviderModelProbe, WorkspaceCommandResult } from "../api/client";
import { deleteProviderSecret, isTauriDesktop, openExternalSafe, pickWorkspaceFolder, saveProviderSecret } from "../api/tauriBridge";
import type { WorkspaceRecord } from "../protocol/types";
import { approveRuntimePatch, getRuntimeSession, rejectRuntimePatch, withRuntimeClient } from "./agentRuntime";

// Every function here talks to the one Mini Hivo runtime (through the shared client) or to the three native helpers in
// api/tauriBridge. None of them invokes an OrchCode host command, so there is no second database or session store to
// drift away from the runtime's.

export type ModelProviderConfigInput = {
  id: string;
  providerType: ModelProviderType;
  providerName: string;
  baseUrl: string;
  selectedModel: string;
  routerModel?: string;
  verifierModel?: string;
  embeddingModel?: string;
  apiKey?: string;
};

export type CodeFreshnessStatus = {
  status: "fresh" | "stale" | "unknown";
  desktopStartedAt: string;
  runtimeStartedAt?: string;
  latestSourceModifiedAt?: string;
  staleFiles: string[];
  reason?: string;
};

type CommandSafetySettings = Pick<
  SafetySettings,
  | "blockDangerousCommands"
  | "redactSecrets"
  | "allowNetworkCommands"
  | "autoRunMediumCommands"
  | "autoRunBackgroundCommands"
  | "autoRunNetworkCommands"
>;

const startedAt = new Date().toISOString();

function activeWorkspaceId(): string {
  const workspaceId = getActiveHivoWorkspaceId();
  if (!workspaceId) throw new Error("Open a workspace first.");
  return workspaceId;
}

// ---------------------------------------------------------------------------------------------------------------------
// Workspace
// ---------------------------------------------------------------------------------------------------------------------

const PACKAGE_MARKERS: ReadonlyArray<readonly [string, string]> = [
  ["package-lock.json", "npm"], ["pnpm-lock.yaml", "pnpm"], ["yarn.lock", "yarn"], ["requirements.txt", "pip"],
  ["pyproject.toml", "pip"], ["Cargo.toml", "cargo"], ["go.mod", "go"],
];
const IMPORTANT_FILE = /^(readme(\..+)?|agents\.md|package\.json|pyproject\.toml|requirements\.txt|cargo\.toml|go\.mod|makefile|index\.html)$/i;
const SECRET_PATH = /(^|\/)(\.env(\..*)?|id_rsa|id_ed25519|[^/]*\.(pem|key|p12|pfx))$/i;

async function workspaceInfo(client: HivoApiClient, workspace: WorkspaceRecord): Promise<WorkspaceInfo> {
  const [git, files] = await Promise.allSettled([
    client.getGitStatus(workspace.workspace_id), client.listWorkspaceFiles(workspace.workspace_id),
  ]);
  const names = files.status === "fulfilled" ? files.value.entries.map((entry) => entry.name) : [];
  return {
    path: workspace.path,
    name: workspace.name,
    isGitRepo: git.status === "fulfilled" && git.value.is_repo,
    ...(git.status === "fulfilled" && git.value.branch ? { currentBranch: git.value.branch } : {}),
    importantFiles: names.filter((name) => IMPORTANT_FILE.test(name)).slice(0, 12),
    languages: {},
    packageManagers: [...new Set(PACKAGE_MARKERS.filter(([marker]) => names.includes(marker)).map(([, manager]) => manager))],
    testCommands: [],
  };
}

export async function openWorkspace(path: string): Promise<WorkspaceInfo> {
  const value = path.trim();
  if (!value) throw new Error("Workspace path is required.");
  return withRuntimeClient(async (client) => {
    const workspace = await client.openWorkspace(value);
    setActiveHivoWorkspaceId(workspace.workspace_id);
    return workspaceInfo(client, workspace);
  });
}

export function pickWorkspaceDirectory(): Promise<string | null> {
  return pickWorkspaceFolder();
}

export async function getWorkspaceInfo(): Promise<WorkspaceInfo> {
  const workspaceId = activeWorkspaceId();
  return withRuntimeClient(async (client) => {
    const workspace = (await client.listWorkspaces()).find((entry) => entry.workspace_id === workspaceId);
    if (!workspace) throw new Error("Open a workspace first.");
    return workspaceInfo(client, workspace);
  });
}

export async function listWorkspaceFiles(): Promise<FileEntry[]> {
  const workspaceId = activeWorkspaceId();
  return withRuntimeClient(async (client) => {
    const listing = await client.listWorkspaceFiles(workspaceId, "");
    return listing.entries.map((entry) => {
      const kind = (entry.kind ?? entry.type ?? "").toLowerCase();
      return {
        path: entry.path,
        name: entry.name,
        isDir: entry.is_dir === true || kind === "dir" || kind === "directory" || kind === "folder",
        isSecretCandidate: SECRET_PATH.test(entry.path),
      };
    });
  });
}

export async function readWorkspaceFile(path: string): Promise<string> {
  const workspaceId = activeWorkspaceId();
  return withRuntimeClient(async (client) => {
    const file = await client.readWorkspaceFile(workspaceId, path);
    if (file.binary || file.content === null) throw new Error("This file is binary or too large to display.");
    return file.content;
  });
}

export async function getGitStatus(): Promise<GitStatus> {
  const workspaceId = activeWorkspaceId();
  return withRuntimeClient(async (client): Promise<GitStatus> => {
    const status = await client.getGitStatus(workspaceId);
    return {
      isRepo: status.is_repo,
      ...(status.branch ? { branch: status.branch } : {}),
      statusText: status.status_text,
      changedFiles: status.changed_files,
    };
  });
}

export async function getGitDiff(): Promise<string> {
  const workspaceId = activeWorkspaceId();
  return withRuntimeClient(async (client) => (await client.getGitDiff(workspaceId)).diff);
}

// ---------------------------------------------------------------------------------------------------------------------
// Commands
// ---------------------------------------------------------------------------------------------------------------------

function toCommandResult(result: WorkspaceCommandResult): CommandResult {
  return {
    command: result.command,
    cwd: result.cwd,
    risk: result.risk,
    status: result.status,
    ...(result.exit_code !== null ? { exitCode: result.exit_code } : {}),
    stdout: result.stdout,
    stderr: result.stderr,
    ...(result.message ? { message: result.message } : {}),
    ...(result.status === "blocked" ? {
      diagnosis: { category: "policy_blocked" as const, severity: "warning" as const, summary: result.message || "The runtime blocked this command." },
    } : {}),
  };
}

// The runtime classifies and fences commands itself; the settings are advisory context, never an override.
export async function runWorkspaceCommand(command: string, safetySettings?: CommandSafetySettings): Promise<CommandResult> {
  const workspaceId = activeWorkspaceId();
  return toCommandResult(await withRuntimeClient((client) =>
    client.runWorkspaceCommand(workspaceId, command, safetySettings ? { ...safetySettings } : undefined)));
}

export function runApprovedWorkspaceCommand(command: string, safetySettings: CommandSafetySettings): Promise<CommandResult> {
  return runWorkspaceCommand(command, safetySettings);
}

export async function executeApprovedCommand(
  sessionId: string,
  _requestId: string,
  command: string,
  _autoRun: boolean,
  safetySettings: CommandSafetySettings,
  _sessionToken?: string,
): Promise<{ result: CommandResult; updatedSession: AgentRuntimeSession }> {
  const result = await withRuntimeClient(async (client) => {
    const snapshot = await client.getSessionSnapshot(sessionId);
    const workspaceId = snapshot.session?.workspace_id ?? snapshot.workspace_id;
    if (!workspaceId) throw new Error("The runtime session did not identify its workspace.");
    return client.runWorkspaceCommand(workspaceId, command, { ...safetySettings });
  });
  return { result: toCommandResult(result), updatedSession: await getRuntimeSession(sessionId) };
}

// ---------------------------------------------------------------------------------------------------------------------
// Sessions
// ---------------------------------------------------------------------------------------------------------------------

// A non-secret placeholder: callers keep it in their token cache, but the runtime never reads it.
const LOCAL_SESSION_TOKEN = "hivo-local-session";
const TOKEN_LIFETIME_MS = 100 * 365 * 24 * 60 * 60 * 1000;

export async function createRuntimeRun(userPrompt: string, _trustProfile: string) {
  if (!userPrompt.trim()) throw new Error("Enter a task before creating a run");
  return {
    sessionId: `run_${globalThis.crypto.randomUUID().replaceAll("-", "_")}`,
    sessionToken: LOCAL_SESSION_TOKEN,
    sessionTokenExpiresAt: new Date(Date.now() + TOKEN_LIFETIME_MS).toISOString(),
  };
}

// The runtime persists its own events, runs and agents, so mirroring them elsewhere would only create a second copy.
export async function appendSessionEvent(
  _sessionId: string, _eventType: string, _payload: AppEvent | Record<string, unknown>,
): Promise<void> {}

export function getSavedRuntimeSession(sessionId: string): Promise<AgentRuntimeSession> {
  return getRuntimeSession(sessionId);
}

export async function upsertOrchestrationRun(_session: AgentRuntimeSession): Promise<void> {}

export async function upsertAgentRun(_sessionId: string, _input: {
  agentId: string;
  roleTitle: string;
  lifecycleStage: string;
  artifactJson?: unknown;
  status: string;
}): Promise<void> {}

export async function applyRuntimePatch(sessionId: string, patchId: string) {
  const { proposal, message } = await approveRuntimePatch(sessionId, patchId);
  return {
    patchId,
    status: proposal.status,
    message,
    authority: "mini_hivo_runtime",
    reconciliationSource: "mini_hivo_runtime",
    durableEventIds: [] as string[],
  };
}

export async function rejectRuntimePatchViaRust(sessionId: string, patchId: string) {
  const { proposal, message } = await rejectRuntimePatch(sessionId, patchId);
  return { patchId, status: proposal.status, message };
}

export async function getTasksForSession(sessionId: string): Promise<Task[]> {
  return (await getRuntimeSession(sessionId)).tasks;
}

const AGENT_STATUS: Record<string, AgentStatus["status"]> = {
  queued: "idle", running: "running", completed: "done", blocked: "blocked", failed: "blocked",
};

export async function getAgentStatuses(sessionId: string): Promise<AgentStatus[]> {
  return (await getRuntimeSession(sessionId)).agentWorkStatuses.map((agent, index) => ({
    id: `${sessionId}:${index}`,
    sessionId,
    name: agent.agentName,
    status: AGENT_STATUS[agent.status] ?? "idle",
    ...(agent.summary ? { detail: agent.summary } : {}),
  }));
}

// ---------------------------------------------------------------------------------------------------------------------
// Model providers
// ---------------------------------------------------------------------------------------------------------------------

const CLOUD_PRESETS: ReadonlySet<string> = new Set(["openai", "groq", "nvidia", "openrouter", "cerebras", "gemini", "deepseek"]);
const PRESET_HOSTS: Readonly<Record<string, string>> = {
  "api.openai.com": "openai", "api.groq.com": "groq", "integrate.api.nvidia.com": "nvidia", "openrouter.ai": "openrouter",
  "api.cerebras.ai": "cerebras", "generativelanguage.googleapis.com": "gemini", "api.deepseek.com": "deepseek",
};
// The runtime treats its "openai" preset as the generic OpenAI-compatible slot, so custom endpoints are saved there.
const GENERIC_PRESET = "openai";

function hostPreset(baseUrl: string): string | undefined {
  try {
    const { hostname } = new URL(baseUrl);
    return Object.hasOwn(PRESET_HOSTS, hostname) ? PRESET_HOSTS[hostname] : undefined;
  } catch {
    return undefined;
  }
}

function presetFor(config: ModelProviderConfigInput): string | undefined {
  if (config.providerType !== "openai_compatible") return undefined;
  const named = [config.id, config.providerName].map((value) => value.trim().toLowerCase().replace(/[\s-]+/g, "_"));
  return named.find((value) => CLOUD_PRESETS.has(value)) ?? hostPreset(config.baseUrl) ?? GENERIC_PRESET;
}

function probeInput(config: ModelProviderConfigInput): ProbeProviderModelsInput {
  const preset = presetFor(config);
  return {
    provider_type: config.providerType,
    base_url: config.baseUrl,
    ...(preset ? { preset } : {}),
    ...(config.apiKey ? { api_key: config.apiKey } : {}),
    ...(config.selectedModel ? { selected_model: config.selectedModel } : {}),
  };
}

function probeModels(config: ModelProviderConfigInput): Promise<ProviderModelProbe> {
  return withRuntimeClient((client) => client.probeProviderModels(probeInput(config)));
}

function hasModel(models: ProviderModelProbe["models"], selected: string): boolean {
  const wanted = selected.trim().toLowerCase();
  return models.some((model) => {
    const id = model.id.toLowerCase();
    return id === wanted || (!wanted.includes(":") && id === `${wanted}:latest`);
  });
}

export async function listAvailableModels(config: ModelProviderConfigInput): Promise<ModelInfo[]> {
  const probe = await probeModels(config);
  if (!probe.valid) throw new Error(probe.error ?? "The provider did not return a model list.");
  return probe.models.map((model) => ({
    id: model.id,
    name: model.name,
    providerId: config.id,
    isLocal: model.is_local,
    ...(model.supports_tools === undefined ? {} : { supportsTools: model.supports_tools }),
  }));
}

function describedConfig(config: ModelProviderConfigInput, apiKeyConfigured: boolean): Omit<ModelProviderConfig, "isValid"> {
  return {
    id: config.id,
    providerType: config.providerType,
    providerName: config.providerName,
    baseUrl: config.baseUrl,
    selectedModel: config.selectedModel,
    ...(config.routerModel ? { routerModel: config.routerModel } : {}),
    ...(config.verifierModel ? { verifierModel: config.verifierModel } : {}),
    ...(config.embeddingModel ? { embeddingModel: config.embeddingModel } : {}),
    apiKeyConfigured,
  };
}

export async function validateModelProvider(config: ModelProviderConfigInput): Promise<ModelProviderConfig> {
  const probe = await probeModels(config);
  const missing = probe.valid && Boolean(config.selectedModel) && probe.models.length > 0 && !hasModel(probe.models, config.selectedModel);
  const error = missing ? `Model ${config.selectedModel} is not available from this provider.` : probe.error;
  return {
    ...describedConfig(config, Boolean(config.apiKey)),
    isValid: probe.valid && !missing,
    lastValidatedAt: new Date().toISOString(),
    ...(error ? { lastValidationError: error } : {}),
  };
}

export async function saveModelProviderConfig(config: ModelProviderConfigInput): Promise<ModelProviderConfig> {
  const preset = presetFor(config);
  const storeKey = Boolean(config.apiKey) && preset !== undefined;
  // Refuse before changing anything, so a rejected key never leaves half-applied settings behind.
  if (storeKey && !isTauriDesktop()) throw new Error("Provider secrets can only be changed in the desktop app.");
  if (storeKey && hostPreset(config.baseUrl) !== preset) {
    throw new Error("API keys can only be saved for the built-in provider endpoints.");
  }
  const settings: Record<string, string> = config.providerType === "ollama"
    ? { ollama_base_url: config.baseUrl, worker_model: config.selectedModel }
    : { cloud_base_url: config.baseUrl, cloud_model: config.selectedModel };
  if (preset) settings.cloud_preset = preset;
  await withRuntimeClient((client) => client.saveProviderSettings(settings));
  // The key goes to the native vault, which hands it to the runtime; it is never stored with the settings.
  if (storeKey && preset && config.apiKey) await saveProviderSecret(preset, config.apiKey);
  return validateModelProvider(config);
}

const text = (value: unknown): string | undefined => typeof value === "string" && value ? value : undefined;
const record = (value: unknown): Record<string, unknown> | undefined =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;

/** The local Ollama worker is the provider every mode uses; a configured cloud planner appears as the router model. */
export async function getModelProviderConfig(): Promise<ModelProviderConfig | null> {
  const settings = await withRuntimeClient((client) => client.getProviderSettings());
  const ollama = record(settings.ollama);
  const cloud = record(settings.cloud_planner);
  const baseUrl = text(settings.ollama_base_url) ?? text(ollama?.base_url);
  const selectedModel = text(settings.worker_model) ?? text(ollama?.model);
  if (!baseUrl || !selectedModel) return null;
  const cloudActive = cloud?.configured === true && settings.mode !== "local_only";
  const router = cloudActive ? text(cloud?.model) : undefined;
  // `isValid` says the runtime accepted these settings, not that the endpoint was reached.
  return {
    id: "mini-hivo-ollama",
    providerType: "ollama",
    providerName: "Ollama",
    baseUrl,
    selectedModel,
    ...(router ? { routerModel: router } : {}),
    apiKeyConfigured: cloudActive,
    isValid: true,
  };
}

export async function clearModelProviderConfig(): Promise<void> {
  const settings = await withRuntimeClient(async (client) => {
    const current = await client.getProviderSettings();
    await client.saveProviderSettings({ mode: "local_only" });
    return current;
  });
  if (!isTauriDesktop() || !Array.isArray(settings.keys_saved)) return;
  for (const preset of settings.keys_saved) {
    if (typeof preset === "string") await deleteProviderSecret(preset);
  }
}

// ---------------------------------------------------------------------------------------------------------------------
// Desktop shell
// ---------------------------------------------------------------------------------------------------------------------

export function openExternalTarget(target: string): Promise<void> {
  return openExternalSafe(target);
}

export async function restartWithLatestCode(): Promise<void> {
  window.location.reload();
}

export async function getCodeFreshnessStatus(runtimeStartedAt?: string): Promise<CodeFreshnessStatus> {
  return {
    status: "unknown",
    desktopStartedAt: startedAt,
    ...(runtimeStartedAt ? { runtimeStartedAt } : {}),
    staleFiles: [],
    reason: "Mini Hivo Studio does not track whether its source changed after launch.",
  };
}
