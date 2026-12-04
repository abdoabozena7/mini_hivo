import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentRuntimeSession, AgentRuntimeSwarmNode } from "@hivo/protocol";
import { HivoApiClient, setActiveHivoClient } from "../api/client";
import type { HivoApiClient as RuntimeClient, SessionSnapshot, WorkspaceCommandResult } from "../api/client";
import { App } from "../app/App";
import { projectStudioStateToOrchCodeSession } from "../app/orchcodeProjection";
import type { ProjectedOrchCodeSession } from "../app/orchcodeProjection";
import { buildReasoningTimeline } from "../app/reasoningTimeline";
import { SwarmAgentInspector } from "../app/swarm/SwarmInspectorAndOverview";
import type {
  ChatMessage, DiffFileState, EventType, FileDiffRecord, JsonObject, PlanSnapshot, PlanTaskItem, VerificationCheckRecord,
  VerificationStatus, WorkspaceRecord,
} from "../protocol/types";
import { createStudioStore } from "../store/studioStore";

const scope = { workspace_id: "ws-1", session_id: "s-1" };
const at = (second: number) => `2026-01-01T00:00:${String(second).padStart(2, "0")}Z`;
const running = { run_id: "run-1", status: "running" } as const;
const completed = { run_id: "run-1", status: "completed" } as const;

function must<T>(value: T | null | undefined): T {
  if (value === null || value === undefined) throw new Error("Expected a value.");
  return value;
}

