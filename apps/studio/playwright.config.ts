import { chromium, defineConfig } from "@playwright/test";
import { existsSync, readdirSync } from "node:fs";
import { basename, dirname, join } from "node:path";

const studioUrl = "http://127.0.0.1:1420";
const shellName = "chrome-headless-shell.exe";
const bundledShellPath = join("chrome-headless-shell-win64", shellName);
const cachedExecutablePaths = [
  join("chrome-win64", "chrome.exe"),
  join("chrome-win", "chrome.exe"),
  bundledShellPath,
  ...["chrome-headless-shell-win32", "chrome-win64", "chrome-win"].map((dir) => join(dir, shellName)),
];

function findCachedChromium(): string | undefined {
  if (process.platform !== "win32") return;

  // Playwright's public executablePath() points to full Chromium, not the default headless shell.
  const defaultChrome = chromium.executablePath();
  const defaultInstall = dirname(dirname(defaultChrome));
  const revision = /^chromium-(\d+)$/.exec(basename(defaultInstall))?.[1];
  if (revision) {
    const defaultShell = join(dirname(defaultInstall), `chromium_headless_shell-${revision}`, bundledShellPath);
    if (existsSync(defaultShell)) return;
  }
  if (existsSync(defaultChrome)) return defaultChrome;

  const appData = process.env.LOCALAPPDATA;
  if (!appData) return;
  const cache = join(appData, "ms-playwright");
  try {
    const installs = readdirSync(cache, { withFileTypes: true }).flatMap((entry) => {
      const match = /^(chromium|chromium_headless_shell)-(\d+)$/.exec(entry.name);
      return entry.isDirectory() && match
        ? [{ name: entry.name, revision: Number(match[2]), shell: match[1] !== "chromium" }]
        : [];
    });
    installs.sort((a, b) => b.revision - a.revision || Number(a.shell) - Number(b.shell));
    for (const { name } of installs) {
      const executable = cachedExecutablePaths.map((path) => join(cache, name, path)).find(existsSync);
      if (executable) return executable;
    }
  } catch {
    // Leave Playwright's normal missing-browser diagnostic intact if the local cache cannot be read.
  }
}

export default defineConfig({
  testDir: "./e2e",
  timeout: 75_000,
  expect: { timeout: 20_000 },
  workers: 1,
  use: {
    baseURL: studioUrl,
    browserName: "chromium",
    launchOptions: { executablePath: process.env.HIVO_STUDIO_E2E_CHROMIUM ?? findCachedChromium() },
  },
  webServer: {
    command: "npm run dev",
    url: studioUrl,
    reuseExistingServer: false,
  },
});
