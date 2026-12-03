import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SessionSnapshot } from "../api/client";
import { ActivityDrawer } from "../features/activity/ActivityDrawer";
import { Composer } from "../features/chat/Composer";
import { ThreadFeed } from "../features/chat/ThreadFeed";
import { FileAndDiffDrawer, type FileAndDiffDrawerProps } from "../features/files/FileAndDiffDrawer";
import type {
  ChatMessage, DiffFileState, EventType, FileDiffRecord, JsonObject, VerificationCheckRecord,
} from "../protocol/types";
import { createStudioStore } from "../store/studioStore";

afterEach(cleanup);

const scope = { workspace_id: "workspace-1", session_id: "session-1", run_id: "run-1" };
const timestamp = "2026-12-02T20:16:05Z";

function openSession(snapshot: SessionSnapshot = {}) {
  const store = createStudioStore();
  store.applySnapshot({ ...scope, ...snapshot });
  let seq = snapshot.last_seq ?? 0;
  return {
    emit(type: EventType, payload: JsonObject, runId = scope.run_id) {
      seq += 1;
      store.applyEvent({
        ...scope, run_id: runId, event_id: `event-${seq}`, seq, type, ephemeral: false, created_at: timestamp, payload,
      });
    },
    view: () => store.getSessionView(scope.workspace_id, scope.session_id),
  };
}

const liveDrawerProps = { tab: "live", onTabChange: () => undefined } as const;

const drawerProps = {
  open: true,
  tab: "diff",
  onTabChange: () => undefined,
  onClose: () => undefined,
  workspaceId: scope.workspace_id,
  files: [],
  selectedPath: null,
  onSelectPath: () => undefined,
  fileContent: null,
  diffs: [],
  checks: [],
  checkpoints: [],
  onRollback: () => undefined,
} satisfies FileAndDiffDrawerProps;

const finishedMessage = {
  ...scope,
  message_id: "message-1",
  role: "assistant",
  content: "Done / تم",
  client_message_id: null,
  token_usage: null,
  created_at: timestamp,
} satisfies ChatMessage;

function fileDiff(path: string, state: DiffFileState): FileDiffRecord {
  return { path, state, change_type: "modified", unified_diff: null, pre_sha256: null, post_sha256: null, verified: state === "verified" };
}

describe("slash palette in the composer", () => {
  it("shows an Arabic match but blocks its click and Enter shortcut until the run can resume", () => {
    const onResume = vi.fn();
    const onSubmit = vi.fn();
    const { rerender } = render(<Composer onResume={onResume} onSubmit={onSubmit} runStatus="idle" />);
    const message = screen.getByRole("textbox", { name: "Message" });
    fireEvent.change(message, { target: { value: "/استئناف" } });

    const palette = within(screen.getByRole("listbox", { name: "Slash commands" }));
    const resume = palette.getByRole("option", { name: /\/resume/ });
    expect(palette.getAllByRole("option")).toEqual([resume]);
    expect(resume).toHaveAttribute("aria-disabled", "true");
    expect(within(resume).getByText("No active run.")).toBeVisible();
    fireEvent.click(resume);
    fireEvent.keyDown(message, { key: "Enter" });
    expect(onResume).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();

    rerender(<Composer onResume={onResume} onSubmit={onSubmit} runStatus="paused" />);
    expect(palette.getByRole("option", { name: /\/resume/ })).toHaveAttribute("aria-disabled", "false");
    fireEvent.keyDown(message, { key: "Enter" });
    expect(onResume).toHaveBeenCalledOnce();
    expect(onSubmit).not.toHaveBeenCalled();
  });
});

describe("agent activity", () => {
  it("counts only active agents after hydration and agent.status transitions", () => {
    const states = [
      ["builder", "active"],
      ["reviewer", "active"],
      ["waiting-worker", "waiting"],
      ["completed-worker", "completed"],
      ["failed-worker", "failed"],
      ["cancelled-worker", "cancelled"],
    ] as const;
    const agents = states.map(([agent_id, state]) => ({ agent_id, state }));
    const session = openSession({ run_status: "running", agents });
    const liveActivity = () => (
      <ActivityDrawer {...liveDrawerProps} runId={session.view().runId} agents={session.view().agents} />
    );
    const { rerender } = render(liveActivity());
    expect(session.view().activeCount).toBe(2);
    expect(screen.getByTestId("active-agents-count").textContent).toBe("2");
    expect(screen.getAllByTestId("live-agent")).toHaveLength(6);

    for (const [agent_id, state, expected] of [
      ["builder", "waiting", 1],
      ["reviewer", "completed", 0],
      ["waiting-worker", "active", 1],
    ] as const) {
      session.emit("agent.status", { agent_id, state });
      rerender(liveActivity());
      expect(session.view().activeCount, `${agent_id}: ${state}`).toBe(expected);
      expect(screen.getByTestId("active-agents-count").textContent).toBe(String(expected));
      expect(screen.getAllByTestId("live-agent")).toHaveLength(6);
    }
  });
});

