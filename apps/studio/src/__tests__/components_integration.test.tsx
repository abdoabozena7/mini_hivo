import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ActivityDrawer, type ActivityDrawerProps } from "../features/activity/ActivityDrawer";
import { AdvancedTracingView } from "../features/activity/AdvancedTracingView";
import { Composer, type ComposerProps } from "../features/chat/Composer";
import { MarkdownRenderer } from "../features/chat/MarkdownRenderer";
import { ThreadFeed } from "../features/chat/ThreadFeed";
import type { ChatMessage, PlanSnapshot, ServerEventEnvelope, SubmitTurnRequest } from "../protocol/types";

afterEach(cleanup);

const scope = { workspace_id: "workspace-1", session_id: "session-1", run_id: "run-1" };
const created_at = "2026-12-02T20:00:00Z";

function assistantMessage(content: string): ChatMessage {
  return {
    ...scope, created_at, message_id: "assistant-1", role: "assistant", content,
    client_message_id: null, token_usage: null,
  };
}

function runEvent(seq: number, type: ServerEventEnvelope["type"], payload: ServerEventEnvelope["payload"]): ServerEventEnvelope {
  return { ...scope, created_at, event_id: `event-${seq}`, seq, ephemeral: false, type, payload };
}

describe("Composer and slash palette", () => {
  it.each(["/تغ", "/diff"])("opens on / and narrows to Changes when typing %s", (query) => {
    render(<Composer onSubmit={vi.fn()} />);
    const draft = screen.getByRole("textbox", { name: "Message" });
    const paletteName = { name: "Slash commands" };
    expect(screen.queryByRole("listbox", paletteName)).not.toBeInTheDocument();

    fireEvent.change(draft, { target: { value: "/" } });
    const palette = within(screen.getByRole("listbox", paletteName));
    expect(palette.getByRole("option", { name: /^\/plan\b/ })).toBeVisible();
    expect(palette.getByRole("option", { name: /^\/diff\b/ })).toBeVisible();

    fireEvent.change(draft, { target: { value: query } });
    const changes = palette.getByRole("option", { name: /^\/diff Changes التغييرات/ });
    expect(palette.getAllByRole("option")).toEqual([changes]);
    expect(changes).toBeVisible();
  });

  it("moves selection with ArrowDown and executes that enabled command with Enter instead of sending a turn", () => {
    const onSlashCommand = vi.fn();
    const onSubmit = vi.fn();
    render(<Composer onSlashCommand={onSlashCommand} onSubmit={onSubmit} />);
    const draft = screen.getByRole("textbox", { name: "Message" });
    fireEvent.change(draft, { target: { value: "/" } });
    const palette = within(screen.getByRole("listbox", { name: "Slash commands" }));
    expect(palette.getByRole("option", { selected: true })).toHaveAccessibleName(/^\/plan\b/);

    fireEvent.keyDown(draft, { key: "ArrowDown" });
    const selected = palette.getByRole("option", { selected: true, name: /^\/todo\b/ });
    expect(selected).toHaveAttribute("aria-disabled", "false");
    expect(draft).toHaveAttribute("aria-activedescendant", selected.id);
    expect(onSlashCommand).not.toHaveBeenCalled();

    fireEvent.keyDown(draft, { key: "Enter" });
    expect(onSlashCommand.mock.calls).toEqual([[expect.objectContaining({ command: "/todo" })]]);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(draft).toHaveValue("");
    expect(screen.queryByRole("listbox", { name: "Slash commands" })).not.toBeInTheDocument();
  });

  it("explains why /pause is disabled and refuses both click and keyboard execution", () => {
    const onPause = vi.fn();
    const onSlashCommand = vi.fn();
    const onSubmit = vi.fn();
    render(<Composer onPause={onPause} onSlashCommand={onSlashCommand} onSubmit={onSubmit} hasActiveWorkspace runStatus="idle" />);
    const draft = screen.getByRole("textbox", { name: "Message" });
    fireEvent.change(draft, { target: { value: "/pause" } });
    const palette = within(screen.getByRole("listbox", { name: "Slash commands" }));
    const pause = palette.getByRole("option", { name: /^\/pause\b/, selected: true });
    expect(pause).toHaveAttribute("aria-disabled", "true");
    expect(within(pause).getByText("No active run.", { exact: true })).toBeVisible();

    fireEvent.click(pause);
    fireEvent.keyDown(draft, { key: "Enter" });
    expect(onPause).not.toHaveBeenCalled();
    expect(onSlashCommand).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(draft).toHaveValue("/pause");
  });

  it.each([
    { outcome: "rejects", submit: () => Promise.reject(new Error("Connection lost.")), error: "Connection lost." },
    { outcome: "returns false", submit: () => false, error: "Message was not accepted. You can retry." },
  ])("reuses the client_message_id when onSubmit $outcome until the message is accepted", async ({ submit, error }) => {
    const onSubmit = vi.fn<ComposerProps["onSubmit"]>().mockResolvedValue(true).mockImplementationOnce(submit);
    const createClientMessageId = vi.fn(() => "cm-next").mockReturnValueOnce("cm-first");
    const request = {
      client_message_id: "cm-first", message: "اشرح التغييرات", mode: "inspect", approval_policy: "plan_approval",
    } satisfies SubmitTurnRequest;
    render(<Composer onSubmit={onSubmit} createClientMessageId={createClientMessageId} mode="inspect" approvalPolicy="plan_approval" />);
    const draft = screen.getByRole("textbox", { name: "Message" });
    const send = screen.getByRole("button", { name: "Send message" });

    fireEvent.change(draft, { target: { value: request.message } });
    fireEvent.click(send);
    expect(await screen.findByRole("alert")).toHaveTextContent(error);
    expect(draft).toHaveValue(request.message);
    expect(send).toBeEnabled();

    fireEvent.click(send);
    await waitFor(() => expect(draft).toHaveValue(""));
    expect(onSubmit.mock.calls).toEqual([[request], [request]]);
    expect(createClientMessageId).toHaveBeenCalledOnce();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    fireEvent.change(draft, { target: { value: request.message } });
    fireEvent.click(send);
    await waitFor(() => expect(draft).toHaveValue(""));
    expect(onSubmit).toHaveBeenNthCalledWith(3, { ...request, client_message_id: "cm-next" });
  });
});

