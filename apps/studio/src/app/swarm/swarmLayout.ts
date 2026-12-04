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
  const normalized = Math.max(0, Math.floor(Number.isFinite(depth) ? depth : 0));
  return DEPTH_PALETTE[normalized % DEPTH_PALETTE.length];
}

export const GOAL_ALIGNED_COLOR = "#22c55e";
export const GOAL_DRIFT_COLOR = "#f59e0b";
export const GOAL_UNKNOWN_COLOR = "#8f8f8f";

export const ZOOM_MIN = 0.32;
export const ZOOM_MAX = 1.7;
export const RADIAL_MARGIN = 180;
export const SWARM_GRAPH_CLUSTER_THRESHOLD = 220;

export function dedupeNodes(nodes: AgentRuntimeSwarmNode[]): AgentRuntimeSwarmNode[] {
  const seen = new Set<string>();
  const deduped: AgentRuntimeSwarmNode[] = [];
  for (const node of nodes) {
    if (seen.has(node.id)) continue;
    seen.add(node.id);
    deduped.push(node);
  }
  return deduped;
}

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
  const deduped = dedupeNodes(swarm.nodes);
  const sourceNodes = filterSourceNodes(deduped, swarm.rootId, query, statusFilter);
  if (sourceNodes.length <= SWARM_GRAPH_CLUSTER_THRESHOLD) {
    return query.trim() || statusFilter !== "all" || sourceNodes.length !== swarm.nodes.length
      ? { ...swarm, nodes: sourceNodes }
      : swarm;
  }
  const root = sourceNodes.find((node) => node.id === swarm.rootId) ?? sourceNodes[0];
  if (!root) return { ...swarm, nodes: sourceNodes };
  const byId = new Map(sourceNodes.map((node) => [node.id, node]));
  const keepIds = new Set<string>([root.id, selectedId]);
  const visited = new Set<string>();
  let cursor = byId.get(selectedId);
  while (cursor && !visited.has(cursor.id)) {
    visited.add(cursor.id);
    keepIds.add(cursor.id);
    if (!cursor.parentId) break;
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
  const clusterNodes: AgentRuntimeSwarmNode[] = [...clusters.entries()].map(([key, items]) => {
    const [depth, _status, kind] = key.split(":");
    const sample = items[0]!;
    const clusterId = `cluster:${root.id}:${key}`;
    const statusLabel = STATUS_LABELS[sample.status] ?? sample.status;
    return {
      id: clusterId,
      parentId: root.id,
      kind: "group",
      nodeKind: `cluster:${kind}`,
      name: `${items.length} ${statusLabel.toLowerCase()} ${kind?.replaceAll("_", " ") ?? "nodes"}`,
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
  statusFilter: AgentRuntimeSwarmNodeStatus | "all",
  options?: { skipFilter?: boolean }
): SwarmLayout {
  const dedupedNodes = dedupeNodes(swarm.nodes);
  const visibleSourceNodes = options?.skipFilter
    ? dedupedNodes
    : filterSourceNodes(dedupedNodes, swarm.rootId, query, statusFilter);
  const root = visibleSourceNodes.find((node) => node.id === swarm.rootId) ?? visibleSourceNodes[0];
  if (!root) return { nodes: [], edges: [], width: 720, height: 520, centerX: 360, centerY: 260, rings: [], outerRadius: 0 };
  const visibleIds = new Set(visibleSourceNodes.map((node) => node.id));
  const byParent = new Map<string, AgentRuntimeSwarmNode[]>();
  const parentOf = new Map<string, string>();
  const byId = new Map<string, AgentRuntimeSwarmNode>();
  for (const node of visibleSourceNodes) {
    byId.set(node.id, node);
    if (node.id === root.id) continue;
    const parentId = node.parentId && node.parentId !== node.id && visibleIds.has(node.parentId)
      ? node.parentId
      : root.id;
    parentOf.set(node.id, parentId);
    const children = byParent.get(parentId) ?? [];
    children.push(node);
    byParent.set(parentId, children);
  }

  // Ensure disconnected cycles are attached cleanly under root.id
  const reachable = new Set<string>([root.id]);
  const markReachable = (startId: string) => {
    const queue = [startId];
    while (queue.length) {
      const currentId = queue.shift()!;
      for (const child of byParent.get(currentId) ?? []) {
        if (reachable.has(child.id)) continue;
        reachable.add(child.id);
        queue.push(child.id);
      }
    }
  };
  markReachable(root.id);

  const unreachable = visibleSourceNodes.filter((node) => !reachable.has(node.id)).sort(compareSwarmNodes);
  for (const node of unreachable) {
    if (reachable.has(node.id)) continue;
    // Walk parentOf until we land on a node in the cycle so breaking that edge connects the component cleanly
    const chain = new Set<string>();
    let entryId = node.id;
    while (!chain.has(entryId)) {
      chain.add(entryId);
      const nextParent = parentOf.get(entryId);
      if (!nextParent || reachable.has(nextParent)) break;
      entryId = nextParent;
    }
    const entryNode = byId.get(entryId);
    if (!entryNode) continue;
    const oldParentId = parentOf.get(entryId);
    if (oldParentId) {
      const oldSiblings = byParent.get(oldParentId);
      if (oldSiblings) {
        const idx = oldSiblings.findIndex((item) => item.id === entryId);
        if (idx >= 0) oldSiblings.splice(idx, 1);
      }
    }
    parentOf.set(entryId, root.id);
    const rootChildren = byParent.get(root.id) ?? [];
    rootChildren.push(entryNode);
    byParent.set(root.id, rootChildren);
    reachable.add(entryId);
    markReachable(entryId);
  }

  for (const children of byParent.values()) {
    children.sort(compareSwarmNodes);
  }

  const leafCount = (node: AgentRuntimeSwarmNode, visited = new Set<string>()): number => {
    if (visited.has(node.id)) return 0;
    visited.add(node.id);
    const children = (byParent.get(node.id) ?? []).filter((child) => !visited.has(child.id));
    let total: number;
    if (!children.length || collapsed.has(node.id)) {
      total = 1;
    } else {
      total = Math.max(1, children.reduce((sum, child) => sum + leafCount(child, visited), 0));
    }
    visited.delete(node.id);
    return total;
  };

  const maxDepthFor = (node: AgentRuntimeSwarmNode, depth: number, visited = new Set<string>()): number => {
    if (visited.has(node.id)) return depth;
    visited.add(node.id);
    const children = (byParent.get(node.id) ?? []).filter((child) => !visited.has(child.id));
    let best = depth;
    if (children.length && !collapsed.has(node.id)) {
      for (const child of children) {
        best = Math.max(best, maxDepthFor(child, depth + 1, visited));
      }
    }
    visited.delete(node.id);
    return best;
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
  const assignVisited = new Set<string>();
  let order = 0;

  const assign = (node: AgentRuntimeSwarmNode, depth: number, startAngle: number, endAngle: number) => {
    if (assignVisited.has(node.id)) return;
    assignVisited.add(node.id);
    const angle = depth === 0 ? -90 : (startAngle + endAngle) / 2;
    const radius = depth * ringGap;
    const point = polarPoint(centerX, centerY, angle, radius);
    const normalized = normalizeAngle(angle);
    const children = (byParent.get(node.id) ?? []).filter((child) => !assignVisited.has(child.id));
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
      hasChildren: children.length > 0,
      collapsed: collapsed.has(node.id),
      order: order++
    };
    nodes.push(layoutNode);
    positions.set(node.id, layoutNode);
    if (!children.length || collapsed.has(node.id)) return;
    const childWeights = children.map((child) => leafCount(child, new Set(assignVisited)));
    const total = childWeights.reduce((sum, weight) => sum + weight, 0);
    let cursor = startAngle;
    for (let i = 0; i < children.length; i++) {
      const child = children[i]!;
      const span = (endAngle - startAngle) * (childWeights[i]! / Math.max(total, 1));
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
      if (child.id === node.sourceId) continue;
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
  const deduped = dedupeNodes(nodes);
  const normalized = query.trim().toLowerCase();
  if (!normalized && statusFilter === "all") return deduped;
  const byId = new Map(deduped.map((node) => [node.id, node]));
  const keep = new Set<string>();
  let matched = false;
  for (const node of deduped) {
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
    matched = true;
    const visited = new Set<string>();
    let current: AgentRuntimeSwarmNode | undefined = node;
    while (current && !visited.has(current.id)) {
      visited.add(current.id);
      keep.add(current.id);
      current = current.parentId ? byId.get(current.parentId) : undefined;
    }
  }
  if (!matched) return [];
  if (byId.has(rootId)) keep.add(rootId);
  return deduped.filter((node) => keep.has(node.id));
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
  const ancestorVisited = new Set<string>();
  let current: string | undefined = sourceId;
  while (current && !ancestorVisited.has(current)) {
    ancestorVisited.add(current);
    path.add(current);
    current = parentMap.get(current);
  }
  const descendantVisited = new Set<string>();
  const stack = [sourceId];
  while (stack.length) {
    const id = stack.pop();
    if (!id || descendantVisited.has(id)) continue;
    descendantVisited.add(id);
    path.add(id);
    for (const childId of childMap.get(id) ?? []) {
      if (!descendantVisited.has(childId)) stack.push(childId);
    }
  }
  return path;
}

export function inspectNodeStats(swarm: AgentRuntimeSwarmState, nodeId: string) {
  const deduped = dedupeNodes(swarm.nodes);
  const childMap = new Map<string, AgentRuntimeSwarmNode[]>();
  for (const node of deduped) {
    if (!node.parentId || node.parentId === node.id) continue;
    const list = childMap.get(node.parentId) ?? [];
    list.push(node);
    childMap.set(node.parentId, list);
  }
  const directList = childMap.get(nodeId) ?? [];
  const directChildren = directList.length;
  const descendants: AgentRuntimeSwarmNode[] = [];
  const visited = new Set<string>([nodeId]);
  const stack = [...directList];
  while (stack.length) {
    const node = stack.pop();
    if (!node || visited.has(node.id)) continue;
    visited.add(node.id);
    descendants.push(node);
    for (const child of childMap.get(node.id) ?? []) {
      if (!visited.has(child.id)) stack.push(child);
    }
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
  if (sourceIds.length === 0) return selectedId;
  const index = Math.max(0, sourceIds.indexOf(selectedId));
  return sourceIds[(index + direction + sourceIds.length) % sourceIds.length] ?? selectedId;
}

export function clampZoom(value: number) {
  if (!Number.isFinite(value)) return 1;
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

export function withAlpha(color: string | undefined, alpha: number) {
  const safeAlpha = Number.isFinite(alpha) ? clamp(alpha, 0, 1) : 1;
  const trimmed = (color ?? "#8f8f8f").trim() || "#8f8f8f";
  const rgbMatch = /^rgba?\(\s*(\d+(?:\.\d+)?)\s*[,\s]\s*(\d+(?:\.\d+)?)\s*[,\s]\s*(\d+(?:\.\d+)?)(?:\s*[,/]\s*[\d.]+%?)?\s*\)$/i.exec(trimmed);
  if (rgbMatch) {
    const r = clamp(Math.round(Number(rgbMatch[1])), 0, 255);
    const g = clamp(Math.round(Number(rgbMatch[2])), 0, 255);
    const b = clamp(Math.round(Number(rgbMatch[3])), 0, 255);
    return `rgba(${r}, ${g}, ${b}, ${safeAlpha})`;
  }
  let hex = trimmed.startsWith("#") ? trimmed.slice(1) : trimmed;
  if (hex.length === 3) {
    hex = hex.split("").map((ch) => ch + ch).join("");
  } else if (hex.length === 4) {
    hex = hex.slice(0, 3).split("").map((ch) => ch + ch).join("");
  } else if (hex.length === 8) {
    hex = hex.slice(0, 6);
  }
  if (/^[0-9a-fA-F]{6}$/.test(hex)) {
    const r = Number.parseInt(hex.slice(0, 2), 16);
    const g = Number.parseInt(hex.slice(2, 4), 16);
    const b = Number.parseInt(hex.slice(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${safeAlpha})`;
  }
  return `rgba(143, 143, 143, ${safeAlpha})`;
}