describe("verification presentation", () => {
  it.each([
    ["verification_unavailable", "Could not run (verification_unavailable)", "warn"],
    ["verified_failed", "Failed", "bad"],
    ["not_run", "Not run", "neutral"],
    ["verified_passed", "Passed", "good"],
  ] as const)("shows %s independently of a completed assistant message", (status, label, tone) => {
    const check: VerificationCheckRecord = {
      check_id: "check-1", kind: "behavioral", name: "Workspace smoke check", status,
      summary: "", details: null, artifacts: [],
    };
    const session = openSession({ run_status: "running" });
    session.emit("verification.updated", { ...check });
    session.emit("message.completed", { message: finishedMessage });
    session.emit("run.status", { status: "completed" });
    const { messages, runId, runStatus, verifications, traceEvents } = session.view();
    expect(runStatus).toBe("completed");
    expect(verifications).toEqual([check]);

    render(
      <>
        <ThreadFeed messages={messages} />
        <ActivityDrawer {...liveDrawerProps} runId={runId} events={traceEvents} verificationChecks={verifications} />
        <FileAndDiffDrawer {...drawerProps} verificationStatus={verifications[0].status} checks={verifications} />
      </>,
    );
    expect(screen.getByRole("log", { name: "Conversation" })).toHaveTextContent("Done / تم");
    expect(screen.getByTestId("activity-run-status")).toHaveTextContent("Status: completed");
    const summary = within(screen.getByRole("region", { name: "Verification summary" }));
    const badges = summary.getAllByTestId("verification-status");
    expect(badges).toHaveLength(2);
    for (const badge of badges) expect(badge).toHaveAttribute("data-status", status);

    const results = within(screen.getByRole("region", { name: "Verification results" }));
    const overall = results.getByText(/^Overall:/);
    const checkRow = results.getByRole("listitem");
    expect(overall).toHaveTextContent(`Overall: ${label}`);
    expect(overall).toHaveClass(`fdd-tone-${tone}`);
    expect(within(checkRow).getByText(label)).toBeVisible();
    expect(checkRow).toHaveClass(`fdd-tone-${tone}`);
    if (status !== "verified_passed") {
      expect(summary.queryByText("Passed")).not.toBeInTheDocument();
      expect(results.queryByText("Passed")).not.toBeInTheDocument();
      expect(overall).not.toHaveClass("fdd-tone-good");
      expect(checkRow).not.toHaveClass("fdd-tone-good");
    }
  });
});

describe("file diff presentation", () => {
  it("shows the distinct state on each file rather than treating all diffs as written or verified", () => {
    const cases = [
      ["proposal.txt", "proposed"],
      ["saved.txt", "written"],
      ["checked.txt", "verified"],
      ["local-edit.txt", "user_modified"],
      ["collision.txt", "conflict"],
    ] as const;
    const session = openSession();
    for (const [path, state] of cases) {
      session.emit("file.diff.updated", { diff: { ...fileDiff(path, state) } });
    }
    render(<FileAndDiffDrawer {...drawerProps} diffs={session.view().diffs} />);

    const changes = within(screen.getByRole("tabpanel", { name: /^Changes/ }));
    for (const [path, state] of cases) {
      const row = changes.getByRole("button", { name: `${path} modified ${state}` });
      expect(within(row).getByText(state)).toHaveClass(`fdd-state-${state}`);
    }
  });

  it("reports zero changed files for already_verified after displaying a previous run's diff", () => {
    const session = openSession({ run_status: "verified", diffs: [fileDiff("saved.txt", "written")] });
    const { rerender } = render(<FileAndDiffDrawer {...drawerProps} diffs={session.view().diffs} />);
    expect(screen.getByRole("tab", { name: "Changes (1)" })).toBeVisible();
    expect(screen.getByRole("button", { name: "saved.txt modified written" })).toBeVisible();

    session.emit("session.snapshot", { run_id: "run-2", run_status: "already_verified", diffs: [] }, "run-2");
    const { diffs, runId, runStatus } = session.view();
    expect({ diffs, runId, runStatus }).toEqual({ diffs: [], runId: "run-2", runStatus: "already_verified" });
    rerender(
      <FileAndDiffDrawer
        {...drawerProps}
        diffs={diffs}
        verificationStatus={runStatus === "already_verified" ? runStatus : undefined}
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent(/already_verified \(0 changes\)/);
    expect(screen.getByText("No file changes.")).toBeVisible();
    expect(screen.queryByRole("tab", { name: "Changes (1)" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /saved\.txt/ })).not.toBeInTheDocument();
  });
});
