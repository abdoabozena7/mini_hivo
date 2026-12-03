import type {
  AgentRiskRef, AgentRuntimeSession, AgentRuntimeSwarmNode, AgentWorkJournalEntry, AgentWorkStatus,
  EvidenceRef, PatchChangeStats, ProviderFailureDetails, RunMode, WorkerSpec, WorkOrder,
} from "@hivo/protocol";
import type { CheckpointRecord, WorkspaceCommandResult } from "../../api/client";
import { openExternalSafe } from "../../api/tauriBridge";
import type { RunAgentActivity } from "../../features/activity/ActivityDrawer";
import { activityObject, activityString } from "../../features/activity/AdvancedTracingView";
import type { PendingClarification } from "../../features/activity/ApprovalAndClarificationCards";
import type { CheckpointSummary } from "../../features/files/FileAndDiffDrawer";
import { CLOUD_PRESETS } from "../../features/settings/SettingsAndMemoryModal";
import type { CloudPreset, StudioModelSettings } from "../../features/settings/SettingsAndMemoryModal";
import { AGENT_ACTIVITY_STATES, VERIFICATION_STATUSES } from "../../protocol/types";
import type {
  ApprovalRequestRecord, JsonObject, JsonValue, PlanSnapshot, PlanTaskItem, ServerEventEnvelope,
  SlashCommandSpec, VerificationStatus,
} from "../../protocol/types";
import { studioCommandAvailability } from "../../store/studioStore";
import type { StudioState } from "../../store/studioStore";
import type { ReasoningTimelineItem } from "../reasoningTimeline";

export const DEFAULT_COMPOSER_SCALE = 0.78;
export const MIN_COMPOSER_SCALE = 0.55;
export const MAX_COMPOSER_SCALE = 1.35;
export const COMPOSER_SCALE_STEP = 0.1;
export const DEFAULT_SIDEBAR_WIDTH = 320;
export const MIN_SIDEBAR_WIDTH = 248;
export const MAX_SIDEBAR_WIDTH = 520;
export const COLLAPSED_SIDEBAR_WIDTH = 72;

export const DEFAULT_MODEL_SETTINGS: StudioModelSettings = {
  cloud_preset: null,
  ollama_base_url: "http://127.0.0.1:11434",
  worker_model: "qwen2.5-coder:3b",
};

export function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function str(value: JsonValue | undefined): string | undefined {
  return typeof value === "string" ? value : undefined;
}

function normalizePreset(value: string | undefined): CloudPreset | undefined {
  if (!value) return undefined;
  const key = value.trim().toLowerCase().replace(/-/g, "_");
  if (key === "ollama" || key === "local" || key === "local_only") return "local_only";
  return CLOUD_PRESETS.find((preset) => preset === key);
}

function jsonObject(value: JsonValue | undefined): JsonObject | undefined {
  return value && typeof value === "object" && !Array.isArray(value) ? value : undefined;
}

export type ModelSettings = StudioModelSettings & { cloud_base_url?: string };

export function modelSettingsFrom(raw: JsonObject): ModelSettings {
  const cloud = jsonObject(raw.cloud_planner ?? raw.orchestrator);
  const ollama = jsonObject(raw.ollama);
  const preset = str(raw.cloud_preset) ?? str(raw.orchestrator_provider) ?? str(raw.preset) ?? str(raw.provider);
  return {
    cloud_preset: raw.mode === "local_only" ? "local_only" : normalizePreset(preset) ?? null,
    cloud_model: str(cloud?.model) ?? str(raw.cloud_model) ?? str(raw.orchestrator_model),
    cloud_configured: cloud?.configured === true,
    cloud_base_url: str(cloud?.base_url) ?? str(raw.cloud_base_url),
    ollama_base_url: str(raw.ollama_base_url) ?? str(ollama?.base_url) ?? str(raw.ollama_url) ?? DEFAULT_MODEL_SETTINGS.ollama_base_url,
    worker_model: str(raw.worker_model) ?? str(ollama?.model) ?? str(raw.ollama_model) ?? DEFAULT_MODEL_SETTINGS.worker_model,
  };
}

export function verificationOverall(
  checks: readonly { status: VerificationStatus }[],
  runStatus: string,
): VerificationStatus | undefined {
  if (runStatus === "already_verified") return "already_verified";
  if (checks.length === 0) return undefined;
  const statuses = checks.map((check) => check.status);
  if (statuses.includes("verified_failed")) return "verified_failed";
  if (statuses.includes("verification_unavailable")) return "verification_unavailable";
  if (statuses.includes("running")) return "running";
  if (statuses.includes("not_run")) return "not_run";
  return statuses.every((status) => status === "already_verified") ? "already_verified" : "verified_passed";
}

export function checkpointSummary(record: CheckpointRecord): CheckpointSummary {
  return {
    checkpoint_id: record.checkpoint_id,
    label: record.label ?? record.summary ?? record.checkpoint_id,
    created_at: record.created_at ?? "",
    paths: record.paths ?? record.files ?? record.target_files,
    user_modified_paths: record.user_modified_paths,
  };
}

export interface PlanDraft {
  planId: string;
  baseHash: string;
  edits: number;
  tasks: PlanTaskItem[];
}

export function planWithDraft(plan: PlanSnapshot | null, draft: PlanDraft | null): PlanSnapshot | null {
  if (!plan || !draft || draft.planId !== plan.plan_id || draft.baseHash !== plan.plan_hash) return plan;
  return { ...plan, tasks: draft.tasks, revision: plan.revision + draft.edits, approved: false };
}

export function formatTerminalResult(result: WorkspaceCommandResult) {
  return [
    `$ ${result.command}`, `cwd: ${result.cwd}`,
    `risk: ${result.risk} | status: ${result.status}${result.exit_code === null ? "" : ` | exit ${result.exit_code}`}`,
    result.message, result.stdout, result.stderr,
  ].filter(Boolean).join("\n");
}