const message = (id: string, role: ChatMessage["role"], content: string, second: number, extra: Partial<ChatMessage> = {}): ChatMessage => ({
  message_id: id, ...scope, run_id: "run-1", role, content, client_message_id: null, token_usage: null, created_at: at(second), ...extra,
});
const task = (id: string, title: string, files: string[]): PlanTaskItem => ({
  task_id: id, title, description: "", target_files: files, depends_on: [], acceptance_criteria: [], status: "in_progress",
  verification_status: "not_run", verification_detail: null,
});
const plan = (...tasks: PlanTaskItem[]): PlanSnapshot => ({
  plan_id: "plan-1", goal: "Build a calculator", tasks, plan_hash: "h", workspace_state_hash: "w", revision: 1, approved: true,
});
const diff = (path: string, state: DiffFileState): FileDiffRecord => ({
  path, state, change_type: "added", unified_diff: null, pre_sha256: null, post_sha256: null, verified: state === "verified",
});
const check = (id: string, status: VerificationStatus, kind?: string): VerificationCheckRecord => ({
  check_id: id, kind: kind as string, name: `Check ${id}`, status, summary: `${id} ${status}`, details: null, artifacts: [],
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

const nodeOf = (session: ProjectedOrchCodeSession, id: string) => must(session.swarmState?.nodes.find((entry) => entry.id === id));

afterEach(() => {
  cleanup();
  setActiveHivoClient(null);
});

describe("swarm graph truth", () => {
  it("draws no swarm for a plain chat that reports only the orchestrator placeholder", async () => {
    const chat = await openChat({ run_id: "run-1", run: running, messages: [message("m1", "user", "hi", 1)] });
    chat.emit("agent.status", { agent_id: "orchestrator", role: "orchestrator", status: "active", label: "Planner" });
    expect(must(chat.project()).swarmState).toBeUndefined();

    chat.emit("message.completed", { message_id: "m2", role: "assistant", content: "Hello!" });
    chat.emit("run.status", { status: "completed" });
    const done = must(chat.project());
    expect(done.status).toBe("completed");
    expect(done.swarmState).toBeUndefined();
    expect(done.agentWorkStatuses).toStrictEqual([]);
    expect(done.orchestration).toBeUndefined();
  });

  it("draws the swarm as soon as a worker reports, a plan exists, or a swarm or hybrid run has started", async () => {
    const worker = await openChat({ run_id: "run-1", run: running });
    worker.emit("agent.status", { agent_id: "orchestrator", status: "active" });
    worker.emit("agent.status", { agent_id: "worker:1", status: "active", kind: "worker", parent_id: "orchestrator" });
    expect(must(worker.project()).swarmState?.nodes.map((entry) => entry.id)).toStrictEqual(["orchestrator", "worker:1"]);

    const planned = await openChat({ run_id: "run-1", run: running, plan: plan(task("t1", "Implement a.py", ["a.py"])) });
    expect(must(planned.project()).swarmState?.nodes.map((entry) => entry.id)).toStrictEqual(["orchestrator"]);

    for (const mode of ["swarm", "hybrid"] as const) {
      const chat = await openChat({ run_id: "run-1", run: running });
      chat.store.setRoutingMode(mode);
      expect(must(chat.project()).swarmState?.nodes.map((entry) => entry.id), mode).toStrictEqual(["orchestrator"]);
    }
  });

  it("does not draw a swarm for a chat that never ran, even in swarm mode, or for chat and inspect modes", async () => {
    const fresh = await openChat();
    fresh.store.setRoutingMode("swarm");
    expect(must(fresh.project()).swarmState).toBeUndefined();

    for (const mode of ["chat", "inspect"] as const) {
      const chat = await openChat({ run_id: "run-1", run: running });
      chat.store.setRoutingMode(mode);
      chat.emit("agent.status", { agent_id: "orchestrator", status: "active" });
      expect(must(chat.project()).swarmState, mode).toBeUndefined();
    }
  });

  const stageEvents = (chat: Awaited<ReturnType<typeof openChat>>) => {
    chat.emit("agent.status", { agent_id: "orchestrator", role: "orchestrator", status: "active", label: "Planner" });
    chat.emit("agent.status", {
      agent_id: "worker:1", role: "worker", status: "active", label: "Local swarm", parent_id: "orchestrator", depth: 1, kind: "worker",
      target_files: ["calc_core.py"],
    });
  };

  it("drops the legacy Local swarm wrapper once the real stage nodes report", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    stageEvents(chat);
    chat.emit("agent.status", {
      agent_id: "swarm:planner", role: "specialist", status: "completed", label: "Layer 1 · Decomposer", parent_id: "orchestrator", depth: 1,
      kind: "specialist", current_action: "", summary: "Stage finished.",
    });
    chat.emit("agent.status", {
      agent_id: "swarm:worker:calc_core.py", role: "worker", status: "active", label: "Layer 2 · Worker (calc_core.py)",
      parent_id: "swarm:planner", depth: 2, kind: "worker", target_files: ["calc_core.py"], current_action: "Drafting and checking the module",
    });

    const session = must(chat.project());
    const graph = must(session.swarmState);
    expect(graph.nodes.map((entry) => [entry.id, entry.parentId, entry.depth])).toStrictEqual([
      ["orchestrator", undefined, 0], ["swarm:planner", "orchestrator", 1], ["swarm:worker:calc_core.py", "swarm:planner", 2],
    ]);
    expect(graph).toMatchObject({ effectiveTotalLogicalAgents: 3, activeAgentCount: 2, statusCounts: { completed: 1, running: 2 } });
    expect(session.agentWorkStatuses.map((status) => status.agentName)).toStrictEqual(["Layer 1 · Decomposer", "Layer 2 · Worker (calc_core.py)"]);
  });

  it("keeps the wrapper while it is the only evidence of the swarm", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    stageEvents(chat);
    expect(must(chat.project()).swarmState?.nodes.map((entry) => entry.id)).toStrictEqual(["orchestrator", "worker:1"]);
  });

  it("drops the wrapper when the stages are rebuilt from the recorded check, and reports the graph as recorded only", async () => {
    const recorded: VerificationCheckRecord = {
      ...check("local_swarm_5layer", "verified_passed", "swarm_verification"),
      details: { role_calls: { topology_planner: 1, leaf_builder: 2 }, layer_catches: {} }, artifacts: ["calc_core.py"],
    };
    const chat = await openChat({ run_id: "run-1", run: completed, verification: [recorded] });
    stageEvents(chat);
    const graph = must(must(chat.project()).swarmState);
    expect(graph.nodes.map((entry) => entry.id)).toStrictEqual(["orchestrator", "swarm:planner", "swarm:worker:calc_core.py"]);
    expect(graph.source).toBe("provider_backed_swarm");
  });

  it("keeps a live stage's objective stable instead of echoing its finished summary", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    chat.emit("agent.status", {
      agent_id: "swarm:worker:cli.py", role: "worker", status: "completed", label: "Layer 2 · Worker (cli.py)", parent_id: "swarm:planner",
      kind: "worker", current_action: "", summary: "Stage finished.",
    });
    chat.emit("agent.status", { agent_id: "worker:2", status: "completed", kind: "worker", current_action: "", summary: "Wrote x." });
    const session = must(chat.project());
    expect(nodeOf(session, "swarm:worker:cli.py")).toMatchObject({ objective: "Drafting and checking the module: cli.py", summary: "Stage finished." });
    expect(nodeOf(session, "swarm:worker:cli.py")).not.toHaveProperty("currentAction");
    // An agent that is not one of the swarm stages keeps describing its objective from what it reports.
    expect(nodeOf(session, "worker:2").objective).toBe("Wrote x.");
  });

  const landedRun = async () => {
    const chat = await openChat({
      run_id: "run-1", run: completed, messages: [message("m1", "user", "Build a calculator", 1)],
      plan: plan(task("file-1", "Implement calc_core.py", ["calc_core.py"]), task("file-2", "Implement cli.py", ["cli.py"])),
      diffs: [diff("calc_core.py", "verified"), diff("cli.py", "proposed"), diff("notes.md", "written")],
    });
    chat.emit("agent.status", { agent_id: "orchestrator", status: "completed", label: "Planner" });
    chat.emit("agent.status", {
      agent_id: "swarm:worker:calc_core.py", status: "completed", kind: "worker", parent_id: "orchestrator", target_files: ["calc_core.py"],
    });
    chat.emit("agent.status", {
      agent_id: "swarm:worker:cli.py", status: "completed", kind: "worker", parent_id: "orchestrator", target_files: ["cli.py"],
    });
    chat.emit("agent.status", {
      agent_id: "swarm:falsifier", status: "completed", kind: "specialist", parent_id: "orchestrator", target_files: ["calc_core.py"],
    });
    return must(chat.project());
  };

  it("credits a worker with the files it targets only once they landed, and links the tasks it owns", async () => {
    const session = await landedRun();
    expect(nodeOf(session, "swarm:worker:calc_core.py")).toMatchObject({
      targetFiles: ["calc_core.py"], changedFiles: ["calc_core.py"], artifactRefs: ["calc_core.py"], workItemRefs: ["file-1"],
    });
    // A proposed file has not changed anything yet, and a reviewer that merely targets a file did not write it.
    expect(nodeOf(session, "swarm:worker:cli.py")).toMatchObject({ targetFiles: ["cli.py"], changedFiles: [], artifactRefs: [], workItemRefs: ["file-2"] });
    expect(nodeOf(session, "swarm:falsifier")).toMatchObject({ changedFiles: [], artifactRefs: [] });
    expect(nodeOf(session, "orchestrator")).toMatchObject({ changedFiles: ["calc_core.py", "notes.md"], workItemRefs: ["file-1", "file-2"] });
    expect(session.orchestration?.agentRuns.find((run) => run.id === "swarm:worker:calc_core.py")?.changedFiles).toStrictEqual(["calc_core.py"]);
  });

  it("keeps the files an agent itself reports as changed", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    chat.emit("agent.status", { agent_id: "worker:1", status: "active", kind: "worker", target_files: ["a.py"], changed_files: ["a.py", "b.py"] });
    expect(nodeOf(must(chat.project()), "worker:1")).toMatchObject({ changedFiles: ["a.py", "b.py"], artifactRefs: ["a.py", "b.py"] });
  });

  it("gives the orchestrator its own scope instead of the run summary", async () => {
    const session = await landedRun();
    const root = nodeOf(session, "orchestrator");
    expect(root.summary).toBe("Coordinated 2 task(s) across 3 agent(s).");
    expect(session.runSummary?.summary).toMatch(/^Completed/);
    expect(root.summary).not.toBe(session.runSummary?.summary);

    const chat = await openChat({ run_id: "run-1", run: running, plan: plan(task("t1", "Implement a.py", ["a.py"])) });
    expect(nodeOf(must(chat.project()), "orchestrator").summary).toBe("Planned 1 task(s).");
    chat.emit("agent.status", { agent_id: "orchestrator", status: "active", summary: "Approved the plan." });
    expect(nodeOf(must(chat.project()), "orchestrator").summary).toBe("Approved the plan.");

    const placeholder = await openChat({ run_id: "run-1", run: running, messages: [message("m1", "user", "Build it", 1)] });
    placeholder.store.setRoutingMode("swarm");
    expect(nodeOf(must(placeholder.project()), "orchestrator").summary).toBe("Build it");
  });
});

