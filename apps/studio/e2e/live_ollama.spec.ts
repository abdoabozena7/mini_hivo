import { expect, test, type Locator, type Page, type Response } from "@playwright/test";
import { createHash } from "node:crypto";
import { mkdir, readFile, readdir, writeFile } from "node:fs/promises";
import { basename, join, relative } from "node:path";
import type { SessionSnapshot, TurnAccepted } from "../src/api/client";

// Live-model journeys: the built Studio GUI in Chromium talks to a real http_server and local Ollama.
// scripts/run_gui_live_playwright.py starts that stack and exports the HIVO_LIVE_* variables used here.
const live = process.env.HIVO_LIVE_OLLAMA_E2E === "1";

const STORAGE_KEY = "hivo-live-bootstrap";
const TERMINAL = ["verified", "already_verified", "completed", "failed", "failed_provider", "cancelled",
  "waiting_approval", "waiting_clarification", "paused"];
const ENGLISH_PROMPT = "create a hello world html file";
const ARABIC_PROMPT = "اعمل ملف html بيعرض اهلا بالعالم";
const ARABIC_GREETING = "اهلا بالعالم";
const PROJECT_MEMORY_RULE = "Use standard library only and clean CLI exit codes.";
const SWARM_PROMPT =
  "Create calc_core.py defining def double_sum(first: int, second: int) -> int returning (first + second) * 2, "
  + "and cli.py taking two integer CLI arguments and printing double_sum(first, second).";
// A verified 2-module swarm reports exactly these agents; no wrapper node stands in for the whole swarm.
const SWARM_NODE_IDS = [
  "orchestrator", "swarm:planner", "swarm:worker:calc_core.py", "swarm:worker:cli.py",
  "swarm:falsifier", "swarm:integration", "swarm:verifier",
];
const SWARM_NODE_NAMES = [
  "Orchestrator", "Layer 1 · Decomposer", "Layer 2 · Worker (calc_core.py)", "Layer 2 · Worker (cli.py)",
  "Layer 3 · Falsifier", "Layer 4.5 · Integration", "Layer 5 · Verifier",
];

// Case 4. The question prompt names no file and avoids words ("Python", "HTML", "CLI") the router would turn into a
// guessed file name, so the single_file route has to ask. Its quoted output is the independent verification oracle.
const SEED_FILES = ["helper.py", "notes.txt"];
const CASE4_FINAL_FILES = [...SEED_FILES, "triple_mod.py", "str_ops.py", "app_rev.py"].sort();
const NEW_CHAT_TITLE = "New chat";
const AGENT_QUESTION = "Which workspace-relative files should this task create or change?";
const UNSCOPED_PROMPT =
  'Create a tripling helper module that defines def triple(n: int) -> int returning n * 3 and prints "21" by printing triple(7).';
const CLARIFICATION_ANSWER = "triple_mod.py";
const CANCEL_SWARM_PROMPT =
  "Create str_ops.py defining def reverse_text(s: str) -> str returning the reversed string, "
  + "and app_rev.py taking one string CLI argument and printing reverse_text(argument).";
const BROWNFIELD_PROMPT =
  'Update triple_mod.py to also define def quadruple(n: int) -> int returning n * 4, keep triple unchanged, '
  + 'and print "28" by printing quadruple(7).';

interface LiveEnv {
  studioUrl: string;
  ticket: string;
  workspaces: [string, string];
  workspace3?: string;
  workspace4?: string;
  outputDir: string;
  turnTimeoutMs: number;
  model: string;
}

interface StreamProbe {
  submitAt: number | null;
  firstStreamAt: number | null;
  streamText: string;
  statuses: { status: string; at: number }[];
}

type Json = Record<string, unknown>;

function liveEnv(): LiveEnv {
  const read = (name: string) => {
    const value = process.env[name];
    if (!value) throw new Error(`${name} is required; run scripts/run_gui_live_playwright.py.`);
    return value;
  };
  return {
    studioUrl: read("HIVO_LIVE_STUDIO_URL").replace(/\/+$/, ""),
    ticket: read("HIVO_LIVE_BOOTSTRAP_TICKET"),
    workspaces: [read("HIVO_LIVE_WORKSPACE_1"), read("HIVO_LIVE_WORKSPACE_2")],
    workspace3: process.env.HIVO_LIVE_WORKSPACE_3,
    workspace4: process.env.HIVO_LIVE_WORKSPACE_4,
    outputDir: read("HIVO_LIVE_OUTPUT_DIR"),
    turnTimeoutMs: Number(process.env.HIVO_LIVE_TURN_TIMEOUT_MS ?? 600_000),
    model: process.env.HIVO_LIVE_MODEL ?? "qwen2.5-coder:3b",
  };
}

// Mirrors the launcher's page bootstrap: exchange the single-use #hivo_bootstrap ticket before Studio starts.
// The handshake survives a reload in sessionStorage because the ticket is consumed and removed from the URL.
function bootstrapExchange(storageKey: string): void {
  if (window.top !== window) return;
  const ticket = new URLSearchParams(location.hash.slice(1)).get("hivo_bootstrap");
  let payload: string | null = null;
  if (ticket) {
    const request = new XMLHttpRequest();
    request.open("POST", "/api/bootstrap-exchange", false);
    request.setRequestHeader("Content-Type", "application/json");
    request.send(JSON.stringify({ ticket }));
    if (request.status !== 200) throw new Error(`Studio bootstrap rejected (HTTP ${request.status})`);
    payload = request.responseText;
    sessionStorage.setItem(storageKey, payload);
    history.replaceState(history.state, "", location.pathname + location.search);
  } else {
    payload = sessionStorage.getItem(storageKey);
  }
  if (payload) (window as unknown as { __HIVO_BOOTSTRAP__: unknown }).__HIVO_BOOTSTRAP__ = JSON.parse(payload);
}

async function installProbe(page: Page): Promise<void> {
  await page.evaluate((terminal) => {
    const probe: StreamProbe = { submitAt: null, firstStreamAt: null, streamText: "", statuses: [] };
    (window as unknown as { __hivoLive: StreamProbe; __hivoTerminal: string[] }).__hivoLive = probe;
    (window as unknown as { __hivoTerminal: string[] }).__hivoTerminal = terminal;
    document.querySelector('[data-testid="composer-input"]')?.addEventListener("keydown", (event) => {
      const key = event as KeyboardEvent;
      if (key.key === "Enter" && !key.shiftKey && probe.submitAt === null) probe.submitAt = performance.now();
    }, true);
    const scan = () => {
      if (probe.submitAt === null) return;
      const now = performance.now();
      if (probe.firstStreamAt === null) {
        const draft = document.querySelector('[role="log"][aria-label="Conversation"] [data-streaming="true"]');
        if (draft && (draft.textContent ?? "").trim()) probe.firstStreamAt = now;
      }
      const streamed = document.querySelector('[role="log"][aria-label="Conversation"] [data-streaming="true"]')
        ?.textContent?.trim();
      if (streamed) probe.streamText = streamed;
      const status = document.querySelector(
        '[role="toolbar"][aria-label="Run and workspace commands"] [role="status"]',
      )?.getAttribute("data-status");
      if (status && probe.statuses.at(-1)?.status !== status) probe.statuses.push({ status, at: now });
    };
    new MutationObserver(scan).observe(document.body, {
      subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: ["data-status", "data-streaming"],
    });
  }, TERMINAL);
}

async function readProbe(page: Page): Promise<StreamProbe> {
  return page.evaluate(() => (window as unknown as { __hivoLive: StreamProbe }).__hivoLive);
}

async function openBootstrapped(page: Page, env: LiveEnv, ticket: string): Promise<void> {
  await page.addInitScript(bootstrapExchange, STORAGE_KEY);
  await page.goto(`${env.studioUrl}/#hivo_bootstrap=${encodeURIComponent(ticket)}`);
  expect(page.url()).not.toContain("hivo_bootstrap");
  await expect(page.locator('.sidebar-connection[data-status="connected"]')).toBeVisible();
}

function collectErrors(page: Page) {
  const errors = { console: [] as string[], page: [] as string[] };
  page.on("console", (message) => {
    if (message.type() === "error") errors.console.push(message.text());
  });
  page.on("pageerror", (error) => errors.page.push(error.message));
  return errors;
}

