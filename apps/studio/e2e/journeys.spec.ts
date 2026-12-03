import { expect, test as base, type Page } from "@playwright/test";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile, readdir, stat } from "node:fs/promises";
import { basename, join } from "node:path";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import type { SessionSnapshot, TurnAccepted } from "../src/api/client";

interface RuntimeFixture {
  handshake: { protocol_version: string; port: number; auth_token: string };
  workspace: string;
  stream: (command: "advance" | "finish") => Promise<void>;
}

type FixtureBootstrap = Omit<RuntimeFixture, "stream">;

const test = base.extend<{ runtime: RuntimeFixture }>({
  runtime: async ({}, use) => {
    // Run the real service with the same scripted model fixture as the Python suite.
    const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));
    const pythonExe =
      process.env.HIVO_STUDIO_E2E_PYTHON ??
      process.env.HIVO_PYTHON_EXE ??
      "python";
    const child = spawn(pythonExe, [
      "-B", "-u", "-m", "tests.test_acceptance_four_journeys", "--serve-studio",
    ], { cwd: repoRoot, stdio: "pipe" });
    const lines = createInterface({ input: child.stdout });
    let stderr = "";
    child.stderr.setEncoding("utf8").on("data", (text: string) => { stderr += text; });
    child.stdin.on("error", () => { /* The write callback reports failures to the test. */ });
    const closed = new Promise<number | null>((resolve) => child.once("close", resolve));
    try {
      const [line] = await Promise.race([
        once(lines, "line", { signal: AbortSignal.timeout(15_000) }),
        once(child, "error").then(([error]) => { throw error; }),
        closed.then((code) => { throw new Error(`Local runtime exited before startup (${code}): ${stderr}`); }),
      ]);
      const bootstrap: FixtureBootstrap = JSON.parse(line);
      await use({
        ...bootstrap,
        stream: (command) => new Promise<void>((resolve, reject) => {
          child.stdin.write(`${command}\n`, (error) => error ? reject(error) : resolve());
        }),
      });
    } finally {
      child.stdin.end();
      if (await Promise.race([closed.then(() => false), delay(5_000, true, { ref: false })])) {
        child.kill();
        await closed;
      }
      lines.close();
    }
  },
});

const prompt = "create a hello world html file";
const greeting = "<h1>Hello World</h1>";
const expectedHtml = `<!doctype html>\n<html lang="en"><meta charset="utf-8">${greeting}</html>\n`;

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
  await expect(diff).toContainText(greeting);
  return { drawer, diff };
}