describe("reasoning timeline", () => {
  const finished = async (messages: ChatMessage[]) => {
    const chat = await openChat({ run_id: "run-1", run: completed, messages, verification: [check("c1", "verified_passed", "web_behavior")] });
    return must(chat.project());
  };
  const hasResultRow = (session: AgentRuntimeSession) => buildReasoningTimeline(session).items.some((item) => item.id === "reasoning:result");

  it("adds no Final response row once the assistant has replied, because the reply is the final response", async () => {
    const answered = await finished([message("m1", "user", "Fix it", 1), message("m2", "assistant", "Fixed it.", 2)]);
    expect(answered.latestDecisionPipeline?.outcome?.action).toBe("ANSWER");
    expect(hasResultRow(answered)).toBe(false);
    expect(answered.latestDecisionPipeline?.outcome?.reason).not.toBe(answered.runSummary?.summary);
  });

  it("keeps the Final response row when no reply has arrived for the latest request", async () => {
    const unanswered = await finished([message("m1", "user", "Fix it", 1)]);
    const row = buildReasoningTimeline(unanswered).items.find((item) => item.id === "reasoning:result");
    expect(row?.summary).toBe(unanswered.runSummary?.summary);

    const stale = await finished([message("m1", "assistant", "An earlier answer", 1), message("m2", "user", "Another question", 2)]);
    expect(hasResultRow(stale)).toBe(true);
  });

  it("does not announce a next step after a finished session, only what the runtime recommends", async () => {
    const base = await finished([message("m1", "user", "Fix it", 1), message("m2", "assistant", "Fixed.", 2)]);
    const progress: AgentRuntimeSession["progressEvents"][number] = {
      id: "p", sessionId: "s-1", stage: "planning", taskTitle: "Verification", summary: "Checked.", status: "completed", targetFiles: [],
      createdAt: at(1),
    };
    const preview = { type: "file", target: "index.html", description: "HTML artifact ready to preview." } as const;
    const session: AgentRuntimeSession = {
      ...base, swarmState: undefined, latestDecisionPipeline: undefined, progressEvents: [progress],
      nextAction: { kind: "preview_ready", message: "HTML artifact ready to preview.", preview },
    };
    expect(buildReasoningTimeline(session).nextStepTitle).toBe("HTML artifact ready to preview.");
    expect(buildReasoningTimeline({ ...session, status: "running" }).nextStepTitle).toBe("Final response");
  });
});

describe("verification summary", () => {
  const summaries = async (checks: VerificationCheckRecord[], extra: SessionSnapshot = {}) => {
    const session = must((await openChat({ run_id: "run-1", run: completed, verification: checks, ...extra })).project());
    return { verification: session.verificationResult?.summary, run: session.runSummary?.summary };
  };

  it("names the kinds of check behind a pass, and flags a pass that only the swarm's own verification vouches for", async () => {
    expect(await summaries([check("c1", "verified_passed", "swarm_verification")])).toStrictEqual({
      verification: "1 of 1 check passed (swarm verification only).", run: "Completed 1 of 1 check passed (swarm verification only).",
    });
    expect((await summaries([
      check("c1", "verified_passed", "web_behavior"), check("c2", "verified_passed", "swarm_verification"),
      check("c3", "verification_unavailable", "python_behavior"),
    ])).verification).toBe("2 of 3 checks passed (web behavior, swarm verification); needs attention: Check c3.");
  });

  it("does not invent a kind for a check that reports none, or for one that did not pass", async () => {
    const sparse = { check_id: "c1", status: "verified_passed" } as unknown as VerificationCheckRecord;
    expect((await summaries([sparse])).verification).toBe("1 of 1 check passed.");
    expect((await summaries([check("c1", "verified_failed", "web_behavior")])).verification).toBe("0 of 1 check passed; needs attention: Check c1.");
  });

  it("describes a run-level verdict without individual checks in plain words", async () => {
    const verdict = async (status: VerificationStatus) => (await summaries([], { run: { run_id: "run-1", status: "completed", verification_status: status } })).verification;
    expect(await verdict("verified_passed")).toBe("Verification passed; no individual checks were reported.");
    expect(await verdict("verification_unavailable")).toBe("Verification was unavailable, so the result is unverified.");
    expect(await verdict("verified_failed")).toBe("Verification failed; no individual checks were reported.");
  });
});