async function openWorkspace(
  page: Page,
  folder: string,
  { expectEmpty = true, via }: { expectEmpty?: boolean; via?: Locator } = {},
): Promise<string> {
  const sidebar = page.getByRole("complementary", { name: "Projects and chats" });
  const project = sidebar.getByRole("button", { name: basename(folder), exact: true });
  if (expectEmpty) expect(await readdir(folder)).toEqual([]);
  await (via ?? sidebar.getByRole("button", { name: "Open workspace", exact: true })).click();
  const picker = page.getByRole("dialog", { name: "Open workspace" });
  await picker.getByLabel("Folder path").fill(folder);
  const opened = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/workspaces");
  await picker.getByRole("button", { name: "Open workspace" }).click();
  const response = await opened;
  expect(response.ok(), `Workspace open returned HTTP ${response.status()}`).toBe(true);
  expect(response.request().postDataJSON()).toEqual({ path: folder });
  await expect(picker).toBeHidden();
  await expect(project).toHaveAttribute("aria-current", "true");
  const { workspace_id } = await response.json() as { workspace_id: string };
  expect(workspace_id).toBeTruthy();
  return workspace_id;
}

async function slash(page: Page, command: string): Promise<void> {
  await page.mouse.move(0, 0);
  const composer = page.getByRole("textbox", { name: "Message", exact: true });
  const palette = page.getByRole("listbox", { name: "Slash commands" });
  await composer.fill(`/${command}`);
  await expect(palette.getByTestId(`slash-item-${command}`)).toHaveAttribute("aria-selected", "true");
  await composer.press("Enter");
  await expect(palette).toBeHidden();
}

async function openVerifiedDiff(page: Page) {
  await slash(page, "diff");
  const drawer = page.getByRole("complementary", { name: "Files and changes" });
  const checks = drawer.getByRole("region", { name: "Verification results" });
  await expect(checks.getByText("Overall: Passed", { exact: true })).toBeVisible();
  const webCheck = checks.getByRole("listitem").filter({ hasText: "web_behavior" });
  await expect(webCheck.getByText("Passed", { exact: true })).toBeVisible();
  await drawer.getByRole("button", { name: /^hello\.html\s+added\s+verified$/ }).click();
  const diff = drawer.getByLabel("Unified diff");
  await expect(diff).not.toBeEmpty();
  return { drawer, diff };
}

async function openPreview(page: Page, workspaceId: string) {
  const drawer = page.getByRole("complementary", { name: "Files and changes" });
  await drawer.getByRole("tab", { name: "Files", exact: true }).click();
  await drawer.getByRole("tree", { name: "Workspace files" }).getByRole("button", { name: "hello.html", exact: true }).click();
  const rendered = page.waitForResponse((response) => response.request().method() === "GET"
    && new URL(response.url()).pathname === `/api/workspaces/${workspaceId}/preview/hello.html`);
  await drawer.getByRole("button", { name: "Open Preview", exact: true }).click();
  const response = await rendered;
  expect(response.ok(), `HTML preview returned HTTP ${response.status()}`).toBe(true);
  expect(response.headers()["content-type"]).toMatch(/^text\/html\b/i);
  return { drawer, body: page.frameLocator('iframe[title="Preview of hello.html"]').locator("body") };
}

async function submitAndMeasure(
  page: Page,
  composer: Locator,
  prompt: string,
  env: LiveEnv,
  {
    requireStream = true,
    expectedMode,
    failureContext = "Fresh-folder hello.html must verify without approval or clarification",
  }: {
    requireStream?: boolean;
    expectedMode?: string;
    failureContext?: string;
  } = {},
) {
  await installProbe(page);
  await composer.fill(prompt);
  const submitted = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname.endsWith("/turns"));
  const startedAt = performance.now();
  await composer.press("Enter");
  const response = await submitted;
  expect(response.status()).toBe(202);
  expect(response.request().postDataJSON()).toMatchObject(
    expectedMode ? { message: prompt, mode: expectedMode } : { message: prompt },
  );
  const turn: TurnAccepted = await response.json();
  expect(turn).toMatchObject({ session_id: expect.any(String), run_id: expect.any(String), deduplicated: false });
  await page.waitForFunction(() => {
    const live = window as unknown as { __hivoLive: StreamProbe; __hivoTerminal: string[] };
    return live.__hivoLive.statuses.some((entry) => live.__hivoTerminal.includes(entry.status));
  }, undefined, { timeout: env.turnTimeoutMs, polling: 250 });
  const nodeElapsedMs = performance.now() - startedAt;
  const probe = await readProbe(page);
  const terminal = probe.statuses.find((entry) => TERMINAL.includes(entry.status))!;
  expect(terminal.status, failureContext).toBe("verified");
  expect(probe.submitAt).not.toBeNull();
  if (requireStream) {
    expect(probe.firstStreamAt, "No streaming assistant text was visible before completion").not.toBeNull();
  }
  const round = (value: number) => Math.round(value * 100) / 100;
  return {
    turn,
    first_stream_visible_ms: probe.firstStreamAt !== null ? round(probe.firstStreamAt - probe.submitAt!) : null,
    verified_complete_ms: round(terminal.at - probe.submitAt!),
    node_wall_clock_ms: round(nodeElapsedMs),
    stream_text: probe.streamText,
    status_transitions: probe.statuses.map((entry) => ({ status: entry.status, at_ms: round(entry.at - probe.submitAt!) })),
  };
}

const sha256 = (bytes: Buffer) => createHash("sha256").update(bytes).digest("hex");

async function readSnapshot(env: LiveEnv, sessionId: string, token: string): Promise<SessionSnapshot> {
  const response = await fetch(`${env.studioUrl}/api/sessions/${encodeURIComponent(sessionId)}`, {
    headers: { Accept: "application/json", "X-Hivo-Auth-Token": token },
  });
  expect(response.ok, `Session snapshot returned HTTP ${response.status}`).toBe(true);
  return await response.json() as SessionSnapshot;
}

// Waits on the service's record of one exact run, so a status left by an earlier run in the same chat never satisfies
// it. A gate that was just decided is not a stop: the run resumes a moment later. Any other hold or end throws.
function reaches(...wanted: string[]) {
  return (snapshot: SessionSnapshot, status: string): boolean => {
    if (wanted.includes(status)) return true;
    if (!TERMINAL.includes(status)) return false;
    const pending = status === "waiting_approval" ? snapshot.approvals?.some((entry) => entry.status === "pending")
      : status === "waiting_clarification" ? snapshot.clarifications?.some((entry) => entry.status === "pending") : true;
    if (!pending) return false;
    const reply = snapshot.messages?.at(-1)?.content ?? "";
    throw new Error(`The run ended as ${status} instead of ${wanted.join(" or ")}: ${reply.slice(0, 300)}`);
  };
}

// The swarm is really running once its planner stage has reported and no file has been written yet.
function swarmStarted(snapshot: SessionSnapshot, status: string): boolean {
  if (status === "running") return (snapshot.active_agents ?? []).some((agent) => agent.agent_id === "swarm:planner");
  return reaches("running")(snapshot, status);
}

async function pollRun(
  env: LiveEnv,
  token: string,
  sessionId: string,
  runId: string,
  ready: (snapshot: SessionSnapshot, status: string) => boolean,
  what: string,
  timeoutMs = env.turnTimeoutMs,
): Promise<SessionSnapshot> {
  const deadline = Date.now() + timeoutMs;
  let last: SessionSnapshot | undefined;
  while (Date.now() < deadline) {
    last = await readSnapshot(env, sessionId, token);
    try {
      if (last.run?.run_id === runId && ready(last, last.run.status)) return last;
    } catch (error) {
      throw new Error(`${what}: ${error instanceof Error ? error.message : String(error)}`);
    }
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
  throw new Error(`${what}: run ${runId} did not get there within ${timeoutMs} ms (last status ${last?.run?.status}).`);
}

// Sends a prompt through the composer and checks the accepted turn, without waiting for the run to end.
async function submitPrompt(page: Page, composer: Locator, prompt: string, expected: Json) {
  await composer.fill(prompt);
  const submitted = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname.endsWith("/turns"));
  await composer.press("Enter");
  return acceptedTurn(await submitted, { message: prompt, ...expected });
}

