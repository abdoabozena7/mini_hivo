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

interface LiveEnv {
  studioUrl: string;
  ticket: string;
  workspaces: [string, string];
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

async function openWorkspace(page: Page, folder: string): Promise<string> {
  const sidebar = page.getByRole("complementary", { name: "Projects and chats" });
  const project = sidebar.getByRole("button", { name: basename(folder), exact: true });
  expect(await readdir(folder)).toEqual([]);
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

async function submitAndMeasure(page: Page, composer: Locator, prompt: string, env: LiveEnv) {
  await installProbe(page);
  await composer.fill(prompt);
  const submitted = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname.endsWith("/turns"));
  const startedAt = performance.now();
  await composer.press("Enter");
  const response = await submitted;
  expect(response.status()).toBe(202);
  expect(response.request().postDataJSON()).toMatchObject({ message: prompt });
  const turn: TurnAccepted = await response.json();
  expect(turn).toMatchObject({ session_id: expect.any(String), run_id: expect.any(String), deduplicated: false });
  await page.waitForFunction(() => {
    const live = window as unknown as { __hivoLive: StreamProbe; __hivoTerminal: string[] };
    return live.__hivoLive.statuses.some((entry) => live.__hivoTerminal.includes(entry.status));
  }, undefined, { timeout: env.turnTimeoutMs, polling: 250 });
  const nodeElapsedMs = performance.now() - startedAt;
  const probe = await readProbe(page);
  const terminal = probe.statuses.find((entry) => TERMINAL.includes(entry.status))!;
  expect(terminal.status, "Fresh-folder hello.html must verify without approval or clarification").toBe("verified");
  expect(probe.submitAt).not.toBeNull();
  expect(probe.firstStreamAt, "No streaming assistant text was visible before completion").not.toBeNull();
  const round = (value: number) => Math.round(value * 100) / 100;
  return {
    turn,
    first_stream_visible_ms: round(probe.firstStreamAt! - probe.submitAt!),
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
});
