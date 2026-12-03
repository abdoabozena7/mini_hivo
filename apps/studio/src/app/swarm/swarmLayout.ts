import type {
  AgentRuntimeSwarmNode,
  AgentRuntimeSwarmNodeStatus,
  AgentRuntimeSwarmState
} from "@hivo/protocol";

export type LayoutNode = {
  id: string;
  sourceId: string;
  node: AgentRuntimeSwarmNode;
  x: number;
  y: number;
  angle: number;
  radius: number;
  depth: number;
  labelSide: "center" | "left" | "right";
  hasChildren: boolean;
  collapsed: boolean;
  order: number;
};

export type LayoutEdge = {
  fromId: string;
  toId: string;
  fromX: number;
  fromY: number;
  toX: number;
  toY: number;
  fromAngle: number;
  toAngle: number;
  fromRadius: number;
  toRadius: number;
  status: AgentRuntimeSwarmNodeStatus;
};

export type SwarmLayout = {
  nodes: LayoutNode[];
  edges: LayoutEdge[];
  width: number;
  height: number;
  centerX: number;
  centerY: number;
  rings: number[];
  outerRadius: number;
};

export type Viewport = { x: number; y: number; w: number; h: number };

export const STATUS_LABELS: Record<AgentRuntimeSwarmNodeStatus, string> = {
  idle: "Idle",
  queued: "Queued",
  running: "Running",
  completed: "Done",
  blocked: "Blocked",
  failed: "Failed"
};

export const STATUS_COLORS: Record<AgentRuntimeSwarmNodeStatus, string> = {
  idle: "#8f8f8f",
  queued: "#e7c85b",
  running: "#49b6e5",
  completed: "#22c55e",
  blocked: "#f59e0b",
  failed: "#ef4444"
};

export const DEPTH_PALETTE = [
  "#49b6e5",
  "#a78bfa",
  "#f472b6",
  "#34d399",
  "#fbbf24",
  "#fb923c",
  "#818cf8",
  "#e879f9",
  "#6ee7b7",
  "#67e8f9"
];

export function depthColor(depth: number): string {
  return DEPTH_PALETTE[depth % DEPTH_PALETTE.length];
}

export const GOAL_ALIGNED_COLOR = "#22c55e";
export const GOAL_DRIFT_COLOR = "#f59e0b";
export const GOAL_UNKNOWN_COLOR = "#8f8f8f";

export const ZOOM_MIN = 0.32;
export const ZOOM_MAX = 1.7;
export const RADIAL_MARGIN = 180;
export const SWARM_GRAPH_CLUSTER_THRESHOLD = 220;

export function emptySwarmLayout(): SwarmLayout {
  return {
    nodes: [],
    edges: [],
    width: 0,
    height: 0,
    centerX: 0,
    centerY: 0,
    rings: [],
    outerRadius: 0
  };
}

