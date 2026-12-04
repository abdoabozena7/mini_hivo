import { Bot, GitBranch, GitMerge, ShieldCheck, Workflow } from "lucide-react";
import { memo, useEffect, useRef, type CSSProperties } from "react";
import type { AgentRuntimeSwarmNode } from "@hivo/protocol";
import {
  depthColor,
  GOAL_ALIGNED_COLOR,
  GOAL_DRIFT_COLOR,
  GOAL_UNKNOWN_COLOR,
  isEdgeVisible,
  polarPoint,
  radialControls,
  sampleBezier,
  STATUS_COLORS,
  STATUS_LABELS,
  withAlpha,
  type LayoutNode,
  type SwarmLayout,
  type Viewport
} from "./swarmLayout";

const MAX_CANVAS_DIM = 8192;
const MINIMAP_WIDTH = 172;
const MINIMAP_HEIGHT = 110;

export function SwarmEdgeCanvas({
  layout,
  viewport,
  selectedId,
  hoverId,
  pathIds,
  zoom
}: {
  layout: SwarmLayout;
  viewport: Viewport;
  selectedId: string;
  hoverId: string | null;
  pathIds: Set<string>;
  zoom: number;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const stateRef = useRef({ layout, viewport, selectedId, hoverId, pathIds, zoom });
  stateRef.current = { layout, viewport, selectedId, hoverId, pathIds, zoom };
  const prefersReduced = typeof window !== "undefined"
    && Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
  const denseLayout = layout.edges.length > 420;
  const shouldAnimate = !prefersReduced && !denseLayout && zoom > 0.44 && layout.edges.length > 0;

  const drawFrame = (canvas: HTMLCanvasElement, elapsed: number, animateParticles: boolean) => {
    const current = stateRef.current;
    if (current.layout.width <= 0 || current.layout.height <= 0) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const backingWidth = Math.max(1, Math.min(MAX_CANVAS_DIM, Math.floor(current.layout.width * dpr)));
    const backingHeight = Math.max(1, Math.min(MAX_CANVAS_DIM, Math.floor(current.layout.height * dpr)));
    if (canvas.width !== backingWidth) canvas.width = backingWidth;
    if (canvas.height !== backingHeight) canvas.height = backingHeight;
    canvas.style.width = `${current.layout.width}px`;
    canvas.style.height = `${current.layout.height}px`;
    const context = canvas.getContext("2d", { alpha: true });
    if (!context) return;
    const scaleX = backingWidth / current.layout.width;
    const scaleY = backingHeight / current.layout.height;
    context.setTransform(scaleX, 0, 0, scaleY, 0, 0);
    context.clearRect(0, 0, current.layout.width, current.layout.height);
    drawRadialGrid(context, current.layout);
    for (const edge of current.layout.edges) {
      if (!isEdgeVisible(edge, current.viewport)) continue;
      const onPath = current.pathIds.has(edge.fromId) && current.pathIds.has(edge.toId);
      const dimmed = (current.selectedId || current.hoverId) && !onPath;
      const color = STATUS_COLORS[edge.status];
      const controls = radialControls(current.layout, edge);
      context.lineCap = "round";
      context.strokeStyle = withAlpha(color, onPath ? 0.74 : dimmed ? 0.08 : 0.24);
      context.lineWidth = onPath ? 2.1 : 1.15;
      context.beginPath();
      context.moveTo(edge.fromX, edge.fromY);
      context.bezierCurveTo(controls.c1.x, controls.c1.y, controls.c2.x, controls.c2.y, edge.toX, edge.toY);
      context.stroke();
      if (animateParticles && !dimmed) {
        const phase = (elapsed * 0.42 + edge.toRadius / Math.max(current.layout.outerRadius, 1)) % 1;
        const point = sampleBezier(edge.fromX, edge.fromY, controls.c1.x, controls.c1.y, controls.c2.x, controls.c2.y, edge.toX, edge.toY, phase);
        context.fillStyle = withAlpha(color, onPath ? 0.9 : 0.48);
        context.beginPath();
        context.arc(point.x, point.y, onPath ? 3.2 : 2.2, 0, Math.PI * 2);
        context.fill();
      }
    }
  };

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !shouldAnimate) return;
    let animation = 0;
    const startedAt = performance.now();
    const tick = (time: number) => {
      drawFrame(canvas, (time - startedAt) / 1000, true);
      animation = requestAnimationFrame(tick);
    };
    animation = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(animation);
  }, [layout.height, layout.width, shouldAnimate]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || shouldAnimate) return;
    drawFrame(canvas, 0, false);
  }, [hoverId, layout, pathIds, selectedId, shouldAnimate, viewport, zoom]);

  return <canvas ref={canvasRef} className="swarm-edge-canvas" aria-hidden="true" />;
}

