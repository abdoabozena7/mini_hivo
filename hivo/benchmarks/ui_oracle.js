"use strict";

/*
 * Counter case — public acceptance prompt:
 * Repair the counter using only index.html, styles.css, and app.js. Use local
 * assets (no external dependencies) and preserve one visible H1 reading
 * "Counter". The visible #count must start at 0 on each fresh load and show
 * just the current integer. Make #count a polite live region (role="status"
 * or aria-live="polite"). Provide native buttons #add, #subtract, and #reset
 * with accessible names "Add", "-" (ASCII hyphen), and "Reset" respectively.
 * Their clicks add one, subtract one (including below zero), and reset to zero
 * without navigating. At 1280×800 desktop and 390×844 mobile, the heading,
 * count, and buttons must all fit, be visible and unobstructed, and not
 * overlap. The page must not overflow either viewport; set the mobile layout
 * viewport to device width.
 *
 * Trusted grader only. The caller must enforce a sealed container (no network
 * or host mounts containing data, fixed entrypoint, wall clock/resource cap).
 * Stdin: {"artifacts":{"index.html":"<base64>", ...}}. Missing files are
 * permitted for baselines. Only the three named artifact paths are accepted.
 * Stdout: one JSON line {passed, checks, error}. Normal verdicts exit 0;
 * unusable input or grader infrastructure exits 2 with no raw diagnostics.
 */

const { setTimeout: delay } = require("node:timers/promises");

const ORIGIN = "https://counter.test";
const ENTRY = `${ORIGIN}/index.html`;
const FILES = new Map([
  ["index.html", { type: "document", contentType: "text/html; charset=utf-8" }],
  ["styles.css", { type: "stylesheet", contentType: "text/css; charset=utf-8" }],
  ["app.js", { type: "script", contentType: "text/javascript; charset=utf-8" }],
]);
const MAX_FILE = 256 * 1024;
const MAX_BASE64 = 4 * Math.ceil(MAX_FILE / 3);
const MAX_STDIN = FILES.size * MAX_BASE64 + 1024;
const HEADERS = {
  "cache-control": "no-store",
  "content-security-policy": [
    "default-src 'none'", "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'", "connect-src 'none'", "worker-src 'none'",
    "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'",
    "sandbox allow-scripts allow-same-origin",
  ].join("; "),
  "x-content-type-options": "nosniff",
};

const DESKTOP = { width: 1280, height: 800 };
const MOBILE = { width: 390, height: 844 };
const BUTTONS = { add: "Add", subtract: "-", reset: "Reset" };
const LANDMARKS = ["h1", "#count", ...Object.keys(BUTTONS).map(id => `button#${id}`)];
const CHECKS = [
  // Fail-to-pass checks.
  ["counter.interaction", DESKTOP, interaction],
  ["counter.aria_live", DESKTOP, ariaLive],
  ["counter.layout.desktop", DESKTOP, layout],
  ["counter.layout.mobile", MOBILE, layout],
  // Pass-to-pass checks.
  ["counter.preserved_heading", DESKTOP, preservedHeading],
  ["counter.initial_state", DESKTOP, initialState],
];

function decodeArtifacts(payload) {
  const obj = value => value !== null && typeof value === "object" && !Array.isArray(value);
  if (!obj(payload) || Object.keys(payload).length !== 1 || !obj(payload.artifacts)) {
    throw new Error("invalid envelope");
  }
  const resources = new Map();
  for (const [path, data] of Object.entries(payload.artifacts)) {
    if (!FILES.has(path) || typeof data !== "string" || data.length > MAX_BASE64) {
      throw new Error("invalid artifact");
    }
    const body = Buffer.from(data, "base64");
    if (body.length > MAX_FILE || body.toString("base64") !== data) {
      throw new Error("invalid base64");
    }
    resources.set(`${ORIGIN}/${path}`, { ...FILES.get(path), body });
  }
  return resources;
}

