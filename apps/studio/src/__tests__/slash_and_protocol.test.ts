import { describe, expect, it, vi } from "vitest";
import { HivoApiClient } from "../api/client";
import { filterSlashCommands } from "../features/chat/SlashPalette";
import {
  evaluateSlashCommandAvailability,
  SLASH_COMMANDS,
  type ServerEventEnvelope,
  type SlashCommandState,
} from "../protocol/types";

const commandLabels = [
  ["/plan", "Plan"],
  ["/todo", "Tasks"],
  ["/diff", "Changes"],
  ["/live", "Live activity"],
  ["/trace", "Run trace"],
  ["/pause", "Pause"],
  ["/resume", "Resume"],
  ["/cancel", "Cancel run"],
  ["/rollback", "Restore checkpoint"],
  ["/memory", "Project memory"],
  ["/models", "Models"],
  ["/doctor", "Diagnostics"],
  ["/mode", "Routing mode"],
  ["/access", "Workspace access"],
  ["/new", "New chat"],
  ["/clear-memory", "Clear project memory"],
] as const;

const ready = { hasActiveWorkspace: true, hasActiveRun: true, hasCheckpoint: true } satisfies SlashCommandState;
const globalCommands = new Set(["/models", "/doctor", "/mode"]);
const disabledWithoutWorkspace = commandLabels.map(([command]) => command).filter((command) => !globalCommands.has(command));
const availabilityCases: { context: string; state: SlashCommandState; disabled: readonly string[] }[] = [
  { context: "all prerequisites met", state: ready, disabled: [] },
  { context: "no workspace selected", state: { ...ready, hasActiveWorkspace: false }, disabled: disabledWithoutWorkspace },
  { context: "no active run", state: { ...ready, hasActiveRun: false }, disabled: ["/pause", "/cancel", "/live", "/resume"] },
  { context: "no checkpoint", state: { ...ready, hasCheckpoint: false }, disabled: ["/rollback"] },
  {
    context: "no workspace, run, or checkpoint",
    state: { hasActiveWorkspace: false, hasActiveRun: false, hasCheckpoint: false },
    disabled: disabledWithoutWorkspace,
  },
];

function matchingCommands(query: string): string[] {
  return filterSlashCommands(query).map(({ command }) => command);
}

describe("slash-command discovery", () => {
  it("shows exactly the 16 protocol commands before the query is narrowed", () => {
    const expected = commandLabels.map(([command]) => command);
    expect(SLASH_COMMANDS.map(({ command, label_en }) => [command, label_en])).toEqual(commandLabels);
    expect(matchingCommands("/")).toEqual(expected);
  });

  it.each(commandLabels)("finds %s by command and English label", (command, label) => {
    for (const query of [command, label.toUpperCase()]) {
      const matches = matchingCommands(query);
      expect(matches, query).toContain(command);
      expect(matches, query).not.toContain(command === "/doctor" ? "/plan" : "/doctor");
    }
  });

  it.each([
    ["الخطة", "/plan"],
    ["المهام", "/todo"],
    ["التغييرات", "/diff"],
    ["استئناف", "/resume"],
  ])("matches only the command named by the Arabic label %s", (label, command) => {
    expect(matchingCommands(label)).toEqual([command]);
    expect(matchingCommands(`/${label}`)).toEqual([command]);
  });

  it("returns no commands for an unknown query", () => {
    expect(matchingCommands("/nonexistent-command")).toEqual([]);
  });
});

describe("slash-command prerequisites", () => {
  it.each(availabilityCases)("enforces availability with $context", ({ state, disabled }) => {
    for (const spec of SLASH_COMMANDS) {
      const availability = evaluateSlashCommandAvailability(spec, state);
      if (disabled.includes(spec.command)) {
        expect(availability, spec.command).toEqual({
          enabled: false,
          disabledReason: expect.stringMatching(/\S/),
        });
      } else {
        expect(availability, spec.command).toEqual({ enabled: true });
      }
    }
  });
});

describe("session stream protocol", () => {
  it("reconstructs Arabic UTF-8 bytes split between SSE chunks", async () => {
    const event: ServerEventEnvelope = {
      event_id: "delta-1",
      workspace_id: "workspace-1",
      session_id: "session-1",
      run_id: "run-1",
      seq: 1,
      type: "message.delta",
      ephemeral: true,
      created_at: "2026-12-02T20:16:05Z",
      payload: { message_id: "message-1", delta: "م" },
    };
    const [prefix, suffix] = `data: ${JSON.stringify(event)}\r\n\r\n`.split("م");
    const encoder = new TextEncoder();
    let source!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        source = controller;
        controller.enqueue(Uint8Array.of(...encoder.encode(prefix), 0xd9));
      },
    });
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(body, {
      headers: { "Content-Type": "text/event-stream; charset=utf-8" },
    }));
    const client = new HivoApiClient("http://127.0.0.1:4317", "test-token", fetcher);
    const onEvent = vi.fn();
    const onStatus = vi.fn();
    const onError = vi.fn();
    const stream = client.connectSessionStream(event.session_id, {
      workspaceId: event.workspace_id, onEvent, onStatus, onError,
    });

    try {
      await vi.waitFor(() => expect(onStatus).toHaveBeenCalledWith("connected"));
      expect(onEvent).not.toHaveBeenCalled();

      source.enqueue(Uint8Array.of(0x85, ...encoder.encode(suffix)));
      await vi.waitFor(() => expect(onEvent.mock.calls).toEqual([[event]]));
      expect(onError).not.toHaveBeenCalled();
      expect(fetcher).toHaveBeenCalledOnce();
    } finally {
      stream.close();
      await stream.done;
    }
  });
});
