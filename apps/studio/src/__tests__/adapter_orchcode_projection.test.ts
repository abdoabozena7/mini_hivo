import { describe, expect, it } from "vitest";
import type { AgentRuntimeSwarmNode } from "@hivo/protocol";
import type { ClarificationRecord, SessionSnapshot } from "../api/client";
import { buildReasoningTimeline } from "../app/reasoningTimeline";
import { projectStudioStateToOrchCodeSession, selectStreamingDraft } from "../app/orchcodeProjection";
import type {
  ApprovalRequestRecord, ApprovalTargetType, ChatMessage, DiffFileState, EventType, FileDiffRecord, JsonObject,
  PlanSnapshot, PlanTaskItem, RunStatus, VerificationCheckRecord, VerificationStatus,
} from "../protocol/types";
import { createStudioStore } from "../store/studioStore";

const scope = { workspace_id: "ws-1", session_id: "s-1" };
const at = (second: number) => `2026-01-01T00:00:${String(second).padStart(2, "0")}Z`;
const running = { run_id: "run-1", status: "running" } as const;

function must<T>(value: T | null | undefined): T {
  if (value === null || value === undefined) throw new Error("Expected a projected session.");
  return value;
}

const message = (id: string, role: ChatMessage["role"], content: string, second: number): ChatMessage => ({
  message_id: id, ...scope, run_id: "run-1", role, content, client_message_id: null, token_usage: null, created_at: at(second),
});
const task = (id: string, status: string, verification: VerificationStatus = "not_run"): PlanTaskItem => ({
  task_id: id, title: `Task ${id}`, description: `Do ${id}`, target_files: [`${id}.js`], depends_on: [],
  acceptance_criteria: ["works"], status, verification_status: verification, verification_detail: null,
});
const plan = (...tasks: PlanTaskItem[]): PlanSnapshot => ({
  plan_id: "plan-1", goal: "Build a page", tasks, plan_hash: "h", workspace_state_hash: "w", revision: 1, approved: true,
});
const diff = (path: string, state: DiffFileState, extra: Partial<FileDiffRecord> = {}): FileDiffRecord => ({
  path, state, change_type: "modified", unified_diff: null, pre_sha256: null, post_sha256: null, verified: state === "verified", ...extra,
});
const approval = (id: string, target: ApprovalTargetType, status = "pending"): ApprovalRequestRecord => ({
  approval_id: id, ...scope, run_id: "run-1", target_type: target, summary: `Approve ${id}`, target_files: ["a.html"],
  command: null, plan_hash: null, workspace_state_hash: null, status, decided_by: null, created_at: at(1), decided_at: null,
});
const check = (id: string, status: VerificationStatus, extra: Partial<VerificationCheckRecord> = {}): VerificationCheckRecord => ({
  check_id: id, kind: "static", name: `Check ${id}`, status, summary: `${id} ${status}`, details: null, artifacts: [], ...extra,
});
const clarification = (status: string): ClarificationRecord => ({
  clarification_id: "c1", run_id: "run-1", question: "Which framework?", options: ["React", "Vue"], status,
});

/** A chat opened through the real store, so the projection is fed exactly what the UI would hold. */
async function openChat(snapshot: SessionSnapshot = {}) {
  const store = createStudioStore();
  await store.selectSession(scope.workspace_id, scope.session_id);
  store.applySnapshot({ ...scope, ...snapshot });
  let seq = 0;
  return {
    store,
    emit(type: EventType, payload: JsonObject, runId: string | null = "run-1") {
      seq += 1;
      store.applyEvent({ ...scope, run_id: runId, event_id: `e-${seq}`, seq, type, ephemeral: false, created_at: at(seq), payload });
    },
    project: () => projectStudioStateToOrchCodeSession(store.getState()),
  };
}

const node = (nodes: readonly AgentRuntimeSwarmNode[] | undefined, id: string) => nodes?.find((entry) => entry.id === id);