export function prepareSwarmForGraph(
  swarm: AgentRuntimeSwarmState,
  selectedId: string,
  query: string,
  statusFilter: AgentRuntimeSwarmNodeStatus | "all"
): AgentRuntimeSwarmState {
  const sourceNodes = filterSourceNodes(swarm.nodes, swarm.rootId, query, statusFilter);
  if (sourceNodes.length <= SWARM_GRAPH_CLUSTER_THRESHOLD) {
    return query.trim() || statusFilter !== "all" ? { ...swarm, nodes: sourceNodes } : swarm;
  }
  const root = sourceNodes.find((node) => node.id === swarm.rootId) ?? sourceNodes[0];
  if (!root) return swarm;
  const byId = new Map(sourceNodes.map((node) => [node.id, node]));
  const keepIds = new Set<string>([root.id, selectedId]);
  let cursor = byId.get(selectedId);
  while (cursor?.parentId) {
    keepIds.add(cursor.parentId);
    cursor = byId.get(cursor.parentId);
  }
  const directChildren = sourceNodes
    .filter((node) => node.parentId === root.id)
    .sort(compareSwarmNodes)
    .slice(0, 32);
  for (const child of directChildren) keepIds.add(child.id);

  const visible = sourceNodes.filter((node) => keepIds.has(node.id));
  const hidden = sourceNodes.filter((node) => !keepIds.has(node.id));
  const clusters = new Map<string, AgentRuntimeSwarmNode[]>();
  for (const node of hidden) {
    const key = `${node.depth ?? 0}:${node.status}:${node.kind}`;
    const items = clusters.get(key) ?? [];
    items.push(node);
    clusters.set(key, items);
  }
  const clusterNodes: AgentRuntimeSwarmNode[] = [...clusters.entries()].map(([key, items], index) => {
    const [depth, _status, kind] = key.split(":");
    const sample = items[0]!;
    const clusterId = `cluster:${swarm.swarmRunId ?? swarm.sessionId}:${index}:${key}`;
    return {
      id: clusterId,
      parentId: root.id,
      kind: "group",
      nodeKind: `cluster:${kind}`,
      name: `${items.length} ${STATUS_LABELS[sample.status].toLowerCase()} ${kind?.replaceAll("_", " ") ?? "nodes"}`,
      role: "Cluster",
      status: sample.status,
      objective: `${items.length} hidden node(s) grouped for graph performance.`,
      currentAction: "Clustered overview node.",
      summary: `Depth ${depth}; sample: ${sample.name}. Use search/filter to inspect exact nodes.`,
      prompt: sample.prompt,
      taskPrompt: sample.taskPrompt,
      originalGoal: sample.originalGoal,
      expandedGoal: sample.expandedGoal,
      depth: Number(depth),
      ownedPaths: [],
      targetFiles: [],
      changedFiles: [],
      artifactRefs: [],
      workItemRefs: items.slice(0, 20).map((item) => item.id),
      evidenceRefs: [],
      riskRefs: items.filter((item) => item.status === "failed" || item.status === "blocked").slice(0, 10).map((item) => item.id),
      updatedAt: items.reduce((latest, item) => latest > item.updatedAt ? latest : item.updatedAt, sample.updatedAt)
    };
  });

  return {
    ...swarm,
    effectiveTotalLogicalAgents: swarm.effectiveTotalLogicalAgents,
    nodes: [...visible, ...clusterNodes],
    messages: swarm.messages
  };
}

export function layoutSwarm(
  swarm: AgentRuntimeSwarmState,
  collapsed: Set<string>,
  query: string,
  statusFilter: AgentRuntimeSwarmNodeStatus | "all"
): SwarmLayout {
  const root = swarm.nodes.find((node) => node.id === swarm.rootId) ?? swarm.nodes[0];
  if (!root) return { nodes: [], edges: [], width: 720, height: 520, centerX: 360, centerY: 260, rings: [], outerRadius: 0 };
  const visibleSourceNodes = filterSourceNodes(swarm.nodes, root.id, query, statusFilter);
  const visibleIds = new Set(visibleSourceNodes.map((node) => node.id));
  const byParent = new Map<string, AgentRuntimeSwarmNode[]>();
  for (const node of visibleSourceNodes) {
    if (node.id === root.id) continue;
    const parentId = node.parentId && visibleIds.has(node.parentId) ? node.parentId : root.id;
    const children = byParent.get(parentId) ?? [];
    children.push(node);
    byParent.set(parentId, children);
  }
  for (const children of byParent.values()) {
    children.sort(compareSwarmNodes);
  }

  const leafCount = (node: AgentRuntimeSwarmNode): number => {
    const children = byParent.get(node.id) ?? [];
    if (!children.length || collapsed.has(node.id)) return 1;
    return children.reduce((sum, child) => sum + leafCount(child), 0);
  };

  const maxDepthFor = (node: AgentRuntimeSwarmNode, depth: number): number => {
    const children = byParent.get(node.id) ?? [];
    if (!children.length || collapsed.has(node.id)) return depth;
    return Math.max(depth, ...children.map((child) => maxDepthFor(child, depth + 1)));
  };

  const leafTotal = Math.max(leafCount(root), 1);
  const maxDepth = Math.max(1, maxDepthFor(root, 0));
  const ringGap = clamp(leafTotal > 140 ? 228 : leafTotal > 60 ? 202 : 148, 128, 232);
  const outerRadius = Math.max(320, ringGap * maxDepth);
  const width = Math.ceil(outerRadius * 2 + RADIAL_MARGIN * 2);
  const height = width;
  const centerX = width / 2;
  const centerY = height / 2;
  const rings = Array.from({ length: maxDepth }, (_, index) => (index + 1) * ringGap);
  const nodes: LayoutNode[] = [];
  const positions = new Map<string, LayoutNode>();
  let order = 0;

  const assign = (node: AgentRuntimeSwarmNode, depth: number, startAngle: number, endAngle: number) => {
    const angle = depth === 0 ? -90 : (startAngle + endAngle) / 2;
    const radius = depth * ringGap;
    const point = polarPoint(centerX, centerY, angle, radius);
    const normalized = normalizeAngle(angle);
    const layoutNode: LayoutNode = {
      id: node.id,
      sourceId: node.id,
      node,
      x: point.x,
      y: point.y,
      angle,
      radius,
      depth,
      labelSide: depth === 0 ? "center" : normalized > 90 && normalized < 270 ? "left" : "right",
      hasChildren: (byParent.get(node.id) ?? []).length > 0,
      collapsed: collapsed.has(node.id),
      order: order++
    };
    nodes.push(layoutNode);
    positions.set(node.id, layoutNode);
    const children = byParent.get(node.id) ?? [];
    if (!children.length || collapsed.has(node.id)) return;
    const total = children.reduce((sum, child) => sum + leafCount(child), 0);
    let cursor = startAngle;
    for (const child of children) {
      const span = (endAngle - startAngle) * (leafCount(child) / Math.max(total, 1));
      assign(child, depth + 1, cursor, cursor + span);
      cursor += span;
    }
  };

  assign(root, 0, -90, 270);

  const edges: LayoutEdge[] = [];
  for (const node of nodes) {
    if (node.collapsed) continue;
    const children = byParent.get(node.sourceId) ?? [];
    for (const child of children) {
      const childPosition = positions.get(child.id);
      if (!childPosition) continue;
      edges.push({
        fromId: node.id,
        toId: childPosition.id,
        fromX: node.x,
        fromY: node.y,
        toX: childPosition.x,
        toY: childPosition.y,
        fromAngle: node.angle,
        toAngle: childPosition.angle,
        fromRadius: node.radius,
        toRadius: childPosition.radius,
        status: child.status
      });
    }
  }

  return { nodes, edges, width, height, centerX, centerY, rings, outerRadius };
}