export const SwarmRadialNode = memo(function SwarmRadialNode({
  layoutNode,
  selected,
  onSelect,
  onHover,
  onToggleCollapse,
  onPath,
  zoom
}: {
  layoutNode: LayoutNode;
  selected: boolean;
  onSelect: () => void;
  onHover: (id: string | null) => void;
  onToggleCollapse: (id: string) => void;
  onPath: boolean;
  zoom: number;
}) {
  const { node } = layoutNode;
  const lowDetail = zoom < 0.62 && layoutNode.depth > 1;
  const dColor = depthColor(layoutNode.depth);
  const goalColor = node.goalAligned === false ? GOAL_DRIFT_COLOR
    : node.goalAligned === true ? GOAL_ALIGNED_COLOR
    : GOAL_UNKNOWN_COLOR;
  const statusLabel = STATUS_LABELS[node.status] ?? node.status;
  const style = {
    left: layoutNode.x,
    top: layoutNode.y,
    "--swarm-node-color": STATUS_COLORS[node.status] ?? "#8f8f8f",
    "--swarm-node-depth-color": dColor,
    "--swarm-goal-color": goalColor,
    "--swarm-node-delay": `${Math.min(layoutNode.order * 18, 900)}ms`
  } as CSSProperties;
  const icon = iconForNode(node);
  const taskPreview = node.taskPrompt
    ? node.taskPrompt.slice(0, 80) + (node.taskPrompt.length > 80 ? "..." : "")
    : node.objective;
  if (lowDetail) {
    return (
      <button
        className={`swarm-node-dot ${node.kind} ${selected ? "selected" : ""} ${onPath ? "on-path" : ""}`}
        style={style}
        onClick={onSelect}
        onMouseEnter={() => onHover(layoutNode.sourceId)}
        onMouseLeave={() => onHover(null)}
        title={`${node.name} | ${node.role} | ${statusLabel} | ${taskPreview}`}
        type="button"
      />
    );
  }
  return (
    <button
      className={`swarm-radial-node ${node.kind} ${layoutNode.labelSide} ${selected ? "selected" : ""} ${onPath ? "on-path" : ""}`}
      style={style}
      onClick={onSelect}
      onMouseEnter={() => onHover(layoutNode.sourceId)}
      onMouseLeave={() => onHover(null)}
      title={`${node.name} | ${node.role} | ${statusLabel} | ${taskPreview}`}
      type="button"
    >
      <span className="swarm-node-avatar">{icon}</span>
      <span className="swarm-node-main">
        <strong>{node.name}</strong>
        <small>{node.role}{node.depth !== undefined ? ` (L${node.depth})` : ""}</small>
      </span>
      <span className="swarm-goal-badge" style={{ backgroundColor: goalColor }} title={node.goalAligned === false ? "Goal drift detected" : node.goalAligned === true ? "Goal aligned" : "Goal unknown"} />
      {node.complexity !== undefined ? (
        <span className="swarm-complexity-badge" title={`Complexity: ${node.complexity}/10`}>
          {node.complexity}
        </span>
      ) : null}
      {layoutNode.hasChildren ? (
        <span
          className="swarm-collapse-hit"
          role="button"
          tabIndex={0}
          aria-label={layoutNode.collapsed ? "Expand children" : "Collapse children"}
          aria-expanded={!layoutNode.collapsed}
          onClick={(event) => {
            event.stopPropagation();
            onToggleCollapse(layoutNode.sourceId);
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              event.stopPropagation();
              onToggleCollapse(layoutNode.sourceId);
            }
          }}
          title={layoutNode.collapsed ? "Expand" : "Collapse"}
        >
          {layoutNode.collapsed ? "+" : "-"}
        </span>
      ) : null}
    </button>
  );
});