describe("session status", () => {
  it("is absent without an active chat", () => {
    expect(projectStudioStateToOrchCodeSession(createStudioStore().getState())).toBeNull();
  });

  const table: Array<[RunStatus, string]> = [
    ["running", "running"], ["pausing", "pausing"], ["paused", "paused"], ["waiting_approval", "needs_approval"],
    ["waiting_clarification", "blocked"], ["verified", "completed"], ["already_verified", "completed"], ["completed", "completed"],
    ["failed_provider", "failed_provider"], ["failed", "failed"], ["cancelled", "failed"], ["idle", "created"],
  ];
  it.each(table)("maps the %s run to a %s session", async (runStatus, expected) => {
    const chat = await openChat({ run_id: "run-1", run: { run_id: "run-1", status: runStatus } });
    expect(must(chat.project()).status).toBe(expected);
  });

  it("treats a chat without a run as created", async () => {
    const chat = await openChat({ run: null });
    expect(chat.project()).toMatchObject({ id: "s-1", status: "created", messages: [], tasks: [], patchProposals: [] });
  });
});

describe("messages and streaming", () => {
  it("projects canonical user and assistant messages and leaves system and tool rows out", async () => {
    const chat = await openChat({
      run_id: "run-1",
      messages: [message("m1", "user", "Build a page", 1), message("m2", "assistant", "Done", 2), message("m3", "system", "note", 3), message("m4", "tool", "out", 4)],
    });
    expect(must(chat.project()).messages).toStrictEqual([
      { id: "m1", role: "user", content: "Build a page", createdAt: at(1) },
      { id: "m2", role: "assistant", content: "Done", createdAt: at(2) },
    ]);
  });

  it("exposes the live draft beside the session without touching the canonical messages", async () => {
    const chat = await openChat({ run_id: "run-1", run: running, messages: [message("m1", "user", "Build a page", 1)] });
    const canonical = chat.store.getState().messages;
    chat.emit("message.delta", { delta: "Hel" });
    chat.emit("message.delta", { delta: "lo" });

    const live = must(chat.project());
    expect(live).toMatchObject({ streamingMessageId: "draft:run-1", streamingText: "Hello" });
    expect(live.messages.map((entry) => entry.id)).toStrictEqual(["m1"]);
    expect(chat.store.getState().messages).toBe(canonical);

    chat.emit("message.completed", { message_id: "m2", role: "assistant", content: "Hello there" });
    const settled = must(chat.project());
    expect(settled).toMatchObject({ streamingMessageId: null, streamingText: "" });
    expect(settled.messages.map((entry) => entry.id)).toStrictEqual(["m1", "m2"]);
  });

  it("keeps everything but the stream text referentially stable while a reply streams", async () => {
    const chat = await openChat({
      run_id: "run-1", run: running, messages: [message("m1", "user", "Build a page", 1)], plan: plan(task("t1", "in_progress")),
    });
    chat.emit("message.delta", { delta: "A" });
    const first = must(chat.project());
    chat.emit("message.delta", { delta: "B" });
    const second = must(chat.project());

    expect(second.streamingText).toBe("AB");
    expect(second).not.toBe(first);
    expect(second.messages).toBe(first.messages);
    expect(second.swarmState).toBe(first.swarmState);
    expect(second.patchProposals).toBe(first.patchProposals);
    expect(chat.project()).toBe(second);
  });

  it("ignores a draft that already exists as a canonical message or belongs to another chat", () => {
    const final = message("m2", "assistant", "Done", 2);
    const base = { activeSessionId: "s-1", messages: [final], draftMessage: null };
    expect(selectStreamingDraft({ ...base, streamingDraft: { messageId: "m2", content: "Do" } })).toStrictEqual({ streamingMessageId: null, streamingText: "" });
    expect(selectStreamingDraft({
      ...base, messages: [], draftMessage: { ...final, session_id: "other" }, streamingDraft: { messageId: "m2", content: "Do" },
    })).toStrictEqual({ streamingMessageId: null, streamingText: "" });
    expect(selectStreamingDraft({ ...base, messages: [], streamingDraft: { messageId: "m3", content: "Do" } }))
      .toStrictEqual({ streamingMessageId: "m3", streamingText: "Do" });
  });
});