describe("token usage", () => {
  it("passes each message's reported usage on and sums the run's counts without inventing any", async () => {
    const usage = { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 };
    const chat = await openChat({
      run_id: "run-1", run: completed,
      messages: [
        message("m1", "user", "Build it", 1),
        message("m2", "assistant", "Which framework?", 2, { token_usage: usage }),
        message("m3", "assistant", "Done", 3, { token_usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5, cached_tokens: null } }),
        message("m0", "assistant", "An earlier run", 0, { run_id: "run-0", token_usage: { total_tokens: 100 } }),
      ],
    });
    const session = must(chat.project());
    expect(session.tokenUsage).toStrictEqual({ prompt_tokens: 13, completion_tokens: 7, total_tokens: 20 });
    const byId = new Map(session.messages.map((entry) => [entry.id, entry]));
    expect(byId.get("m2")?.tokenUsage).toBe(chat.store.getState().messages.find((entry) => entry.message_id === "m2")?.token_usage);
    expect(byId.get("m1")).not.toHaveProperty("tokenUsage");
  });

  it("ignores malformed counts, a run without ids, and runs that reported nothing", async () => {
    const malformed = { total_tokens: -1, prompt_tokens: 1.5, completion_tokens: "7", reasoning_tokens: null, cost: 3 };
    const noisy = await openChat({ run_id: "run-1", run: completed, messages: [message("m1", "assistant", "Done", 1, { token_usage: malformed })] });
    expect(must(noisy.project()).tokenUsage).toBeUndefined();

    const silent = await openChat({ run_id: "run-1", run: completed, messages: [message("m1", "assistant", "Done", 1)] });
    expect(must(silent.project()).tokenUsage).toBeUndefined();

    const unscoped = projectStudioStateToOrchCodeSession({
      activeSessionId: "s-1", messages: [message("m1", "assistant", "Done", 1, { run_id: null, token_usage: { total_tokens: 4 } })],
    });
    expect(unscoped?.tokenUsage).toBeUndefined();
    expect(unscoped?.messages[0]?.tokenUsage).toStrictEqual({ total_tokens: 4 });
  });
});

describe("terminal command records", () => {
  const ran: WorkspaceCommandResult = {
    command: "git status", cwd: "D:/ws-1", risk: "safe", status: "completed", exit_code: 0, stdout: "clean", stderr: "", message: "",
  };

  it("surfaces the command run from the workspace terminal as a user-run execution", () => {
    const session = must(projectStudioStateToOrchCodeSession({ activeSessionId: "s-1", terminalResult: ran }));
    expect(session.commandExecutions).toMatchObject([{
      id: "terminal:s-1", sessionId: "s-1", command: "git status", cwd: "D:/ws-1", risk: "safe", status: "completed", exitCode: 0,
      stdout: "clean", stderr: "", autoRun: false,
      provenance: { source: "user", trigger: "manual", requestedBy: "user", approvalSource: "manual", policyDecision: "allow" },
    }]);
    expect(session.commandExecutions[0]).not.toHaveProperty("message");
    expect(session.commandRequests).toStrictEqual([]);
  });

  it("reports a blocked command as denied without an exit code, and shows nothing when no command ran", () => {
    const blocked = { ...ran, command: "rm -rf /", risk: "dangerous", status: "blocked", exit_code: null, message: "Command is not allowed." } as const;
    const [execution] = must(projectStudioStateToOrchCodeSession({ activeSessionId: "s-1", terminalResult: blocked })).commandExecutions;
    expect(execution).toMatchObject({
      status: "blocked", risk: "dangerous", message: "Command is not allowed.", provenance: { approvalSource: "denied", policyDecision: "deny" },
    });
    expect(execution).not.toHaveProperty("exitCode");
    expect(must(projectStudioStateToOrchCodeSession({ activeSessionId: "s-1" })).commandExecutions).toStrictEqual([]);
    expect(must(projectStudioStateToOrchCodeSession({ activeSessionId: "s-1", terminalResult: null })).commandExecutions).toStrictEqual([]);
  });
});