export function filterSourceNodes(
  nodes: AgentRuntimeSwarmNode[],
  rootId: string,
  query: string,
  statusFilter: AgentRuntimeSwarmNodeStatus | "all"
) {
  const normalized = query.trim().toLowerCase();
  if (!normalized && statusFilter === "all") return nodes;
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const keep = new Set<string>([rootId]);
  for (const node of nodes) {
    const statusMatches = statusFilter === "all" || node.status === statusFilter;
    const textMatches = !normalized || [
      node.name,
      node.role,
      node.kind,
      node.objective,
      node.currentAction ?? "",
      node.summary ?? "",
      ...node.targetFiles,
      ...node.artifactRefs,
      ...node.workItemRefs
    ].join(" ").toLowerCase().includes(normalized);
    if (!statusMatches || !textMatches) continue;
    let current: AgentRuntimeSwarmNode | undefined = node;
    while (current) {
      keep.add(current.id);
      current = current.parentId ? byId.get(current.parentId) : undefined;
    }
  }
  return nodes.filter((node) => keep.has(node.id));
}

export function computePathIds(layout: SwarmLayout, sourceId: string) {
  const path = new Set<string>();
  if (!layout.nodes.some((node) => node.sourceId === sourceId)) return path;
  const childMap = new Map<string, string[]>();
  const parentMap = new Map<string, string>();
  for (const edge of layout.edges) {
    parentMap.set(edge.toId, edge.fromId);
    const list = childMap.get(edge.fromId) ?? [];
    list.push(edge.toId);
    childMap.set(edge.fromId, list);
  }
  let current: string | undefined = sourceId;
  while (current) {
    path.add(current);
    current = parentMap.get(current);
  }
  const stack = [sourceId];
  while (stack.length) {
    const id = stack.pop();
    if (!id) continue;
    path.add(id);
    stack.push(...(childMap.get(id) ?? []));
  }
  return path;
}

export function inspectNodeStats(swarm: AgentRuntimeSwarmState, nodeId: string) {
  const childMap = new Map<string, AgentRuntimeSwarmNode[]>();
  for (const node of swarm.nodes) {
    if (!node.parentId) continue;
    const list = childMap.get(node.parentId) ?? [];
    list.push(node);
    childMap.set(node.parentId, list);
  }
  const directChildren = childMap.get(nodeId)?.length ?? 0;
  const descendants: AgentRuntimeSwarmNode[] = [];
  const stack = [...(childMap.get(nodeId) ?? [])];
  while (stack.length) {
    const node = stack.pop();
    if (!node) continue;
    descendants.push(node);
    stack.push(...(childMap.get(node.id) ?? []));
  }
  return {
    directChildren,
    agentCount: descendants.filter(isMessageableNode).length,
    workItemCount: descendants.filter((node) => node.kind === "work_item").length
  };
}

