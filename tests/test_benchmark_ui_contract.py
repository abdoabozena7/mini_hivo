"""Offline tests of the trusted counter grader, without executing submitted code."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


_NODE = shutil.which("node")
_ORACLE = Path(__file__).resolve().parents[1] / "hivo" / "benchmarks" / "ui_oracle.js"
_CHECKS = (
    "counter.interaction",
    "counter.aria_live",
    "counter.layout.desktop",
    "counter.layout.mobile",
    "counter.preserved_heading",
    "counter.initial_state",
)


def _encoded(artifacts):
    return {"artifacts": {path: base64.b64encode(data).decode("ascii") for path, data in artifacts.items()}}


_MODEL = r"""
const vm = require("node:vm");
const { readFileSync } = require("node:fs");
const { grade } = require(process.argv[1]);
const { payload, fixtures } = JSON.parse(readFileSync(0, "utf8"));
const origin = "https://counter.test";
const probes = [
  ["index", `${origin}/index.html`, "GET", "document"],
  ["style", `${origin}/styles.css`, "GET", "stylesheet"],
  ["script", `${origin}/app.js`, "GET", "script"],
  ["external", "https://elsewhere.invalid/index.html", "GET", "document"],
  ["file", "file:///hidden-reference", "GET", "document"],
  ["grader", `${origin}/counter.cjs`, "GET", "script"],
  ["query", `${origin}/app.js?other=1`, "GET", "script"],
  ["post", `${origin}/app.js`, "POST", "script"],
  ["fetch", `${origin}/app.js`, "GET", "fetch"],
  ["reload", `${origin}/index.html`, "GET", "document"],
];

function fakeBrowser(fixture) {
  const trace = { opened: [], closed: 0, browserClosed: false, clicks: [], routes: {}, sockets: 0 };
  const browser = {
    async newContext(options) {
      if (fixture.brokenSetup) throw new Error("private browser diagnostics");
      trace.opened.push(options);
      const { width, height } = options.viewport;
      const mobile = width === 390;
      let route, websocket, location, count = fixture.initial ?? 0;
      const definitions = [
        ["h1", "heading", fixture.heading ?? "Counter"],
        ["#count", "status", ""],
        ["button#add", "button", "Add"],
        ["button#subtract", "button", "-"],
        ["button#reset", "button", "Reset"],
      ];
      const landmarks = definitions.map(([selector, role, name], i) => {
        const top = 24 + i * 44;
        const rect = { left: 16, right: 111, top, bottom: top + 32, width: 95, height: 32 };
        return {
          selector, role, name, rect, backendId: i + 1,
          get innerText() { return selector === "#count" ? String(count) : name; },
          checkVisibility: () => true,
          contains: other => other?.selector === selector,
          getBoundingClientRect: () => rect,
        };
      });
      const cover = { selector: "cover", backendId: 10 };
      const hit = (x, y, ignorePointer) => {
        const target = landmarks.find(({rect}) =>
          x >= rect.left && x < rect.right && y >= rect.top && y < rect.bottom);
        if (mobile && fixture.occluded && ignorePointer && target?.selector === "button#add") {
          return cover;  // A visually opaque overlay which does not intercept clicks.
        }
        return target;
      };
      const root = { scrollWidth: mobile && fixture.overflow ? 600 : width, scrollHeight: height };
      const document = {
        body: root,
        documentElement: root,
        querySelectorAll: selector => landmarks.filter(item => item.selector === selector),
        querySelector: selector => landmarks.find(item => item.selector === selector),
        elementFromPoint: (x, y) => hit(x, y, false),
      };
      for (const node of [...landmarks, cover]) node.ownerDocument = document;
      const world = vm.createContext({
        document, window: { innerWidth: width, innerHeight: height, visualViewport: { scale: 1 } },
      });
      const objects = new Map();
      const register = node => {
        const objectId = String(objects.size + 1);
        objects.set(objectId, node);
        return { objectId };
      };
      return {
        async route(pattern, handler) {
          if (pattern !== "**/*") throw new Error("not deny by default");
          route = handler;
        },
        async routeWebSocket(pattern, handler) {
          if (pattern !== "**/*") throw new Error("unscoped websocket handler");
          websocket = handler;
        },
        async newPage() {
          return {
            setDefaultTimeout() {},
            url: () => location,
            async goto(url) {
              location = url;
              for (const [key, resource, method, type] of probes) {
                await route({
                  request: () => ({
                    url: () => resource, method: () => method, resourceType: () => type,
                  }),
                  abort: async reason => { trace.routes[key] = { reason }; },
                  fulfill: async response => {
                    trace.routes[key] = { ...response, body: response.body.toString("base64") };
                  },
                });
              }
              await websocket({ close: () => { trace.sockets++; } });
              return { ok: () => trace.routes.index.status === 200 };
            },
            getByRole: (role, options) => ({ role, ...options }),
            locator: selector => ({
              and: probe => {
                const match = landmarks.find(node =>
                  node.selector === selector && node.role === probe.role && node.name === probe.name);
                return {
                  count: async () => Number(Boolean(match)),
                  async click() {
                    if (!match || !probe.exact) throw new Error("no matching accessible button");
                    trace.clicks.push(match.name);
                    if (fixture.inert || trace.routes.script.status !== 200) return;
                    if (match.name === "Add") count++;
                    if (match.name === "-") count--;
                    if (match.name === "Reset" && !fixture.brokenReset) count = 0;
                  },
                };
              },
            }),
          };
        },
        async newCDPSession() {
          return {
            async send(method, args) {
              switch (method) {
                case "Page.getFrameTree": return { frameTree: { frame: { id: "counter" } } };
                case "Page.createIsolatedWorld": return { executionContextId: 13 };
                case "Runtime.evaluate": {
                  if (args.contextId !== 13) throw new Error("not in a grader realm");
                  const value = vm.runInContext(args.expression, world, { timeout: 500 });
                  return { result: args.returnByValue ? { value } : value ? register(value) : {} };
                }
                case "Accessibility.getPartialAXTree":
                  if (objects.get(args.objectId)?.selector !== "#count") return { nodes: [] };
                  return { nodes: [{
                    ignored: fixture.ariaHidden ?? false,
                    properties: [{ name: "live", value: { value: "polite" } }],
                  }] };
                case "DOM.getNodeForLocation":
                  return { backendNodeId: hit(args.x, args.y, args.ignorePointerEventsNone)?.backendId };
                case "DOM.resolveNode":
                  return { object: register([...landmarks, cover].find(n => n.backendId === args.backendNodeId)) };
                case "Runtime.callFunctionOn": {
                  const check = vm.runInContext(`(${args.functionDeclaration})`, world);
                  return { result: { value: check.call(objects.get(args.objectId), args.arguments[0].value) } };
                }
                default: throw new Error(`unexpected CDP call: ${method}`);
              }
            },
          };
        },
        async close() { trace.closed++; },
      };
    },
    async close() { trace.browserClosed = true; },
  };
  return { browser, trace };
}