describe("store truth", () => {
  const workspace = (id: string): WorkspaceRecord => ({
    workspace_id: id, name: id, path: `D:/${id}`, created_at: at(0), last_opened_at: null, available: true,
  });
  const fakeApi = (overrides: Record<string, unknown> = {}) => ({
    getHealth: async () => ({ ok: true }),
    listWorkspaces: async () => [workspace("ws-1")],
    listSessions: async () => [{ session_id: "s-1", workspace_id: "ws-1", title: "New chat" }],
    getSessionSnapshot: async () => ({}),
    connectSessionStream: () => ({ close: vi.fn() }),
    ...overrides,
  }) as unknown as RuntimeClient;

  async function openListed() {
    const store = createStudioStore(fakeApi());
    await store.initialize();
    await store.selectWorkspace("ws-1");
    await store.selectSession("ws-1", "s-1");
    let seq = 10;
    return {
      store,
      snapshotEvent: (payload: JsonObject) => store.applyEvent({
        ...scope, run_id: null, event_id: `e-${++seq}`, seq, type: "session.snapshot", ephemeral: false, created_at: at(1), payload,
      }),
    };
  }

  it("shows a session.snapshot title at once in the sessions list and in the active session", async () => {
    const { store, snapshotEvent } = await openListed();
    expect(store.getState().session?.title).toBe("New chat");

    snapshotEvent({ ...scope, title: "Build a calculator", status: "idle" });
    expect(store.getState().sessionsByWorkspace["ws-1"]?.map((entry) => entry.title)).toStrictEqual(["Build a calculator"]);
    expect(store.getState().session?.title).toBe("Build a calculator");

    snapshotEvent({ snapshot: { session: { ...scope, title: "Renamed" } } });
    expect(store.getState().session?.title).toBe("Renamed");
  });

  it("ignores a snapshot title that is blank, or that belongs to another chat", async () => {
    const { store, snapshotEvent } = await openListed();
    snapshotEvent({ ...scope, title: "   " });
    snapshotEvent({ ...scope, title: null });
    snapshotEvent({ workspace_id: "ws-1", session_id: "other", title: "Someone else's chat" });
    expect(store.getState().sessionsByWorkspace["ws-1"]?.map((entry) => [entry.session_id, entry.title])).toStrictEqual([["s-1", "New chat"]]);
  });

  it("counts the events that can change workspace files, and nothing else", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    const revision = () => chat.store.getState().workspaceFileRevision;
    expect(revision()).toBe(0);

    chat.emit("file.diff.updated", { diffs: [{ path: "a.py", state: "written", change_type: "added" }] });
    expect(revision()).toBe(1);
    chat.emit("checkpoint.restored", { checkpoint_id: "cp-1", ...scope });
    expect(revision()).toBe(2);
    chat.emit("run.status", { status: "completed" });
    expect(revision()).toBe(3);

    // Anything else, including a run that has not finished, leaves the files as they were.
    for (const [type, payload] of [
      ["run.status", { status: "running" }], ["run.status", { status: "paused" }], ["step.rationale", { summary: "Plan" }],
      ["checkpoint.created", { checkpoint_id: "cp-2", ...scope }], ["agent.status", { agent_id: "w", status: "active" }],
    ] as const) {
      chat.emit(type, payload, "run-2");
    }
    expect(revision()).toBe(3);

    for (const status of ["failed", "cancelled", "verified", "already_verified", "failed_provider"]) {
      const before = revision();
      chat.emit("run.status", { status }, "run-2");
      expect(revision(), status).toBe(before + 1);
    }
  });

  it("does not count replays behind the snapshot cursor or another workspace's events", async () => {
    const chat = await openChat({ run_id: "run-1", run: running, last_seq: 50 });
    const revision = () => chat.store.getState().workspaceFileRevision;
    chat.store.applyEvent({
      ...scope, run_id: "run-1", event_id: "old", seq: 3, type: "file.diff.updated", ephemeral: false, created_at: at(1), payload: { diffs: [] },
    });
    expect(revision()).toBe(0);

    chat.store.applyEvent({
      workspace_id: "ws-2", session_id: "s-9", run_id: "run-9", event_id: "elsewhere", seq: 1, type: "file.diff.updated", ephemeral: false,
      created_at: at(1), payload: { diffs: [] },
    });
    expect(revision()).toBe(0);

    chat.store.applyEvent({
      ...scope, run_id: "run-1", event_id: "new", seq: 51, type: "file.diff.updated", ephemeral: false, created_at: at(2), payload: { diffs: [] },
    });
    expect(revision()).toBe(1);
  });

  it("keeps the files an agent reports as changed and drops reports of the wrong type", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    chat.emit("agent.status", { agent_id: "worker:1", status: "active", changed_files: ["a.py", 7, null] });
    expect(chat.store.getState().agents[0]?.changed_files).toStrictEqual(["a.py"]);
    chat.emit("agent.status", { agent_id: "worker:1", status: "completed" });
    expect(chat.store.getState().agents[0]?.changed_files).toStrictEqual(["a.py"]);

    chat.emit("agent.status", { agent_id: "worker:2", status: "waiting", changed_files: "a.py" });
    expect(chat.store.getState().agents[1]).not.toHaveProperty("changed_files");
  });

  it("releases the client's preview blobs on disconnect, and tolerates a client that has none", async () => {
    const clearPreviewUrls = vi.fn();
    const store = createStudioStore(fakeApi({ clearPreviewUrls }));
    await store.initialize();
    expect(clearPreviewUrls).not.toHaveBeenCalled();
    store.disconnect();
    expect(clearPreviewUrls).toHaveBeenCalledOnce();

    const legacy = createStudioStore(fakeApi());
    await legacy.initialize();
    expect(() => legacy.disconnect()).not.toThrow();
  });

  it("preserves prior landed diffs across a read-only follow-up without claiming them as current-run writes", async () => {
    const chat = await openChat({ run_id: "run-1", run: running });
    chat.emit("file.diff.updated", { diffs: [{ path: "calc.py", state: "verified", change_type: "added", verified: true }] });
    chat.emit("run.status", { status: "verified", modified_files: ["calc.py"], file_changes: 1 });
    expect(must(projectStudioStateToOrchCodeSession(chat.store.getState())).runSummary?.summary).toContain("1 file written (calc.py)");

    // Read-only follow-up turn over SSE: Diff drawer keeps calc.py, but summary never claims calc.py was written again.
    chat.emit("run.status", { status: "running", modified_files: [], file_changes: 0 }, "run-2");
    chat.emit("run.status", { status: "completed", modified_files: [], file_changes: 0 }, "run-2");
    expect(chat.store.getState().diffs.map((diff) => diff.path)).toStrictEqual(["calc.py"]);
    expect(must(projectStudioStateToOrchCodeSession(chat.store.getState())).runSummary?.summary).toBe("Completed");

    // REST reload of the read-only follow-up produces the exact same outcome.
    chat.store.applySnapshot({
      workspace_id: "ws-1", session_id: "s-1", last_seq: 999,
      run: { run_id: "run-2", status: "completed", modified_files: [], file_changes: 0 } as unknown as SessionSnapshot["run"],
      diffs: [{ path: "calc.py", state: "verified", change_type: "added", unified_diff: null, pre_sha256: null, post_sha256: "h", verified: true }],
    });
    expect(chat.store.getState().diffs.map((diff) => diff.path)).toStrictEqual(["calc.py"]);
    expect(must(projectStudioStateToOrchCodeSession(chat.store.getState())).runSummary?.summary).toBe("Completed");
  });

  it("never credits a failed worker with files changed by a later worker, and scopes terminal runs to their chat", async () => {
    const swarm = must(projectStudioStateToOrchCodeSession({
      activeSessionId: "s-1", runId: "run-1", runStatus: "verified", routingMode: "hybrid",
      diffs: [{ path: "shared.py", state: "verified", change_type: "modified", unified_diff: null, pre_sha256: null, post_sha256: "h", verified: true }],
      agents: [
        { agent_id: "worker:1", state: "failed", status: "failed", role: "worker", kind: "worker", target_files: ["shared.py"], changed_files: [] },
        { agent_id: "worker:2", state: "completed", status: "completed", role: "worker", kind: "worker", target_files: ["shared.py"], changed_files: ["shared.py"] },
      ],
    })).swarmState;
    expect(swarm?.nodes.find((node) => node.id === "worker:1")?.changedFiles).toStrictEqual([]);
    expect(swarm?.nodes.find((node) => node.id === "worker:2")?.changedFiles).toStrictEqual(["shared.py"]);

    const ran: WorkspaceCommandResult = {
      command: "git status", cwd: "D:/ws-1", status: "completed", risk: "safe", exit_code: 0, stdout: "clean", stderr: "", message: "",
    };
    expect(must(projectStudioStateToOrchCodeSession({
      activeSessionId: "s-1", terminalResult: ran, terminalSessionId: "s-1",
    })).commandExecutions).toHaveLength(1);
    expect(must(projectStudioStateToOrchCodeSession({
      activeSessionId: "s-2", terminalResult: ran, terminalSessionId: "s-1",
    })).commandExecutions).toStrictEqual([]);
  });
});