async function acceptedTurn(response: Response, expected: Json) {
  expect(response.status()).toBe(202);
  const request = response.request().postDataJSON() as { client_message_id: string };
  expect(request).toMatchObject(expected);
  const turn: TurnAccepted = await response.json();
  expect(turn).toMatchObject({ session_id: expect.any(String), run_id: expect.any(String), deduplicated: false });
  return { turn, clientMessageId: request.client_message_id };
}

test.describe("live Ollama Studio GUI", () => {
  test.skip(!live, "Set HIVO_LIVE_OLLAMA_E2E=1 (scripts/run_gui_live_playwright.py) to run live Ollama journeys.");
  test.describe.configure({ mode: "serial" });

  const cases: Record<string, Json> = {};
  let adminHandshake: { auth_token: string } | undefined;

  async function mintBootstrapTicket(env: LiveEnv): Promise<string> {
    if (!adminHandshake?.auth_token) {
      const exchanged = await fetch(`${env.studioUrl}/api/bootstrap-exchange`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ticket: env.ticket }),
      });
      expect(exchanged.ok, `Bootstrap exchange returned HTTP ${exchanged.status}`).toBe(true);
      adminHandshake = await exchanged.json() as { auth_token: string };
    }
    expect(adminHandshake?.auth_token, "Service auth token is required to mint a bootstrap ticket").toBeTruthy();
    const minted = await fetch(`${env.studioUrl}/api/bootstrap-ticket`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Hivo-Auth-Token": adminHandshake!.auth_token },
      body: "{}",
    });
    expect(minted.ok, `Ticket mint returned HTTP ${minted.status}`).toBe(true);
    const { ticket } = await minted.json() as { ticket: string };
    expect(ticket).toBeTruthy();
    return ticket;
  }

  async function record(env: LiveEnv, id: string, body: (metrics: Json) => Promise<void>): Promise<void> {
    const metrics: Json = { case_id: id, status: "failed", started_at: new Date().toISOString() };
    cases[id] = metrics;
    try {
      await body(metrics);
      metrics.status = "passed";
    } catch (error) {
      metrics.error = (error instanceof Error ? error.message : String(error))
        .replace(/\u001b\[[0-9;]*m/g, "").slice(0, 2000);
      throw error;
    } finally {
      metrics.finished_at = new Date().toISOString();
      await mkdir(env.outputDir, { recursive: true });
      await writeFile(join(env.outputDir, "playwright-metrics.json"), `${JSON.stringify({
        model: env.model, cases,
      }, null, 2)}\n`);
    }
  }

  test("case 1: English workspace, slash palette, streamed Ollama turn, preview and reload persistence", async ({ browser }) => {
    const env = liveEnv();
    test.setTimeout(env.turnTimeoutMs + 240_000);
    await record(env, "case1_english_hello", async (metrics) => {
      const folder = env.workspaces[0];
      const shot = async (page: Page, name: string, fullPage = false) => {
        const file = `case1-${name}.png`;
        await page.screenshot({ path: join(env.outputDir, file), fullPage });
        ((metrics.screenshots ??= []) as string[]).push(file);
      };
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      try {
        const page = await context.newPage();
        const errors = collectErrors(page);
        const writes: string[] = [];
        page.on("request", (request) => {
          const path = new URL(request.url()).pathname;
          if (path.startsWith("/api/") && !["GET", "HEAD", "OPTIONS"].includes(request.method())) writes.push(path);
        });
        await openBootstrapped(page, env, env.ticket);
        adminHandshake = await page.evaluate(
          (key) => JSON.parse(sessionStorage.getItem(key) ?? "null"), STORAGE_KEY,
        );
        expect(adminHandshake?.auth_token).toBeTruthy();

        const workspaceId = await openWorkspace(page, folder);
        metrics.workspace = relative(env.outputDir, folder).replaceAll("\\", "/");
        metrics.workspace_id = workspaceId;
        await shot(page, "01-workspace-opened");

        const composer = page.getByRole("textbox", { name: "Message", exact: true });
        const palette = page.getByRole("listbox", { name: "Slash commands" });
        const runStatus = page.getByRole("toolbar", { name: "Run and workspace commands" }).getByRole("status");
        await test.step("Filter and close the slash palette without sending", async () => {
          await page.mouse.move(0, 0);
          await composer.press("/");
          await expect(palette).toBeVisible();
          await composer.pressSequentially("di");
          await expect(palette.getByTestId("slash-item-diff")).toHaveAttribute("aria-selected", "true");
          await expect(palette.getByTestId("slash-item-plan")).toHaveCount(0);
          await shot(page, "02-slash-palette");
          await composer.press("Escape");
          await expect(palette).toBeHidden();
          await expect(composer).toHaveValue("/di");
          await expect(runStatus).toHaveAttribute("data-status", "idle");
          expect(writes.filter((path) => /\/(turns|control)$/.test(path))).toEqual([]);
          await composer.fill("");
        });

        const conversation = page.getByRole("log", { name: "Conversation" });
        const bubbles = conversation.getByTestId("message-bubble");
        const finalMessage = bubbles.and(conversation.locator('[data-role="assistant"]:not([data-streaming])'));
        const measured = await submitAndMeasure(page, composer, ENGLISH_PROMPT, env);
        const { turn } = measured;
        await expect(finalMessage.last()).toBeVisible();
        await expect(runStatus).toHaveAttribute("data-status", "verified");
        await shot(page, "03-verified-run");
        Object.assign(metrics, {
          prompt: ENGLISH_PROMPT, session_id: turn.session_id, run_id: turn.run_id,
          first_stream_visible_ms: measured.first_stream_visible_ms,
          verified_complete_ms: measured.verified_complete_ms,
          node_wall_clock_ms: measured.node_wall_clock_ms,
          status_transitions: measured.status_transitions,
          streamed_text: measured.stream_text.slice(0, 1000),
        });

        const finalText = (await finalMessage.last().textContent() ?? "").trim();
        const finalId = await finalMessage.last().getAttribute("data-message-id");
        expect(finalText.trim()).not.toBe("");
        const file = join(folder, "hello.html");
        expect(await readdir(folder)).toContain("hello.html");
        const html = await readFile(file);
        expect(html.toString("utf8")).toMatch(/hello/i);
        metrics.hello_html = { bytes: html.length, sha256: sha256(html) };

        const originalDiff = await test.step("Inspect the verified diff and render hello.html in Live Preview", async () => {
          const { diff } = await openVerifiedDiff(page);
          const text = await diff.innerText();
          const { drawer, body } = await openPreview(page, workspaceId);
          await expect(body).toContainText(/hello/i);
          metrics.preview_text = (await body.innerText()).trim().slice(0, 500);
          await shot(page, "04-live-preview");
          await drawer.getByRole("button", { name: "Close files and changes" }).click();
          return text;
        });

        await test.step("Restore the same SQLite run after a browser reload", async () => {
          const sessionPath = `/api/sessions/${turn.session_id}`;
          const writesBeforeReload = [...writes];
          const restored = page.waitForResponse((response) => response.request().method() === "GET"
            && new URL(response.url()).pathname === sessionPath);
          await page.reload();
          const response = await restored;
          expect(response.ok(), `Session restore returned HTTP ${response.status()}`).toBe(true);
          const snapshot: SessionSnapshot = await response.json();
          const { messages = [], diffs = [], verification = [] } = snapshot;
          expect(snapshot).toMatchObject({
            session_id: turn.session_id,
            workspace_id: workspaceId,
            run: { run_id: turn.run_id, status: "verified", verification_status: "verified_passed" },
            diffs: [{ path: "hello.html", change_type: "added", state: "verified" }],
            verification: expect.arrayContaining([expect.objectContaining({
              kind: "web_behavior", status: "verified_passed", artifacts: ["hello.html"],
            })]),
          });
          expect(messages[0]).toMatchObject({ role: "user", content: ENGLISH_PROMPT });
          expect(messages.at(-1)).toMatchObject({
            role: "assistant", message_id: finalId, content: expect.stringMatching(/\S/),
          });
          await expect(conversation.getByText(ENGLISH_PROMPT, { exact: true })).toHaveCount(1);
          await expect(finalMessage.last()).toHaveText(finalText);
          await expect(runStatus).toHaveAttribute("data-status", "verified");
          const { diff } = await openVerifiedDiff(page);
          await expect(diff).toHaveText(originalDiff);
          await shot(page, "05-restored-after-reload", true);
          expect(writes).toEqual(writesBeforeReload);
          expect(sha256(await readFile(file))).toBe((metrics.hello_html as { sha256: string }).sha256);
          metrics.reload_restored = {
            messages: messages.length, diff_state: diffs[0].state,
            verification_kinds: verification.map((check) => check.kind),
            run_status: snapshot.run?.status, no_new_writes: true,
          };
        });

        metrics.console_error_count = errors.console.length;
        metrics.page_error_count = errors.page.length;
        metrics.console_errors = errors.console;
        metrics.page_errors = errors.page;
        expect(errors.console, "Browser console errors").toEqual([]);
        expect(errors.page, "Uncaught page errors").toEqual([]);
      } finally {
        await context.close();
      }
    });
  });

  test("case 2: Arabic RTL prompt, real Ollama HTML synthesis and preview", async ({ browser }) => {
    const env = liveEnv();
    test.setTimeout(env.turnTimeoutMs + 240_000);
    await record(env, "case2_arabic_hello", async (metrics) => {
      expect(adminHandshake?.auth_token, "Case 1 must run first to provide the service handshake").toBeTruthy();
      const folder = env.workspaces[1];
      // Case 1 consumed the launch ticket; authenticate a fresh browser context with a newly minted one.
      const minted = await fetch(`${env.studioUrl}/api/bootstrap-ticket`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Hivo-Auth-Token": adminHandshake!.auth_token },
        body: "{}",
      });
      expect(minted.ok, `Ticket mint returned HTTP ${minted.status}`).toBe(true);
      const { ticket } = await minted.json() as { ticket: string };

      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      try {
        const page = await context.newPage();
        const errors = collectErrors(page);
        await openBootstrapped(page, env, ticket);
        const workspaceId = await openWorkspace(page, folder);
        metrics.workspace = relative(env.outputDir, folder).replaceAll("\\", "/");
        metrics.workspace_id = workspaceId;

        const composer = page.getByRole("textbox", { name: "Message", exact: true });
        await expect(composer).toHaveAttribute("dir", "auto");
        const runStatus = page.getByRole("toolbar", { name: "Run and workspace commands" }).getByRole("status");
        const conversation = page.getByRole("log", { name: "Conversation" });
        const finalMessage = conversation.getByTestId("message-bubble")
          .and(conversation.locator('[data-role="assistant"]:not([data-streaming])'));

        const measured = await submitAndMeasure(page, composer, ARABIC_PROMPT, env);
        await expect(finalMessage.last()).toBeVisible();
        await expect(runStatus).toHaveAttribute("data-status", "verified");
        await expect(conversation.getByText(ARABIC_PROMPT, { exact: true })).toHaveCount(1);
        const finalText = (await finalMessage.last().textContent() ?? "").trim();
        // The final assistant message may be a localized-free verification summary, so also accept the Arabic the model streamed.
        const arabicResponse = [measured.stream_text, finalText].find((text) => /[\u0600-\u06FF]/.test(text));
        expect(arabicResponse, "The live assistant response (streamed or final) must contain Arabic text").toBeTruthy();
        Object.assign(metrics, {
          prompt: ARABIC_PROMPT, session_id: measured.turn.session_id, run_id: measured.turn.run_id,
          first_stream_visible_ms: measured.first_stream_visible_ms,
          verified_complete_ms: measured.verified_complete_ms,
          node_wall_clock_ms: measured.node_wall_clock_ms,
          status_transitions: measured.status_transitions,
          streamed_text: measured.stream_text.slice(0, 1000),
          assistant_final_message: finalText.slice(0, 1000),
          arabic_response_source: arabicResponse === finalText ? "final_message" : "streamed_draft",
        });

        const html = await readFile(join(folder, "hello.html"));
        expect(html.toString("utf8")).toContain(ARABIC_GREETING);
        metrics.hello_html = { bytes: html.length, sha256: sha256(html) };

        const { drawer, diff } = await openVerifiedDiff(page);
        await expect(diff).toContainText(ARABIC_GREETING);
        const { body } = await openPreview(page, workspaceId);
        await expect(body).toContainText(ARABIC_GREETING);
        metrics.preview_text = (await body.innerText()).trim().slice(0, 500);
        await drawer.getByRole("button", { name: "Close files and changes" }).click();

        const screenshot = "case2-01-arabic-verified-full-page.png";
        await page.screenshot({ path: join(env.outputDir, screenshot), fullPage: true });
        ((metrics.screenshots ??= []) as string[]).push(screenshot);

        metrics.console_error_count = errors.console.length;
        metrics.page_error_count = errors.page.length;
        metrics.console_errors = errors.console;
        metrics.page_errors = errors.page;
        expect(errors.console, "Browser console errors").toEqual([]);
        expect(errors.page, "Uncaught page errors").toEqual([]);
      } finally {
        await context.close();
      }
    });
  });

  test("case 3: full OrchCode component and 5-layer swarm showcase", async ({ browser }) => {
    const env = liveEnv();
    test.setTimeout(env.turnTimeoutMs + 240_000);
    await record(env, "case3_full_orchcode_component_and_swarm_showcase", async (metrics) => {
      const folder = env.workspace3;
      expect(folder, "HIVO_LIVE_WORKSPACE_3 is required for Case 3; run scripts/run_gui_live_playwright.py.").toBeTruthy();
      const workspaceDir = folder!;
      const initialEntries = await readdir(workspaceDir);
      expect(initialEntries).toContain(".git");
      expect(initialEntries).toContain("README.md");
      const seedReadmeBytes = await readFile(join(workspaceDir, "README.md"));
      const seedReadmeSha = sha256(seedReadmeBytes);
      metrics.seed_readme = { bytes: seedReadmeBytes.length, sha256: seedReadmeSha };

      const shot = async (page: Page, name: string, fullPage = false) => {
        const file = `case3-${name}.png`;
        await page.screenshot({ path: join(env.outputDir, file), fullPage });
        ((metrics.screenshots ??= []) as string[]).push(file);
      };

      const ticket = await mintBootstrapTicket(env);
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      try {
        const page = await context.newPage();
        const errors = collectErrors(page);

        const workspaceId = await test.step("1. Open Studio and Git-initialized workspace 3", async () => {
          await openBootstrapped(page, env, ticket);
          const id = await openWorkspace(page, workspaceDir, { expectEmpty: false });
          metrics.workspace = relative(env.outputDir, workspaceDir).replaceAll("\\", "/");
          metrics.workspace_id = id;
          await expect(page.getByTestId("welcome-panel")).toBeVisible();
          const sidebar = page.getByRole("complementary", { name: "Projects and chats" });
          await expect(sidebar.locator(".active-project-group .project-group-main small")).not.toHaveText("active");
          await shot(page, "01-orchcode-hero-shell");
          return id;
        });

        await test.step("2. Inspect Doctor diagnostics, Models settings, and add Project Memory rule", async () => {
          await slash(page, "doctor");
          const settingsDialog = page.getByRole("dialog", { name: "Settings & Project Memory" });
          await expect(settingsDialog).toBeVisible();
          await expect(settingsDialog.getByRole("tab", { name: "Diagnostics", exact: true })).toHaveAttribute("aria-selected", "true");
          await expect(settingsDialog.getByText("Local Ollama worker", { exact: true })).toBeVisible();
          await expect(settingsDialog.getByRole("button", { name: "Run checks again", exact: true })).toBeEnabled();
          const ollamaProbe = settingsDialog.locator(".smm-probe").filter({ hasText: "Local Ollama worker" });
          await expect(ollamaProbe.getByText("Ready", { exact: true })).toBeVisible();
          await shot(page, "02-doctor-diagnostics");

          const modelsTab = settingsDialog.getByRole("tab", { name: "Models & Access", exact: true });
          await modelsTab.click();
          await expect(modelsTab).toHaveAttribute("aria-selected", "true");
          await expect(settingsDialog.getByRole("heading", { name: "Cloud orchestrator", exact: true })).toBeVisible();
          await expect(settingsDialog.getByRole("heading", { name: "Local Ollama worker", exact: true })).toBeVisible();
          await expect(settingsDialog.getByRole("heading", { name: "Workspace access", exact: true })).toBeVisible();
          await shot(page, "03-models-settings");

          const memoryTab = settingsDialog.getByRole("tab", { name: "Project Memory", exact: true });
          await memoryTab.click();
          await expect(memoryTab).toHaveAttribute("aria-selected", "true");
          await settingsDialog.getByLabel("Add a project rule", { exact: true }).fill(PROJECT_MEMORY_RULE);
          const savedMemory = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname === `/api/workspaces/${workspaceId}/memory`);
          await settingsDialog.getByRole("button", { name: "Add rule", exact: true }).click();
          const saveResponse = await savedMemory;
          expect(saveResponse.ok(), `Add memory rule returned HTTP ${saveResponse.status()}`).toBe(true);
          const memoryList = settingsDialog.locator(".smm-memory");
          await expect(memoryList.locator(".smm-mem-content").getByText(PROJECT_MEMORY_RULE, { exact: true })).toBeVisible();
          await expect(memoryList.getByText("user_decision", { exact: true })).toBeVisible();
          await expect(memoryList.getByText("Active", { exact: true })).toBeVisible();
          metrics.memory_rule = PROJECT_MEMORY_RULE;
          await shot(page, "04-project-memory");

          await settingsDialog.getByRole("button", { name: "Close settings", exact: true }).click();
          await expect(settingsDialog).toBeHidden();
        });

        await test.step("3. Open File Explorer and FileReferencePanel line viewer for README.md", async () => {
          await page.getByRole("button", { name: "File Explorer", exact: true }).click();
          const explorer = page.getByRole("complementary", { name: "File explorer" });
          await expect(explorer).toBeVisible();
          const readmeButton = explorer.getByRole("tree").getByRole("button", { name: "README.md", exact: true });
          await expect(readmeButton).toBeVisible();
          await readmeButton.click();

          const filePreview = page.getByRole("complementary", { name: "File preview" });
          await expect(filePreview).toBeVisible();
          await expect(filePreview.getByRole("region", { name: "README.md preview" })).toContainText("OrchCode Showcase Workspace");
          await shot(page, "05-file-explorer-and-reference");

          await page.keyboard.press("Escape");
          await expect(filePreview).toBeHidden();
          if (await explorer.isVisible()) {
            await page.keyboard.press("Escape");
          }
          await expect(explorer).toBeHidden();
        });

        await test.step("4. Verify Bottom Terminal read-only git status and single-authority negative boundary", async () => {
          await page.getByRole("button", { name: "Toggle terminal", exact: true }).click();
          const terminal = page.getByRole("region", { name: "Terminal" });
          await expect(terminal).toBeVisible();
          const terminalInput = terminal.getByRole("textbox", { name: "Terminal command", exact: true });
          const runCommandButton = terminal.getByRole("button", { name: "Run classified command", exact: true });
          const terminalOutput = terminal.getByLabel("Terminal output", { exact: true });
          await expect(terminalInput).toHaveValue("git status");

          const gitStatusPending = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname === `/api/workspaces/${workspaceId}/command`);
          await runCommandButton.click();
          const gitStatusResponse = await gitStatusPending;
          expect(gitStatusResponse.ok(), `Terminal git status returned HTTP ${gitStatusResponse.status()}`).toBe(true);
          const gitStatusJson = await gitStatusResponse.json() as { status: string; exit_code: number | null };
          expect(gitStatusJson.status).toBe("completed");
          expect(gitStatusJson.exit_code).toBe(0);
          await expect(terminalOutput).toContainText("$ git status");
          await expect(terminalOutput).toContainText("status: completed | exit 0");

          await terminalInput.fill("rm -rf README.md");
          const blockedPending = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname === `/api/workspaces/${workspaceId}/command`);
          await runCommandButton.click();
          const blockedResponse = await blockedPending;
          expect(blockedResponse.ok(), `Terminal blocked check returned HTTP ${blockedResponse.status()}`).toBe(true);
          const blockedJson = await blockedResponse.json() as { status: string; risk: string; message: string };
          expect(blockedJson.status).toBe("blocked");
          expect(blockedJson.risk).toBe("dangerous");
          await expect(terminalOutput).toContainText("$ rm -rf README.md");
          await expect(terminalOutput).toContainText("Blocked by Mini Hivo single-authority policy");

          const readmeAfterBlock = await readFile(join(workspaceDir, "README.md"));
          expect(sha256(readmeAfterBlock)).toBe(seedReadmeSha);
          metrics.terminal_checks = {
            git_status_exit_code: gitStatusJson.exit_code,
            blocked_command: "rm -rf README.md",
            blocked_status: blockedJson.status,
            readme_intact_after_block: true,
          };
          await shot(page, "06-terminal-readonly-guard");

          await page.getByRole("button", { name: "Close drawer", exact: true }).click();
          await expect(terminal).toBeHidden();
        });

        const toolbar = page.getByRole("toolbar", { name: "Run and workspace commands" });
        const runStatus = toolbar.getByRole("status");
        const conversation = page.getByRole("log", { name: "Conversation" });
        const finalMessage = conversation.getByTestId("message-bubble")
          .and(conversation.locator('[data-role="assistant"]:not([data-streaming])'));
        const composer = page.getByRole("textbox", { name: "Message", exact: true });

        const turn = await test.step("5. Run real 2-file Python Swarm turn and verify artifacts", async () => {
          const modeSelect = page.locator("select.hivo-mode-select");
          await modeSelect.selectOption("swarm");
          await expect(modeSelect).toHaveValue("swarm");

          const measured = await submitAndMeasure(page, composer, SWARM_PROMPT, env, {
            requireStream: false,
            expectedMode: "swarm",
            failureContext: "2-file Python swarm must verify without approval or clarification",
          });
          await expect(finalMessage.last()).toBeVisible();
          await expect(runStatus).toHaveAttribute("data-status", "verified");

          const calcCoreBytes = await readFile(join(workspaceDir, "calc_core.py"));
          const cliBytes = await readFile(join(workspaceDir, "cli.py"));
          expect(calcCoreBytes.toString("utf8")).toMatch(/def\s+double_sum\b/);
          expect(cliBytes.toString("utf8")).toMatch(/double_sum/);

          await expect(toolbar.locator("button.swarm-dock-chip")).toContainText(`${SWARM_NODE_IDS.length} agents`);
          await shot(page, "07-swarm-verified-thread-and-cards");

          Object.assign(metrics, {
            prompt: SWARM_PROMPT,
            routing_mode: "swarm",
            session_id: measured.turn.session_id,
            run_id: measured.turn.run_id,
            first_stream_visible_ms: measured.first_stream_visible_ms,
            verified_complete_ms: measured.verified_complete_ms,
            node_wall_clock_ms: measured.node_wall_clock_ms,
            status_transitions: measured.status_transitions,
            swarm_artifacts: {
              "calc_core.py": { bytes: calcCoreBytes.length, sha256: sha256(calcCoreBytes) },
              "cli.py": { bytes: cliBytes.length, sha256: sha256(cliBytes) },
            },
          });
          return measured.turn;
        });

        await test.step("6. Inspect the 7 real swarm nodes, their changed files, and the radial Map", async () => {
          const snapshot = await readSnapshot(env, turn.session_id!, adminHandshake!.auth_token);
          const agents = snapshot.active_agents ?? snapshot.agents ?? [];
          const agentIds = agents.map((agent) => agent.agent_id);
          // Exactly the 7 real hierarchical nodes: no "Local swarm" (worker:N) node stands in for the whole swarm.
          expect([...agentIds].sort()).toEqual([...SWARM_NODE_IDS].sort());
          expect(agents.filter((agent) => /local swarm/i.test(agent.label ?? ""))).toEqual([]);
          for (const file of ["calc_core.py", "cli.py"]) {
            const worker = agents.find((agent) => agent.agent_id === `swarm:worker:${file}`);
            expect(worker?.target_files, `${file} worker targets`).toEqual([file]);
            expect(worker?.changed_files, `${file} worker changed files`).toEqual([file]);
          }
          metrics.swarm_agent_ids = agentIds;

          await toolbar.locator("button.swarm-dock-chip").click();
          const swarmDialog = page.getByRole("dialog", { name: "Swarm dock" });
          await expect(swarmDialog).toBeVisible();
          await expect(swarmDialog.getByRole("tab", { name: /Overview/ })).toHaveAttribute("aria-selected", "true");

          const summary = swarmDialog.getByRole("region", { name: "Run summary" });
          await expect(summary).toBeVisible();
          const statValue = async (label: string) => Number(
            (await summary.locator(".swarm-stat-card").filter({ hasText: label }).locator("strong").textContent() ?? "0").trim(),
          );
          expect(await statValue("Agents")).toBe(SWARM_NODE_IDS.length);
          expect(await statValue("Done")).toBe(SWARM_NODE_IDS.length);
          expect(await statValue("Needs review")).toBe(0);

          const agentList = swarmDialog.getByRole("region", { name: "Virtualized agent list" });
          await expect(agentList).toBeVisible();
          for (const name of SWARM_NODE_NAMES) {
            await expect(agentList.getByText(name, { exact: true }), `${name} row`).toHaveCount(1);
          }
          await expect(agentList.getByText("Local swarm")).toHaveCount(0);

          const inspector = swarmDialog.locator(".swarm-agent-inspector");
          await expect(inspector).toBeVisible();
          const inspectorRow = (label: string) => inspector.locator(".swarm-agent-grid > div")
            .filter({ has: page.locator("strong", { hasText: new RegExp(`^${label}$`) }) });
          const escaped = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
          for (const file of ["calc_core.py", "cli.py"]) {
            await agentList.getByText(`Layer 2 · Worker (${file})`, { exact: true }).click();
            await expect(inspector.locator(".swarm-agent-title strong")).toHaveText(`Layer 2 · Worker (${file})`);
            // The file the worker landed is listed as changed, not "None".
            await expect(inspectorRow("Changed files")).toHaveText(new RegExp(`^Changed files\\s*${escaped(file)}$`));
            await expect(inspectorRow("Target files")).toHaveText(new RegExp(`^Target files\\s*${escaped(file)}$`));
            await expect(inspector).toContainText("Fenced Mini Hivo worker");
            if (file === "calc_core.py") await shot(page, "08-swarmdock-overview-and-inspector");
          }
          await agentList.getByText("Orchestrator", { exact: true }).click();
          for (const file of ["calc_core.py", "cli.py"]) await expect(inspectorRow("Changed files")).toContainText(file);

          const mapTab = swarmDialog.getByRole("tab", { name: /Map/ });
          await mapTab.click();
          await expect(mapTab).toHaveAttribute("aria-selected", "true");
          await expect(swarmDialog.getByText("Agent map", { exact: true })).toBeVisible();
          await expect(swarmDialog.locator("canvas.swarm-edge-canvas")).toBeVisible();
          await expect(swarmDialog.locator("canvas.swarm-minimap")).toBeVisible();
          const mapNodes = swarmDialog.locator(".swarm-radial-node, .swarm-node-dot");
          await expect.poll(async () => mapNodes.count()).toBeGreaterThanOrEqual(SWARM_NODE_IDS.length);

          const workerMapNode = swarmDialog.locator('button[title^="Layer 2 · Worker (calc_core.py)"]');
          await expect(workerMapNode).toBeVisible();
          await workerMapNode.click();

          await expect(inspector.getByText("Worker status", { exact: true })).toBeVisible();
          await expect(inspector).toContainText("Fenced Mini Hivo worker");
          await expect(inspectorRow("Changed files")).toHaveText(/^Changed files\s*calc_core\.py$/);
          await expect(inspector.locator("textarea")).toHaveCount(0);
          await expect(inspector.getByText("Scoped steer")).toHaveCount(0);
          await shot(page, "09-swarmdock-radial-map");

          // Selecting a worker also opens its side panel, which sits under the dock; close the dock first, then the panel.
          const agentPanelOverlay = page.getByRole("complementary", { name: "Agent panel" });
          await swarmDialog.getByRole("button", { name: "Close swarm dock", exact: true }).click();
          await expect(swarmDialog).toBeHidden();
          if (await agentPanelOverlay.isVisible()) {
            await agentPanelOverlay.getByRole("button", { name: "Close agent panel", exact: true }).click();
          }
          await expect(agentPanelOverlay).toBeHidden();
        });

        await test.step("7. Inspect right Run Activity drawer Plan & Todo and Advanced Trace tabs", async () => {
          await slash(page, "plan");
          const activityDrawer = page.getByTestId("activity-drawer");
          await expect(activityDrawer).toBeVisible();
          await expect(activityDrawer.getByTestId("activity-tab-plan")).toHaveAttribute("aria-selected", "true");
          await expect(activityDrawer.getByTestId("task-target-file").getByText("calc_core.py", { exact: true })).toBeVisible();
          await expect(activityDrawer.getByTestId("task-target-file").getByText("cli.py", { exact: true })).toBeVisible();
          await expect(activityDrawer.getByTestId("verification-status").filter({ hasText: "Passed" }).first()).toBeVisible();
          await shot(page, "10-activity-plan-and-todo");

          const traceTab = activityDrawer.getByTestId("activity-tab-trace");
          await traceTab.click();
          await expect(traceTab).toHaveAttribute("aria-selected", "true");
          const traceView = activityDrawer.getByTestId("advanced-tracing-view");
          await expect(traceView).toBeVisible();
          await expect(traceView).toContainText(turn.run_id);
          await expect.poll(async () => traceView.getByTestId("trace-event").count()).toBeGreaterThan(0);
          await expect(traceView.getByTestId("trace-verification").filter({ hasText: "5-Layer Autonomous Swarm Verifier" })).toBeVisible();
          await shot(page, "11-activity-advanced-trace");
        });

        metrics.console_error_count = errors.console.length;
        metrics.page_error_count = errors.page.length;
        metrics.console_errors = errors.console;
        metrics.page_errors = errors.page;
        expect(errors.console, "Browser console errors").toEqual([]);
        expect(errors.page, "Uncaught page errors").toEqual([]);
      } finally {
        await context.close();
      }
    });
  });

  test("case 4: mid-run agent question, composer reply, cancel with 1-click retry, brownfield approval", async ({ browser }) => {
    const env = liveEnv();
    // Three model turns follow the first one: the retried swarm and the approved brownfield edit.
    test.setTimeout(env.turnTimeoutMs * 3 + 300_000);
    await record(env, "case4_midrun_clarification_retry_and_brownfield", async (metrics) => {
      expect(env.workspace4, "HIVO_LIVE_WORKSPACE_4 is required for Case 4; run scripts/run_gui_live_playwright.py.").toBeTruthy();
      const workspaceDir = env.workspace4!;
      const listing = async () => (await readdir(workspaceDir)).sort();
      const fileInfo = async (name: string) => {
        const bytes = await readFile(join(workspaceDir, name));
        return { bytes: bytes.length, sha256: sha256(bytes), text: bytes.toString("utf8") };
      };
      // Existing files become the agent's clarification options, so the runner seeds them and they must stay untouched.
      expect(await listing()).toEqual(SEED_FILES);
      const seeds: Record<string, { bytes: number; sha256: string }> = {};
      for (const name of SEED_FILES) {
        const { bytes, sha256: digest } = await fileInfo(name);
        seeds[name] = { bytes, sha256: digest };
      }
      metrics.seed_files = seeds;
      const expectSeedsIntact = async () => {
        for (const name of SEED_FILES) expect((await fileInfo(name)).sha256, `${name} must stay byte-identical`).toBe(seeds[name].sha256);
      };

      const shot = async (page: Page, name: string) => {
        const file = `case4-${name}.png`;
        await page.screenshot({ path: join(env.outputDir, file) });
        ((metrics.screenshots ??= []) as string[]).push(file);
      };

      const ticket = await mintBootstrapTicket(env);
      const token = adminHandshake!.auth_token;
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      try {
        const page = await context.newPage();
        const errors = collectErrors(page);
        const posts: string[] = [];
        page.on("request", (request) => {
          const path = new URL(request.url()).pathname;
          if (path.startsWith("/api/") && request.method() === "POST") posts.push(path);
        });
        const postedTo = (suffix: string) => posts.filter((path) => path.endsWith(suffix)).length;

        const sidebar = page.getByRole("complementary", { name: "Projects and chats" });
        const toolbar = page.getByRole("toolbar", { name: "Run and workspace commands" });
        const runStatus = toolbar.getByRole("status");
        const conversation = page.getByRole("log", { name: "Conversation" });
        const composer = page.getByRole("textbox", { name: "Message", exact: true });
        const modeSelect = page.getByTestId("mode-selector");
        const activeChat = sidebar.locator('.project-session-main[aria-current="true"]');
        const retryButton = conversation.getByRole("button", { name: "Retry last request", exact: true });
        const approvalCard = conversation.locator('[data-testid^="approval-request-"]');

        const workspaceId = await test.step("1. Welcome CTA and unified toolbar, then open the seeded workspace", async () => {
          await openBootstrapped(page, env, ticket);
          const welcome = page.getByTestId("welcome-panel");
          const cta = welcome.getByRole("button", { name: "Open workspace folder", exact: true });
          await expect(cta).toBeVisible();
          await expect(cta).toBeEnabled();
          await expect(toolbar).toBeVisible();
          const groups = ["Workspace and inspection", "Run and recovery", "Project and system"];
          for (const group of groups) await expect(toolbar.getByRole("group", { name: group, exact: true })).toBeVisible();
          await expect(runStatus).toHaveAttribute("data-status", "idle");
          await shot(page, "01-welcome-and-unified-toolbar");

          // The CTA itself starts the folder dialog, so one click is all it takes to open a project.
          const id = await openWorkspace(page, workspaceDir, { expectEmpty: false, via: cta });
          metrics.workspace = relative(env.outputDir, workspaceDir).replaceAll("\\", "/");
          metrics.workspace_id = id;
          await expect(cta).toHaveCount(0);
          await expect(welcome).toBeVisible();
          expect(await listing()).toEqual(SEED_FILES);
          metrics.welcome = { open_workspace_cta_visible: true, toolbar_groups: groups };
          return id;
        });

        const { sessionId, question, runId } = await test.step("2. The agent asks a mid-run question: inline card, option pills, composer invites a reply", async () => {
          const newChat = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname === `/api/workspaces/${workspaceId}/sessions`);
          await sidebar.locator(".sidebar-top").getByRole("button", { name: NEW_CHAT_TITLE, exact: true }).click();
          const createdResponse = await newChat;
          expect(createdResponse.ok(), `New chat returned HTTP ${createdResponse.status()}`).toBe(true);
          const { session_id: id } = await createdResponse.json() as { session_id: string };
          expect(id).toBeTruthy();
          await expect(activeChat).toHaveAttribute("aria-label", NEW_CHAT_TITLE);
          metrics.session_id = id;

          await modeSelect.selectOption("single_file");
          await expect(modeSelect).toHaveValue("single_file");
          const { turn } = await submitPrompt(page, composer, UNSCOPED_PROMPT, { mode: "single_file" });
          expect(turn.session_id).toBe(id);

          const gate = await pollRun(env, token, id, turn.run_id, reaches("waiting_clarification"), "Unscoped single_file request");
          await expect(runStatus).toHaveAttribute("data-status", "waiting_clarification");
          const pending = (gate.clarifications ?? []).filter((entry) => entry.status === "pending");
          expect(pending).toHaveLength(1);
          expect(pending[0].question).toBe(AGENT_QUESTION);
          // The existing workspace files are the offered options, and nothing is written before the answer.
          expect(pending[0].options).toEqual(SEED_FILES);
          expect(await listing()).toEqual(SEED_FILES);

          const card = conversation.getByTestId("clarification-card");
          await expect(card).toBeVisible();
          await expect(conversation.getByText("Plan clarification needed", { exact: true })).toBeVisible();
          await expect(card.getByText(AGENT_QUESTION, { exact: true })).toBeVisible();
          for (const label of [...SEED_FILES, "Other answer"]) {
            await expect(card.getByRole("button", { name: label, exact: true }), `${label} pill`).toBeVisible();
          }
          await expect(page.getByTestId("activity-drawer")).toHaveCount(0);
          await expect(composer).toHaveAttribute("placeholder", /Reply to Hivo.s question above/);
          await expect(page.getByTestId("composer-send")).toHaveAttribute("aria-label", "Send answer");
          await card.scrollIntoViewIfNeeded();
          await shot(page, "02-midrun-agent-question-card");

          Object.assign(metrics, { prompt: UNSCOPED_PROMPT, routing_mode: "single_file", run_id: turn.run_id });
          metrics.clarification = {
            run_id: turn.run_id, clarification_id: pending[0].clarification_id, question: pending[0].question,
            options: pending[0].options, composer_placeholder: await composer.getAttribute("placeholder"),
          };
          return { sessionId: id, question: pending[0], runId: turn.run_id };
        });

        const created = await test.step("3. Reply in the main composer: the same run continues and writes the answered file", async () => {
          const turnPosts = postedTo("/turns");
          await composer.fill(CLARIFICATION_ANSWER);
          const answered = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname === `/api/sessions/${sessionId}/clarifications`);
          await composer.press("Enter");
          const reply = await answered;
          expect(reply.ok(), `Clarification reply returned HTTP ${reply.status()}`).toBe(true);
          expect(reply.request().postDataJSON()).toMatchObject({
            answer: CLARIFICATION_ANSWER, clarification_id: question.clarification_id,
          });

          const done = await pollRun(env, token, sessionId, runId, reaches("verified"), "Clarified single_file request");
          await expect(runStatus).toHaveAttribute("data-status", "verified");
          await expect(conversation.getByTestId("clarification-card")).toHaveCount(0);
          await expect(composer).toHaveAttribute("placeholder", /Ask Hivo to create or edit/);
          await expect(composer).toHaveValue("");
          // The reply resolved the question; it was not sent as another chat turn.
          expect(postedTo("/turns")).toBe(turnPosts);
          expect(done.messages?.filter((message) => message.role === "user").map((message) => message.content))
            .toEqual([UNSCOPED_PROMPT]);

          expect(await listing()).toEqual([...SEED_FILES, CLARIFICATION_ANSWER].sort());
          const triple = await fileInfo(CLARIFICATION_ANSWER);
          expect(triple.text).toMatch(/def\s+triple\s*\(/);
          await expectSeedsIntact();
          metrics.triple_mod_py = { bytes: triple.bytes, sha256: triple.sha256 };

          // The placeholder chat took its name from the first prompt.
          const title = done.title ?? "";
          expect(title).not.toBe("");
          expect(title).not.toBe(NEW_CHAT_TITLE);
          expect(UNSCOPED_PROMPT.split(/\s+/).join(" ").startsWith(title.replace(/…$/u, ""))).toBe(true);
          await expect(activeChat).toHaveAttribute("aria-label", title);
          await expect(sidebar.locator(`.project-session-main[aria-label="${NEW_CHAT_TITLE}"]`)).toHaveCount(0);
          metrics.session_title = { before: NEW_CHAT_TITLE, after: title };
          Object.assign(metrics.clarification as Json, { answer: CLARIFICATION_ANSWER, answered_in: "main_composer" });
          await conversation.getByTestId("message-bubble").last().scrollIntoViewIfNeeded();
          await shot(page, "03-clarification-answered-and-verified");
          return triple;
        });

        await test.step("4. Cancel a running swarm, then recover with the 1-click Retry last request", async () => {
          await modeSelect.selectOption("swarm");
          await expect(modeSelect).toHaveValue("swarm");
          const { turn, clientMessageId } = await submitPrompt(page, composer, CANCEL_SWARM_PROMPT, { mode: "swarm" });
          // The planner reports before any file exists, so cancelling now interrupts a swarm that is really running.
          await pollRun(env, token, sessionId, turn.run_id, swarmStarted, "Swarm start", 120_000);
          await expect(runStatus).toHaveAttribute("data-status", "running");
          const cancel = page.getByTestId("composer-cancel");
          await expect(cancel).toBeVisible();
          const cancelled = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname === `/api/sessions/${sessionId}/control`);
          await cancel.click();
          const control = await cancelled;
          expect(control.ok(), `Cancel returned HTTP ${control.status()}`).toBe(true);
          expect(control.request().postDataJSON()).toEqual({ action: "cancel" });
          await pollRun(env, token, sessionId, turn.run_id, reaches("cancelled"), "Cancelled swarm", 120_000);
          await expect(runStatus).toHaveAttribute("data-status", "cancelled");

          await expect(conversation.locator(".thread-callout", { hasText: "Run cancelled" })).toBeVisible();
          await expect(retryButton).toBeVisible();
          await expect(retryButton).toBeEnabled();
          // A cancelled swarm leaves the workspace as it was.
          expect(await listing()).toEqual([...SEED_FILES, CLARIFICATION_ANSWER].sort());
          expect((await fileInfo(CLARIFICATION_ANSWER)).sha256).toBe(created.sha256);
          await expectSeedsIntact();
          await retryButton.scrollIntoViewIfNeeded();
          await shot(page, "04-interrupted-with-1click-retry");

          const resubmitted = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname.endsWith("/turns"));
          await retryButton.click();
          const retried = await acceptedTurn(await resubmitted, { message: CANCEL_SWARM_PROMPT, mode: "swarm" });
          expect(retried.turn.session_id).toBe(sessionId);
          expect(retried.turn.run_id).not.toBe(turn.run_id);
          expect(retried.clientMessageId).not.toBe(clientMessageId);
          await pollRun(env, token, sessionId, retried.turn.run_id, reaches("verified"), "Retried swarm");
          await expect(runStatus).toHaveAttribute("data-status", "verified");

          const strOps = await fileInfo("str_ops.py");
          const appRev = await fileInfo("app_rev.py");
          expect(strOps.text).toMatch(/def\s+reverse_text\b/);
          expect(appRev.text).toMatch(/reverse_text/);
          expect(await listing()).toEqual([...SEED_FILES, CLARIFICATION_ANSWER, "str_ops.py", "app_rev.py"].sort());
          expect((await fileInfo(CLARIFICATION_ANSWER)).sha256).toBe(created.sha256);
          await expectSeedsIntact();
          metrics.cancel = {
            prompt: CANCEL_SWARM_PROMPT, run_id: turn.run_id, status: "cancelled", retry_button_visible: true,
            workspace_unchanged: true,
          };
          metrics.retry = {
            run_id: retried.turn.run_id, previous_run_id: turn.run_id, client_message_id_changed: true, status: "verified",
          };
          metrics.swarm_artifacts = {
            "str_ops.py": { bytes: strOps.bytes, sha256: strOps.sha256 },
            "app_rev.py": { bytes: appRev.bytes, sha256: appRev.sha256 },
          };
        });

        await test.step("5. Brownfield edit under plan approval: reject, retry, approve", async () => {
          await modeSelect.selectOption("auto");
          await expect(modeSelect).toHaveValue("auto");
          const access = page.getByTestId("approval-selector");
          await access.click();
          await page.locator(".access-menu").getByRole("button", { name: "Plan approval", exact: true }).click();
          await expect(access).toHaveAttribute("aria-label", "Access: Plan approval");
          if (await page.locator(".access-menu").isVisible()) await page.keyboard.press("Escape");

          const expected = { message: BROWNFIELD_PROMPT, mode: "auto", approval_policy: "plan_approval" };
          const { turn } = await submitPrompt(page, composer, BROWNFIELD_PROMPT, expected);
          await pollRun(env, token, sessionId, turn.run_id, reaches("waiting_approval"), "Brownfield plan approval");
          await expect(runStatus).toHaveAttribute("data-status", "waiting_approval");
          await expect(approvalCard).toHaveCount(1);
          await expect(approvalCard.getByRole("heading", { name: "Plan approval", exact: true })).toBeVisible();
          await expect(approvalCard.getByTestId("approval-target-file")).toHaveText(CLARIFICATION_ANSWER);
          await expect(approvalCard.getByTestId("approve-button")).toBeEnabled();
          await expect(approvalCard.getByTestId("reject-button")).toBeEnabled();
          // Nothing changes before the person decides.
          expect((await fileInfo(CLARIFICATION_ANSWER)).sha256).toBe(created.sha256);
          await approvalCard.scrollIntoViewIfNeeded();
          await shot(page, "05a-brownfield-plan-approval-card");

          const decide = async (button: "approve-button" | "reject-button", decision: string) => {
            const decided = page.waitForResponse((response) => response.request().method() === "POST"
              && new URL(response.url()).pathname.startsWith(`/api/sessions/${sessionId}/approvals/`));
            await approvalCard.getByTestId(button).click();
            const response = await decided;
            expect(response.ok(), `Approval ${decision} returned HTTP ${response.status()}`).toBe(true);
            expect(response.request().postDataJSON()).toMatchObject({ decision });
          };

          await decide("reject-button", "reject");
          await pollRun(env, token, sessionId, turn.run_id, reaches("failed"), "Rejected plan", 120_000);
          await expect(runStatus).toHaveAttribute("data-status", "failed");
          expect((await fileInfo(CLARIFICATION_ANSWER)).sha256).toBe(created.sha256);
          await expect(retryButton).toBeVisible();

          const resubmitted = page.waitForResponse((response) => response.request().method() === "POST"
            && new URL(response.url()).pathname.endsWith("/turns"));
          await retryButton.click();
          const retried = await acceptedTurn(await resubmitted, expected);
          expect(retried.turn.run_id).not.toBe(turn.run_id);
          await pollRun(env, token, sessionId, retried.turn.run_id, reaches("waiting_approval"), "Retried plan approval");
          await expect(approvalCard).toHaveCount(1);
          await decide("approve-button", "approve");
          const settled = await pollRun(env, token, sessionId, retried.turn.run_id, reaches("verified"), "Approved brownfield edit");
          await expect(runStatus).toHaveAttribute("data-status", "verified");
          await expect(approvalCard).toHaveCount(0);

          const edited = await fileInfo(CLARIFICATION_ANSWER);
          expect(edited.sha256).not.toBe(created.sha256);
          expect(edited.text).toMatch(/def\s+quadruple\s*\(/);
          expect(edited.text).toMatch(/def\s+triple\s*\(/);
          expect(await listing()).toEqual(CASE4_FINAL_FILES);
          await expectSeedsIntact();
          expect((settled.approvals ?? []).map((entry) => [entry.target_type, entry.status])).toEqual([["plan", "approved"]]);
          expect((settled.diffs ?? []).map((diff) => [diff.path, diff.change_type, diff.state]))
            .toEqual([[CLARIFICATION_ANSWER, "modified", "verified"]]);
          expect(postedTo("/turns")).toBe(5);
          expect(postedTo("/clarifications")).toBe(1);
          expect(postedTo("/control")).toBe(1);
          metrics.brownfield = {
            prompt: BROWNFIELD_PROMPT, approval_policy: "plan_approval", routing_mode: "auto",
            rejected_run_id: turn.run_id, approved_run_id: retried.turn.run_id,
            approvals: [{ type: "plan", decision: "reject" }, { type: "plan", decision: "approve" }],
            triple_mod_py_before: { sha256: created.sha256 },
            triple_mod_py: { bytes: edited.bytes, sha256: edited.sha256 },
            diff: { path: CLARIFICATION_ANSWER, change_type: "modified", state: "verified" },
          };
          await conversation.getByTestId("message-bubble").last().scrollIntoViewIfNeeded();
          await shot(page, "05-brownfield-edit-verified");
        });

        metrics.workspace_files = await listing();
        metrics.console_error_count = errors.console.length;
        metrics.page_error_count = errors.page.length;
        metrics.console_errors = errors.console;
        metrics.page_errors = errors.page;
        expect(errors.console, "Browser console errors").toEqual([]);
        expect(errors.page, "Uncaught page errors").toEqual([]);
      } finally {
        await context.close();
      }
    });
  });
});