describe("Markdown and thread feed", () => {
  it("keeps Arabic prose auto-directed and fenced code LTR, and shows the live indicator only during streaming", () => {
    const prose = "هذه نتيجة التحقق";
    const code = "// تعليق بالعربية\nconst result = 42;";
    const text = [prose, "", "```ts", code, "```"].join("\n");
    const responding = { name: "Assistant is responding" };
    const { rerender } = render(<MarkdownRenderer text={text} />);

    expect(screen.getByText(prose)).toHaveAttribute("dir", "auto");
    const block = screen.getByTestId("code-block");
    expect(block).toHaveAttribute("dir", "ltr");
    expect(block.querySelector("pre code")?.textContent).toBe(code);
    expect(screen.queryByRole("status", responding)).not.toBeInTheDocument();

    rerender(<MarkdownRenderer text={text} isStreaming />);
    expect(screen.getByRole("status", responding)).toBeVisible();
    rerender(<MarkdownRenderer text={text} isStreaming={false} />);
    expect(screen.queryByRole("status", responding)).not.toBeInTheDocument();
  });

  it("shows the streaming indicator for a draft but not for the completed message with the same ID", () => {
    const final = assistantMessage("تم التحقق من المشروع.");
    const streamingDraft = { messageId: final.message_id, content: "تم التحقق" };
    const { rerender } = render(<ThreadFeed messages={[]} streamingDraft={streamingDraft} />);
    const feed = within(screen.getByRole("log", { name: "Conversation" }));
    const responding = { name: "Assistant is responding" };
    expect(feed.getByText(streamingDraft.content)).toBeVisible();
    expect(feed.getByRole("status", responding)).toBeVisible();

    rerender(<ThreadFeed messages={[final]} streamingDraft={streamingDraft} />);
    expect(feed.getByText(final.content)).toBeVisible();
    expect(feed.queryByText(streamingDraft.content)).not.toBeInTheDocument();
    expect(feed.queryByRole("status", responding)).not.toBeInTheDocument();
  });

  it("opens workspace-relative paths from a message but leaves parent-directory references inert", () => {
    const onOpenFile = vi.fn();
    const message = assistantMessage([
      "`./src/main.ts:12`", "[Workspace guide](docs/guide.md)", "[../evil](../evil)", "`../evil.ts`",
    ].join("\n\n"));
    render(<ThreadFeed messages={[message]} onOpenFile={onOpenFile} />);
    const feed = within(screen.getByRole("log", { name: "Conversation" }));
    const source = feed.getByRole("button", { name: "./src/main.ts:12" });
    const guide = feed.getByRole("button", { name: "Workspace guide" });
    expect(feed.getAllByRole("button")).toEqual([source, guide]);
    expect(feed.queryByRole("link")).not.toBeInTheDocument();

    fireEvent.click(feed.getByText("../evil"));
    fireEvent.click(feed.getByText("../evil.ts"));
    expect(onOpenFile).not.toHaveBeenCalled();

    fireEvent.click(source);
    fireEvent.click(guide);
    expect(onOpenFile.mock.calls).toEqual([["src/main.ts"], ["docs/guide.md"]]);
  });
});