describe("preview blob cache", () => {
  let counter = 0;
  const createObjectURL = vi.fn(() => `blob:preview-${++counter}`);
  const revokeObjectURL = vi.fn();

  beforeEach(() => {
    counter = 0;
    createObjectURL.mockClear();
    revokeObjectURL.mockClear();
    Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: createObjectURL });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: revokeObjectURL });
  });
  afterEach(() => {
    Reflect.deleteProperty(URL, "createObjectURL");
    Reflect.deleteProperty(URL, "revokeObjectURL");
  });

  async function previews(count: number) {
    const fetcher = vi.fn(async () => new Response("<h1>Hi</h1>", { status: 200, headers: { "Content-Type": "text/html" } }));
    const client = new HivoApiClient("http://127.0.0.1:4801", "secret", fetcher as unknown as typeof fetch);
    const urls: string[] = [];
    for (let index = 0; index < count; index += 1) urls.push((await client.getPreviewUrl("ws-1", "index.html")).url);
    return { client, urls };
  }

  it("revokes one preview it created and leaves every other preview valid", async () => {
    const { client, urls } = await previews(3);
    expect(client.revokePreviewUrl(urls[0])).toBe(true);
    expect(revokeObjectURL.mock.calls).toStrictEqual([[urls[0]]]);
    expect(urls.map((url) => client.ownsPreviewUrl(url))).toStrictEqual([false, true, true]);

    // Revoking twice, or revoking a URL this client never created, must not touch anything.
    expect(client.revokePreviewUrl(urls[0])).toBe(false);
    expect(client.revokePreviewUrl("blob:somebody-elses")).toBe(false);
    expect(revokeObjectURL).toHaveBeenCalledOnce();
  });

  it("clears every preview, or every one except those still on screen", async () => {
    const { client, urls } = await previews(4);
    expect(client.clearPreviewUrls(urls[3])).toBe(3);
    expect(revokeObjectURL.mock.calls.map(([url]) => url)).toStrictEqual(urls.slice(0, 3));
    expect(client.ownsPreviewUrl(urls[3])).toBe(true);

    expect(client.clearPreviewUrls([urls[3], "blob:not-mine"])).toBe(0);
    expect(client.clearPreviewUrls()).toBe(1);
    expect(client.ownsPreviewUrl(urls[3])).toBe(false);
    expect(client.clearPreviewUrls()).toBe(0);
    expect(revokeObjectURL).toHaveBeenCalledTimes(4);
  });

  it("keeps only the newest twelve previews alive", async () => {
    const { client, urls } = await previews(13);
    expect(revokeObjectURL.mock.calls).toStrictEqual([[urls[0]]]);
    expect(client.ownsPreviewUrl(urls[0])).toBe(false);
    expect(urls.slice(1).every((url) => client.ownsPreviewUrl(url))).toBe(true);
  });

  it("clears without throwing where the browser offers no revoke", async () => {
    const { client } = await previews(1);
    Reflect.deleteProperty(URL, "revokeObjectURL");
    expect(client.clearPreviewUrls()).toBe(1);
  });
});