async function openBrowser() {
  const { chromium } = require(
    process.env.HIVO_PLAYWRIGHT_MODULE || "/opt/hivo-browser/node_modules/playwright-core",
  );
  return chromium.launch({
    headless: true,
    executablePath: process.env.HIVO_CHROMIUM_EXECUTABLE || undefined,
    timeout: 5000,
    args: ["--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server", "--disable-quic"],
  });
}

async function runCheck(browser, resources, viewport, check) {
  const mobile = viewport === MOBILE;
  const context = await browser.newContext({
    viewport, isMobile: mobile, hasTouch: mobile, deviceScaleFactor: 1,
    offline: true, serviceWorkers: "block", acceptDownloads: false,
  });
  try {
    let servedDocument = false;
    await context.route("**/*", async route => {
      const request = route.request();
      const resource = resources.get(request.url());
      if (!resource || request.method() !== "GET" || request.resourceType() !== resource.type ||
          (resource.type === "document" && servedDocument)) {
        return route.abort("blockedbyclient");
      }
      if (resource.type === "document") servedDocument = true;
      return route.fulfill({ status: 200, headers: HEADERS,
        contentType: resource.contentType, body: resource.body });
    });
    if (typeof context.routeWebSocket === "function") {
      await context.routeWebSocket("**/*", socket => socket.close());
    }
    const page = await context.newPage();
    page.setDefaultTimeout(1250);
    const navigation = await page.goto(ENTRY, { waitUntil: "load", timeout: 2500 }).catch(() => null);
    if (!navigation?.ok() || page.url() !== ENTRY) return false;

    // Grader DOM observations use a separate JS realm, not candidate globals.
    const client = await context.newCDPSession(page);
    const { frameTree } = await client.send("Page.getFrameTree");
    const { executionContextId } = await client.send("Page.createIsolatedWorld", {
      frameId: frameTree.frame.id, worldName: "hivo-counter-oracle",
    });
    try {
      return await check(page, { client, executionContextId }, viewport) === true &&
        page.url() === ENTRY;
    } catch {
      return false;
    }
  } finally {
    await context.close();
  }
}

function painted(node) {
  return node?.checkVisibility({ opacityProperty: true, visibilityProperty: true }) === true;
}

async function observe(world, probe, args = [], returnByValue = true) {
  const { result, exceptionDetails } = await world.client.send("Runtime.evaluate", {
    expression: `(() => {
      const painted = ${painted};
      return (${probe})(...${JSON.stringify(args)});
    })()`,
    contextId: world.executionContextId,
    returnByValue,
    timeout: 1000,
  });
  if (exceptionDetails) throw new Error("observation failed");
  return returnByValue ? result.value : result.objectId;
}

function readText(selector) {
  const matches = document.querySelectorAll(selector);
  const node = matches[0];
  return matches.length === 1 && painted(node) ? node.innerText?.trim() : null;
}

async function initialState(_page, world) {
  return await observe(world, readText, ["#count"]) === "0";
}

async function preservedHeading(page, world) {
  return await observe(world, readText, ["h1"]) === "Counter" &&
    await page.locator("h1").and(page.getByRole("heading", {
      level: 1, name: "Counter", exact: true,
    })).count() === 1;
}

async function interaction(page, world) {
  if (!await initialState(page, world)) return false;
  for (const [id, value] of [
    ["add", "1"], ["add", "2"], ["subtract", "1"], ["reset", "0"],
    ["subtract", "-1"], ["subtract", "-2"], ["add", "-1"], ["reset", "0"],
  ]) {
    await page.locator(`button#${id}`).and(page.getByRole("button", {
      name: BUTTONS[id], exact: true,
    })).click();
    let seen = false;
    for (let attempt = 0; attempt < 8; attempt++) {
      if (await observe(world, readText, ["#count"]) === value) {
        seen = true;
        break;
      }
      await delay(40);
    }
    if (!seen) return false;
  }
  return true;
}