describe("next action", () => {
  it("asks for a clarification before an approval, and offers a preview last", async () => {
    const chat = await openChat({
      run_id: "run-1", run: { run_id: "run-1", status: "waiting_clarification" },
      clarifications: [clarification("pending")], approvals: [approval("a1", "plan")], diffs: [diff("index.html", "written")],
    });
    expect(must(chat.project()).nextAction).toStrictEqual({
      kind: "clarify_plan", message: "Which framework?", allowCustom: true,
      options: [{ id: "c1:1", label: "React", prompt: "React" }, { id: "c1:2", label: "Vue", prompt: "Vue" }],
    });

    chat.store.applySnapshot({ ...scope, clarifications: [clarification("answered")] });
    expect(must(chat.project()).nextAction).toStrictEqual({ kind: "confirm_plan", message: "Approve a1" });

    chat.store.applySnapshot({ ...scope, approvals: [approval("a1", "plan", "approved")] });
    expect(must(chat.project())).toMatchObject({
      nextAction: { kind: "preview_ready", message: "HTML artifact ready to preview.", preview: { target: "index.html" } },
      previewRecommendation: { target: "index.html" },
    });
  });

  it("offers a preview only for HTML that was written or verified, preferring the index page", async () => {
    expect(must((await openChat({ run_id: "run-1", diffs: [diff("index.html", "proposed")] })).project()).nextAction).toBeUndefined();
    expect(must((await openChat({ run_id: "run-1", diffs: [diff("app.js", "written")] })).project()).nextAction).toBeUndefined();
    const chat = await openChat({ run_id: "run-1", diffs: [diff("docs/page.html", "verified"), diff("index.html", "written")] });
    expect(must(chat.project()).previewRecommendation?.target).toBe("index.html");
  });

  it("never recommends deleted or conflicting HTML, even if it is an index page", async () => {
    const removed = diff("index.html", "verified", { change_type: "deleted" });
    const conflict = diff("docs/index.html", "conflict");
    const fallback = diff("docs/page.html", "written");
    const chat = await openChat({ run_id: "run-1", diffs: [removed, conflict, fallback] });
    expect(must(chat.project())).toMatchObject({
      nextAction: { kind: "preview_ready", preview: { target: fallback.path } },
      previewRecommendation: { target: fallback.path },
    });

    chat.store.applySnapshot({ ...scope, diffs: [removed, conflict] });
    expect(must(chat.project()).previewRecommendation).toBeUndefined();
    expect(must(chat.project()).nextAction).toBeUndefined();
  });
});