describe("swarm inspector truth", () => {
  async function swarmSession() {
    const chat = await openChat({
      run_id: "run-1", run: completed,
      plan: plan(task("file-1", "Implement calc_core.py", ["calc_core.py"]), task("file-2", "Implement cli.py", ["cli.py"])),
      diffs: [diff("calc_core.py", "verified")],
    });
    chat.emit("agent.status", { agent_id: "orchestrator", status: "completed", label: "Planner" });
    chat.emit("agent.status", { agent_id: "swarm:planner", status: "completed", kind: "specialist", parent_id: "orchestrator", current_action: "", summary: "Stage finished." });
    chat.emit("agent.status", { agent_id: "swarm:integration", status: "completed", kind: "gate", parent_id: "orchestrator", summary: "Stage finished." });
    chat.emit("agent.status", {
      agent_id: "swarm:worker:calc_core.py", status: "completed", kind: "worker", parent_id: "swarm:planner", target_files: ["calc_core.py"],
      current_action: "", summary: "Stage finished.",
    });
    chat.emit("tool.started", { tool_call_id: "t1", tool: "write_file", agent_id: "worker:7", path: "cli.py" });
    chat.emit("tool.completed", { tool_call_id: "t1", tool: "write_file", ok: true });
    chat.emit("agent.status", { agent_id: "worker:7", status: "completed", kind: "worker", target_files: ["cli.py"] });
    chat.emit("agent.status", { agent_id: "worker:8", status: "active", kind: "worker", target_files: ["extra.py"] });
    return must(chat.project());
  }

  function inspect(session: ProjectedOrchCodeSession, node: AgentRuntimeSwarmNode) {
    const swarm = must(session.swarmState);
    return render(<SwarmAgentInspector session={session} node={node} swarm={swarm} sessionToken="" onSessionUpdate={vi.fn()} />);
  }
  const row = (container: HTMLElement, label: string) =>
    [...container.querySelectorAll(".swarm-agent-grid > div")].find((entry) => entry.querySelector("strong")?.textContent === label);

  it("shows how a finished node ended instead of claiming nothing was reported", async () => {
    const session = await swarmSession();
    const { container, rerender } = inspect(session, nodeOf(session, "swarm:planner"));
    expect(row(container, "Action")).toHaveTextContent("Stage finished.");
    expect(row(container, "Action")).not.toHaveTextContent("Not reported yet.");

    // Without a summary the last tool call that finished is what the node did.
    const worker = nodeOf(session, "worker:7");
    expect(worker.summary).toBeUndefined();
    const swarm = must(session.swarmState);
    rerender(<SwarmAgentInspector session={session} node={worker} swarm={swarm} sessionToken="" onSessionUpdate={vi.fn()} />);
    expect(row(container, "Action")).toHaveTextContent("Completed write_file cli.py");
  });

  it("still says nothing was reported for a running node, or a finished one with nothing to show", async () => {
    const session = await swarmSession();
    const { container, rerender } = inspect(session, nodeOf(session, "worker:8"));
    expect(row(container, "Action")).toHaveTextContent("Not reported yet.");

    const bare: AgentRuntimeSwarmNode = { ...nodeOf(session, "worker:7"), evidenceRefs: [], status: "completed" };
    rerender(<SwarmAgentInspector session={session} node={bare} swarm={must(session.swarmState)} sessionToken="" onSessionUpdate={vi.fn()} />);
    expect(row(container, "Action")).toHaveTextContent("Not reported yet.");
  });

  it("lists work items by their task titles and the worker's landed file as changed", async () => {
    const session = await swarmSession();
    const { container, rerender } = inspect(session, nodeOf(session, "orchestrator"));
    expect(row(container, "Work items")).toHaveTextContent("Implement calc_core.py, Implement cli.py");
    expect(row(container, "Work items")).not.toHaveTextContent("file-1");

    rerender(<SwarmAgentInspector session={session} node={nodeOf(session, "swarm:worker:calc_core.py")} swarm={must(session.swarmState)}
      sessionToken="" onSessionUpdate={vi.fn()} />);
    expect(row(container, "Work items")).toHaveTextContent(/Work items\s*Implement calc_core\.py$/);
    expect(row(container, "Changed files")).toHaveTextContent(/Changed files\s*calc_core\.py$/);
    expect(row(container, "Artifacts")).toHaveTextContent(/Artifacts\s*calc_core\.py$/);

    // A reference the session has no task for stays as it is rather than vanishing.
    const orphan = { ...nodeOf(session, "orchestrator"), workItemRefs: ["file-1", "mystery"] };
    rerender(<SwarmAgentInspector session={session} node={orphan} swarm={must(session.swarmState)} sessionToken="" onSessionUpdate={vi.fn()} />);
    expect(row(container, "Work items")).toHaveTextContent("Implement calc_core.py, mystery");
  });

  it("describes the read-only footer by the kind of node", async () => {
    const session = await swarmSession();
    const swarm = must(session.swarmState);
    const first = nodeOf(session, "orchestrator");
    const { container, rerender } = inspect(session, first);
    const footer = () => container.querySelector(".swarm-agent-chat.compact")?.textContent ?? "";
    expect(footer()).toContain("Worker status");
    expect(footer()).toContain("Root orchestrator coordinating scoped plan tasks and verification gates.");

    const expected: Array<[string, string]> = [
      ["swarm:integration", "Independent deterministic verification gate."],
      ["swarm:planner", "Specialized planning / adversarial review sub-agent."],
      ["swarm:worker:calc_core.py", "Fenced Mini Hivo worker — writes strictly inside assigned target files."],
    ];
    for (const [id, description] of expected) {
      rerender(<SwarmAgentInspector session={session} node={nodeOf(session, id)} swarm={swarm} sessionToken="" onSessionUpdate={vi.fn()} />);
      expect(footer(), id).toContain(description);
      expect(footer(), id).not.toContain("Root orchestrator");
    }

    const collector = { ...first, kind: "collector" } as const;
    rerender(<SwarmAgentInspector session={session} node={collector} swarm={swarm} sessionToken="" onSessionUpdate={vi.fn()} />);
    expect(footer()).toContain("Mini Hivo runtime agent");
    expect(footer()).not.toContain("Fenced Mini Hivo worker");
  });
});

