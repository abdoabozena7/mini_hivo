"""Layer 5 autonomous headless Chromium runtime, geometry, and smoke verifier.

Runs a generic, task-agnostic Playwright check inside the hardened local
Chromium container without ever touching benchmark oracles. Only caller-supplied
HTML/CSS/JS bytes and declarative smoke actions cross stdin into the container.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
import json
import math
import os
import posixpath
import re
import subprocess
import uuid
import zlib

from hivo.hybrid.swarm_types import LayerVerdict, UISmokeAction


LAYER_NAME = "layer5_browser"
DEFAULT_BROWSER_IMAGE = (
    "sha256:3498f59223f88719a9e0967e84f801157178371b12ecada084ac8ea6ce7d2036"
)
MAX_SMOKE_ACTIONS = 12

_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_REPOSITORY = re.compile(
    r"(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+|/[a-z0-9]+)*"
)
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_ALLOWED_SUFFIXES = frozenset({".html", ".css", ".js"})
_ALLOWED_ACTIONS = frozenset({"fill", "click", "select", "check", "reload"})

_MAX_FILES = 32
_MAX_PATH_LEN = 192
_MAX_PATH_DEPTH = 6
_MAX_FILE_BYTES = 512 * 1024
_MAX_TOTAL_BYTES = 2 * 1024 * 1024
_MAX_SELECTOR_LEN = 512
_MAX_VALUE_LEN = 4096
_MAX_EXPECTED_GLOBALS = 32
_MAX_GLOBAL_MEMBERS = 128
_MAX_IDENT_LEN = 128
_MAX_TIMEOUT_SEC = 120.0
_MAX_STDOUT_BYTES = 64 * 1024
_MAX_STDERR_SNIPPET = 240

_JS_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_MISSING_GLOBAL_NS_RE = re.compile(
    r"^Missing global namespace 'window\.([A-Za-z_$][A-Za-z0-9_$]*)'"
)
_MISSING_GLOBAL_EXPORT_RE = re.compile(
    r"^Missing export 'window\.([A-Za-z_$][A-Za-z0-9_$]*)\.([A-Za-z_$][A-Za-z0-9_$]*)'"
)

_SCRIPT_SRC_RE = re.compile(
    r"<script\b[^>]*?\bsrc\s*=\s*['\"]([^'\"]+)['\"][^>]*>",
    re.IGNORECASE,
)
_STYLE_HREF_RE = re.compile(
    r"<link\b[^>]*?\bhref\s*=\s*['\"]([^'\"]+\.css(?:\?[^'\"]*)?(?:#[^'\"]*)?)['\"][^>]*>",
    re.IGNORECASE,
)

_LOAD_ERROR_PREFIXES = (
    "missing_asset:",
    "blocked_external_url:",
    "blocked_invalid_url:",
    "invalid_local_path:",
    "document_load_failed:",
    "asset_load_failed:",
    "Failed to load resource:",
)

_HOST_ENV = frozenset({
    "APPDATA",
    "HOME",
    "LOCALAPPDATA",
    "PATH",
    "PATHEXT",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "USERPROFILE",
    "WINDIR",
})
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "FTP_PROXY", "ALL_PROXY")

GENERIC_BROWSER_SCRIPT = r"""
"use strict";
const { chromium } = require("/opt/hivo-browser/node_modules/playwright-core");

const ORIGIN = "https://hivo-local.test";
const ACTION_TIMEOUT_MS = 1200;
const NAV_TIMEOUT_MS = 8000;
const MIME_TYPES = Object.freeze({
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
});

function emit(payload) {
  process.stdout.write(JSON.stringify(payload) + "\n");
}

function uniqueStrings(items) {
  return Array.from(new Set(items.filter((x) => typeof x === "string" && x.length > 0)));
}

function formatPageError(err) {
  if (!err) return "Uncaught pageerror";
  const raw = String(err).trim();
  const firstLine = raw.split("\n")[0].trim();
  let head = firstLine || "Uncaught pageerror";
  if (err.name && !head.startsWith(err.name)) {
    head = `${err.name}: ${head}`;
  }
  const stackStr = typeof err.stack === "string" ? err.stack : raw;
  const frames = [];
  for (const m of stackStr.matchAll(/https:\/\/hivo-local\.test\/([^\s):]+):(\d+)(?::\d+)?/g)) {
    const loc = `${m[1]} line ${m[2]}`;
    if (!frames.includes(loc)) frames.push(loc);
    if (frames.length >= 3) break;
  }
  return frames.length > 0 ? `${head} [at ${frames.join(" <- ")}]` : head;
}

async function readStdinJson() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

function decodeFiles(rawFiles) {
  const fileMap = new Map();
  if (!rawFiles || typeof rawFiles !== "object") return fileMap;
  for (const [relPath, b64] of Object.entries(rawFiles)) {
    if (typeof relPath !== "string" || typeof b64 !== "string") continue;
    const dot = relPath.lastIndexOf(".");
    const ext = dot >= 0 ? relPath.slice(dot).toLowerCase() : "";
    const contentType = MIME_TYPES[ext];
    if (!contentType) continue;
    fileMap.set(relPath, {
      body: Buffer.from(b64, "base64"),
      contentType,
    });
  }
  return fileMap;
}

async function attachSyntheticRoutes(context, fileMap, entry, hasExplicitFavicon, assetErrors) {
  await context.route("**/*", async (route) => {
    const req = route.request();
    let parsed;
    try {
      parsed = new URL(req.url());
    } catch {
      assetErrors.push(`blocked_invalid_url: ${req.url()}`);
      await route.abort();
      return;
    }
    if (parsed.origin !== ORIGIN) {
      assetErrors.push(`blocked_external_url: ${req.url()}`);
      await route.abort();
      return;
    }
    let relPath = "";
    try {
      relPath = decodeURIComponent(parsed.pathname).replace(/^\/+/, "");
    } catch {
      assetErrors.push(`invalid_local_path: ${parsed.pathname}`);
      await route.fulfill({
        status: 400,
        contentType: "text/plain; charset=utf-8",
        body: "Bad Request",
      });
      return;
    }
    if (relPath === "") {
      relPath = entry;
    }
    if (fileMap.has(relPath)) {
      const item = fileMap.get(relPath);
      await route.fulfill({
        status: 200,
        contentType: item.contentType,
        body: item.body,
      });
      return;
    }
    const rType = req.resourceType();
    if (
      relPath === "favicon.ico" &&
      !hasExplicitFavicon &&
      rType !== "script" &&
      rType !== "stylesheet" &&
      rType !== "document"
    ) {
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    assetErrors.push(`missing_asset: ${relPath} (${rType})`);
    await route.fulfill({
      status: 404,
      contentType: "text/plain; charset=utf-8",
      body: "Not Found",
    });
  });
}

function attachPageObservers(page, runtimeErrors, assetErrors) {
  page.on("dialog", (dialog) => {
    const dtype = dialog.type();
    const dmsg = String(dialog.message() || "").slice(0, 120);
    runtimeErrors.push(
      `Blocking modal dialog '${dtype}("${dmsg}")' triggered in app.js; render validation/status messages inline in DOM and run clear/reset/delete actions directly without window.alert/confirm/prompt.`
    );
    dialog.dismiss().catch(() => {});
  });
  page.on("pageerror", (err) => {
    runtimeErrors.push(formatPageError(err));
  });
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    const text = msg.text().trim();
    if (
      assetErrors.length > 0 &&
      (text.startsWith("Failed to load resource: the server responded with a status of 404") ||
        text.startsWith("Failed to load resource: net::ERR_"))
    ) {
      return;
    }
    runtimeErrors.push(`console.error: ${text}`);
  });
}

async function settleFrame(page) {
  await page
    .evaluate(
      () =>
        new Promise((resolve) => {
          requestAnimationFrame(() => setTimeout(resolve, 20));
        })
    )
    .catch(() => {});
}

async function inspectExpectedGlobals(page, expectedGlobals) {
  if (!expectedGlobals || typeof expectedGlobals !== "object" || Array.isArray(expectedGlobals)) {
    return [];
  }
  return await page.evaluate((spec) => {
    const errs = [];
    for (const [ns, members] of Object.entries(spec)) {
      const nsVal = window[ns];
      if (typeof nsVal === "undefined" || nsVal === null) {
        errs.push(
          `Missing global namespace 'window.${ns}' at runtime (check <script> tag in HTML and globalThis.${ns} assignment).`
        );
        continue;
      }
      const canInspect = typeof nsVal === "object" || typeof nsVal === "function";
      if (!Array.isArray(members)) continue;
      for (const m of members) {
        if (!canInspect || !(m in nsVal) || typeof nsVal[m] === "undefined") {
          errs.push(
            `Missing export 'window.${ns}.${m}' at runtime (typeof window.${ns}.${m} is undefined).`
          );
        }
      }
    }
    return errs;
  }, expectedGlobals);
}

async function captureMainAndStorageState(page) {
  return await page
    .evaluate(() => {
      const mainEl = document.querySelector("main") || document.body;
      const rawText = mainEl ? String(mainEl.innerText || mainEl.textContent || "") : "";
      const mainText = rawText.replace(/\s+/g, " ").trim();
      const itemCount = mainEl
        ? mainEl.querySelectorAll("li, tr, article, [data-id], .card, .task, .item").length
        : 0;
      let storageKeys = [];
      let storageEntries = [];
      try {
        storageKeys = Object.keys(window.localStorage);
        storageEntries = Object.entries(window.localStorage).filter(([k, v]) => {
          if (!v) return false;
          const trimmed = String(v).trim();
          return Boolean(k) && trimmed !== "" && trimmed !== "[]" && trimmed !== "{}";
        });
      } catch (_) {}
      return { mainText, itemCount, storageKeys, storageEntries };
    })
    .catch(() => null);
}