describe("plan, files, approvals and verification", () => {
  it("projects plan progress, aggregated file changes and the approvals that need a decision", async () => {
    const chat = await openChat({
      run_id: "run-1", run: running, messages: [message("m1", "user", "Build a page", 1)],
      plan: plan(task("t1", "done", "verified_passed"), task("t2", "in_progress")),
      diffs: [
        diff("index.html", "written", { change_type: "added", unified_diff: "--- /dev/null\n+++ b/index.html\n+<h1>Hi</h1>\n+<p>x</p>" }),
        diff("style.css", "proposed"),
      ],
      approvals: [approval("a-over", "overwrite"), approval("a-plan", "plan")],
    });
    const session = must(chat.project());

    expect(session.plan?.steps.map((step) => [step.id, step.status])).toStrictEqual([["t1", "completed"], ["t2", "in_progress"]]);
    expect(session.tasks.map((entry) => [entry.id, entry.status])).toStrictEqual([["t1", "done"], ["t2", "in_progress"]]);
    expect(session.progressEvents.map((event) => [event.id, event.status])).toStrictEqual([["task:t1", "completed"], ["task:t2", "running"]]);
    expect(session.patchProposals.map((proposal) => proposal.id)).toStrictEqual(["patch:run-1", "a-over"]);
    expect(session.patchProposals[0]).toMatchObject({
      status: "apply_started", requiresApproval: false,
      filesChanged: [{ path: "index.html", changeType: "create" }, { path: "style.css", changeType: "modify" }],
    });
    expect(session.patchProposals[1]).toMatchObject({
      requiresApproval: true, approvalId: "a-over", status: "proposed", riskLevel: "medium",
      filesChanged: [{ path: "a.html", changeType: "modify" }],
    });
    expect(session.runSummary).toMatchObject({
      status: "pending", filesChanged: [{ path: "index.html", added: 2, removed: 0, changeType: "create" }],
    });
  });

  const verdicts: Array<[string, VerificationCheckRecord[], string | undefined]> = [
    ["all checks pass", [check("c1", "verified_passed"), check("c2", "verified_passed")], "passed"],
    ["any check fails", [check("c1", "verified_passed"), check("c2", "verified_failed")], "failed"],
    ["a check is still running", [check("c1", "running")], "running"],
    ["a check cannot run", [check("c1", "verification_unavailable")], "unavailable"],
    ["a check has not run", [check("c1", "not_run")], "not_run"],
    ["a check reports a status nobody knows", [check("c1", "mystery" as VerificationStatus)], "unavailable"],
    ["there are no checks", [], undefined],
  ];
  it.each(verdicts)("reports %s", async (_name, checks, expected) => {
    const chat = await openChat({ run_id: "run-1", run: running, verification: checks });
    expect(must(chat.project()).verificationResult?.status).toBe(expected);
  });

  it("lets the run-level verification status decide when there are no checks", async () => {
    const chat = await openChat({ run_id: "run-1", run: { run_id: "run-1", status: "verified", verification_status: "verified_passed" } });
    expect(must(chat.project()).verificationResult).toMatchObject({ status: "passed", truthStatus: "verified_passed" });
  });
});

describe("decision pipeline", () => {
  it("builds the reasoning trace from rationale, tool calls and checks, and feeds the timeline", async () => {
    const chat = await openChat({
      run_id: "run-1", run: running, messages: [message("m1", "user", "Fix the header", 1)], verification: [check("c1", "verified_passed")],
    });
    chat.emit("step.rationale", { summary: "Read the page", agent_id: "orchestrator" });
    chat.emit("tool.started", { tool_call_id: "t1", tool: "read_file", agent_id: "orchestrator", path: "index.html" });
    chat.emit("tool.completed", { tool_call_id: "t1", tool: "read_file", ok: true });
    chat.emit("tool.started", { tool_call_id: "t2", tool: "write_file", path: "index.html" });

    const session = must(chat.project());
    const pipeline = must(session.latestDecisionPipeline);
    const trace = must(pipeline.reasoningTrace);
    expect(pipeline.turnUnderstanding?.originalRequest).toBe("Fix the header");
    expect(trace.steps).toHaveLength(1);
    expect(trace.steps[0].rationale).toBe("Read the page");
    expect(trace.steps[0].toolRequests.map((request) => [request.id, request.kind])).toStrictEqual([["t1", "read_file"], ["t2", "propose_patch"]]);
    expect(trace.toolResults.map((result) => [result.requestId, result.status])).toStrictEqual([["t1", "success"]]);
    expect(trace.verificationResults).toMatchObject([{ verdict: "pass" }]);
    expect(session.reasoningSummaries).toStrictEqual(["Read the page"]);
    expect(session.toolCalls.map((call) => [call.id, call.status])).toStrictEqual([["t1", "success"], ["t2", "running"]]);

    const timeline = buildReasoningTimeline(session);
    expect(timeline.items.length).toBeGreaterThan(0);
    expect(timeline.items.some((item) => item.kind === "tool")).toBe(true);
  });

  it("reports failed tools and answers in Arabic when the request was Arabic", async () => {
    const chat = await openChat({ run_id: "run-1", run: running, messages: [message("m1", "user", "اعمل ملف html", 1)] });
    chat.emit("tool.started", { tool_call_id: "t1", tool: "write_file", path: "index.html" });
    chat.emit("tool.completed", { tool_call_id: "t1", tool: "write_file", ok: false, error_code: "path_denied" });

    const session = must(chat.project());
    expect(session.responseLanguage).toBe("ar");
    expect(session.latestDecisionPipeline?.turnUnderstanding?.language).toBe("arabic");
    expect(session.latestDecisionPipeline?.reasoningTrace?.toolResults).toMatchObject([{ requestId: "t1", status: "failed", error: "path_denied" }]);
  });

  it("has no pipeline before the user has asked for anything", async () => {
    expect(must((await openChat({ run_id: "run-1", run: running })).project()).latestDecisionPipeline).toBeUndefined();
  });
});

