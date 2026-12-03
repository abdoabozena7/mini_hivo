import type {
  AgentLifecycleStage, AgentRun, AgentRunStatus, AgentRuntimeActivityProjection, AgentRuntimeSwarmNode,
  AgentRuntimeSwarmNodeKind, AgentRuntimeSwarmNodeStatus, AgentRuntimeSwarmState, AgentWorkStatus, ApprovalRecord,
  OrchestrationState, RunSummary, RuntimeProgressStatus, TaskGraph, TaskNode, WorkOrder,
} from "@hivo/protocol";
import { accessProfileDefaults } from "@hivo/protocol";
import type { AgentActivity } from "../../api/client";
import type { ToolRecord } from "../../store/studioStore";
import type { VerificationCheckRecord } from "../../protocol/types";
import {
  SWARM_CAPACITY, checkStatusOf, earliest, firstLine, isFailedStatus, needsUser, plural, sum, summaryText, taskPhase, truncate,
  unique,
} from "./core";
import { isViewKind, toolKindOf, toolLabel, toolSummary } from "./timelineAndPipeline";
import { ORCHESTRATOR_NODE_ID } from "./types";
import type { ProjectionContext } from "./types";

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

function agentNodeStatus(agent: AgentActivity, ctx: ProjectionContext): NodeStatus {
  switch (agent.state) {
    case "active": return "running";
    case "waiting": return needsUser(ctx.status) ? "blocked" : "queued";
    case "completed": return "completed";
    default: return "failed";
  }
}

function runNodeStatus(ctx: ProjectionContext): NodeStatus {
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
export function projectSwarm(ctx: ProjectionContext, runSummary: RunSummary | undefined): AgentRuntimeSwarmState | undefined {
  // `ctx.input.agents` is already scoped to the current run by the context builder.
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
function addSwarmStages(ctx: ProjectionContext, nodes: AgentRuntimeSwarmNode[]): void {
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
  ctx: ProjectionContext, nodes: readonly AgentRuntimeSwarmNode[], counters: AgentRuntimeActivityProjection["counters"],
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
  if (isFailedStatus(ctx.status)) {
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

const agentRunStatus = (status: NodeStatus): AgentRunStatus => status === "queued" ? "idle" : status;
const progressStatus = (status: NodeStatus): RuntimeProgressStatus => status === "idle" ? "queued" : status;

export function projectAgents(ctx: ProjectionContext, swarm: AgentRuntimeSwarmState | undefined, stage: AgentLifecycleStage): {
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

export function projectOrchestration(ctx: ProjectionContext, agentRuns: AgentRun[]): OrchestrationState | undefined {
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
