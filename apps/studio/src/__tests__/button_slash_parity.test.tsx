import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../app/App";
import { createStudioStore, type StudioState, type StudioStore } from "../store/studioStore";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

async function createFixture(runStatus: "idle" | "running" | null) {
  const store = createStudioStore();
  if (runStatus !== null) {
    const scope = { workspace_id: "workspace-1", session_id: "session-1" };
    await store.selectSession(scope.workspace_id, scope.session_id);
    store.applySnapshot({ ...scope, run_status: runStatus, run_id: runStatus === "running" ? "run-1" : null });
  }
  store.setActiveRightTab("approvals");
  store.setRightDrawerOpen(false);
  return store;
}

function renderToolbar(store: StudioStore) {
  vi.spyOn(store, "initialize").mockResolvedValue(undefined);
  render(<App store={store} />);
  return within(screen.getByRole("toolbar", { name: "Run and workspace commands" }));
}

function observeTransitions(store: StudioStore) {
  const before = store.getState();
  const snapshots: StudioState[] = [];
  const stop = store.subscribe(() => { snapshots.push(store.getState()); });
  return { before, snapshots, stop };
}

describe("Studio toolbar and slash-command parity", () => {
  it.each([
    ["/plan", "Plan", "idle", { activeRightTab: "plan", rightDrawerOpen: true }],
    ["/todo", "Tasks", "idle", { activeRightTab: "plan", rightDrawerOpen: true }],
    ["/diff", "Changes", "idle", { activeBottomTab: "diff" }],
    ["/live", "Live activity", "running", { activeRightTab: "live", rightDrawerOpen: true }],
    ["/trace", "Run trace", "idle", { activeRightTab: "trace", rightDrawerOpen: true }],
    ["/memory", "Project memory", "idle", { settingsModalOpen: "memory" }],
    ["/models", "Settings", null, { settingsModalOpen: "providers" }],
    ["/doctor", "Doctor", null, { settingsModalOpen: "doctor" }],
  ] as const)("%s makes the same transition as clicking %s", async (command, label, runStatus, patch) => {
    const buttonStore = await createFixture(runStatus);
    const slashStore = await createFixture(runStatus);
    const button = renderToolbar(buttonStore).getByRole("button", { name: label });
    expect(button).toBeEnabled();

    const clicked = observeTransitions(buttonStore);
    const executed = observeTransitions(slashStore);
    try {
      fireEvent.click(button);
      await expect(slashStore.executeSlashCommand(command)).resolves.toStrictEqual({ handled: true, ok: true });

      expect(clicked.snapshots).toStrictEqual([{ ...clicked.before, ...patch }]);
      expect(executed.snapshots).toStrictEqual([{ ...executed.before, ...patch }]);
    } finally {
      clicked.stop();
      executed.stop();
    }
  });

  it.each([
    ["/pause", "Pause", "idle", "No active run."],
    ["/rollback", "Restore checkpoint", "running", "No checkpoint is available."],
    ["/pause", "Pause", null, "Select a workspace first."],
    ["/rollback", "Restore checkpoint", null, "Select a workspace first."],
  ] as const)("%s is blocked without changing work state: %s (%s → %s)", async (command, label, runStatus, reason) => {
    const store = await createFixture(runStatus);
    const button = renderToolbar(store).getByRole("button", { name: label });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", reason);

    const { before, snapshots, stop } = observeTransitions(store);
    try {
      fireEvent.click(button);
      expect(snapshots).toHaveLength(0);
      expect(store.getState()).toBe(before);

      await act(async () => {
        await expect(store.executeSlashCommand(command)).resolves.toStrictEqual({
          handled: true, ok: false, disabledReason: reason,
        });
      });

      expect(snapshots).toStrictEqual([{ ...before, error: reason }]);
      expect(within(screen.getByRole("alert")).getByText(reason)).toBeVisible();
    } finally {
      stop();
    }
  });
});