async function inspectViewportGeometry(page, label, viewportWidth) {
  return await page.evaluate(
    ({ viewLabel, vw }) => {
      const issues = [];
      const docEl = document.documentElement;
      if (!docEl || !document.body) {
        issues.push(`${viewLabel}: missing documentElement or body`);
        return issues;
      }
      const scrollWidth = docEl.scrollWidth;
      if (scrollWidth > vw + 2) {
        issues.push(
          `${viewLabel}: horizontal overflow (scrollWidth=${scrollWidth} > ${vw + 2})`
        );
      }

      function describeControl(el) {
        const tag = el.tagName.toLowerCase();
        const id = el.id ? `#${el.id}` : "";
        const cls =
          !id && typeof el.className === "string" && el.className.trim()
            ? "." + el.className.trim().split(/\s+/).slice(0, 2).join(".")
            : "";
        return `<${tag}${id}${cls}>`;
      }

      function isVisibleControl(el) {
        if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "hidden") {
          return false;
        }
        if (el.hidden || el.closest("[hidden], [inert]")) return false;
        const dlg = el.closest("dialog");
        if (dlg && !dlg.open) return false;
        if (typeof el.checkVisibility === "function") {
          if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
            return false;
          }
        } else {
          let cur = el;
          while (cur && cur.nodeType === 1) {
            const st = window.getComputedStyle(cur);
            if (
              st.display === "none" ||
              st.visibility === "hidden" ||
              st.visibility === "collapse" ||
              Number(st.opacity) === 0
            ) {
              return false;
            }
            cur = cur.parentElement;
          }
        }
        return true;
      }

      const controls = Array.from(
        document.querySelectorAll("button, input:not([type=hidden]), select, textarea")
      );
      const visible = [];

      for (const el of controls) {
        if (!isVisibleControl(el)) continue;
        const rect = el.getBoundingClientRect();
        const desc = describeControl(el);
        const inMain = typeof el.closest === "function" && Boolean(el.closest("main"));
        if (
          inMain &&
          rect.width > 0 &&
          rect.height > 0 &&
          (rect.height < 16 || rect.width < 16)
        ) {
          issues.push(
            `[${viewLabel}] Interactive control ${desc} in styles.css has collapsed size (${Math.round(rect.width)}x${Math.round(rect.height)}px < 16x16px); add padding and border in styles.css.`
          );
        } else if (rect.width < 4 || rect.height < 4) {
          issues.push(
            `${viewLabel}: control ${desc} too small (width=${rect.width.toFixed(1)}, height=${rect.height.toFixed(1)}; min 4x4)`
          );
        }
        if (rect.left < -1) {
          issues.push(
            `${viewLabel}: control ${desc} clipped left (left=${rect.left.toFixed(1)} < -1)`
          );
        }
        if (rect.right > vw + 2) {
          issues.push(
            `${viewLabel}: control ${desc} overflows right (right=${rect.right.toFixed(1)} > ${vw + 2})`
          );
        }
        visible.push({ el, rect, desc });
        if (issues.length >= 16) return issues;
      }

      for (let i = 0; i < visible.length; i++) {
        for (let j = i + 1; j < visible.length; j++) {
          const a = visible[i];
          const b = visible[j];
          if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
          const overlapX =
            Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left);
          const overlapY =
            Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top);
          if (overlapX > 2 && overlapY > 2) {
            issues.push(
              `${viewLabel}: controls overlap (${a.desc} and ${b.desc} overlap by ${overlapX.toFixed(1)}px x ${overlapY.toFixed(1)}px)`
            );
            if (issues.length >= 16) return issues;
          }
        }
      }
      return issues;
    },
    { viewLabel: label, vw: viewportWidth }
  );
}

async function runPreReloadProbes(page, initialMainState, runtimeErrors, interactionIssues) {
  if (!initialMainState) return;
  const beforeProbeState = await captureMainAndStorageState(page);
  if (!beforeProbeState || beforeProbeState.mainText === initialMainState.mainText) {
    return;
  }

  const filterSelects = await page
    .evaluate(() => {
      function isVisible(el) {
        if (!el || el.hidden || el.disabled) return false;
        if (typeof el.closest === "function") {
          if (el.closest("[hidden], [inert], fieldset[disabled]")) return false;
          const dlg = el.closest("dialog");
          if (dlg && !dlg.open) return false;
        }
        if (typeof el.checkVisibility === "function") {
          if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
            return false;
          }
        } else if (typeof window.getComputedStyle === "function") {
          let cur = el;
          while (cur && cur.nodeType === 1) {
            const st = window.getComputedStyle(cur);
            if (
              st.display === "none" ||
              st.visibility === "hidden" ||
              st.visibility === "collapse" ||
              Number(st.opacity) === 0
            ) {
              return false;
            }
            cur = cur.parentElement;
          }
        }
        if (typeof el.getBoundingClientRect === "function") {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return false;
        }
        return true;
      }

      const explicitMain = document.querySelector("main");
      const mainEl = explicitMain || document.body;
      if (!mainEl || typeof mainEl.querySelectorAll !== "function") return [];
      const selects = Array.from(mainEl.querySelectorAll("select"));
      const matches = [];
      for (let idx = 0; idx < selects.length; idx++) {
        const el = selects[idx];
        if (!el || String(el.tagName || "").toUpperCase() !== "SELECT") continue;
        if (!isVisible(el)) continue;
        const rawOpts = Array.from(
          el.options ||
            (typeof el.querySelectorAll === "function" ? el.querySelectorAll("option") : [])
        );
        const enabledOpts = rawOpts.filter((o) => o && !o.disabled && typeof o.value === "string");
        const hasAll = enabledOpts.some((o) => o.value === "all");
        if (!hasAll) continue;
        const nonEmptyNonAll = enabledOpts.filter((o) => o.value !== "all" && o.value !== "");
        const nonAllOpts =
          nonEmptyNonAll.length > 0
            ? nonEmptyNonAll
            : enabledOpts.filter((o) => o.value !== "all");
        if (nonAllOpts.length === 0) continue;
        const rawId = typeof el.id === "string" ? el.id.trim() : "";
        let selector = "";
        if (rawId) {
          selector = /^[A-Za-z_][A-Za-z0-9_-]*$/.test(rawId)
            ? `#${rawId}`
            : `[id="${rawId.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"]`;
        }
        matches.push({
          id: rawId,
          selector,
          baseSelector: explicitMain ? "main select" : "body select",
          index: idx,
          nonAllVal: nonAllOpts[nonAllOpts.length - 1].value,
          nonAllCandidates: nonAllOpts.slice(-2).map((o) => o.value),
          nonAllCount: nonAllOpts.length,
        });
        if (matches.length >= 3) break;
      }
      return matches;
    })
    .catch(() => []);

  async function selectFilterValue(selInfo, val) {
    if (selInfo.selector && typeof page.selectOption === "function") {
      await page.selectOption(selInfo.selector, val, { timeout: ACTION_TIMEOUT_MS });
    } else if (selInfo.selector) {
      await page
        .locator(selInfo.selector)
        .first()
        .selectOption(val, { timeout: ACTION_TIMEOUT_MS });
    } else {
      const baseLoc = page.locator(selInfo.baseSelector);
      const targetLoc =
        typeof baseLoc.nth === "function" ? baseLoc.nth(selInfo.index) : baseLoc.first();
      await targetLoc.selectOption(val, { timeout: ACTION_TIMEOUT_MS });
    }
  }

  for (const selInfo of filterSelects) {
    const beforeFilterSnap = await captureMainAndStorageState(page);
    if (!beforeFilterSnap || beforeFilterSnap.mainText === initialMainState.mainText) {
      break;
    }
    const beforeFilterText = beforeFilterSnap.mainText;
    let sawFilteredChange = false;
    try {
      const cands = Array.isArray(selInfo.nonAllCandidates) && selInfo.nonAllCandidates.length > 0
        ? selInfo.nonAllCandidates
        : [selInfo.nonAllVal];
      for (const candVal of cands) {
        await selectFilterValue(selInfo, candVal);
        await settleFrame(page);
        const midSnap = await captureMainAndStorageState(page);
        if (midSnap && (midSnap.mainText !== beforeFilterText || midSnap.itemCount < beforeFilterSnap.itemCount)) {
          sawFilteredChange = true;
        }
      }
      await selectFilterValue(selInfo, "all");
      await settleFrame(page);
    } catch (_) {
      await settleFrame(page);
      continue;
    }
    if (!sawFilteredChange && selInfo.nonAllCount >= 2 && beforeFilterSnap.itemCount === 1) {
      const selTag = selInfo.id ? `<select#${selInfo.id}>` : "<select>";
      interactionIssues.push(
        `Broken filter rendering in app.js: changing ${selTag} across multiple filter categories/columns did NOT filter visible items in <main> (ensure renderBoard/render iterates over the filtered array returned by filterCards/filterExpenses rather than the unfiltered master array!).`
      );
      break;
    }
    const afterFilterSnap = await captureMainAndStorageState(page);
    if (afterFilterSnap) {
      const afterFilterAllText = afterFilterSnap.mainText;
      if (
        afterFilterAllText !== beforeFilterText &&
        afterFilterAllText === initialMainState.mainText
      ) {
        const selTag = selInfo.id ? `<select#${selInfo.id}>` : "<select>";
        interactionIssues.push(
          `Destructive filter bug in app.js: selecting a filter option on ${selTag} and returning to 'all' permanently erased items from state (keep the full master items/cards array separate from filtered rendering and never overwrite state/localStorage with filter results).`
        );
        break;
      }
    }
  }

  const preDynSnap = await captureMainAndStorageState(page);
  if (!preDynSnap || preDynSnap.mainText === initialMainState.mainText) {
    return;
  }

  const dynBtnInfo = await page
    .evaluate(() => {
      function isVisible(el) {
        if (!el || el.hidden || el.disabled) return false;
        if (typeof el.closest === "function") {
          if (el.closest("[hidden], [inert], fieldset[disabled]")) return false;
          const dlg = el.closest("dialog");
          if (dlg && !dlg.open) return false;
        }
        if (typeof el.checkVisibility === "function") {
          if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
            return false;
          }
        } else if (typeof window.getComputedStyle === "function") {
          let cur = el;
          while (cur && cur.nodeType === 1) {
            const st = window.getComputedStyle(cur);
            if (
              st.display === "none" ||
              st.visibility === "hidden" ||
              st.visibility === "collapse" ||
              Number(st.opacity) === 0
            ) {
              return false;
            }
            cur = cur.parentElement;
          }
        }
        if (typeof el.getBoundingClientRect === "function") {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return false;
        }
        return true;
      }

      const explicitMain = document.querySelector("main");
      const mainEl = explicitMain || document.body;
      if (!mainEl || typeof mainEl.querySelectorAll !== "function") return null;
      const buttons = Array.from(mainEl.querySelectorAll("button"));
      const eligible = [];
      for (let idx = 0; idx < buttons.length; idx++) {
        const btn = buttons[idx];
        if (!btn || String(btn.tagName || "").toUpperCase() !== "BUTTON") continue;
        const attrId = typeof btn.getAttribute === "function" ? btn.getAttribute("id") : btn.id;
        if (
          (typeof btn.id === "string" && btn.id.trim() !== "") ||
          (typeof attrId === "string" && attrId.trim() !== "")
        ) {
          continue;
        }
        if (!isVisible(btn)) continue;
        const txt = String(btn.textContent || "").trim();
        const aria =
          typeof btn.getAttribute === "function"
            ? String(btn.getAttribute("aria-label") || "").trim()
            : "";
        if (
          /delete|remove|clear|reset/i.test(txt) ||
          (aria && /delete|remove|clear|reset/i.test(aria))
        ) {
          continue;
        }
        const insideForm = typeof btn.closest === "function" && Boolean(btn.closest("form"));
        eligible.push({
          baseSelector: explicitMain ? "main button" : "body button",
          index: idx,
          insideForm,
        });
      }
      if (eligible.length === 0) return null;
      return eligible.find((c) => !c.insideForm) || eligible[0];
    })
    .catch(() => null);

  if (dynBtnInfo) {
    try {
      const baseLoc = page.locator(dynBtnInfo.baseSelector);
      const dynBtn =
        typeof baseLoc.nth === "function" ? baseLoc.nth(dynBtnInfo.index) : baseLoc.first();
      await dynBtn.click({ timeout: ACTION_TIMEOUT_MS });
    } catch (_) {}
    await settleFrame(page);
    const postDynSnap = await captureMainAndStorageState(page);
    if (
      postDynSnap &&
      postDynSnap.mainText === preDynSnap.mainText &&
      postDynSnap.itemCount === preDynSnap.itemCount
    ) {
      interactionIssues.push(
        "Card/item action button click in app.js produced zero DOM change in <main> (check the return object keys of moveCard—it returns { cards, blocked }, NOT { success, newCards }—and re-render <main> after updating state)."
      );
    }
    const postDynDisabled = await page
      .evaluate(() => {
        const mainEl = document.querySelector("main") || document.body;
        if (!mainEl || typeof mainEl.querySelectorAll !== "function") return null;
        for (const btn of Array.from(mainEl.querySelectorAll("button"))) {
          if (!btn.id && btn.disabled) {
            return String(btn.className || btn.textContent || "button").trim().slice(0, 40);
          }
        }
        return null;
      })
      .catch(() => null);
    if (postDynDisabled) {
      interactionIssues.push(
        `Disabled card/item action button (${postDynDisabled}) in app.js: do NOT set 'disabled' on dynamically rendered card/row action buttons (.move-doing, .move-done, Delete); keep action buttons enabled so repeated transitions/WIP checks work.`
      );
    }
  }
}