describe("Run activity", () => {
  it("counts active and waiting agents separately when agent events change their state", () => {
    const onTabChange = vi.fn();
    const events = [
      runEvent(1, "agent.status", { agent_id: "builder", state: "active" }),
      runEvent(2, "agent.status", { agent_id: "reviewer", state: "waiting" }),
      runEvent(3, "agent.status", { agent_id: "verifier", state: "waiting" }),
    ];
    const { rerender } = render(<ActivityDrawer tab="live" runId={scope.run_id} events={events} onTabChange={onTabChange} />);
    const live = within(screen.getByRole("region", { name: "Live activity" }));
    expect(live.getByTestId("active-agents-count")).toHaveTextContent(/^1$/);
    expect(live.getByTestId("waiting-agents-count")).toHaveTextContent(/^2$/);

    const updates = [...events, runEvent(4, "agent.status", { agent_id: "builder", state: "waiting" })];
    rerender(<ActivityDrawer tab="live" runId={scope.run_id} events={updates} onTabChange={onTabChange} />);
    expect(live.getByTestId("active-agents-count")).toHaveTextContent(/^0$/);
    expect(live.getByTestId("waiting-agents-count")).toHaveTextContent(/^3$/);
  });

  it("submits edits against the approved plan revision and prompts for re-approval", async () => {
    const task = {
      task_id: "task-1", title: "Update docs", description: "Document the shortcut.", target_files: ["README.md"],
      depends_on: [], acceptance_criteria: [], status: "pending", verification_status: "not_run", verification_detail: null,
    } satisfies PlanSnapshot["tasks"][number];
    const plan = {
      plan_id: "plan-1", goal: "Document keyboard navigation", tasks: [task],
      plan_hash: "plan-hash-2", workspace_state_hash: "workspace-hash", revision: 2, approved: true,
    } satisfies PlanSnapshot;
    const onEditPlan = vi.fn<NonNullable<ActivityDrawerProps["onEditPlan"]>>().mockResolvedValue(true);
    const drawerProps = { tab: "plan", onTabChange: vi.fn(), onEditPlan } as const;
    const { rerender } = render(<ActivityDrawer {...drawerProps} plan={plan} />);
    const panel = within(screen.getByRole("tabpanel", { name: "Plan & Todo" }));
    expect(panel.getByText("Approved")).toBeVisible();

    fireEvent.click(panel.getByText("Suggest / Edit Plan"));
    expect(panel.getByText(/Editing the plan or its file scope invalidates the old approval\./)).toBeVisible();
    const description = panel.getByRole("textbox", { name: "Task description" });
    const paths = panel.getByRole("textbox", { name: "Target files (one path per line)" });
    const submit = panel.getByRole("button", { name: "Submit plan edit" });
    expect(submit).toBeDisabled();
    fireEvent.click(submit);
    expect(onEditPlan).not.toHaveBeenCalled();

    const revisedTask = { ...task, description: "Document all keyboard shortcuts.", target_files: ["README.md", "docs/shortcuts.md"] };
    fireEvent.change(description, { target: { value: revisedTask.description } });
    fireEvent.change(paths, { target: { value: revisedTask.target_files.join("\n\n") } });
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(await panel.findByRole("status")).toHaveTextContent("Edit submitted. Review and approve the new revision when it appears.");
    expect(onEditPlan.mock.calls).toEqual([[
      { plan_id: "plan-1", base_revision: 2, base_plan_hash: "plan-hash-2", task_id: "task-1",
        description: "Document all keyboard shortcuts.", target_files: ["README.md", "docs/shortcuts.md"] },
    ]]);

    rerender(<ActivityDrawer {...drawerProps} plan={{ ...plan, revision: 3, plan_hash: "plan-hash-3", approved: false, tasks: [revisedTask] }} />);
    expect(panel.getByText("Revision 3")).toBeVisible();
    expect(panel.getByText("Not approved")).toBeVisible();
    expect(panel.queryByRole("status")).not.toBeInTheDocument();
  });

  it("redacts Bearer credentials and nested provider keys while preserving surrounding trace details", () => {
    const bearerToken = "sk-secret12345";
    const providerKey = "gsk_secret999";
    const event = runEvent(1, "step.rationale", {
      rationale: `Planner logged Bearer ${bearerToken} during startup`,
      details: [{ diagnostic: `Worker logged ${providerKey} before retrying` }],
    });
    render(<AdvancedTracingView runId={scope.run_id} events={[event]} />);
    const trace = screen.getByRole("region", { name: "Advanced trace" });
    const row = within(within(trace).getByTestId("trace-event"));

    fireEvent.click(row.getByText("step.rationale"));
    expect(row.getByText(/Planner logged \[REDACTED\] during startup/)).toBeVisible();
    expect(row.getByText(/Worker logged \[REDACTED\] before retrying/)).toBeVisible();
    expect(trace.innerHTML).not.toContain(bearerToken);
    expect(trace.innerHTML).not.toContain(providerKey);
  });
});