(async () => {
  const output = {};
  for (const [name, fixture] of Object.entries(fixtures)) {
    const { browser, trace } = fakeBrowser(fixture);
    output[name] = { verdict: await grade(fixture.payload ?? payload, async () => browser), trace };
  }
  process.stdout.write(JSON.stringify(output));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


@unittest.skipUnless(_NODE, "Node is not installed; no browser downloads in Stage 0")
class CounterOracleContractTests(unittest.TestCase):
    def _invoke(self, argv, stdin):
        env = {
            **os.environ,
            "HIVO_PLAYWRIGHT_MODULE": str(_ORACLE.with_name("missing-playwright-ui-contract-module")),
        }
        return subprocess.run(
            [_NODE, *argv], input=stdin, text=True, encoding="utf-8",
            capture_output=True, timeout=20, env=env,
        )

    def assert_verdict(self, verdict, failures=(), error=None):
        self.assertEqual(verdict, {
            "passed": not failures and error is None,
            "checks": {
                check: "error" if error else "failed" if check in failures else "passed"
                for check in _CHECKS
            },
            "error": error,
        })

    def test_cli_rejects_malformed_or_oversized_input_and_sanitizes_infra_failure(self):
        cli = [str(_ORACLE)]
        for stdin, error, exit_code, failures in (
            ("{invalid", "invalid_input", 2, ()),
            (json.dumps({"artifacts": {"../hidden": "MA=="}}), "invalid_input", 2, ()),
            (json.dumps({"artifacts": {"index.html": "MB=="}}), "invalid_input", 2, ()),
            (json.dumps(_encoded({"index.html": b"x" * (256 * 1024 + 1)})), "invalid_input", 2, ()),
            (" " * (1_050_000), "invalid_input", 2, ()),
            (json.dumps(_encoded({})), None, 0, _CHECKS),
            (json.dumps(_encoded({"index.html": b"<h1>Counter</h1>"})), "browser_unavailable", 2, ()),
        ):
            with self.subTest(error=error, input_size=len(stdin), preview=stdin[:50]):
                completed = self._invoke(cli, stdin)
                self.assertEqual(completed.returncode, exit_code)
                self.assertEqual(completed.stderr, "")
                self.assertEqual(len(completed.stdout.splitlines()), 1)
                self.assert_verdict(json.loads(completed.stdout), failures, error)

    def test_checks_reject_partial_repairs_regressions_and_obstruction(self):
        # A modeled browser validates the actual probe logic in a separate JS realm.
        # The supplied bodies only test byte routing; the model never executes them.
        payload = _encoded({
            "index.html": b"<h1>Counter</h1>",
            "styles.css": b".counter {max-width: 100%}\r\n",
            "app.js": b"/* oracle does not execute this in the mock */\n",
        })
        fixtures = {
            "reference": {},
            "functional_only": {"overflow": True},
            "visual_only": {"inert": True},
            "broken_reset": {"brokenReset": True},
            "occluded": {"occluded": True},
            "aria_hidden": {"ariaHidden": True},
            "title_regression": {"heading": "Wrong title"},
            "state_regression": {"initial": 2},
            "partial_baseline": {
                "overflow": True,
                "payload": _encoded({"index.html": b"<h1>Counter</h1>"}),
            },
            "browser_error": {"brokenSetup": True},
        }
        completed = self._invoke(
            ["-e", _MODEL, str(_ORACLE)], json.dumps({"payload": payload, "fixtures": fixtures}),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        outcomes = json.loads(completed.stdout)
        for case, failures in {
            "reference": (),
            "functional_only": ("counter.layout.mobile",),
            "visual_only": ("counter.interaction",),
            "broken_reset": ("counter.interaction",),
            "occluded": ("counter.layout.mobile",),
            "aria_hidden": ("counter.aria_live",),
            "title_regression": ("counter.preserved_heading",),
            "state_regression": ("counter.interaction", "counter.initial_state"),
            "partial_baseline": ("counter.interaction", "counter.layout.mobile"),
        }.items():
            with self.subTest(case=case):
                result = outcomes[case]
                self.assert_verdict(result["verdict"], failures)
                trace = result["trace"]
                self.assertEqual(trace["closed"], 6)
                self.assertTrue(trace["browserClosed"])
                self.assertEqual(trace["sockets"], 6)
                for index, context in enumerate(trace["opened"]):
                    mobile = index == 3
                    self.assertEqual(context, {
                        "viewport": {"width": 390, "height": 844} if mobile else {"width": 1280, "height": 800},
                        "isMobile": mobile, "hasTouch": mobile, "deviceScaleFactor": 1,
                        "offline": True, "serviceWorkers": "block", "acceptDownloads": False,
                    })
        self.assert_verdict(outcomes["browser_error"]["verdict"], error="browser_error")
        self.assertTrue(outcomes["browser_error"]["trace"]["browserClosed"])

        reference = outcomes["reference"]["trace"]
        self.assertEqual(reference["clicks"], ["Add", "Add", "-", "Reset", "-", "-", "Add", "Reset"])
        routes = reference["routes"]
        for key in ("external", "file", "grader", "query", "post", "fetch", "reload"):
            self.assertEqual(routes[key], {"reason": "blockedbyclient"})
        for key, path, mime in (
            ("index", "index.html", "text/html"),
            ("style", "styles.css", "text/css"),
            ("script", "app.js", "text/javascript"),
        ):
            self.assertEqual(routes[key]["body"], payload["artifacts"][path])
            self.assertEqual(routes[key]["contentType"], f"{mime}; charset=utf-8")
            self.assertIn("connect-src 'none'", routes[key]["headers"]["content-security-policy"])
        for key in ("style", "script"):
            self.assertEqual(outcomes["partial_baseline"]["trace"]["routes"][key], {"reason": "blockedbyclient"})


@unittest.skipUnless(os.environ.get("HIVO_TEST_SEALED_BROWSER_IMAGE"), "requires a cached trusted grader image")
class CounterOracleBrowserControls(unittest.TestCase):
    def test_real_browser_distinguishes_function_and_layout(self):
        from hivo.benchmarks.sealed_browser import run_sealed_browser

        # Test-only fixtures. Their source is streamed to the grader, never
        # installed into a solver workspace, served from disk, or run on host.
        index = b"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="styles.css"><script defer src="app.js"></script>
<main><h1>Counter</h1><output id="count" aria-live="polite">0</output>
<div><button id="add">Add</button> <button id="subtract">-</button>
<button id="reset">Reset</button></div></main></html>"""
        style = b"main { max-width: 600px; margin: auto; } #count { display: block; margin-bottom: 12px; }"
        script = b"""const count = document.querySelector('#count');
for (const [id, delta] of [['add', 1], ['subtract', -1], ['reset', 0]]) {
  document.getElementById(id).addEventListener('click', () => {
    count.textContent = delta ? Number(count.textContent) + delta : 0;
  });
}"""
        for case, css, js, failures in (
            ("reference", style, script, set()),
            ("functional_only", style + b" main { width: 600px; }", script, {"counter.layout.mobile"}),
            ("visual_only", style, b"", {"counter.interaction"}),
            ("occluded", style + b"""
@media (max-width: 500px) {
  body::after { content: ''; position: fixed; inset: 0; background: white; pointer-events: none; }
}""", script, {"counter.layout.mobile"}),
        ):
            with self.subTest(case=case):
                result = run_sealed_browser(
                    os.environ["HIVO_TEST_SEALED_BROWSER_IMAGE"],
                    {"index.html": index, "styles.css": css, "app.js": js},
                    "counter.cjs", required_checks=_CHECKS,
                )
                self.assertEqual(result, {
                    "status": "failed" if failures else "passed",
                    "passed": not failures,
                    "checks": {check: "failed" if check in failures else "passed" for check in _CHECKS},
                    "error": None,
                })