async function runSmokeActions(page, actions, runtimeErrors, interactionIssues, skippedActions, usesLocalStorage = false, expectedGlobals = null, emptyLiveIds = []) {
  const bounded = Array.isArray(actions) ? actions.slice(0, 12) : [];
  if (bounded.length === 0) return;
  const initialMainState = await captureMainAndStorageState(page);
  if (typeof page.evaluate === "function") {
    await page
      .evaluate((globalsSpec) => {
        window.__hivoCallTrace = [];
        if (!globalsSpec || typeof globalsSpec !== "object") return;
        for (const [ns, members] of Object.entries(globalsSpec)) {
          const nsObj = window[ns];
          if (!nsObj || typeof nsObj !== "object" || !Array.isArray(members)) continue;
          for (const fnName of members) {
            if (typeof nsObj[fnName] !== "function") continue;
            const orig = nsObj[fnName];
            try {
              nsObj[fnName] = function (...args) {
                const fmt = (v) => {
                  if (Array.isArray(v)) return `arr(${v.length})`;
                  if (v && typeof v === "object") return `{${Object.keys(v).slice(0, 4).join(",")}}`;
                  return JSON.stringify(v);
                };
                const argStr = args.slice(0, 5).map(fmt).join(",");
                try {
                  const res = orig.apply(this, args);
                  if (window.__hivoCallTrace.length < 8) {
                    window.__hivoCallTrace.push(`${ns}.${fnName}(${argStr})=>${fmt(res)}`);
                  }
                  return res;
                } catch (err) {
                  if (window.__hivoCallTrace.length < 8) {
                    window.__hivoCallTrace.push(
                      `${ns}.${fnName}(${argStr})=>ERR:${err && err.message ? err.message : String(err)}`
                    );
                  }
                  throw err;
                }
              };
            } catch (_) {}
          }
        }
      }, expectedGlobals || null)
      .catch(() => {});
  }
  let ranPreReloadProbes = false;
  let executedFillCount = 0;
  let executedClickCount = 0;
  let postCreateSnap = null;
  const filledTitleSamples = [];
  const clickedSelectors = [];
  const recentConsoleNotes = [];
  if (typeof page.on === "function") {
    page.on("console", (msg) => {
      try {
        const t = String(msg.type ? msg.type() : "");
        if (t === "warn" || t === "warning" || t === "log" || t === "info") {
          const txt = String(msg.text ? msg.text() : "").trim();
          if (txt && recentConsoleNotes.length < 6) {
            recentConsoleNotes.push(`${t}: ${txt.slice(0, 120)}`);
          }
        }
      } catch (_) {}
    });
  }

  for (let i = 0; i < bounded.length; i++) {
    const step = bounded[i] || {};
    const action = String(step.action || "");
    const selector = String(step.selector || "");
    const value = String(step.value ?? "");
    if (action === "reload" && !ranPreReloadProbes) {
      ranPreReloadProbes = true;
      if (executedFillCount > 0 && executedClickCount > 0 && initialMainState) {
        const currentSnap = await captureMainAndStorageState(page);
        const checkSnap = postCreateSnap || currentSnap;
        if (
          checkSnap &&
          checkSnap.mainText === initialMainState.mainText &&
          checkSnap.itemCount === initialMainState.itemCount
        ) {
          const xray = await page
            .evaluate(() => {
              const calls = Array.isArray(window.__hivoCallTrace) ? window.__hivoCallTrace : [];
              const mainEl = document.querySelector("main") || document.body;
              const vals = [];
              if (mainEl && typeof mainEl.querySelectorAll === "function") {
                for (const el of Array.from(mainEl.querySelectorAll("input, select"))) {
                  if (el.id) vals.push(`#${el.id}=${JSON.stringify(el.value)}`);
                }
              }
              return { calls, vals };
            })
            .catch(() => ({ calls: [], vals: [] }));
          const diagDetail =
            ` [clicked=${clickedSelectors.join(",") || "none"}` +
            `; modelCalls=${xray.calls.length ? xray.calls.join(" ; ") : "NONE (click handler did not call upstream model functions!)"}` +
            (xray.vals.length ? `; controlValues=${xray.vals.join(",")}` : "") +
            (recentConsoleNotes.length ? `; console=${recentConsoleNotes.join(" | ")}` : "") +
            (skippedActions.length ? `; skipped=${skippedActions.join(" | ")}` : "") +
            "]";
          interactionIssues.push(
            `Interactive UI smoke failure in app.js: filling inputs and clicking the action button produced zero visible DOM update in <main>${diagDetail} (ensure initialization runs immediately if document.readyState !== 'loading', pass valid positional arguments matching upstream signature, attach 'click' directly to #<button-id> with event.preventDefault(), and render items into <main> immediately).`
          );
        } else if (
          checkSnap &&
          filledTitleSamples.length > 0 &&
          !checkSnap.mainText.includes(filledTitleSamples[0]) &&
          (!currentSnap || !currentSnap.mainText.includes(filledTitleSamples[0]))
        ) {
          const renderedPreview = String(checkSnap.mainText || "").slice(0, 180);
          interactionIssues.push(
            `Interactive UI smoke failure in app.js: filled '${filledTitleSamples[0]}' and clicked action button, yet '${filledTitleSamples[0]}' did not appear in <main> [renderedMain="${renderedPreview}"] (check item property names like item.title vs item.description, check return value of addCard/addExpense—it returns the updated array directly, so assign 'items = add(...)', NEVER '[...items, add(...)]'—and render into existing container #ids in HTML).`
          );
        }
        if (
          checkSnap &&
          initialMainState &&
          !/\b(?:undefined|NaN)\b|\[object Object\]/.test(initialMainState.mainText) &&
          (/\b(?:undefined|NaN)\b|\[object Object\]/.test(checkSnap.mainText) ||
            (currentSnap && /\b(?:undefined|NaN)\b|\[object Object\]/.test(currentSnap.mainText)))
        ) {
          const badPreview = String((currentSnap && /\b(?:undefined|NaN)\b|\[object Object\]/.test(currentSnap.mainText) ? currentSnap.mainText : checkSnap.mainText) || "").slice(0, 180);
          interactionIssues.push(
            `Rendered 'undefined'/'NaN'/'[object Object]' text inside <main> after UI interaction in app.js [renderedMain="${badPreview}"] (inspect the exact property rendered as undefined/NaN—e.g. item.title vs item.name/description, item.cents vs item.amount, plain object vs Map for byCategory—and remember addCard/addExpense returns the full updated array rather than a single item).`
          );
        }
      }
      await runPreReloadProbes(page, initialMainState, runtimeErrors, interactionIssues);
    }
    const beforeErrors = runtimeErrors.length;
    let preReloadState = null;

    try {
      if (action === "reload") {
        preReloadState = await captureMainAndStorageState(page);
        await page.reload({ waitUntil: "load", timeout: NAV_TIMEOUT_MS });
      } else {
        if (!selector.trim()) {
          skippedActions.push(`action[${i}] (${action}): empty selector`);
          continue;
        }
        const loc = page.locator(selector).first();
        if (action === "fill") {
          const isSelectTag = await page
            .evaluate((sel) => {
              const el = document.querySelector(sel);
              return Boolean(el && String(el.tagName || "").toUpperCase() === "SELECT");
            }, selector)
            .catch(() => false);
          if (isSelectTag) {
            const resolvedFillOpt = await page
              .evaluate(
                ({ sel, wanted }) => {
                  const el = document.querySelector(sel);
                  if (!el || !el.options) return wanted;
                  const opts = Array.from(el.options);
                  const exact = opts.find((o) => o.value === wanted);
                  if (exact) return exact.value;
                  const lower = String(wanted || "").trim().toLowerCase();
                  const ci = opts.find(
                    (o) =>
                      String(o.value || "").toLowerCase() === lower ||
                      String(o.textContent || "").trim().toLowerCase() === lower
                  );
                  if (ci) return ci.value;
                  const firstNonEmpty = opts.find((o) => String(o.value || "").trim() !== "");
                  return firstNonEmpty ? firstNonEmpty.value : opts.length > 0 ? opts[0].value : wanted;
                },
                { sel: selector, wanted: value }
              )
              .catch(() => value);
            await loc.selectOption(resolvedFillOpt, { timeout: ACTION_TIMEOUT_MS });
          } else {
            await loc.fill(value, { timeout: ACTION_TIMEOUT_MS });
            executedFillCount += 1;
            const trimmedVal = value.trim();
            if (trimmedVal && !/^[0-9.+-]+$/.test(trimmedVal) && !/search|filter|query/i.test(selector)) {
              filledTitleSamples.push(trimmedVal);
            }
          }
        } else if (action === "click") {
          if (executedFillCount > 0 && !/delete|remove|clear|reset/i.test(selector)) {
            // Auto-fill any empty required sibling <input> or placeholder <select> in <main> before click!
            const unfilledControls = await page
              .evaluate(() => {
                const mainEl = document.querySelector("main") || document.body;
                if (!mainEl || typeof mainEl.querySelectorAll !== "function") return { inputs: [], selects: [] };
                const inputs = [];
                for (const inp of Array.from(mainEl.querySelectorAll("input"))) {
                  const t = String(inp.type || "text").toLowerCase();
                  if (t === "hidden" || t === "checkbox" || t === "radio" || t === "submit" || t === "button") continue;
                  const id = String(inp.id || "").trim();
                  const hint = `${id} ${inp.name || ""} ${inp.placeholder || ""}`;
                  if (/search|filter|query/i.test(hint)) continue;
                  if (String(inp.value || "").trim() === "" && id) {
                    const isNum = t === "number" || /amount|price|cost|cents|qty|count|limit/i.test(hint);
                    inputs.push({ selector: `#${id}`, fallback: isNum ? "25.00" : "Sample Item" });
                  }
                }
                const selects = [];
                for (const sel of Array.from(mainEl.querySelectorAll("select"))) {
                  const id = String(sel.id || "").trim();
                  const hint = `${id} ${sel.name || ""}`;
                  if (!id || /search|filter|query/i.test(hint)) continue;
                  if (String(sel.value || "").trim() === "" && sel.options && sel.options.length > 0) {
                    const nonEmpty = Array.from(sel.options).find((o) => String(o.value || "").trim() !== "");
                    if (nonEmpty) selects.push({ selector: `#${id}`, value: nonEmpty.value });
                  }
                }
                return { inputs, selects };
              })
              .catch(() => ({ inputs: [], selects: [] }));
            for (const item of unfilledControls.inputs || []) {
              try {
                await page.locator(item.selector).first().fill(item.fallback, { timeout: ACTION_TIMEOUT_MS });
              } catch (_) {}
            }
            for (const sItem of unfilledControls.selects || []) {
              try {
                await page.locator(sItem.selector).first().selectOption(sItem.value, { timeout: ACTION_TIMEOUT_MS });
              } catch (_) {}
            }
          }
          await loc.click({ timeout: ACTION_TIMEOUT_MS });
          const clickedTag = await page
            .evaluate((sel) => {
              const el = document.querySelector(sel);
              return el ? String(el.tagName || "").toUpperCase() : "";
            }, selector)
            .catch(() => "");
          const isCreateClick =
            !/delete|remove|clear|reset|filter|search/i.test(selector) &&
            clickedTag !== "SELECT";
          if (isCreateClick) {
            executedClickCount += 1;
            clickedSelectors.push(selector);
          }
          await settleFrame(page);
          if (executedFillCount > 0 && isCreateClick && initialMainState) {
            const afterClickSnap = await captureMainAndStorageState(page);
            if (
              afterClickSnap &&
              (afterClickSnap.mainText !== initialMainState.mainText ||
                afterClickSnap.itemCount > initialMainState.itemCount)
            ) {
              const prevHadSample =
                postCreateSnap &&
                filledTitleSamples.length > 0 &&
                postCreateSnap.mainText.includes(filledTitleSamples[0]);
              const nextHasSample =
                filledTitleSamples.length === 0 ||
                afterClickSnap.mainText.includes(filledTitleSamples[0]);
              if (!prevHadSample || nextHasSample) {
                postCreateSnap = afterClickSnap;
              }
              if (Array.isArray(emptyLiveIds) && emptyLiveIds.length > 0) {
                const postClickAlert = await page
                  .evaluate((ids) => {
                    const bad = [];
                    for (const id of ids) {
                      const el = document.getElementById(id);
                      if (!el) continue;
                      const txt = String(el.textContent || "").trim();
                      if (txt.length > 0) bad.push({ id, txt: txt.slice(0, 80) });
                    }
                    return bad;
                  }, emptyLiveIds)
                  .catch(() => []);
                for (const item of postClickAlert) {
                  interactionIssues.push(
                    `Spurious confirmation message in app.js: live alert region '#${item.id}' contained '${item.txt}' after adding a normal valid item; keep '#${item.id}' strictly empty ('') on valid non-breach actions and ONLY populate '#${item.id}' when a WIP limit or budget cap is breached!`
                  );
                }
              }
              const disabledDynamicBtn = await page
                .evaluate(() => {
                  const mainEl = document.querySelector("main") || document.body;
                  if (!mainEl || typeof mainEl.querySelectorAll !== "function") return null;
                  for (const btn of Array.from(mainEl.querySelectorAll("button"))) {
                    if (!btn.id && btn.disabled) {
                      return String(btn.className || btn.textContent || "button").trim().slice(0, 40);
                    }
                  }
                  return null;
                })
                .catch(() => null);
              if (disabledDynamicBtn) {
                interactionIssues.push(
                  `Disabled card/item action button (${disabledDynamicBtn}) in app.js: do NOT set 'disabled' on dynamically rendered card/row action buttons (.move-doing, .move-done, Delete); keep action buttons enabled and handle transitions via state logic.`
                );
              }
            }
          }
        } else if (action === "select") {
          const resolvedOpt = await page
            .evaluate(
              ({ sel, wanted }) => {
                const el = document.querySelector(sel);
                if (!el || !el.options) return wanted;
                const opts = Array.from(el.options);
                const exact = opts.find((o) => o.value === wanted);
                if (exact) return exact.value;
                const lower = String(wanted || "").trim().toLowerCase();
                const ci = opts.find(
                  (o) =>
                    String(o.value || "").toLowerCase() === lower ||
                    String(o.textContent || "").trim().toLowerCase() === lower
                );
                if (ci) return ci.value;
                if (lower === "all") {
                  const allOpt = opts.find(
                    (o) =>
                      String(o.value || "").trim() === "" ||
                      /^all\b/i.test(String(o.textContent || "").trim())
                  );
                  if (allOpt) return allOpt.value;
                }
                const firstNonEmpty = opts.find((o) => String(o.value || "").trim() !== "");
                return firstNonEmpty ? firstNonEmpty.value : opts.length > 0 ? opts[0].value : wanted;
              },
              { sel: selector, wanted: value }
            )
            .catch(() => value);
          await loc.selectOption(resolvedOpt, { timeout: ACTION_TIMEOUT_MS });
        } else if (action === "check") {
          const normalized = value.trim().toLowerCase();
          if (normalized === "false" || normalized === "0" || normalized === "uncheck") {
            await loc.uncheck({ timeout: ACTION_TIMEOUT_MS });
          } else {
            await loc.check({ timeout: ACTION_TIMEOUT_MS });
          }
        } else {
          skippedActions.push(`action[${i}]: unsupported action '${action}'`);
          continue;
        }
      }
      await settleFrame(page);
    } catch (err) {
      await settleFrame(page);
      const msg = err && err.message ? String(err.message).split("\n")[0] : String(err);
      if (action === "reload") {
        interactionIssues.push(`action[${i}] (reload) failed: ${msg}`);
      } else if (runtimeErrors.length > beforeErrors) {
        interactionIssues.push(
          `action[${i}] (${action} '${selector}') failed with runtime error: ${runtimeErrors[beforeErrors]}`
        );
      } else {
        skippedActions.push(`action[${i}] (${action} '${selector}'): ${msg}`);
      }
      continue;
    }

    if (runtimeErrors.length > beforeErrors) {
      interactionIssues.push(
        `action[${i}] (${action}${selector ? " '" + selector + "'" : ""}) triggered runtime error: ${runtimeErrors[beforeErrors]}`
      );
    }

    if (action === "reload" && initialMainState && preReloadState) {
      const postReloadState = await captureMainAndStorageState(page);
      const mainChanged = preReloadState.mainText !== initialMainState.mainText;
      if (usesLocalStorage && mainChanged && preReloadState.storageEntries.length === 0) {
        interactionIssues.push(
          "State persistence failure across page reload: UI updated <main> before reload, yet nothing was written to localStorage synchronously (call localStorage.setItem immediately on every state change rather than relying on beforeunload)."
        );
      } else if (postReloadState && preReloadState.storageEntries.length > 0) {
        const mainReverted =
          mainChanged &&
          postReloadState.mainText === initialMainState.mainText &&
          postReloadState.mainText !== preReloadState.mainText;
        const itemsReverted =
          !mainChanged &&
          preReloadState.itemCount > initialMainState.itemCount &&
          postReloadState.itemCount === initialMainState.itemCount;
        if (mainReverted || itemsReverted) {
          const keys = preReloadState.storageEntries.map(([k]) => k).join(", ");
          interactionIssues.push(
            `State persistence failure across page reload: data was saved to localStorage (${keys}), but after reload <main> reverted to its empty initial state instead of rendering saved state on startup.`
          );
        }
      }
    }
  }

  if (!ranPreReloadProbes) {
    ranPreReloadProbes = true;
    if (executedFillCount > 0 && executedClickCount > 0 && initialMainState) {
      const currentSnap = await captureMainAndStorageState(page);
      const checkSnap = postCreateSnap || currentSnap;
      if (
        checkSnap &&
        checkSnap.mainText === initialMainState.mainText &&
        checkSnap.itemCount === initialMainState.itemCount
      ) {
        const xray = await page
          .evaluate(() => {
            const calls = Array.isArray(window.__hivoCallTrace) ? window.__hivoCallTrace : [];
            const mainEl = document.querySelector("main") || document.body;
            const vals = [];
            if (mainEl && typeof mainEl.querySelectorAll === "function") {
              for (const el of Array.from(mainEl.querySelectorAll("input, select"))) {
                if (el.id) vals.push(`#${el.id}=${JSON.stringify(el.value)}`);
              }
            }
            return { calls, vals };
          })
          .catch(() => ({ calls: [], vals: [] }));
        const diagDetail =
          ` [clicked=${clickedSelectors.join(",") || "none"}` +
          `; modelCalls=${xray.calls.length ? xray.calls.join(" ; ") : "NONE (click handler did not call upstream model functions!)"}` +
          (xray.vals.length ? `; controlValues=${xray.vals.join(",")}` : "") +
          (recentConsoleNotes.length ? `; console=${recentConsoleNotes.join(" | ")}` : "") +
          (skippedActions.length ? `; skipped=${skippedActions.join(" | ")}` : "") +
          "]";
        interactionIssues.push(
          `Interactive UI smoke failure in app.js: filling inputs and clicking the action button produced zero visible DOM update in <main>${diagDetail} (ensure top-level initialization runs immediately if document.readyState !== 'loading', pass exact positional arguments matching upstream signature, call event.preventDefault() on form buttons, and render added items into <main> immediately).`
        );
      } else if (
        checkSnap &&
        filledTitleSamples.length > 0 &&
        !checkSnap.mainText.includes(filledTitleSamples[0]) &&
        (!currentSnap || !currentSnap.mainText.includes(filledTitleSamples[0]))
      ) {
        const renderedPreview = String(checkSnap.mainText || "").slice(0, 180);
        interactionIssues.push(
          `Interactive UI smoke failure in app.js: filled '${filledTitleSamples[0]}' and clicked action button, yet '${filledTitleSamples[0]}' did not appear in <main> [renderedMain="${renderedPreview}"] (check item property names like item.title vs item.description, ensure initialization runs on startup, and render items into existing container #ids in HTML).`
        );
      }
      if (
        checkSnap &&
        initialMainState &&
        !/\b(?:undefined|NaN)\b|\[object Object\]/.test(initialMainState.mainText) &&
        (/\b(?:undefined|NaN)\b|\[object Object\]/.test(checkSnap.mainText) ||
          (currentSnap && /\b(?:undefined|NaN)\b|\[object Object\]/.test(currentSnap.mainText)))
      ) {
        const badPreview = String((currentSnap && /\b(?:undefined|NaN)\b|\[object Object\]/.test(currentSnap.mainText) ? currentSnap.mainText : checkSnap.mainText) || "").slice(0, 180);
        interactionIssues.push(
          `Rendered 'undefined'/'NaN'/'[object Object]' text inside <main> after UI interaction in app.js [renderedMain="${badPreview}"] (inspect the exact property rendered as undefined/NaN—e.g. item.title vs item.name/description, item.cents vs item.amount, plain object vs Map for byCategory—and remember addCard/addExpense returns the full updated array rather than a single item).`
        );
      }
    }
    await runPreReloadProbes(page, initialMainState, runtimeErrors, interactionIssues);
    if (usesLocalStorage && executedFillCount > 0 && executedClickCount > 0 && initialMainState) {
      const autoPreReload = await captureMainAndStorageState(page);
      if (autoPreReload && autoPreReload.mainText !== initialMainState.mainText) {
        if (autoPreReload.storageEntries.length === 0) {
          interactionIssues.push(
            "State persistence failure across page reload: UI updated <main> before reload, yet nothing was written to localStorage synchronously (call localStorage.setItem immediately on every state change rather than relying on beforeunload)."
          );
        } else {
          try {
            await page.reload({ waitUntil: "load", timeout: NAV_TIMEOUT_MS });
            await settleFrame(page);
            const autoPostReload = await captureMainAndStorageState(page);
            if (
              autoPostReload &&
              autoPostReload.mainText === initialMainState.mainText &&
              autoPostReload.mainText !== autoPreReload.mainText
            ) {
              const keys = autoPreReload.storageEntries.map(([k]) => k).join(", ");
              interactionIssues.push(
                `State persistence failure across page reload: data was saved to localStorage (${keys}), but after reload <main> reverted to its empty initial state instead of rendering saved state on startup.`
              );
            }
          } catch (_) {}
        }
      }
    }
  }
}