export function compareSwarmNodes(left: AgentRuntimeSwarmNode, right: AgentRuntimeSwarmNode) {
  return kindRank(left.kind) - kindRank(right.kind)
    || statusRank(left.status) - statusRank(right.status)
    || left.role.localeCompare(right.role)
    || left.name.localeCompare(right.name)
    || left.id.localeCompare(right.id);
}

export function kindRank(kind: AgentRuntimeSwarmNode["kind"]) {
  if (kind === "group") return 0;
  if (kind === "coordinator") return 1;
  if (kind === "specialist") return 2;
  if (kind === "worker") return 3;
  if (kind === "work_item") return 4;
  if (kind === "gate") return 5;
  if (kind === "aggregator") return 6;
  if (kind === "splitter") return 0;
  if (kind === "executor") return 3;
  if (kind === "goal_keeper") return 5;
  if (kind === "collector") return 6;
  return 7;
}

export function statusRank(status: AgentRuntimeSwarmNodeStatus) {
  if (status === "failed") return 0;
  if (status === "blocked") return 1;
  if (status === "running") return 2;
  if (status === "queued") return 3;
  if (status === "idle") return 4;
  return 5;
}

export function isMessageableNode(node: AgentRuntimeSwarmNode) {
  return node.kind === "worker" || node.kind === "specialist" || node.kind === "coordinator"
    || node.kind === "aggregator" || node.kind === "splitter" || node.kind === "executor"
    || node.kind === "goal_keeper" || node.kind === "collector";
}

export function radialControls(layout: SwarmLayout, edge: LayoutEdge) {
  const midRadius = (edge.fromRadius + edge.toRadius) / 2;
  return {
    c1: polarPoint(layout.centerX, layout.centerY, edge.fromAngle, midRadius),
    c2: polarPoint(layout.centerX, layout.centerY, edge.toAngle, midRadius)
  };
}

export function polarPoint(centerX: number, centerY: number, angleDeg: number, radius: number) {
  const radians = angleDeg * Math.PI / 180;
  return {
    x: centerX + Math.cos(radians) * radius,
    y: centerY + Math.sin(radians) * radius
  };
}

export function normalizeAngle(angle: number) {
  return ((angle % 360) + 360) % 360;
}

export function isNodeVisible(node: LayoutNode, viewport: Viewport) {
  if (!viewport.w || !viewport.h) return true;
  return node.x >= viewport.x - 220
    && node.x <= viewport.x + viewport.w + 220
    && node.y >= viewport.y - 180
    && node.y <= viewport.y + viewport.h + 180;
}

export function isEdgeVisible(edge: LayoutEdge, viewport: Viewport) {
  if (!viewport.w || !viewport.h) return true;
  const minX = Math.min(edge.fromX, edge.toX);
  const maxX = Math.max(edge.fromX, edge.toX);
  const minY = Math.min(edge.fromY, edge.toY);
  const maxY = Math.max(edge.fromY, edge.toY);
  return maxX >= viewport.x - 180
    && minX <= viewport.x + viewport.w + 180
    && maxY >= viewport.y - 180
    && minY <= viewport.y + viewport.h + 180;
}

export function nextVisibleNodeId(nodes: LayoutNode[], selectedId: string, direction: 1 | -1) {
  const sourceIds = nodes
    .slice()
    .sort((left, right) => left.depth - right.depth || left.angle - right.angle)
    .map((node) => node.sourceId);
  const index = Math.max(0, sourceIds.indexOf(selectedId));
  return sourceIds[(index + direction + sourceIds.length) % sourceIds.length] ?? selectedId;
}

export function clampZoom(value: number) {
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Number(value.toFixed(2))));
}

export function clamp(value: number, min: number, max: number) {
  return Math.min(max, Math.max(min, value));
}

export function sampleBezier(x0: number, y0: number, x1: number, y1: number, x2: number, y2: number, x3: number, y3: number, t: number) {
  const mt = 1 - t;
  const a = mt * mt * mt;
  const b = 3 * mt * mt * t;
  const c = 3 * mt * t * t;
  const d = t * t * t;
  return {
    x: a * x0 + b * x1 + c * x2 + d * x3,
    y: a * y0 + b * y1 + c * y2 + d * y3
  };
}

export function withAlpha(color: string, alpha: number) {
  const hex = color.replace("#", "");
  const r = Number.parseInt(hex.slice(0, 2), 16);
  const g = Number.parseInt(hex.slice(2, 4), 16);
  const b = Number.parseInt(hex.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}