async function ariaLive(_page, world) {
  const objectId = await observe(world, () => {
    const nodes = document.querySelectorAll("#count");
    return nodes.length === 1 && painted(nodes[0]) ? nodes[0] : null;
  }, [], false);
  if (!objectId) return false;
  const { nodes: [node] } = await world.client.send("Accessibility.getPartialAXTree", {
    objectId, fetchRelatives: false,
  });
  return node?.ignored === false &&
    node.properties?.some(prop => prop.name === "live" && prop.value.value === "polite") === true &&
    !node.properties.some(prop => prop.name === "busy" && prop.value.value === true);
}

function layoutPoints(selectors, { width, height }) {
  const root = document.documentElement;
  if (window.innerWidth !== width || window.innerHeight !== height ||
      window.visualViewport?.scale !== 1 ||
      [root, document.body].some(node => !node || node.scrollWidth > width || node.scrollHeight > height)) {
    return null;
  }
  const rects = [];
  const targets = [];
  for (const [index, selector] of selectors.entries()) {
    const matches = document.querySelectorAll(selector);
    const node = matches[0];
    if (matches.length !== 1 || !painted(node)) return null;
    const rect = node.getBoundingClientRect();
    if (!(rect.left >= 0 && rect.top >= 0 && rect.right <= width && rect.bottom <= height &&
          rect.width > 0 && rect.height > 0)) return null;
    if (rects.some(other => other.left < rect.right && rect.left < other.right &&
                           other.top < rect.bottom && rect.top < other.bottom)) return null;
    rects.push(rect);
    for (const [xRatio, yRatio] of [[.5, .5], [.25, .25], [.75, .25], [.25, .75], [.75, .75]]) {
      const x = Math.floor(rect.left + rect.width * xRatio);
      const y = Math.floor(rect.top + rect.height * yRatio);
      if (index >= 2 && !node.contains(document.elementFromPoint(x, y))) return null;
      targets.push({ selector, x, y });
    }
  }
  return targets;
}

async function layout(_page, world, viewport) {
  const targets = await observe(world, layoutPoints, [LANDMARKS, viewport]);
  if (!Array.isArray(targets) || targets.length === 0) return false;
  for (const { selector, x, y } of targets) {
    // Visual obstruction includes layers that opt out of pointer hit-testing.
    const { backendNodeId } = await world.client.send("DOM.getNodeForLocation", {
      x, y, ignorePointerEventsNone: true,
    });
    const { object } = await world.client.send("DOM.resolveNode", {
      backendNodeId, executionContextId: world.executionContextId,
    });
    const { result } = await world.client.send("Runtime.callFunctionOn", {
      objectId: object.objectId,
      functionDeclaration: `function(selector) {
        return this.ownerDocument.querySelector(selector)?.contains(this) === true;
      }`,
      arguments: [{ value: selector }], returnByValue: true,
    });
    if (result.value !== true) return false;
  }
  return true;
}

function verdict(error = null, checks = Object.fromEntries(
  CHECKS.map(([id]) => [id, error ? "error" : "failed"]),
)) {
  return { passed: error === null && Object.values(checks).every(status => status === "passed"), checks, error };
}

async function grade(payload, launch = openBrowser) {
  let resources;
  try {
    resources = decodeArtifacts(payload);
  } catch {
    return verdict("invalid_input");
  }
  if (!resources.has(ENTRY)) return verdict();
  let browser;
  try {
    browser = await launch();
  } catch {
    return verdict("browser_unavailable");
  }
  try {
    const checks = {};
    try {
      for (const [id, viewport, probe] of CHECKS) {
        checks[id] = await runCheck(browser, resources, viewport, probe) ? "passed" : "failed";
      }
    } finally {
      await browser.close();
    }
    return verdict(null, checks);
  } catch {
    return verdict("browser_error");
  }
}

async function main() {
  let payload;
  try {
    let size = 0;
    const chunks = [];
    for await (const chunk of process.stdin) {
      size += chunk.length;
      if (size > MAX_STDIN) throw new Error("oversize input");
      chunks.push(chunk);
    }
    payload = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    payload = null;
  }
  const result = await grade(payload);
  process.stdout.write(`${JSON.stringify(result)}\n`);
  process.exitCode = result.error === null ? 0 : 2;
}

module.exports = { grade };
if (require.main === module) void main();