export function SwarmMinimap({
  layout,
  viewport,
  pathIds,
  onJump
}: {
  layout: SwarmLayout;
  viewport: Viewport;
  pathIds: Set<string>;
  onJump: (x: number, y: number) => void;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const width = MINIMAP_WIDTH;
    const height = MINIMAP_HEIGHT;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const backingWidth = Math.round(width * dpr);
    const backingHeight = Math.round(height * dpr);
    if (canvas.width !== backingWidth) canvas.width = backingWidth;
    if (canvas.height !== backingHeight) canvas.height = backingHeight;
    const context = canvas.getContext("2d");
    if (!context) return;
    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    context.clearRect(0, 0, width, height);
    if (layout.width <= 0 || layout.height <= 0) return;
    const scale = Math.min(width / layout.width, height / layout.height);
    const offsetX = (width - layout.width * scale) / 2;
    const offsetY = (height - layout.height * scale) / 2;
    context.strokeStyle = "rgba(255,255,255,0.12)";
    for (const ring of layout.rings) {
      context.beginPath();
      context.arc(offsetX + layout.centerX * scale, offsetY + layout.centerY * scale, ring * scale, 0, Math.PI * 2);
      context.stroke();
    }
    for (const edge of layout.edges) {
      context.strokeStyle = pathIds.has(edge.fromId) && pathIds.has(edge.toId) ? "rgba(73,182,229,0.72)" : "rgba(255,255,255,0.08)";
      context.beginPath();
      context.moveTo(offsetX + edge.fromX * scale, offsetY + edge.fromY * scale);
      context.lineTo(offsetX + edge.toX * scale, offsetY + edge.toY * scale);
      context.stroke();
    }
    for (const node of layout.nodes) {
      context.fillStyle = STATUS_COLORS[node.node.status] ?? "#8f8f8f";
      context.globalAlpha = pathIds.has(node.id) ? 1 : 0.48;
      context.beginPath();
      context.arc(offsetX + node.x * scale, offsetY + node.y * scale, pathIds.has(node.id) ? 2.6 : 1.8, 0, Math.PI * 2);
      context.fill();
    }
    context.globalAlpha = 1;
    context.strokeStyle = "rgba(245,245,245,0.7)";
    context.strokeRect(offsetX + viewport.x * scale, offsetY + viewport.y * scale, Math.max(8, viewport.w * scale), Math.max(8, viewport.h * scale));
  }, [layout, pathIds, viewport]);

  return (
    <canvas
      ref={canvasRef}
      className="swarm-minimap"
      width={MINIMAP_WIDTH}
      height={MINIMAP_HEIGHT}
      style={{ width: `${MINIMAP_WIDTH}px`, height: `${MINIMAP_HEIGHT}px` }}
      onClick={(event) => {
        if (layout.width <= 0 || layout.height <= 0) return;
        const rect = event.currentTarget.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return;
        const scale = Math.min(rect.width / layout.width, rect.height / layout.height);
        if (scale <= 0) return;
        const offsetX = (rect.width - layout.width * scale) / 2;
        const offsetY = (rect.height - layout.height * scale) / 2;
        onJump((event.clientX - rect.left - offsetX) / scale, (event.clientY - rect.top - offsetY) / scale);
      }}
    />
  );
}

function iconForNode(node: AgentRuntimeSwarmNode) {
  if (node.kind === "group") return <Workflow size={13} />;
  if (node.kind === "splitter") return <GitBranch size={13} />;
  if (node.kind === "executor") return <Bot size={13} />;
  if (node.kind === "goal_keeper") return <ShieldCheck size={13} />;
  if (node.kind === "collector") return <GitMerge size={13} />;
  if (node.kind === "work_item" || node.kind === "gate") return <GitBranch size={13} />;
  return <Bot size={13} />;
}

function drawRadialGrid(context: CanvasRenderingContext2D, layout: SwarmLayout) {
  context.save();
  context.strokeStyle = "rgba(255,255,255,0.055)";
  context.lineWidth = 1;
  for (const ring of layout.rings) {
    context.beginPath();
    context.arc(layout.centerX, layout.centerY, ring, 0, Math.PI * 2);
    context.stroke();
  }
  if (layout.outerRadius > 0) {
    context.strokeStyle = "rgba(73,182,229,0.08)";
    for (let angle = 0; angle < 360; angle += 15) {
      const inner = polarPoint(layout.centerX, layout.centerY, angle, Math.max(52, layout.rings[0] ?? 72));
      const outer = polarPoint(layout.centerX, layout.centerY, angle, layout.outerRadius + 18);
      context.beginPath();
      context.moveTo(inner.x, inner.y);
      context.lineTo(outer.x, outer.y);
      context.stroke();
    }
  }
  context.restore();
}