(async () => {
  let payload;
  try {
    payload = await readStdinJson();
  } catch (err) {
    emit({
      passed: false,
      desktop_layout_ok: false,
      mobile_layout_ok: false,
      asset_errors: [],
      runtime_errors: [],
      layout_issues: [],
      interaction_issues: [],
      skipped_actions: [],
      error: `invalid_stdin_json: ${err && err.message ? err.message : String(err)}`,
    });
    return;
  }

  const entry = typeof payload.entry === "string" ? payload.entry.replace(/^\/+/, "") : "";
  const fileMap = decodeFiles(payload.files);
  if (!entry || !fileMap.has(entry)) {
    emit({
      passed: false,
      desktop_layout_ok: false,
      mobile_layout_ok: false,
      asset_errors: [`document_load_failed: entry '${entry}' missing from payload`],
      runtime_errors: [],
      layout_issues: [],
      interaction_issues: [],
      skipped_actions: [],
      error: null,
    });
    return;
  }

  const entryHtmlText = fileMap.get(entry).body.toString("utf8");
  const hasExplicitFavicon = /favicon/i.test(entryHtmlText);
  const entryUrl = `${ORIGIN}/${entry}`;

  const assetErrors = [];
  const runtimeErrors = [];
  const desktopIssues = [];
  const mobileIssues = [];
  const interactionIssues = [];
  const skippedActions = [];

  let browser;
  try {
    browser = await chromium.launch({
      headless: true,
      args: ["--no-sandbox", "--disable-setuid-sandbox"],
    });

    const desktopCtx = await browser.newContext({
      viewport: { width: 1280, height: 800 },
      ignoreHTTPSErrors: true,
    });
    await desktopCtx.addInitScript(() => {
      window.print = () => {};
    });
    await attachSyntheticRoutes(desktopCtx, fileMap, entry, hasExplicitFavicon, assetErrors);
    const desktopPage = await desktopCtx.newPage();
    attachPageObservers(desktopPage, runtimeErrors, assetErrors);

    let desktopLoaded = false;
    const strippedHtmlText = entryHtmlText.replace(/<!--[\s\S]*?-->/g, "");
    const emptyLiveIds = [];
    for (const m of strippedHtmlText.matchAll(/<([a-z0-9]+)\b([^>]*)>\s*<\/\1>/gi)) {
      const attrs = m[2] || "";
      if (!/\baria-live\s*=\s*["'](?:polite|assertive)["']/i.test(attrs)) continue;
      const idMatch = /\bid\s*=\s*["']([A-Za-z_][\w.:-]*)["']/i.exec(attrs);
      if (idMatch && !emptyLiveIds.includes(idMatch[1])) emptyLiveIds.push(idMatch[1]);
    }
    const emptyListIds = [];
    for (const m of strippedHtmlText.matchAll(/<(ul|ol)\b([^>]*)>\s*<\/\1>/gi)) {
      const attrs = m[2] || "";
      const idMatch = /\bid\s*=\s*["']([A-Za-z_][\w.:-]*)["']/i.exec(attrs);
      if (idMatch && !emptyListIds.includes(idMatch[1])) emptyListIds.push(idMatch[1]);
    }
    try {
      const resp = await desktopPage.goto(entryUrl, {
        waitUntil: "load",
        timeout: NAV_TIMEOUT_MS,
      });
      if (!resp || resp.status() >= 400) {
        assetErrors.push(
          `document_load_failed: ${entry} returned status ${resp ? resp.status() : "none"}`
        );
      } else {
        desktopLoaded = true;
      }
    } catch (err) {
      assetErrors.push(
        `document_load_failed: ${entry} (${err && err.message ? String(err.message).split("\n")[0] : String(err)})`
      );
    }

    if (desktopLoaded) {
      await settleFrame(desktopPage);
      if (payload.expected_globals) {
        const globalErrs = await inspectExpectedGlobals(desktopPage, payload.expected_globals);
        runtimeErrors.push(...globalErrs);
      }
      const staticHtmlText = entryHtmlText;
      const staticIds = Array.from(
        new Set(Array.from(staticHtmlText.matchAll(/\bid\s*=\s*["']([A-Za-z_][\w.:-]*)["']/g), m => m[1]))
      );
      const missingInitialIds = await desktopPage.evaluate((ids) => {
        return ids.filter((id) => !document.getElementById(id));
      }, staticIds);
      for (const mid of missingInitialIds) {
        runtimeErrors.push(
          `Runtime DOM destruction: static element '#${mid}' from ${entry} was removed from the live DOM on load (do NOT overwrite textContent/innerHTML of a container wrapping child #id elements)`
        );
      }
      if (emptyLiveIds.length > 0) {
        const pollutedLive = await desktopPage
          .evaluate((ids) => {
            const bad = [];
            for (const id of ids) {
              const el = document.getElementById(id);
              if (!el) continue;
              const txt = String(el.textContent || "").trim();
              if (txt.length > 0) bad.push({ id, txt: txt.slice(0, 80) });
            }
            return bad;
          }, emptyLiveIds)
          .catch(() => []);
        for (const item of pollutedLive) {
          runtimeErrors.push(
            `Spurious startup alert text in app.js: live region '#${item.id}' was empty in HTML but populated with '${item.txt}' on normal startup; keep '#${item.id}' empty ('') unless an active limit/cap breach occurs, and clear '#${item.id}' back to '' on valid actions.`
          );
        }
      }
      if (emptyListIds.length > 0) {
        const pollutedLists = await desktopPage
          .evaluate((ids) => {
            const bad = [];
            for (const id of ids) {
              const el = document.getElementById(id);
              if (!el) continue;
              const liCount = el.querySelectorAll("li").length;
              if (liCount > 0) {
                bad.push({ id, txt: String(el.textContent || "").trim().slice(0, 60) });
              }
            }
            return bad;
          }, emptyListIds)
          .catch(() => []);
        for (const item of pollutedLists) {
          runtimeErrors.push(
            `Spurious placeholder <li> in app.js: list '#${item.id}' was empty in HTML but populated with <li> ('${item.txt}') on empty startup; keep '#${item.id}' completely empty (0 <li> elements, innerHTML = '') when there are 0 items!`
          );
        }
      }
      const issues = await inspectViewportGeometry(desktopPage, "desktop (1280x800)", 1280);
      desktopIssues.push(...issues);
    }

    const mobileCtx = await browser.newContext({
      viewport: { width: 390, height: 844 },
      ignoreHTTPSErrors: true,
    });
    await mobileCtx.addInitScript(() => {
      window.print = () => {};
    });
    await attachSyntheticRoutes(mobileCtx, fileMap, entry, hasExplicitFavicon, assetErrors);
    const mobilePage = await mobileCtx.newPage();
    attachPageObservers(mobilePage, runtimeErrors, assetErrors);

    try {
      const resp = await mobilePage.goto(entryUrl, {
        waitUntil: "load",
        timeout: NAV_TIMEOUT_MS,
      });
      if (!resp || resp.status() >= 400) {
        assetErrors.push(
          `document_load_failed: ${entry} mobile status ${resp ? resp.status() : "none"}`
        );
      } else {
        await settleFrame(mobilePage);
        const issues = await inspectViewportGeometry(mobilePage, "mobile (390x844)", 390);
        mobileIssues.push(...issues);
      }
    } catch (err) {
      assetErrors.push(
        `document_load_failed: ${entry} mobile (${err && err.message ? String(err.message).split("\n")[0] : String(err)})`
      );
    }
    await mobileCtx.close();

    if (desktopLoaded && Array.isArray(payload.actions) && payload.actions.length > 0) {
      const usesLocalStorage = Array.from(fileMap.entries()).some(
        ([k, v]) => k.toLowerCase().endsWith(".js") && v.body.toString("utf8").includes("localStorage")
      );
      await runSmokeActions(
        desktopPage,
        payload.actions,
        runtimeErrors,
        interactionIssues,
        skippedActions,
        usesLocalStorage,
        payload.expected_globals || null,
        emptyLiveIds
      );
    }

    await desktopCtx.close();
  } catch (err) {
    emit({
      passed: false,
      desktop_layout_ok: false,
      mobile_layout_ok: false,
      asset_errors: uniqueStrings(assetErrors),
      runtime_errors: uniqueStrings(runtimeErrors),
      layout_issues: uniqueStrings([...desktopIssues, ...mobileIssues]),
      interaction_issues: uniqueStrings(interactionIssues),
      skipped_actions: uniqueStrings(skippedActions),
      error: `browser_runtime_failure: ${err && err.message ? String(err.message).split("\n")[0] : String(err)}`,
    });
    return;
  } finally {
    if (browser) {
      await browser.close().catch(() => {});
    }
  }

  const dedupAssets = uniqueStrings(assetErrors);
  const dedupRuntime = uniqueStrings(runtimeErrors);
  const dedupLayout = uniqueStrings([...desktopIssues, ...mobileIssues]);
  const dedupInteraction = uniqueStrings(interactionIssues);
  const desktopOk = desktopIssues.length === 0;
  const mobileOk = mobileIssues.length === 0;
  const passed =
    desktopOk &&
    mobileOk &&
    dedupAssets.length === 0 &&
    dedupRuntime.length === 0 &&
    dedupLayout.length === 0 &&
    dedupInteraction.length === 0;

  emit({
    passed,
    desktop_layout_ok: desktopOk,
    mobile_layout_ok: mobileOk,
    asset_errors: dedupAssets,
    runtime_errors: dedupRuntime,
    layout_issues: dedupLayout,
    interaction_issues: dedupInteraction,
    skipped_actions: uniqueStrings(skippedActions),
    error: null,
  });
})().catch((err) => {
  emit({
    passed: false,
    desktop_layout_ok: false,
    mobile_layout_ok: false,
    asset_errors: [],
    runtime_errors: [],
    layout_issues: [],
    interaction_issues: [],
    skipped_actions: [],
    error: `unhandled_verifier_error: ${err && err.message ? err.message : String(err)}`,
  });
  process.exitCode = 1;
});
""".strip()


@dataclass(frozen=True)
class BrowserCheckResult:
    """Structured result of Layer 5 headless Chromium verification."""

    passed: bool
    desktop_layout_ok: bool
    mobile_layout_ok: bool
    runtime_errors: tuple[str, ...] = ()
    layout_issues: tuple[str, ...] = ()
    interaction_issues: tuple[str, ...] = ()
    suspected_file: str | None = None


def _is_valid_browser_image(image: str) -> bool:
    if type(image) is not str or not image or len(image) > 327 or image.startswith("-"):
        return False
    repository, sep, digest = image.partition("@")
    if not sep:
        return _IMAGE_ID.fullmatch(repository) is not None
    return (
        _REPOSITORY.fullmatch(repository) is not None
        and _IMAGE_ID.fullmatch(digest) is not None
    )


def _validate_relative_path(path: object) -> str | None:
    """Return an error reason if ``path`` is not a safe relative web artifact path."""
    if type(path) is not str or not path or len(path) > _MAX_PATH_LEN:
        return "path must be a non-empty string <= 192 chars"
    if "\\" in path or path.startswith("/") or path.endswith("/"):
        return f"unsafe path syntax: {path!r}"
    parts = path.split("/")
    if len(parts) > _MAX_PATH_DEPTH:
        return f"path exceeds max depth {_MAX_PATH_DEPTH}: {path!r}"
    for part in parts:
        if part in {"", ".", ".."} or part.endswith(".") or not _PATH_SEGMENT.fullmatch(part):
            return f"invalid or traversal path segment in {path!r}"
    _, dot, ext = parts[-1].rpartition(".")
    if not dot or (dot + ext.lower()) not in _ALLOWED_SUFFIXES:
        return f"unsupported file extension in {path!r} (expected .html, .css, or .js)"
    return None


def _resolve_local_ref(entry_html: str, raw_ref: str) -> str | None:
    cleaned = raw_ref.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned or cleaned.startswith(("http://", "https://", "//", "data:", "javascript:")):
        return None
    if cleaned.startswith("/"):
        normalized = posixpath.normpath(cleaned.lstrip("/"))
    else:
        entry_dir = posixpath.dirname(entry_html)
        joined = f"{entry_dir}/{cleaned}" if entry_dir else cleaned
        normalized = posixpath.normpath(joined)
    if normalized in {"", "."} or normalized.startswith("../"):
        return None
    return normalized


def _pick_css_file(files: Mapping[str, bytes], entry_html: str) -> str:
    if "styles.css" in files:
        return "styles.css"
    for path in files:
        if path.endswith("/styles.css"):
            return path
    html_bytes = files.get(entry_html, b"")
    if isinstance(html_bytes, bytes):
        html_text = html_bytes.decode("utf-8", errors="ignore")
        linked = [
            resolved
            for match in _STYLE_HREF_RE.finditer(html_text)
            if (resolved := _resolve_local_ref(entry_html, match.group(1))) in files
        ]
        if linked:
            return linked[-1]
    css_files = [path for path in files if path.lower().endswith(".css")]
    if css_files:
        return css_files[-1]
    return "styles.css"


def _pick_js_file(files: Mapping[str, bytes], entry_html: str) -> str:
    if "app.js" in files:
        return "app.js"
    for path in files:
        if path.endswith("/app.js"):
            return path
    html_bytes = files.get(entry_html, b"")
    if isinstance(html_bytes, bytes):
        html_text = html_bytes.decode("utf-8", errors="ignore")
        scripts = [
            resolved
            for match in _SCRIPT_SRC_RE.finditer(html_text)
            if (resolved := _resolve_local_ref(entry_html, match.group(1))) in files
            and resolved.lower().endswith(".js")
        ]
        if scripts:
            return scripts[-1]
    js_files = [path for path in files if path.lower().endswith(".js")]
    if js_files:
        return js_files[-1]
    return "app.js"


def _pick_file_for_global_contract_error(
    files: Mapping[str, bytes],
    entry_html: str,
    js_runtime_errors: Sequence[str],
) -> str | None:
    if not js_runtime_errors:
        return None
    html_bytes = files.get(entry_html, b"")
    html_text = html_bytes.decode("utf-8", errors="ignore") if isinstance(html_bytes, bytes) else ""
    linked_scripts = {
        resolved
        for match in _SCRIPT_SRC_RE.finditer(html_text)
        if (resolved := _resolve_local_ref(entry_html, match.group(1))) in files
        and resolved.lower().endswith(".js")
    }
    js_texts = {
        path: raw.decode("utf-8", errors="ignore")
        for path, raw in files.items()
        if path.lower().endswith(".js") and isinstance(raw, bytes)
    }

    for msg in js_runtime_errors:
        ns_match = _MISSING_GLOBAL_NS_RE.match(msg)
        if ns_match is not None:
            ns = ns_match.group(1)
            ns_pat = re.compile(rf"\b(?:globalThis|window|self)\s*\.\s*{re.escape(ns)}\b")
            for js_path, js_src in js_texts.items():
                if ns_pat.search(js_src):
                    if entry_html in files and js_path not in linked_scripts:
                        return entry_html
                    return js_path
            continue

        exp_match = _MISSING_GLOBAL_EXPORT_RE.match(msg)
        if exp_match is not None:
            ns, member = exp_match.group(1), exp_match.group(2)
            ns_pat = re.compile(rf"\b(?:globalThis|window|self)\s*\.\s*{re.escape(ns)}\b")
            for js_path, js_src in js_texts.items():
                if ns_pat.search(js_src):
                    return js_path
            member_pat = re.compile(rf"\b{re.escape(member)}\b")
            for js_path, js_src in js_texts.items():
                if not js_path.endswith("app.js") and member_pat.search(js_src):
                    return js_path
    return None


def build_docker_command(browser_image: str) -> tuple[str, ...]:
    """Construct the hardened ``docker run`` command for Layer 5 verification."""
    return (
        "docker",
        "run",
        "--rm",
        "--interactive",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--ipc=private",
        "--no-healthcheck",
        "--cpus=1",
        "--pids-limit=256",
        "--tmpfs=/tmp:rw,noexec,nosuid,size=64m,mode=1777",
        "--shm-size=128m",
        "--memory=768m",
        "--memory-swap=768m",
        "--workdir=/tmp",
        "--env=HOME=/tmp",
        "--env=TMPDIR=/tmp",
        "--env=XDG_CACHE_HOME=/tmp/cache",
        "--env=XDG_CONFIG_HOME=/tmp/config",
        *(f"--env={name}=" for proxy in _PROXY_VARS for name in (proxy, proxy.lower())),
        browser_image,
        "node",
        "-e",
        GENERIC_BROWSER_SCRIPT,
    )


def _default_runner(
    cmd: Sequence[str],
    stdin_bytes: bytes,
    timeout_sec: float,
) -> tuple[int, bytes, bytes]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _HOST_ENV}
    exec_cmd = list(cmd)
    container_name: str | None = None
    if (
        len(exec_cmd) >= 2
        and exec_cmd[0] == "docker"
        and exec_cmd[1] == "run"
        and not any(arg == "--name" or arg.startswith("--name=") for arg in exec_cmd)
    ):
        container_name = f"hivo-layer5-{uuid.uuid4().hex}"
        exec_cmd.insert(2, f"--name={container_name}")

    if (
        len(exec_cmd) >= 3
        and exec_cmd[-3] == "node"
        and exec_cmd[-2] == "-e"
        and len(exec_cmd[-1]) > 16_000
    ):
        b64_z = base64.b64encode(zlib.compress(exec_cmd[-1].encode("utf-8"), 9)).decode("ascii")
        exec_cmd[-1] = (
            f"eval(require('node:zlib').inflateSync(Buffer.from('{b64_z}','base64')).toString('utf8'))"
        )

    try:
        completed = subprocess.run(
            exec_cmd,
            input=stdin_bytes,
            env=env,
            shell=False,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
        return completed.returncode, completed.stdout, completed.stderr
    except subprocess.TimeoutExpired:
        if container_name is not None:
            try:
                subprocess.run(
                    ["docker", "rm", "--force", "--volumes", container_name],
                    env=env,
                    shell=False,
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        raise


def _failed_result(
    issue: str,
    *,
    suspected_file: str | None = None,
) -> BrowserCheckResult:
    return BrowserCheckResult(
        passed=False,
        desktop_layout_ok=False,
        mobile_layout_ok=False,
        runtime_errors=(issue,),
        layout_issues=(),
        interaction_issues=(),
        suspected_file=suspected_file,
    )


def _validate_and_encode_payload(
    files: Mapping[str, bytes],
    entry_html: str,
    smoke_actions: Sequence[UISmokeAction],
    expected_globals: Mapping[str, Sequence[str]] | None = None,
) -> tuple[bytes | None, BrowserCheckResult | None]:
    entry_err = _validate_relative_path(entry_html)
    if entry_err is not None or not entry_html.lower().endswith(".html"):
        return None, _failed_result(
            f"invalid_entry_html: {entry_html!r} ({entry_err or 'must end with .html'})"
        )

    if not isinstance(files, Mapping):
        return None, _failed_result("invalid_files: files must be a mapping of path -> bytes")
    if len(files) > _MAX_FILES:
        return None, _failed_result(
            f"invalid_files: {len(files)} files exceeds limit of {_MAX_FILES}"
        )

    encoded_files: dict[str, str] = {}
    seen_lower: set[str] = set()
    parent_dirs: set[str] = set()
    total_bytes = 0

    for path, content in files.items():
        path_err = _validate_relative_path(path)
        if path_err is not None:
            return None, _failed_result(f"invalid_file_path: {path_err}")
        if type(content) is not bytes:
            return None, _failed_result(
                f"invalid_file_content: {path!r} must map to raw bytes"
            )
        if len(content) > _MAX_FILE_BYTES:
            return None, _failed_result(
                f"file_too_large: {path!r} ({len(content)} bytes > {_MAX_FILE_BYTES})"
            )
        total_bytes += len(content)
        if total_bytes > _MAX_TOTAL_BYTES:
            return None, _failed_result(
                f"payload_too_large: total file bytes {total_bytes} > {_MAX_TOTAL_BYTES}"
            )
        lowered = path.lower()
        parts = path.split("/")
        parents = {"/".join(parts[:idx]).lower() for idx in range(1, len(parts))}
        if lowered in seen_lower or lowered in parent_dirs or (parents & seen_lower):
            return None, _failed_result(f"conflicting_file_path: {path!r}")
        seen_lower.add(lowered)
        parent_dirs.update(parents)
        encoded_files[path] = base64.b64encode(content).decode("ascii")

    if entry_html not in files:
        return None, _failed_result(
            f"missing_entry_html: {entry_html!r} is not present in files",
            suspected_file=entry_html,
        )

    if isinstance(smoke_actions, (str, bytes)) or not isinstance(smoke_actions, Sequence):
        return None, _failed_result("invalid_smoke_actions: must be a sequence of UISmokeAction")

    serialized_actions: list[dict[str, str]] = []
    for index, item in enumerate(smoke_actions[:MAX_SMOKE_ACTIONS]):
        if not isinstance(item, UISmokeAction):
            return None, _failed_result(
                f"invalid_smoke_action[{index}]: expected UISmokeAction instance"
            )
        if type(item.action) is not str or item.action not in _ALLOWED_ACTIONS:
            return None, _failed_result(
                f"invalid_smoke_action[{index}]: unsupported action {item.action!r}"
            )
        if type(item.selector) is not str or len(item.selector) > _MAX_SELECTOR_LEN:
            return None, _failed_result(
                f"invalid_smoke_action[{index}]: invalid selector"
            )
        if type(item.value) is not str or len(item.value) > _MAX_VALUE_LEN:
            return None, _failed_result(
                f"invalid_smoke_action[{index}]: invalid value"
            )
        serialized_actions.append(asdict(item))

    normalized_globals: dict[str, list[str]] = {}
    if expected_globals is not None:
        if not isinstance(expected_globals, Mapping):
            return None, _failed_result(
                "invalid_expected_globals: expected_globals must be a mapping of namespace -> member names"
            )
        if len(expected_globals) > _MAX_EXPECTED_GLOBALS:
            return None, _failed_result(
                f"invalid_expected_globals: {len(expected_globals)} namespaces exceeds limit of {_MAX_EXPECTED_GLOBALS}"
            )
        for ns, raw_members in expected_globals.items():
            if type(ns) is not str or len(ns) > _MAX_IDENT_LEN or not _JS_IDENT_RE.fullmatch(ns):
                return None, _failed_result(
                    f"invalid_expected_globals: invalid namespace identifier {ns!r}"
                )
            if (
                isinstance(raw_members, (str, bytes))
                or not isinstance(raw_members, Sequence)
                or len(raw_members) > _MAX_GLOBAL_MEMBERS
            ):
                return None, _failed_result(
                    f"invalid_expected_globals: members for {ns!r} must be a sequence of <= {_MAX_GLOBAL_MEMBERS} names"
                )
            clean_members: list[str] = []
            ns_prefix = f"{ns}."
            for raw_member in raw_members:
                if type(raw_member) is not str:
                    return None, _failed_result(
                        f"invalid_expected_globals: invalid member identifier {raw_member!r} in {ns!r}"
                    )
                member = (
                    raw_member[len(ns_prefix) :]
                    if raw_member.startswith(ns_prefix)
                    else raw_member
                )
                if len(member) > _MAX_IDENT_LEN or not _JS_IDENT_RE.fullmatch(member):
                    return None, _failed_result(
                        f"invalid_expected_globals: invalid member identifier {raw_member!r} in {ns!r}"
                    )
                if member not in clean_members:
                    clean_members.append(member)
            normalized_globals[ns] = clean_members

    payload_dict: dict[str, object] = {
        "files": encoded_files,
        "entry": entry_html,
        "actions": serialized_actions,
    }
    if normalized_globals:
        payload_dict["expected_globals"] = normalized_globals

    payload = json.dumps(
        payload_dict,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return payload, None


def _validate_str_list(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(type(item) is not str for item in value):
        raise ValueError(f"{field_name} must be a list of strings")
    return tuple(dict.fromkeys(item.strip() for item in value if item.strip()))


def _is_load_failure_message(message: str) -> bool:
    return message.startswith(_LOAD_ERROR_PREFIXES)


def _parse_runner_output(
    returncode: int,
    stdout_bytes: bytes,
    stderr_bytes: bytes,
    *,
    files: Mapping[str, bytes],
    entry_html: str,
) -> BrowserCheckResult:
    stderr_snippet = stderr_bytes.decode("utf-8", errors="replace").strip()
    if len(stderr_snippet) > _MAX_STDERR_SNIPPET:
        stderr_snippet = stderr_snippet[:_MAX_STDERR_SNIPPET] + "..."

    if type(returncode) is not int or type(returncode) is bool:
        return _failed_result("browser_container_error: invalid runner exit code")

    if len(stdout_bytes) > _MAX_STDOUT_BYTES:
        return _failed_result(
            f"browser_container_error: stdout exceeded {_MAX_STDOUT_BYTES} bytes"
        )

    if returncode != 0:
        detail = f" ({stderr_snippet})" if stderr_snippet else ""
        return _failed_result(
            f"browser_container_crashed: exit code {returncode}{detail}"
        )

    raw_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    if not raw_text:
        detail = f" ({stderr_snippet})" if stderr_snippet else ""
        return _failed_result(f"browser_container_error: empty stdout{detail}")

    lines = [line for line in raw_text.splitlines() if line.strip()]
    if len(lines) != 1:
        return _failed_result("browser_container_error: expected single JSON line on stdout")

    try:
        parsed = json.loads(lines[0])
    except ValueError:
        return _failed_result("browser_container_error: malformed JSON on stdout")

    if type(parsed) is not dict:
        return _failed_result("browser_container_error: stdout JSON must be an object")

    desktop_ok = parsed.get("desktop_layout_ok")
    mobile_ok = parsed.get("mobile_layout_ok")
    if type(desktop_ok) is not bool or type(mobile_ok) is not bool:
        return _failed_result(
            "browser_container_error: missing boolean layout flags in verifier output"
        )

    raw_error = parsed.get("error")
    if raw_error is not None:
        if type(raw_error) is str and raw_error.strip():
            return _failed_result(raw_error.strip())
        return _failed_result("browser_container_error: verifier reported non-null error")

    raw_passed = parsed.get("passed", True)
    if type(raw_passed) is not bool:
        return _failed_result("browser_container_error: invalid passed flag")

    try:
        asset_errors = _validate_str_list(parsed.get("asset_errors", []), "asset_errors")
        js_runtime_errors = _validate_str_list(parsed.get("runtime_errors", []), "runtime_errors")
        layout_issues = list(_validate_str_list(parsed.get("layout_issues", []), "layout_issues"))
        interaction_issues = _validate_str_list(
            parsed.get("interaction_issues", []), "interaction_issues"
        )
        if "skipped_actions" in parsed:
            _validate_str_list(parsed["skipped_actions"], "skipped_actions")
    except ValueError as exc:
        return _failed_result(f"browser_container_error: {exc}")

    if not desktop_ok and not any("desktop" in item.lower() for item in layout_issues):
        layout_issues.append("desktop (1280x800): layout check failed")
    if not mobile_ok and not any("mobile" in item.lower() for item in layout_issues):
        layout_issues.append("mobile (390x844): layout check failed")
    layout_tuple = tuple(dict.fromkeys(layout_issues))

    combined_runtime = tuple(dict.fromkeys((*asset_errors, *js_runtime_errors)))
    load_failed = bool(asset_errors) or any(
        _is_load_failure_message(msg) for msg in js_runtime_errors
    )

    computed_passed = (
        desktop_ok
        and mobile_ok
        and not combined_runtime
        and not layout_tuple
        and not interaction_issues
    )
    if not raw_passed and computed_passed:
        return _failed_result("browser_container_error: verifier reported passed=false without issues")

    if computed_passed:
        suspected_file: str | None = None
    elif load_failed:
        suspected_file = entry_html
    elif combined_runtime or interaction_issues:
        suspected_file = (
            _pick_file_for_global_contract_error(files, entry_html, js_runtime_errors)
            or _pick_js_file(files, entry_html)
        )
    else:
        suspected_file = _pick_css_file(files, entry_html)

    return BrowserCheckResult(
        passed=computed_passed,
        desktop_layout_ok=desktop_ok,
        mobile_layout_ok=mobile_ok,
        runtime_errors=combined_runtime,
        layout_issues=layout_tuple,
        interaction_issues=interaction_issues,
        suspected_file=suspected_file,
    )


def run_browser_check(
    files: Mapping[str, bytes],
    *,
    entry_html: str = "index.html",
    smoke_actions: Sequence[UISmokeAction] = (),
    expected_globals: Mapping[str, Sequence[str]] | None = None,
    browser_image: str = DEFAULT_BROWSER_IMAGE,
    timeout_sec: float = 30.0,
    runner: Callable[[Sequence[str], bytes, float], tuple[int, bytes, bytes]] | None = None,
) -> BrowserCheckResult:
    """Execute the task-agnostic browser check and return structured findings."""
    if not _is_valid_browser_image(browser_image):
        return _failed_result(
            f"invalid_browser_image: expected pinned sha256 image ID or repo@sha256 digest, got {browser_image!r}"
        )
    if (
        type(timeout_sec) is bool
        or not isinstance(timeout_sec, (int, float))
        or not math.isfinite(timeout_sec)
        or not (0.0 < float(timeout_sec) <= _MAX_TIMEOUT_SEC)
    ):
        return _failed_result(
            f"invalid_timeout: timeout_sec must be in (0, {_MAX_TIMEOUT_SEC}], got {timeout_sec!r}"
        )

    payload, validation_failure = _validate_and_encode_payload(
        files,
        entry_html,
        smoke_actions,
        expected_globals=expected_globals,
    )
    if validation_failure is not None or payload is None:
        return validation_failure or _failed_result("invalid_payload")

    cmd = build_docker_command(browser_image)
    active_runner = _default_runner if runner is None else runner
    try:
        returncode, stdout_bytes, stderr_bytes = active_runner(
            cmd, payload, float(timeout_sec)
        )
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        return _failed_result(f"browser_container_timeout: timed out after {timeout_sec}s ({exc})")
    except OSError as exc:
        return _failed_result(f"browser_container_unavailable: {exc}")
    except Exception as exc:
        return _failed_result(f"browser_runner_error: {type(exc).__name__}: {exc}")

    if not isinstance(stdout_bytes, (bytes, bytearray)) or not isinstance(
        stderr_bytes, (bytes, bytearray)
    ):
        return _failed_result("browser_container_error: runner must return raw stdout/stderr bytes")

    return _parse_runner_output(
        returncode,
        bytes(stdout_bytes),
        bytes(stderr_bytes),
        files=files,
        entry_html=entry_html,
    )


def verify_browser_app(
    files: Mapping[str, bytes],
    *,
    entry_html: str = "index.html",
    smoke_actions: Sequence[UISmokeAction] = (),
    expected_globals: Mapping[str, Sequence[str]] | None = None,
    browser_image: str = "sha256:3498f59223f88719a9e0967e84f801157178371b12ecada084ac8ea6ce7d2036",
    timeout_sec: float = 30.0,
    runner: Callable[[Sequence[str], bytes, float], tuple[int, bytes, bytes]] | None = None,
) -> LayerVerdict:
    """Run Layer 5 browser verification and return a ``LayerVerdict``."""
    check = run_browser_check(
        files,
        entry_html=entry_html,
        smoke_actions=smoke_actions,
        expected_globals=expected_globals,
        browser_image=browser_image,
        timeout_sec=timeout_sec,
        runner=runner,
    )
    issues = tuple(
        dict.fromkeys((*check.runtime_errors, *check.layout_issues, *check.interaction_issues))
    )
    return LayerVerdict(
        layer=LAYER_NAME,
        passed=check.passed,
        issues=issues,
        target_file=check.suspected_file,
    )


__all__ = [
    "BrowserCheckResult",
    "DEFAULT_BROWSER_IMAGE",
    "GENERIC_BROWSER_SCRIPT",
    "LAYER_NAME",
    "MAX_SMOKE_ACTIONS",
    "build_docker_command",
    "run_browser_check",
    "verify_browser_app",
]