describe("Studio shell truth (controlled functional)", () => {
  const SCOPE = { workspace_id: "ws-1", session_id: "session-1", run_id: "run-1" };
  const TS = "2026-12-03T10:00:00Z";

  class ResizeObserverStub {
    observe = vi.fn();
    disconnect = vi.fn();
    unobserve = vi.fn();
  }

  const runtime = () => ({
    getHealth: async () => ({ ok: true }),
    listWorkspaces: async () => [{ workspace_id: "ws-1", name: "ws-1", path: "D:/ws-1", created_at: TS, last_opened_at: null, available: true }],
    listSessions: async () => [{ session_id: "session-1", workspace_id: "ws-1", title: "Chat in ws-1", created_at: TS, updated_at: TS }],
    getSessionSnapshot: async () => ({}),
    connectSessionStream: vi.fn(() => ({ close: vi.fn() })),
    getGitStatus: vi.fn(async () => ({ is_repo: true, branch: "main", status_text: "", changed_files: [] })),
    getGitDiff: vi.fn(async () => ({ is_repo: true, diff: "", truncated: false })),
    controlRun: vi.fn(),
    submitTurn: vi.fn(),
  }) as unknown as RuntimeClient;

  /** The real App over the real store, fed run events the way the runtime stream would deliver them. */
  async function mountStudio() {
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    const store = createStudioStore(runtime());
    await store.initialize();
    await store.selectWorkspace("ws-1");
    vi.spyOn(store, "initialize").mockResolvedValue(undefined);
    render(<App store={store} />);
    act(() => store.applySnapshot({ ...SCOPE, last_seq: 10, run_status: "running" }));
    let seq = 10;
    const emit = (type: EventType, payload: JsonObject) => act(() => store.applyEvent({
      ...SCOPE, event_id: `event-${++seq}`, seq, type, ephemeral: false, created_at: TS, payload,
    }));
    return { store, emit };
  }

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("shows no swarm dock after a plain chat turn, and shows it once a worker reports", async () => {
    const { emit } = await mountStudio();
    emit("agent.status", { agent_id: "orchestrator", role: "orchestrator", status: "active", label: "Planner" });
    emit("message.completed", { message: { ...SCOPE, message_id: "a1", role: "assistant", content: "Hello there!", created_at: TS } });
    emit("run.status", { status: "completed" });
    expect(await screen.findByText("Hello there!")).toBeVisible();
    expect(screen.queryByTitle("Open swarm dock")).not.toBeInTheDocument();
    expect(screen.queryByTitle("Open swarm dock (new)")).not.toBeInTheDocument();

    emit("agent.status", { agent_id: "worker:1", role: "worker", status: "completed", kind: "worker", parent_id: "orchestrator" });
    expect(await screen.findByTitle("Open swarm dock")).toHaveTextContent("2 agents");
  });

  it("lists only the real agents in the dock and shows the worker's landed file as changed", async () => {
    const { emit } = await mountStudio();
    const task = (id: string, file: string) => ({
      task_id: id, title: `Implement ${file}`, description: "", target_files: [file], depends_on: [], acceptance_criteria: [],
      status: "done", verification_status: "verified_passed", verification_detail: null,
    });
    emit("plan.updated", { plan: { plan_id: "p1", goal: "Build a calculator", plan_hash: "h", workspace_state_hash: "w", revision: 1, approved: true, tasks: [task("file-1", "calc_core.py"), task("file-2", "cli.py")] } });
    emit("agent.status", { agent_id: "orchestrator", role: "orchestrator", status: "completed", label: "Planner" });
    emit("agent.status", { agent_id: "worker:1", role: "worker", status: "completed", label: "Local swarm", kind: "worker", parent_id: "orchestrator" });
    emit("agent.status", { agent_id: "swarm:planner", role: "specialist", status: "completed", label: "Layer 1 · Decomposer", kind: "specialist", parent_id: "orchestrator", current_action: "", summary: "Stage finished." });
    for (const file of ["calc_core.py", "cli.py"]) {
      emit("agent.status", {
        agent_id: `swarm:worker:${file}`, role: "worker", status: "completed", label: `Layer 2 · Worker (${file})`, kind: "worker",
        parent_id: "swarm:planner", target_files: [file], current_action: "", summary: "Stage finished.",
      });
    }
    emit("file.diff.updated", { diffs: [{ path: "calc_core.py", state: "verified", change_type: "added", unified_diff: null, pre_sha256: null, post_sha256: "a", verified: true }] });
    emit("run.status", { status: "verified" });

    const chip = await screen.findByTitle("Open swarm dock");
    expect(chip).toHaveTextContent("4 agents");
    fireEvent.click(chip);
    const dock = within(screen.getByRole("dialog", { name: "Swarm dock" }));
    const list = within(dock.getByRole("region", { name: "Virtualized agent list" }));
    expect(["Orchestrator", "Layer 1 · Decomposer", "Layer 2 · Worker (calc_core.py)", "Layer 2 · Worker (cli.py)"].every((name) => list.queryByText(name))).toBe(true);
    expect(list.queryByText("Local swarm")).not.toBeInTheDocument();

    fireEvent.click(list.getByText("Layer 2 · Worker (calc_core.py)"));
    const inspector = document.querySelector(".swarm-agent-inspector") as HTMLElement;
    expect(inspector).toHaveTextContent(/Changed files\s*calc_core\.py/);
    expect(inspector).toHaveTextContent(/Artifacts\s*calc_core\.py/);
    expect(inspector).toHaveTextContent(/Work items\s*Implement calc_core\.py/);
    expect(inspector).toHaveTextContent("Fenced Mini Hivo worker");

    // The sibling whose file never landed claims nothing, and the orchestrator's summary is its scope, not the run's outcome.
    fireEvent.click(list.getByText("Layer 2 · Worker (cli.py)"));
    expect(inspector).toHaveTextContent(/Changed files\s*None/);
    fireEvent.click(list.getByText("Orchestrator"));
    expect(inspector).toHaveTextContent("Coordinated 2 task(s) across 3 agent(s).");
    expect(inspector).not.toHaveTextContent("Completed");
  });
});