describe("swarm graph", () => {
  const fiveLayer = check("local_swarm_5layer", "verified_passed", {
    kind: "swarm_verification",
    name: "Local 5-layer swarm",
    details: {
      role_calls: { topology_planner: 1, interface_architect: 1, leaf_builder: 3, adversarial_falsifier: 2, integration_verifier: 1, browser_interaction_author: 1 },
      layer_catches: { layer1_syntax: 2, layer4_falsifier: 1 },
    },
    artifacts: ["a.js", "b.js"],
  });
  const completed = { run_id: "run-1", status: "completed" } as const;

  it("has no graph when nothing reports agents, a plan or a swarm check", async () => {
    const session = must((await openChat({ run_id: "run-1", run: running })).project());
    expect(session.swarmState).toBeUndefined();
    expect(session.agentWorkStatuses).toStrictEqual([]);
    expect(session.orchestration).toBeUndefined();
  });

  it("roots the graph at the orchestrator as soon as the plan has tasks", async () => {
    const { swarmState } = must((await openChat({ run_id: "run-1", run: running, plan: plan(task("t1", "in_progress")) })).project());
    expect(swarmState).toMatchObject({
      rootId: "orchestrator", source: "orchestration", effectiveTotalLogicalAgents: 1, activeAgentCount: 1, statusCounts: { running: 1 },
    });
    expect(swarmState?.nodes).toMatchObject([{
      id: "orchestrator", kind: "coordinator", depth: 0, name: "Orchestrator", role: "Planner", status: "running", workItemRefs: ["t1"],
    }]);
  });

  it("hangs reported agents under their parents and re-roots unknown or cyclic parents", async () => {
    const chat = await openChat({ run_id: "run-1", run: running, messages: [message("m1", "user", "Build", 1)] });
    chat.emit("agent.status", { agent_id: "orchestrator", role: "orchestrator", status: "active", label: "Planner", run_id: "run-1" });
    chat.emit("agent.status", {
      agent_id: "worker:1", role: "worker", status: "active", label: "Worker 1", parent_id: "orchestrator", depth: 1, kind: "worker",
      target_files: ["index.html"], current_action: "Writing index.html",
    });
    chat.emit("agent.status", { agent_id: "swarm:worker:a.js", role: "worker", status: "completed", label: "a.js", parent_id: "swarm:planner", kind: "worker" });
    chat.emit("agent.status", { agent_id: "loop:a", status: "waiting", parent_id: "loop:b" });
    chat.emit("agent.status", { agent_id: "loop:b", status: "waiting", parent_id: "loop:a" });

    const session = must(chat.project());
    const graph = must(session.swarmState);
    expect(node(graph.nodes, "orchestrator")).toMatchObject({ status: "running", depth: 0 });
    expect(node(graph.nodes, "worker:1")).toMatchObject({
      parentId: "orchestrator", depth: 1, kind: "worker", status: "running", targetFiles: ["index.html"], currentAction: "Writing index.html",
    });
    expect(node(graph.nodes, "swarm:worker:a.js")).toMatchObject({ parentId: "orchestrator", depth: 1, status: "completed" });
    for (const entry of graph.nodes) {
      const seen = new Set<string>();
      for (let cursor: string | undefined = entry.id; cursor && cursor !== "orchestrator"; cursor = node(graph.nodes, cursor)?.parentId) {
        expect(seen.has(cursor)).toBe(false);
        seen.add(cursor);
      }
    }
    expect(graph).toMatchObject({
      source: "orchestration", effectiveTotalLogicalAgents: 5, activeAgentCount: 2,
      statusCounts: { running: 2, completed: 1, queued: 2, failed: 0 },
      activityProjection: { counters: { agentsActive: 2, agentsDone: 1, agentsFailed: 0 } },
    });
    expect(new Set(session.agentWorkStatuses.map((status) => status.agentName)).size).toBe(4);
  });

  it("resets run-scoped agents and trace records and ignores delayed events from an earlier run", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    chat.emit("agent.status", { agent_id: "worker:old", status: "active" });
    chat.emit("tool.started", { tool_call_id: "tool-old", tool: "read_file" });
    chat.emit("step.rationale", { summary: "Previous run rationale" });
    expect(chat.store.getState()).toMatchObject({
      activeCount: 1, agents: [{ agent_id: "worker:old" }],
      toolRecords: [{ tool_call_id: "tool-old" }], rationaleSteps: [{ summary: "Previous run rationale" }],
    });

    chat.emit("run.status", { status: "running" }, "run-2");
    expect.soft(chat.store.getState()).toMatchObject({ runId: "run-2", activeCount: 0, agents: [], toolRecords: [], rationaleSteps: [] });
    expect.soft(must(chat.project()).swarmState).toBeUndefined();
    chat.emit("agent.status", { agent_id: "worker:late", status: "active" }, "run-1");
    chat.emit("tool.completed", { tool_call_id: "tool-old", tool: "read_file" }, "run-1");
    chat.emit("step.rationale", { summary: "A delayed rationale" }, "run-1");
    chat.emit("agent.status", { agent_id: "worker:new", status: "active" }, "run-2");
    chat.emit("agent.status", { agent_id: "worker:legacy", status: "waiting" }, null);
    expect(chat.store.getState()).toMatchObject({ runId: "run-2", activeCount: 1, stepRationale: null, toolRecords: [], rationaleSteps: [] });
    const graph = must(must(chat.project()).swarmState);
    expect(graph.nodes.map((entry) => entry.id)).toEqual(["orchestrator", "worker:new", "worker:legacy"]);
  });

  it("filters foreign-run workers at projection time and keeps legacy unscoped workers", async () => {
    const chat = await openChat({
      run: running,
      agents: [
        { agent_id: "worker:previous", run_id: "older", state: "active" },
        { agent_id: "worker:current", run_id: "run-1", state: "active" },
        { agent_id: "worker:legacy", state: "waiting" },
      ],
    });
    const graph = must(must(chat.project()).swarmState);
    expect(graph.nodes.map((entry) => entry.id)).toEqual(["orchestrator", "worker:current", "worker:legacy"]);
    expect(graph.activeAgentCount).toBe(2);
  });

  it("rebuilds the 5-layer stages a recorded run proves but never reported", async () => {
    const chat = await openChat({ run_id: "run-1", run: completed, verification: [fiveLayer] });
    const graph = must(must(chat.project()).swarmState);

    expect(graph.nodes.map((entry) => entry.id)).toStrictEqual([
      "orchestrator", "swarm:planner", "swarm:worker:a.js", "swarm:worker:b.js", "swarm:falsifier", "swarm:integration", "swarm:verifier",
    ]);
    expect(node(graph.nodes, "swarm:planner")).toMatchObject({ parentId: "orchestrator", depth: 1, kind: "specialist" });
    expect(node(graph.nodes, "swarm:worker:b.js")).toMatchObject({ parentId: "swarm:planner", depth: 2, kind: "worker", targetFiles: ["b.js"] });
    expect(node(graph.nodes, "swarm:integration")).toMatchObject({ parentId: "orchestrator", kind: "gate" });
    expect(graph).toMatchObject({
      source: "provider_backed_swarm", effectiveTotalLogicalAgents: 7, activeAgentCount: 0, statusCounts: { completed: 7 },
      metrics: { "role:leaf_builder": 3, "catch:layer1_syntax": 2 },
      activityProjection: { counters: { thoughts: 9, agentsDone: 7 } },
    });
  });

  it("enriches the stage nodes a live run reported instead of duplicating them", async () => {
    const chat = await openChat({ run_id: "run-1", run: completed, verification: [fiveLayer] });
    chat.emit("agent.status", { agent_id: "swarm:planner", role: "specialist", status: "completed", label: "Decomposer", parent_id: "orchestrator", depth: 1, kind: "specialist" });
    chat.emit("agent.status", { agent_id: "swarm:worker:a.js", role: "worker", status: "completed", label: "a.js", parent_id: "swarm:planner", depth: 2, kind: "worker" });

    const graph = must(must(chat.project()).swarmState);
    const ids = graph.nodes.map((entry) => entry.id);
    expect(ids.filter((id) => id === "swarm:planner")).toHaveLength(1);
    expect(ids).not.toContain("swarm:worker:b.js");
    expect(ids).toEqual(expect.arrayContaining(["swarm:falsifier", "swarm:integration", "swarm:verifier"]));
    expect(node(graph.nodes, "swarm:planner")?.metrics).toMatchObject({ completedWorkItemCount: 2, failureCount: 0 });
    expect(graph.source).toBe("mixed");
  });

  it("projects the same events to the same session", async () => {
    const run = async () => {
      const chat = await openChat({ run_id: "run-1", run: running, messages: [message("m1", "user", "Build", 1)], plan: plan(task("t1", "in_progress")) });
      chat.emit("agent.status", { agent_id: "worker:1", status: "active", parent_id: "orchestrator", depth: 1, kind: "worker" });
      chat.emit("tool.started", { tool_call_id: "t1", tool: "read_file", agent_id: "worker:1", path: "index.html" });
      return must(chat.project());
    };
    expect(await run()).toStrictEqual(await run());
  });
});