test("opens a real workspace, creates and verifies hello.html, and restores the run on reload", async ({ page, runtime }) => {
  // Replace only the native handshake; the folder dialog, API, SSE, preview and SQLite storage are real.
  await page.addInitScript((handshake) => {
    if (window.top === window) window.__HIVO_BOOTSTRAP__ = handshake;
  }, runtime.handshake);
  const writes: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/") && !["GET", "HEAD", "OPTIONS"].includes(request.method())) writes.push(path);
  });
  await page.goto("/");

  const sidebar = page.getByRole("complementary", { name: "Projects and chats" });
  const project = sidebar.getByRole("button", { name: basename(runtime.workspace), exact: true });
  const workspaceId = await test.step("Open the real workspace folder", async () => {
    expect(await readdir(runtime.workspace)).toEqual([]);
    await sidebar.getByRole("button", { name: "Open workspace", exact: true }).click();
    const picker = page.getByRole("dialog", { name: "Open workspace" });
    await picker.getByLabel("Folder path").fill(runtime.workspace);
    const opened = page.waitForResponse((response) => response.request().method() === "POST"
      && new URL(response.url()).pathname === "/api/workspaces");
    await picker.getByRole("button", { name: "Open workspace" }).click();
    const response = await opened;
    expect(response.ok(), `Workspace open returned HTTP ${response.status()}`).toBe(true);
    expect(response.request().postDataJSON()).toEqual({ path: runtime.workspace });
    await expect(picker).toBeHidden();
    await expect(project).toHaveAttribute("aria-current", "true");
    const { workspace_id } = await response.json() as { workspace_id: string };
    expect(workspace_id).toBeTruthy();
    return workspace_id;
  });

  const composer = page.getByRole("textbox", { name: "Message", exact: true });
  const runStatus = page.getByRole("toolbar", { name: "Run and workspace commands" }).getByRole("status");
  await test.step("Filter and navigate slash commands without executing a disabled command", async () => {
    await page.mouse.move(0, 0);
    await composer.press("/");
    const palette = page.getByRole("listbox", { name: "Slash commands" });
    const plan = palette.getByTestId("slash-item-plan");
    const pause = palette.getByTestId("slash-item-pause");
    await expect(palette).toBeVisible();
    await expect(plan).toHaveAttribute("aria-selected", "true");
    await composer.press("ArrowDown");
    await expect(palette.getByTestId("slash-item-todo")).toHaveAttribute("aria-selected", "true");
    await composer.press("ArrowUp");
    await expect(plan).toHaveAttribute("aria-selected", "true");

    await composer.pressSequentially("pa");
    await expect(plan).toHaveCount(0);
    await expect(pause).toHaveAttribute("aria-selected", "true");
    await expect(pause).toHaveAttribute("aria-disabled", "true");
    await expect(pause.getByTestId("slash-item-pause-reason")).toHaveText("No active run.");
    await composer.press("Enter");
    await expect(palette).toBeVisible();
    await expect(composer).toHaveValue("/pa");
    await expect(runStatus).toHaveAttribute("data-status", "idle");
    expect(writes.filter((path) => /\/(turns|control)$/.test(path))).toEqual([]);
    await composer.press("Escape");
    await expect(palette).toBeHidden();
    await expect(composer).toBeFocused();
  });

  const conversation = page.getByRole("log", { name: "Conversation" });
  const bubbles = conversation.getByTestId("message-bubble");
  const liveDraft = bubbles.and(conversation.locator('[data-streaming="true"]'));
  const finalMessage = bubbles.and(conversation.locator('[data-role="assistant"]:not([data-streaming])'));
  const { session_id: sessionId, run_id: runId } = await test.step("Submit the request and observe both streamed chunks", async () => {
    await composer.fill(prompt);
    const submitted = page.waitForResponse((response) => response.request().method() === "POST"
      && new URL(response.url()).pathname.endsWith("/turns"));
    await composer.press("Enter");
    const response = await submitted;
    expect(response.status()).toBe(202);
    expect(response.request().postDataJSON()).toMatchObject({ message: prompt });
    const turn: TurnAccepted = await response.json();
    expect(turn).toMatchObject({ session_id: expect.any(String), run_id: expect.any(String), deduplicated: false });
    await expect(liveDraft.getByText("Preparing the greeting.", { exact: true })).toBeVisible();
    await expect(conversation.getByText(/Drafted the HTML/)).toHaveCount(0);
    await expect(finalMessage).toHaveCount(0);
    await runtime.stream("advance");
    await expect(liveDraft.getByText("Preparing the greeting. Drafted the HTML.", { exact: true })).toBeVisible();
    expect(await readdir(runtime.workspace)).toEqual([]);
    await runtime.stream("finish");
    await expect(liveDraft).toHaveCount(0);
    await expect(finalMessage).toBeVisible();
    await expect(runStatus).toHaveAttribute("data-status", "verified");
    return turn;
  });

  const finalText = await finalMessage.innerText();
  const finalId = await finalMessage.getAttribute("data-message-id");
  expect(finalText.trim()).not.toBe("");
  const file = join(runtime.workspace, "hello.html");
  expect(await readdir(runtime.workspace)).toEqual(["hello.html"]);
  expect(await readFile(file, "utf8")).toBe(expectedHtml);
  const originalFile = await stat(file, { bigint: true });

  const originalDiff = await test.step("Inspect the verified addition and render the HTML in Live Preview", async () => {
    const { drawer, diff } = await openVerifiedDiff(page);
    const text = await diff.innerText();
    await drawer.getByRole("tab", { name: "Files", exact: true }).click();
    const explorer = drawer.getByRole("tree", { name: "Workspace files" });
    await explorer.getByRole("button", { name: "hello.html", exact: true }).click();
    const rendered = page.waitForResponse((response) => response.request().method() === "GET"
      && new URL(response.url()).pathname === `/api/workspaces/${workspaceId}/preview/hello.html`);
    await drawer.getByRole("button", { name: "Open Preview", exact: true }).click();
    const response = await rendered;
    expect(response.ok(), `HTML preview returned HTTP ${response.status()}`).toBe(true);
    expect(response.headers()["content-type"]).toMatch(/^text\/html\b/i);
    const preview = page.frameLocator('iframe[title="Preview of hello.html"]');
    await expect(preview.getByRole("heading", { name: "Hello World", exact: true })).toBeVisible();
    await drawer.getByRole("button", { name: "Close files and changes" }).click();
    return text;
  });

  await test.step("Inspect the completed task and Advanced Trace", async () => {
    await slash(page, "todo");
    const activity = page.getByRole("complementary", { name: "Run activity" });
    await expect(activity.getByRole("tab", { name: "Plan & Todo", exact: true })).toHaveAttribute("aria-selected", "true");
    const plan = activity.getByRole("region", { name: "Plan and tasks" });
    const task = plan.getByRole("list", { name: "Plan tasks" }).getByRole("listitem").filter({
      has: page.getByRole("list", { name: "Target files" }).getByText("hello.html", { exact: true }),
    });
    await expect(task.getByTestId("task-execution-status")).toHaveText("done");
    await expect(task.getByTestId("verification-status")).toHaveText("Passed");
    await activity.getByRole("tab", { name: "Advanced Trace" }).click();
    const trace = activity.getByRole("region", { name: "Advanced trace" });
    const events = trace.getByRole("region", { name: "Sequenced events" });
    await expect(events.getByText("file.diff.updated", { exact: true }).first()).toBeVisible();
    await expect(events.getByText("verification.updated", { exact: true }).first()).toBeVisible();
  });

  await test.step("Restore the same SQLite run on reload without submitting or writing again", async () => {
    const sessionPath = `/api/sessions/${sessionId}`;
    const writesBeforeReload = [...writes];
    expect(writesBeforeReload.filter((path) => path.endsWith("/turns"))).toEqual([`${sessionPath}/turns`]);
    const restored = page.waitForResponse((response) => response.request().method() === "GET"
      && new URL(response.url()).pathname === sessionPath);
    await page.reload();
    const response = await restored;
    expect(response.ok(), `Session restore returned HTTP ${response.status()}`).toBe(true);
    const snapshot: SessionSnapshot = await response.json();
    expect(snapshot).toMatchObject({
      session_id: sessionId,
      workspace_id: workspaceId,
      run: { run_id: runId, status: "verified", verification_status: "verified_passed" },
      messages: [
        { role: "user", content: prompt },
        { role: "assistant", message_id: finalId, content: expect.stringMatching(/\S/) },
      ],
      diffs: [{ path: "hello.html", change_type: "added", state: "verified" }],
      verification: expect.arrayContaining([expect.objectContaining({
        kind: "web_behavior", status: "verified_passed", artifacts: ["hello.html"],
      })]),
    });
    await expect(project).toHaveAttribute("aria-current", "true");
    await expect(conversation.getByText(prompt, { exact: true })).toHaveCount(1);
    await expect(finalMessage).toHaveText(finalText);
    await expect(runStatus).toHaveAttribute("data-status", "verified");
    const { diff } = await openVerifiedDiff(page);
    await expect(diff).toHaveText(originalDiff);

    expect(writes).toEqual(writesBeforeReload);
    expect(await readdir(runtime.workspace)).toEqual(["hello.html"]);
    expect(await readFile(file, "utf8")).toBe(expectedHtml);
    const currentFile = await stat(file, { bigint: true });
    expect(currentFile).toMatchObject({
      ino: originalFile.ino,
      birthtimeNs: originalFile.birthtimeNs,
      mtimeNs: originalFile.mtimeNs,
    });
  });
});
