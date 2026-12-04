import { expect, test, type Locator, type Page } from "@playwright/test";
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

interface LiveEnv {
  studioUrl: string;
  ticket: string;
  workspaces: [string, string];
  workspace3?: string;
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
  { expectEmpty = true }: { expectEmpty?: boolean } = {},
): Promise<string> {
  const sidebar = page.getByRole("complementary", { name: "Projects and chats" });
  const project = sidebar.getByRole("button", { name: basename(folder), exact: true });
  if (expectEmpty) expect(await readdir(folder)).toEqual([]);
  await sidebar.getByRole("button", { name: "Open workspace", exact: true }).click();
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

          await expect(toolbar.locator("button.swarm-dock-chip")).toBeVisible();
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

        await test.step("6. Inspect SwarmDockModal Overview, multi-layer nodes, and radial Map", async () => {
          const snapshotResponse = await fetch(`${env.studioUrl}/api/sessions/${encodeURIComponent(turn.session_id!)}`, {
            headers: { Accept: "application/json", "X-Hivo-Auth-Token": adminHandshake!.auth_token },
          });
          expect(snapshotResponse.ok, `Session snapshot returned HTTP ${snapshotResponse.status}`).toBe(true);
          const snapshot = await snapshotResponse.json() as SessionSnapshot;
          const agentIds = (snapshot.active_agents ?? snapshot.agents ?? []).map((agent) => agent.agent_id);
          expect(agentIds).toContain("orchestrator");
          expect(agentIds).toContain("swarm:planner");
          expect(agentIds.some((id) => id.startsWith("swarm:worker:"))).toBe(true);
          expect(agentIds).toContain("swarm:verifier");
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
          expect(await statValue("Agents")).toBeGreaterThanOrEqual(4);
          expect(await statValue("Done")).toBeGreaterThanOrEqual(4);
          expect(await statValue("Needs review")).toBe(0);

          const agentList = swarmDialog.getByRole("region", { name: "Virtualized agent list" });
          await expect(agentList).toBeVisible();
          await expect(agentList.getByText("Orchestrator", { exact: true })).toBeVisible();
          await expect(agentList.getByText("Layer 1 · Decomposer", { exact: true })).toBeVisible();
          await expect(agentList.getByText(/Layer 2 · Worker/).first()).toBeVisible();
          const verifierRow = agentList.getByText("Layer 5 · Verifier", { exact: true });
          if (!(await verifierRow.isVisible())) {
            const listScroller = agentList.locator(".swarm-agent-list-scroll");
            await listScroller.evaluate((el) => { el.scrollTop = el.scrollHeight; });
            await expect(verifierRow).toBeVisible();
            await listScroller.evaluate((el) => { el.scrollTop = 0; });
          } else {
            await expect(verifierRow).toBeVisible();
          }
          await expect(swarmDialog.locator(".swarm-agent-inspector")).toBeVisible();
          await shot(page, "08-swarmdock-overview-and-inspector");

          const mapTab = swarmDialog.getByRole("tab", { name: /Map/ });
          await mapTab.click();
          await expect(mapTab).toHaveAttribute("aria-selected", "true");
          await expect(swarmDialog.getByText("Agent map", { exact: true })).toBeVisible();
          await expect(swarmDialog.locator("canvas.swarm-edge-canvas")).toBeVisible();
          await expect(swarmDialog.locator("canvas.swarm-minimap")).toBeVisible();
          const mapNodes = swarmDialog.locator(".swarm-radial-node, .swarm-node-dot");
          await expect.poll(async () => mapNodes.count()).toBeGreaterThanOrEqual(4);

          const workerMapNode = swarmDialog.locator('button[title^="Layer 2 · Worker"]').first();
          await expect(workerMapNode).toBeVisible();
          await workerMapNode.click();

          const inspector = swarmDialog.locator(".swarm-agent-inspector");
          await expect(inspector.getByText("Worker status", { exact: true })).toBeVisible();
          await expect(inspector).toContainText("Fenced Mini Hivo worker");
          await expect(inspector).toContainText(/(calc_core|cli)\.py/);
          await expect(inspector.locator("textarea")).toHaveCount(0);
          await expect(inspector.getByText("Scoped steer")).toHaveCount(0);
          await shot(page, "09-swarmdock-radial-map");

          const agentPanelOverlay = page.getByRole("complementary", { name: "Agent panel" });
          if (await agentPanelOverlay.isVisible()) {
            await page.keyboard.press("Escape");
            await expect(agentPanelOverlay).toBeHidden();
          }
          await page.keyboard.press("Escape");
          await expect(swarmDialog).toBeHidden();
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
});