describe("sparse records", () => {
  it("projects a state that only knows its chat id", () => {
    expect(projectStudioStateToOrchCodeSession({ activeSessionId: "s-9" })).toMatchObject({
      id: "s-9", workspacePath: "", status: "created", messages: [], tasks: [], patchProposals: [], streamingMessageId: null,
    });
  });

  it("projects wire records with missing fields without throwing", async () => {
    const sparse = {
      plan: { plan_id: "p", goal: "", tasks: [{ task_id: "t1" }], plan_hash: "", workspace_state_hash: "", revision: 0, approved: false },
      diffs: [{ path: "x.html", state: "written" }],
      approvals: [{ approval_id: "a1", ...scope, status: "pending" }],
      verification: [{ check_id: "c1" }],
    } as unknown as SessionSnapshot;
    const chat = await openChat({ run_id: "run-1", run: running, ...sparse });

    const session = must(chat.project());
    expect(session.tasks[0]).toMatchObject({ id: "t1", title: "t1", status: "todo" });
    expect(session.patchProposals.map((proposal) => proposal.id)).toStrictEqual(["patch:run-1"]);
    expect(session.verificationResult).toMatchObject({ status: "not_run", checks: [{ id: "c1", name: "c1" }] });
    expect(session.nextAction).toMatchObject({ kind: "confirm_plan" });
  });
});