export function allowedExternalUrl(target: string) {
  if (!/^https?:\/\//i.test(target) || /[\s\u0000-\u001f\u007f]/.test(target)) return null;
  try {
    const url = new URL(target);
    return (url.protocol === "https:" || (url.protocol === "http:" && url.hostname === "127.0.0.1")) &&
      !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

export async function openAllowedExternal(target: string) {
  const url = allowedExternalUrl(target);
  if (!url) throw new Error("Only HTTPS and local preview links without embedded credentials can be opened.");
  await openExternalSafe(url);
}

export type ExplorerEntry = { path: string; isDir: boolean };
export const EMPTY_FILES: ExplorerEntry[] = [];
export const EMPTY_AGENT_PANEL: AgentSidePanelModel = { agents: [], backgroundJobs: [] };

export function approvalIsCurrent(approval: ApprovalRequestRecord, state: StudioState) {
  return approval.status === "pending" && (state.runId === null || state.runId === approval.run_id);
}

export function clarificationIsCurrent(clarification: PendingClarification, state: StudioState) {
  return (!clarification.status || clarification.status === "pending") &&
    (state.runId === null || clarification.run_id === undefined || clarification.run_id === state.runId);
}

export function commandAvailability(spec: SlashCommandSpec, state: StudioState) {
  const availability = studioCommandAvailability(spec, state);
  return availability.enabled && spec.command === "/resume" && state.runStatus !== "paused"
    ? { enabled: false as const, disabledReason: "The run is not paused." }
    : availability;
}

export type FileReference = {
  path: string;
  line: number;
  lineEnd?: number;
};

export type ActiveFileReference = FileReference & {
  content: string;
  status: "loading" | "ready" | "failed";
  error?: string;
};
export type FileTreeNode = {
  key: string;
  name: string;
  path: string;
  isDir: boolean;
  children: FileTreeNode[];
};
export const starterPrompts = [
  "Explain this project to me",
  "Analyze the workspace and suggest the safest first change"
];

export function flattenReasoningTimelineItems(
  items: ReasoningTimelineItem[],
  expandedIds: Set<string>,
  depth = 0
): Array<{ item: ReasoningTimelineItem; depth: number }> {
  const result: Array<{ item: ReasoningTimelineItem; depth: number }> = [];
  for (const item of items) {
    result.push({ item, depth });
    if (expandedIds.has(item.id)) {
      result.push(...flattenReasoningTimelineItems(item.children, expandedIds, depth + 1));
    }
  }
  return result;
}

export function limitTimelineRows<T>(rows: T[], limit: number) {
  if (rows.length <= limit) return rows;
  return [rows[0]!, ...rows.slice(-(limit - 1))];
}

export function formatReasoningItemMeta(item: ReasoningTimelineItem, arabic: boolean) {
  const metrics: string[] = [];
  if (item.subtitle) metrics.push(item.subtitle);
  if (item.thoughtCount) metrics.push(arabic ? `تفكير ${item.thoughtCount} مرة` : `Thought ${item.thoughtCount} time(s)`);
  if (item.fileCount) metrics.push(arabic ? `عرض ${item.fileCount} ملف` : `Viewed ${item.fileCount} file(s)`);
  if (item.commandCount) metrics.push(arabic ? `شغّل ${item.commandCount} أمر` : `Ran ${item.commandCount} command(s)`);
  return metrics.join(" | ") || item.summary;
}

export function formatElapsedSince(startedAt: string | undefined, now: number) {
  const parsed = startedAt ? Date.parse(startedAt) : Number.NaN;
  if (!Number.isFinite(parsed)) return "0s";
  const elapsedSeconds = Math.max(0, Math.floor((now - parsed) / 1_000));
  if (elapsedSeconds < 60) return `${elapsedSeconds}s`;
  const minutes = Math.floor(elapsedSeconds / 60);
  return `${minutes}m ${String(elapsedSeconds % 60).padStart(2, "0")}s`;
}

export type ThoughtChainStatus = AgentRuntimeSwarmNode["status"];

export type ThoughtChainRow = {
  id: string;
  title: string;
  subtitle: string;
  summary: string;
  prompt?: string;
  status: ThoughtChainStatus;
  thoughtCount: number;
  fileNames: string[];
  commandCount: number;
  children: ThoughtChainRow[];
};

export function buildThoughtChainRows(session: AgentRuntimeSession): ThoughtChainRow[] {
  const activityProjection = getRunActivityProjection(session);
  if (activityProjection?.durableRows.length) {
    return activityProjection.durableRows.slice(-12).map((row) => ({
      id: `activity:${row.id}`,
      title: row.title,
      subtitle: row.kind.replaceAll("_", " "),
      summary: row.summary,
      status: mapActivityStatusToThoughtStatus(row.status),
      thoughtCount: row.kind === "thought" || row.kind === "split" ? 1 : 0,
      fileNames: [],
      commandCount: row.kind === "command" ? 1 : 0,
      children: []
    }));
  }
  const recursiveTree = session.recursiveSwarmRunState?.tree;
  if (recursiveTree?.nodes?.length) {
    if (recursiveTree.nodes.length > 80) {
      return buildCompactThoughtRowsFromNodes(session, recursiveTree.nodes);
    }
    const byParent = new Map<string, AgentRuntimeSwarmNode[]>();
    const byId = new Map(recursiveTree.nodes.map((node) => [node.id, node]));
    for (const node of recursiveTree.nodes) {
      if (!node.parentId) continue;
      const children = byParent.get(node.parentId) ?? [];
      children.push(node);
      byParent.set(node.parentId, children);
    }
    for (const children of byParent.values()) {
      children.sort(compareThoughtNodes);
    }
    const root = byId.get(recursiveTree.rootId) ?? recursiveTree.nodes[0];
    if (root) {
      return [buildThoughtRowFromNode(session, root, byParent, new Set(), true)];
    }
  }
  const swarm = session.swarmState;
  if (swarm?.nodes.length) {
    if (swarm.nodes.length > 80) {
      return buildCompactThoughtRowsFromNodes(session, swarm.nodes);
    }
    const byParent = new Map<string, AgentRuntimeSwarmNode[]>();
    const byId = new Map(swarm.nodes.map((node) => [node.id, node]));
    for (const node of swarm.nodes) {
      if (!node.parentId) continue;
      const children = byParent.get(node.parentId) ?? [];
      children.push(node);
      byParent.set(node.parentId, children);
    }
    for (const children of byParent.values()) {
      children.sort(compareThoughtNodes);
    }
    const root = byId.get(swarm.rootId) ?? swarm.nodes[0];
    if (root) {
      return [buildThoughtRowFromNode(session, root, byParent, new Set(), true)];
    }
  }
  return session.progressEvents.slice(-8).map((event) => ({
    id: `progress:${event.id}`,
    title: event.taskTitle ?? event.stage.replaceAll("_", " "),
    subtitle: event.agentName ? `${event.agentName} | ${event.stage}` : event.stage.replaceAll("_", " "),
    summary: event.summary,
    status: mapProgressStatusToThoughtStatus(event.status),
    thoughtCount: 1,
    fileNames: event.targetFiles,
    commandCount: /command/i.test(`${event.taskTitle ?? ""} ${event.summary}`) ? 1 : 0,
    children: []
  }));
}

export function buildThoughtRowFromNode(
  session: AgentRuntimeSession,
  node: AgentRuntimeSwarmNode,
  byParent: Map<string, AgentRuntimeSwarmNode[]>,
  seen: Set<string>,
  root = false
): ThoughtChainRow {
  if (seen.has(node.id)) {
    return {
      id: node.id,
      title: node.name,
      subtitle: `${node.name} | ${node.role}`,
      summary: "Cycle detected while projecting the recursive chain.",
      status: "blocked",
      thoughtCount: 1,
      fileNames: [],
      commandCount: 0,
      children: []
    };
  }
  const nextSeen = new Set(seen);
  nextSeen.add(node.id);
  const childNodes = byParent.get(node.id) ?? [];
  const children = childNodes.map((child) => buildThoughtRowFromNode(session, child, byParent, nextSeen));
  const descendantRows = collectThoughtDescendants(children);
  const fileNames = uniqueThoughtValues([
    ...node.targetFiles,
    ...node.changedFiles,
    ...node.ownedPaths,
    ...descendantRows.flatMap((row) => row.fileNames)
  ]);
  const directThoughtCount = isThoughtAgentNode(node) ? 1 : 0;
  const thoughtCount = Math.max(1, directThoughtCount + descendantRows.filter((row) => row.thoughtCount > 0).length);
  const commandCount = root ? session.commandRequests.length + session.commandExecutions.length : commandCountForNode(session, node);
  return {
    id: node.id,
    title: node.name,
    subtitle: `${node.name} | ${node.role} | ${humanizeSwarmNodeStatus(node.status)}`,
    summary: node.currentAction ?? node.summary ?? node.objective,
    prompt: node.taskPrompt ?? node.prompt,
    status: node.status,
    thoughtCount,
    fileNames,
    commandCount,
    children
  };
}

export function flattenThoughtRows(rows: ThoughtChainRow[], expandedIds: Set<string>, depth = 0): Array<{ row: ThoughtChainRow; depth: number }> {
  const result: Array<{ row: ThoughtChainRow; depth: number }> = [];
  for (const row of rows) {
    result.push({ row, depth });
    if (expandedIds.has(row.id)) {
      result.push(...flattenThoughtRows(row.children, expandedIds, depth + 1));
    }
  }
  return result;
}

export function collectThoughtDescendants(rows: ThoughtChainRow[]): ThoughtChainRow[] {
  return rows.flatMap((row) => [row, ...collectThoughtDescendants(row.children)]);
}

export function countThoughtRows(rows: ThoughtChainRow[], cap = Number.POSITIVE_INFINITY): number {
  let count = 0;
  const stack = [...rows];
  while (stack.length && count < cap) {
    const row = stack.pop()!;
    count += 1;
    stack.push(...row.children);
  }
  return count;
}

export function formatThoughtMetricLabel(row: ThoughtChainRow) {
  const parts = [`Thought ${Math.max(1, row.thoughtCount)} time(s)`];
  if (row.fileNames.length) parts.push(`Viewed ${row.fileNames.length} file(s)`);
  if (row.commandCount) parts.push(`Ran ${row.commandCount} command(s)`);
  return parts.join(", ");
}

export function compareThoughtNodes(left: AgentRuntimeSwarmNode, right: AgentRuntimeSwarmNode) {
  return thoughtStatusRank(left.status) - thoughtStatusRank(right.status)
    || thoughtKindRank(left.kind) - thoughtKindRank(right.kind)
    || left.name.localeCompare(right.name)
    || left.id.localeCompare(right.id);
}

export function thoughtStatusRank(status: ThoughtChainStatus) {
  if (status === "running") return 0;
  if (status === "queued") return 1;
  if (status === "blocked" || status === "failed") return 2;
  if (status === "idle") return 3;
  return 4;
}

export function thoughtKindRank(kind: AgentRuntimeSwarmNode["kind"]) {
  if (kind === "root") return 0;
  if (kind === "group") return 1;
  if (kind === "coordinator" || kind === "splitter") return 2;
  if (kind === "worker" || kind === "specialist" || kind === "executor" || kind === "task_agent") return 3;
  if (kind === "collector" || kind === "aggregator") return 4;
  if (kind === "gate" || kind === "goal_keeper") return 5;
  return 6;
}

export function isThoughtAgentNode(node: AgentRuntimeSwarmNode) {
  return node.kind !== "group" && node.kind !== "work_item" && node.kind !== "gate";
}

export function commandCountForNode(session: AgentRuntimeSession, node: AgentRuntimeSwarmNode) {
  const needles = [node.id, node.name, node.role, ...node.workItemRefs].filter(Boolean).map((value) => value.toLowerCase());
  if (!needles.length) return 0;
  const records = [...session.commandRequests, ...session.commandExecutions];
  return records.filter((record) => {
    const haystack = [
      "command" in record ? String(record.command) : "",
      "reason" in record ? String(record.reason) : "",
      "message" in record ? String(record.message ?? "") : ""
    ].join(" ").toLowerCase();
    return needles.some((needle) => haystack.includes(needle));
  }).length;
}

export function mapProgressStatusToThoughtStatus(status: AgentRuntimeSession["progressEvents"][number]["status"]): ThoughtChainStatus {
  if (status === "completed") return "completed";
  if (status === "blocked") return "blocked";
  if (status === "failed") return "failed";
  if (status === "queued") return "queued";
  return "running";
}

export function mapActivityStatusToThoughtStatus(status: NonNullable<NonNullable<AgentRuntimeSession["swarmState"]>["activityProjection"]>["durableRows"][number]["status"]): ThoughtChainStatus {
  if (status === "completed") return "completed";
  if (status === "blocked") return "blocked";
  if (status === "failed") return "failed";
  if (status === "queued") return "queued";
  return "running";
}

export function getRunActivityProjection(session: AgentRuntimeSession) {
  return session.swarmState?.activityProjection ?? session.recursiveSwarmRunState?.activityProjection;
}

export function hasActiveThoughtRows(rows: ThoughtChainRow[]) {
  const stack = [...rows];
  let visited = 0;
  while (stack.length && visited < 80) {
    const row = stack.pop()!;
    visited += 1;
    if (row.status === "queued" || row.status === "running" || row.status === "idle") return true;
    stack.push(...row.children);
  }
  return false;
}

export function buildCompactThoughtRowsFromNodes(session: AgentRuntimeSession, nodes: AgentRuntimeSwarmNode[]): ThoughtChainRow[] {
  const ranked = [...nodes]
    .sort(compareThoughtNodes)
    .slice(0, 12);
  const totalFiles = uniqueThoughtValues(nodes.flatMap((node) => [...node.targetFiles, ...node.changedFiles, ...node.ownedPaths]));
  return ranked.map((node, index) => ({
    id: `compact:${node.id}`,
    title: node.name,
    subtitle: `${node.name} | ${node.role} | ${humanizeSwarmNodeStatus(node.status)}`,
    summary: node.currentAction ?? node.summary ?? node.objective,
    prompt: node.taskPrompt ?? node.prompt,
    status: node.status,
    thoughtCount: index === 0 ? Math.max(1, nodes.filter(isThoughtAgentNode).length) : 1,
    fileNames: index === 0 ? totalFiles : uniqueThoughtValues([...node.targetFiles, ...node.changedFiles, ...node.ownedPaths]),
    commandCount: index === 0 ? session.commandRequests.length + session.commandExecutions.length : commandCountForNode(session, node),
    children: []
  }));
}

export function humanizeSwarmNodeStatus(status: ThoughtChainStatus) {
  if (status === "completed") return "Done";
  return status.replaceAll("_", " ");
}

export function truncateThoughtText(value: string, max: number) {
  return value.length > max ? `${value.slice(0, max - 3).trimEnd()}...` : value;
}

export function uniqueThoughtValues(values: string[]) {
  return [...new Set(values.map((value) => value.trim()).filter(Boolean))];
}

export function isProbablyDuplicateOutcomeSummary(summary: string, latestAssistantMessage: string) {
  const left = normalizeOutcomeSummaryText(summary);
  const right = normalizeOutcomeSummaryText(latestAssistantMessage);
  if (!left || !right) return false;
  if (left === right) return true;
  const sharedPrefixLength = Math.min(180, left.length, right.length);
  if (sharedPrefixLength < 80) return false;
  const leftPrefix = left.slice(0, sharedPrefixLength);
  const rightPrefix = right.slice(0, sharedPrefixLength);
  return left.includes(rightPrefix) || right.includes(leftPrefix);
}

export function normalizeOutcomeSummaryText(value: string) {
  return value
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[`*_#|]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

export function getSessionPatchStats(session: AgentRuntimeSession): PatchChangeStats[] {
  if (session.runSummary?.filesChanged.length) return session.runSummary.filesChanged;
  const progressStats = session.progressEvents.flatMap((event) => event.patchStats ?? []);
  if (progressStats.length) return mergePatchStats(progressStats);
  return mergePatchStats(session.patchProposals.flatMap((proposal) => computePatchStats(proposal.unifiedDiff, proposal.filesChanged)));
}

export function computePatchStats(
  unifiedDiff: string,
  filesChanged: Array<{ path: string; changeType: PatchChangeStats["changeType"] }>
): PatchChangeStats[] {
  const stats = new Map<string, PatchChangeStats>();
  for (const file of filesChanged) {
    stats.set(file.path, { path: file.path, added: 0, removed: 0, changeType: file.changeType });
  }
  let currentPath = filesChanged[0]?.path;
  for (const line of unifiedDiff.split("\n")) {
    if (line.startsWith("diff --git ")) {
      const match = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      currentPath = match?.[2] ?? currentPath;
      if (currentPath && !stats.has(currentPath)) {
        stats.set(currentPath, { path: currentPath, added: 0, removed: 0, changeType: "modify" });
      }
      continue;
    }
    if (line.startsWith("+++ b/")) {
      currentPath = line.slice("+++ b/".length);
      if (!stats.has(currentPath)) {
        stats.set(currentPath, { path: currentPath, added: 0, removed: 0, changeType: "modify" });
      }
      continue;
    }
    if (!currentPath) continue;
    const target = stats.get(currentPath) ?? { path: currentPath, added: 0, removed: 0, changeType: "modify" as const };
    if (line.startsWith("+") && !line.startsWith("+++")) target.added = (target.added ?? 0) + 1;
    if (line.startsWith("-") && !line.startsWith("---")) target.removed = (target.removed ?? 0) + 1;
    stats.set(currentPath, target);
  }
  return [...stats.values()];
}

export function mergePatchStats(stats: PatchChangeStats[]) {
  const merged = new Map<string, PatchChangeStats>();
  for (const stat of stats) {
    const current = merged.get(stat.path);
    merged.set(stat.path, {
      path: stat.path,
      changeType: stat.changeType,
      added: typeof stat.added === "number" || typeof current?.added === "number" ? (current?.added ?? 0) + (stat.added ?? 0) : undefined,
      removed: typeof stat.removed === "number" || typeof current?.removed === "number" ? (current?.removed ?? 0) + (stat.removed ?? 0) : undefined
    });
  }
  return [...merged.values()];
}

export type AgentContractView = {
  id: string;
  name: string;
  role: string;
  status: "idle" | "running" | "completed" | "blocked" | "failed";
  objective: string;
  currentAction: string;
  ownedPaths: string[];
  forbiddenPaths: string[];
  allowedActions: string[];
  stopConditions: string[];
  integrationNotes: string[];
  recentActions: string[];
  changedFiles: string[];
  commandsRun: string[];
  testsRun: string[];
  decisionsMade: string[];
  evidenceRefs: EvidenceRef[];
  riskRefs: AgentRiskRef[];
  workJournal: AgentWorkJournalEntry[];
  riskLevel: "low" | "medium" | "high";
  blockers: string[];
  diffLabel: string;
};

export type AgentSidePanelAgentView = {
  id: string;
  name: string;
  role: string;
  color: string;
  status: AgentContractView["status"];
  currentAction: string;
  diffLabel: string;
  updatedAt?: string;
  changedFiles: string[];
  commandsRun: string[];
  recentActions: string[];
  workJournal: AgentWorkJournalEntry[];
  objective: string;
  assignedPrompt?: string;
  tasks: string[];
  targetFiles: string[];
  traceEntries: Array<{
    id: string;
    title: string;
    summary: string;
    meta?: string;
    status: "running" | "completed" | "blocked" | "failed";
  }>;
};

export type AgentSidePanelModel = {
  agents: AgentSidePanelAgentView[];
  backgroundJobs: AgentRuntimeSession["backgroundJobs"];
};
export function buildAgentSidePanel(session: AgentRuntimeSession): AgentSidePanelModel {
  const workerSpecs = session.orchestration?.assignmentPlan?.workerSpecs ?? [];
  const workOrders = session.orchestration?.workOrders ?? [];
  const artifactHandoffs = session.orchestration?.artifactHandoffs ?? [];
  const contracts = getAgentContracts(session);
  const workers = contracts.filter((agent) => !isCoordinatorLikeAgent(agent.name, agent.role));
  const agents = (workers.length ? workers : contracts).map((agent) => {
    const workerSpec = workerSpecs.find((spec) =>
      spec.roleTitle === agent.role
      || spec.objective === agent.objective
      || spec.id === agent.id
    );
    const workOrder = workOrders.find((order) =>
      order.agentName === agent.name
      || order.dynamicRole === agent.role
      || order.objective === agent.objective
    );
    const handoffs = artifactHandoffs.filter((handoff) =>
      handoff.roleTitle === agent.role
      || handoff.workerId === workerSpec?.id
      || handoff.summary === agent.objective
    );
    return {
      id: agent.id,
      name: prettyAgentName(agent.name),
      role: agent.role,
      color: colorForAgent(agent.id),
      status: agent.status,
      currentAction: agent.currentAction,
      diffLabel: agent.diffLabel,
      updatedAt: agent.workJournal.at(-1)?.timestamp,
      changedFiles: agent.changedFiles,
      commandsRun: agent.commandsRun,
      recentActions: agent.recentActions,
      workJournal: agent.workJournal,
      objective: workOrder?.objective ?? workerSpec?.objective ?? agent.objective,
      assignedPrompt: buildAssignedPrompt(workerSpec, workOrder),
      tasks: workerSpec?.tasks ?? (workOrder ? [workOrder.objective, ...workOrder.acceptanceCriteria] : []),
      targetFiles: workerSpec?.targetFiles ?? workOrder?.requiredArtifacts ?? agent.changedFiles,
      traceEntries: buildAgentTraceEntries(agent, handoffs)
    };
  });
  return {
    agents,
    backgroundJobs: session.backgroundJobs ?? []
  };
}

export function getAgentContracts(session: AgentRuntimeSession): AgentContractView[] {
  const agentRuns = session.orchestration?.agentRuns ?? [];
  if (agentRuns.length) {
    return agentRuns.map((agent) => ({
      id: agent.id,
      name: agent.displayName ?? agent.agentName,
      role: agent.roleTitle ?? agent.role,
      status: agent.status,
      objective: agent.objective ?? session.userPrompt,
      currentAction: agent.currentAction ?? agent.currentTask ?? "Not reported yet.",
      ownedPaths: agent.ownedPaths ?? [],
      forbiddenPaths: agent.forbiddenPaths ?? [],
      allowedActions: agent.allowedActions ?? [],
      stopConditions: agent.stopConditions ?? [],
      integrationNotes: agent.integrationNotes ?? [],
      recentActions: agent.recentActions ?? (agent.lastEvent ? [agent.lastEvent] : []),
      changedFiles: agent.changedFiles ?? [],
      commandsRun: agent.commandsRun ?? [],
      testsRun: agent.testsRun ?? [],
      decisionsMade: agent.decisionsMade ?? [],
      evidenceRefs: agent.evidenceRefs ?? [],
      riskRefs: agent.riskRefs ?? [],
      workJournal: agent.workJournal ?? [],
      riskLevel: agent.riskLevel ?? "medium",
      blockers: agent.blockers ?? [],
      diffLabel: formatPatchTotalsLabel(agent.diffStats?.fileCount, agent.diffStats?.additions, agent.diffStats?.deletions)
    }));
  }

  return (session.agentWorkStatuses ?? []).map((status, index) => ({
    id: `${status.agentName}-${index}`,
    name: status.agentName,
    role: status.role,
    status: mapProgressStatusToAgentStatus(status.status),
    objective: status.objective,
    currentAction: status.summary ?? status.taskTitle,
    ownedPaths: [],
    forbiddenPaths: [],
    allowedActions: [],
    stopConditions: [],
    integrationNotes: [],
    recentActions: [status.taskTitle],
    changedFiles: status.targetFiles,
    commandsRun: [],
    testsRun: [],
    decisionsMade: [],
    evidenceRefs: [],
    riskRefs: [],
    workJournal: [],
    riskLevel: "medium",
    blockers: [],
    diffLabel: formatPatchTotalsLabel(status.targetFiles.length)
  }));
}

export function prettyAgentName(name: string) {
  return name.replace(/Agent$/, "").replace(/([a-z])([A-Z])/g, "$1 $2");
}

export function mapProgressStatusToAgentStatus(status: AgentWorkStatus["status"]): AgentContractView["status"] {
  if (status === "failed") return "failed";
  if (status === "blocked") return "blocked";
  if (status === "completed") return "completed";
  if (status === "running") return "running";
  return "idle";
}

export function humanizeRunMode(mode: RunMode | undefined) {
  switch (mode) {
    case "quick_fix":
      return "Quick fix";
    case "normal_run":
      return "Normal run";
    case "inspect_only":
      return "Explain only";
    case "deep_audit":
      return "Deep local run";
    case "soak_mode":
      return "Soak mode";
    case "paranoid_mode":
      return "Paranoid mode";
    default:
      return "Local run";
  }
}

export function humanizeAgentStatus(status: AgentContractView["status"]) {
  switch (status) {
    case "idle":
      return "Idle";
    case "running":
      return "Running";
    case "completed":
      return "Done";
    case "blocked":
      return "Needs attention";
    case "failed":
      return "Failed";
  }
}

export function buildAgentPanelUpdates(agent: AgentSidePanelAgentView) {
  if (agent.traceEntries.length) {
    return agent.traceEntries.slice(-8).reverse();
  }
  if (agent.workJournal.length) {
    return agent.workJournal.slice(-6).reverse().map((entry) => ({
      id: entry.id,
      title: entry.title,
      summary: entry.summary,
      meta: entry.filePath ? entry.filePath : entry.command ? entry.command : undefined,
      status: mapJournalStatus(entry.status)
    }));
  }

  return agent.recentActions.slice(-4).reverse().map((action, index) => ({
    id: `${agent.id}-recent-${index}`,
    title: action,
    summary: agent.currentAction,
    meta: agent.updatedAt ? formatRelativeDate(agent.updatedAt) : undefined,
    status: agent.status === "failed" ? "failed" : agent.status === "blocked" ? "blocked" : agent.status === "completed" ? "completed" : "running"
  }));
}

export function buildAssignedPrompt(workerSpec: WorkerSpec | undefined, workOrder: WorkOrder | undefined) {
  if (!workerSpec && !workOrder) return undefined;
  const parts = [
    workerSpec?.persona,
    workerSpec?.objective,
    ...(workerSpec?.tasks ?? []),
    ...(workOrder?.acceptanceCriteria ?? [])
  ].filter(Boolean);
  return parts.join(" | ");
}

export function buildAgentTraceEntries(
  agent: AgentContractView,
  handoffs: Array<NonNullable<NonNullable<AgentRuntimeSession["orchestration"]>["artifactHandoffs"]>[number]>
) {
  const journalEntries = agent.workJournal.map((entry) => ({
    id: entry.id,
    title: entry.title,
    summary: entry.summary,
    meta: entry.filePath ? entry.filePath : entry.command ? entry.command : undefined,
      status: mapJournalStatus(entry.status) as "running" | "completed" | "blocked" | "failed"
    }));
  const handoffEntries = handoffs.flatMap((handoff) =>
    handoff.details.map((detail, index) => ({
      id: `${handoff.id}-${index}`,
      title: handoff.summary,
      summary: detail,
      meta: handoff.patchProposalIds[0] ?? handoff.commandRequestIds[0],
      status: "completed" as const
    }))
  );
  return [...journalEntries, ...handoffEntries];
}

export function isCoordinatorLikeAgent(name: string, role: string) {
  return /local run|coordinator|product orchestrator|business orchestrator|engineering orchestrator/i.test(name)
    || /senior coding agent|coordinator|product orchestrator|business orchestrator|engineering orchestrator/i.test(role);
}

export function colorForAgent(agentId: string) {
  const palette = ["#5ea2ff", "#ff8a4c", "#67d58c", "#b27dff", "#ff6b6b", "#ffd166", "#6dd3ce"];
  let hash = 0;
  for (const char of agentId) {
    hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  }
  return palette[hash % palette.length]!;
}
export function mapJournalStatus(status: AgentWorkJournalEntry["status"] | undefined) {
  if (status === "blocked") return "blocked";
  if (status === "failed") return "failed";
  if (status === "completed") return "completed";
  return "running";
}
export function formatPatchTotalsLabel(fileCount?: number, additions?: number, deletions?: number) {
  const filesLabel = typeof fileCount === "number" ? `${fileCount} file(s)` : "File count not reported yet.";
  if (typeof additions === "number" && typeof deletions === "number") {
    return `${filesLabel}, +${additions} -${deletions}`;
  }
  return `${filesLabel}, line diff not reported yet.`;
}

export function clampComposerScale(value: number) {
  if (!Number.isFinite(value)) return DEFAULT_COMPOSER_SCALE;
  return Math.min(MAX_COMPOSER_SCALE, Math.max(MIN_COMPOSER_SCALE, Number(value.toFixed(2))));
}

export function clampSidebarWidth(value: number) {
  if (!Number.isFinite(value)) return DEFAULT_SIDEBAR_WIDTH;
  return Math.min(MAX_SIDEBAR_WIDTH, Math.max(MIN_SIDEBAR_WIDTH, Math.round(value)));
}

export function getProviderCertification(provider: AgentRuntimeSession["providerTelemetry"]) {
  const fallbackModel = provider?.modelName ?? "unknown";
  const certification = provider?.modelCertification;
  const authorModel = certification?.authorModel ?? fallbackModel;
  return {
    authorModel,
    routerModel: certification?.routerModel ?? authorModel,
    verifierModel: certification?.verifierModel ?? fallbackModel,
    status: certification?.status ?? "uncertified",
    reason: certification?.reason,
    certifiedGates: certification?.certifiedGates ?? []
  };
}

export function getReasoningTraceSummary(session: AgentRuntimeSession) {
  const trace = session.latestDecisionPipeline?.reasoningTrace;
  const progress = trace?.progress ?? [];
  const contextOmissions = trace?.contextOmissions ?? [];
  const verificationResults = trace?.verificationResults ?? [];
  const indexReadiness = trace?.indexReadiness
    ? `${trace.indexReadiness.before} -> ${trace.indexReadiness.after}`
    : "not checked";
  const budgetLabel = trace?.budget
    ? `${trace.budget.profile}: ${trace.providerCalls}/${trace.budget.maxProviderCalls} calls`
    : "none";
  return {
    toolRounds: trace?.toolRounds ?? 0,
    evidenceCount: trace?.evidenceRefs?.length ?? 0,
    informationGain: progress.reduce((total, entry) => total + (entry.informationGain ?? 0), 0),
    stagnantRounds: progress.filter((entry) => entry.stagnant).length,
    contextOmissions: contextOmissions.reduce((total, entry) => total + (entry.omittedEvidenceIds?.length ?? 0), 0),
    verifierVerdict: verificationResults.at(-1)?.verdict ?? "none",
    indexReadiness,
    budgetLabel
  };
}
export function isTerminalOrOperatorHeldSession(session: Pick<AgentRuntimeSession, "status" | "lifecycleStage">) {
  return session.status === "completed"
    || session.status === "failed"
    || session.status === "failed_provider"
    || session.status === "blocked"
    || session.status === "needs_approval"
    || session.status === "paused"
    || session.status === "pausing"
    || session.status === "expired"
    || session.lifecycleStage === "BLOCKED"
    || session.lifecycleStage === "FAILED"
    || session.lifecycleStage === "DONE";
}
export function humanSessionStatus(
  session: AgentRuntimeSession | null,
  agentBusy = false,
  connectionState: "connected" | "disconnected" = "connected"
) {
  if (!session) return "Open a workspace to begin";
  if (connectionState === "disconnected" && session.status === "running") return "Live updates disconnected";
  if (agentBusy && !isTerminalOrOperatorHeldSession(session)) return "Working on your request";

  switch (session.nextAction?.kind) {
    case "clarify_plan":
      return "Plan clarification needed";
    case "confirm_plan":
      return "Plan review required";
    case "confirm_preview":
      return "Preview launch pending";
    case "preview_ready":
      return "Preview available";
    case "approve_commands":
      return "Waiting on command approval";
    default:
      break;
  }

  const restoreDisposition = session.taskState?.restoreState?.disposition;
  if (restoreDisposition === "corrupt") return "Restore history is corrupt";
  if (restoreDisposition === "non_restorable") return "Restore unavailable";
  if (restoreDisposition === "reconciliation_required") return "Manual inspection required";
  if (restoreDisposition === "expired") return "Expired";
  if (session.status === "expired") return "Expired";
  if (session.status === "blocked" || session.lifecycleStage === "BLOCKED") {
    return "Needs attention";
  }
  if (session.status === "paused" || session.status === "pausing") return "Paused at checkpoint";
  if (session.status === "resuming") return "Resuming from checkpoint";
  if (session.status === "needs_approval") return "Waiting for operator review";
  if (session.status === "completed") return "Done";
  if (session.status === "running") return "Working on your request";
  if (session.status === "failed_provider") return "Provider failed";
  if (session.status === "failed") return "Run failed";
  return "Session active";
}
export function describeVerificationState(session: AgentRuntimeSession) {
  if (!session.verificationResult) return "No verification record yet.";
  if (session.verificationResult.truthStatus && session.verificationResult.truthStatus !== "verified_passed") {
    const labels = {
      verified_failed: "Verification failed after an executed command.",
      unverified: "Unverified: no completed validation command proves success.",
      not_run_blocked_by_policy: "Unverified: validation was blocked by command policy.",
      not_run_needs_approval: "Unverified: validation needs approval and did not run.",
      not_run_runtime_error: "Unverified: validation did not run because of a runtime error.",
      not_run_missing_command: "Unverified: no validation command was selected."
    } as const;
    return labels[session.verificationResult.truthStatus];
  }
  if (session.verificationResult.truthStatus === "verified_passed") return "Verification passed after an executed validation command.";
  if (session.runToGreen?.status === "blocked" && (session.verificationResult.status === "unavailable" || session.verificationResult.status === "skipped")) {
    return session.runToGreen.blockerReason
      ? `Verification was not started yet: ${session.runToGreen.blockerReason}`
      : "Verification was not started because the run could not continue automatically.";
  }
  if (session.verificationResult.status === "pending" || session.verificationResult.status === "running") return "Verification is still pending.";
  if (session.verificationResult.status === "failed") return "Verification failed; inspect the checks before trusting the output.";
  if (session.verificationResult.status === "unavailable") return "Verification evidence is unavailable; manual inspection is still required.";
  if (session.verificationResult.status === "skipped") return "Verification was skipped; review the reconciliation and diff before trusting the output.";
  return "Verification passed for the recorded checks.";
}
export function describeProviderFailure(failure: ProviderFailureDetails) {
  const stage = failure.stage ? ` at ${failure.stage}` : "";
  return `${failure.failureClass}${stage}, ${failure.attempts} attempt${failure.attempts === 1 ? "" : "s"}, ${formatCount(failure.elapsedMs)}ms`;
}
export function formatOptionalTimestamp(value: string | undefined) {
  if (!value) return "never";
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return value;
  return date.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit"
  });
}

export function formatCount(value: number) {
  return new Intl.NumberFormat().format(value);
}

export function sessionStatusTruth(session: AgentRuntimeSession): { label: string; kind: "running" | "completed" | "blocked" | "failed" } {
  if (session.status === "completed") return { label: "Session completed", kind: "completed" };
  if (session.status === "failed_provider") return { label: "Provider failed", kind: "failed" };
  if (session.status === "failed") return { label: "Session failed", kind: "failed" };
  if (session.status === "expired") return { label: "Session expired", kind: "failed" };
  if (session.status === "blocked") return { label: "Session blocked", kind: "blocked" };
  if (session.status === "paused" || session.status === "pausing") return { label: "Session paused", kind: "blocked" };
  if (session.status === "resuming") return { label: "Session resuming", kind: "running" };
  if (session.status === "needs_approval") return { label: "Review required", kind: "blocked" };
  if (session.status === "running") return { label: "Session running", kind: "running" };
  return { label: `Session ${humanizeRuntimeStatus(session.status)}`, kind: "running" };
}

export function humanizeRuntimeStatus(status: string) {
  switch (status) {
    case "blocked":
      return "needs attention";
    case "failed_provider":
      return "provider failed";
    case "needs_approval":
      return "waiting for review";
    case "completed":
      return "completed";
    case "running":
      return "running";
    case "pausing":
      return "pausing";
    case "paused":
      return "paused at checkpoint";
    case "resuming":
      return "resuming";
    case "failed":
      return "failed";
    case "expired":
      return "expired";
    case "token_expired":
      return "token expired";
    case "unauthorized":
      return "unauthorized";
    case "reconnecting":
      return "reconnecting";
    case "disconnected":
      return "disconnected";
    case "connected":
      return "connected";
    case "created":
      return "created";
    default:
      return humanizeUiStatus(status);
  }
}

export function humanizeLifecycleStage(stage: string) {
  return stage.toLowerCase().replaceAll("_", " ");
}

export function humanizePatchStatus(status: string) {
  return status.replaceAll("_", " ");
}

export function humanizeCommandRequestStatus(status: string) {
  if (status === "requested") return "requested, not executed";
  if (status === "executing") return "running";
  return humanizeUiStatus(status);
}

export function humanizeCommandResultStatus(status: string) {
  return status === "approval_required" ? "approval required" : humanizeUiStatus(status);
}

export function humanizeUiStatus(status: string) {
  if (status === "blocked") return "needs attention";
  return status.replaceAll("_", " ");
}
export function describeCommandExecutionProvenance(execution: AgentRuntimeSession["commandExecutions"][number]) {
  const approval = execution.provenance?.approvalSource ?? "unknown";
  const policy = execution.provenance?.policyDecision ?? "unknown";
  const detection = execution.provenance?.detectionSource ?? "unknown";
  return `approval: ${approval.replaceAll("_", " ")} | policy: ${policy.replaceAll("_", " ")} | detection: ${detection.replaceAll("_", " ")} | cwd: ${execution.cwd}`;
}
export function shouldDescribeBackground(command: string) {
  return /\b(dev|serve|http\.server|vite|next dev|react-scripts start)\b/i.test(command);
}

export function readStoredJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}
export function truncateLabel(value: string, max = 42) {
  return value.length > max ? `${value.slice(0, max - 1)}…` : value;
}

export function pathBasename(targetPath: string) {
  const compact = normalizeWorkspacePath(targetPath).replaceAll("\\", "/").replace(/\/$/, "");
  return compact.split("/").pop() || compact;
}

export function buildFileExplorerTree(files: ExplorerEntry[], filter: string) {
  const normalizedFilter = filter.trim().toLowerCase();
  const root: FileTreeNode = {
    key: ".",
    name: ".",
    path: ".",
    isDir: true,
    children: []
  };
  const nodeMap = new Map<string, FileTreeNode>([[".", root]]);

  const relevantFiles = files
    .filter((entry) => (normalizedFilter ? entry.path.toLowerCase().includes(normalizedFilter) : true))
    .sort((left, right) => left.path.localeCompare(right.path));

  for (const entry of relevantFiles) {
    const parts = entry.path.split("/").filter(Boolean);
    if (!parts.length) continue;
    let currentPath = ".";
    let parent = root;
    for (let index = 0; index < parts.length; index += 1) {
      const name = parts[index]!;
      const nextPath = currentPath === "." ? name : `${currentPath}/${name}`;
      const isLeaf = index === parts.length - 1;
      let node = nodeMap.get(nextPath);
      if (!node) {
        node = {
          key: nextPath,
          name,
          path: nextPath,
          isDir: isLeaf ? entry.isDir : true,
          children: []
        };
        nodeMap.set(nextPath, node);
        parent.children.push(node);
      }
      if (!isLeaf) node.isDir = true;
      parent = node;
      currentPath = nextPath;
    }
  }

  const sortChildren = (nodes: FileTreeNode[]) => {
    nodes.sort((left, right) => {
      if (left.isDir && !right.isDir) return -1;
      if (!left.isDir && right.isDir) return 1;
      return left.name.localeCompare(right.name);
    });
    for (const node of nodes) {
      if (node.children.length) sortChildren(node.children);
    }
  };

  sortChildren(root.children);
  return root.children;
}

export function defaultExpandedExplorerDirs(files: ExplorerEntry[]) {
  const expanded = new Set<string>();
  for (const file of files) {
    const parts = file.path.split("/").filter(Boolean);
    if (parts.length > 1) {
      expanded.add(parts[0]!);
    }
    if (parts.length > 2) {
      expanded.add(`${parts[0]!}/${parts[1]!}`);
    }
  }
  return [...expanded];
}
export function shouldSuggestPlanMode(prompt: string, planModeEnabled: boolean) {
  if (planModeEnabled) return false;
  const compact = prompt.trim();
  if (!compact) return false;
  if (compact.length >= 160) return true;
  return /\b(plan|review|analyze|understand|architecture|approach)\b/i.test(compact)
    || /(خطة|حلل|راجع|افهم|معمارية|اقترح)/.test(compact);
}
export function formatRelativeDate(value: string) {
  const delta = Date.now() - Date.parse(value);
  if (!Number.isFinite(delta)) return "";
  const minutes = Math.floor(delta / 60000);
  if (minutes < 1) return "now";
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d`;
  const weeks = Math.floor(days / 7);
  if (weeks < 5) return `${weeks}w`;
  const months = Math.floor(days / 30);
  return `${months}mo`;
}

export function formatMessageTime(value: string) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "";
  return date.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit"
  });
}
export function normalizeWorkspacePath(targetPath: string) {
  return targetPath.startsWith("\\\\?\\") ? targetPath.slice(4) : targetPath;
}

export function liveFacts(events: readonly ServerEventEnvelope[]) {
  const agents = new Map<string, RunAgentActivity>();
  let phase: string | undefined;
  let status: string | undefined;
  let rationale: string | undefined;
  let tokenUsage: JsonObject | undefined;
  let verificationStatus: VerificationStatus | undefined;
  for (const { type, payload, run_id } of events) {
    if (type === "run.status") {
      phase = activityString(payload.phase) ?? phase;
      status = activityString(payload.status, payload.run_status) ?? status;
    } else if (type === "step.rationale") {
      rationale = activityString(payload.rationale, payload.summary, payload.text) ?? rationale;
      phase = activityString(payload.phase) ?? phase;
    } else if (type === "agent.status") {
      const agent = activityObject(payload.agent) ?? payload;
      const id = activityString(agent.agent_id);
      const reportedState = agent.state ?? agent.status;
      const state = AGENT_ACTIVITY_STATES.find((value) => value === reportedState) ?? (reportedState === "queued" ? "queued" : undefined);
      if (id && state) {
        agents.set(id, {
          agent_id: id, state, run_id,
          name: activityString(agent.name, agent.label, agent.role) ?? agents.get(id)?.name,
          detail: activityString(agent.detail),
          task_id: activityString(agent.task_id),
        });
      }
    } else if (type === "verification.updated") {
      const verification = activityObject(payload.verification) ?? payload;
      verificationStatus = VERIFICATION_STATUSES.find((value) => value === (verification.verification_status ?? verification.status)) ?? verificationStatus;
    }
    tokenUsage = activityObject(payload.token_usage) ?? activityObject(activityObject(payload.message)?.token_usage) ?? tokenUsage;
  }
  return { agents: [...agents.values()], phase, status, rationale, tokenUsage, verificationStatus };
}
