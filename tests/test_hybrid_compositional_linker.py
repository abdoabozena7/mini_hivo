"""Unit, negative, and boundary tests for Layer 1 & Layer 2 compositional_linker."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from textwrap import dedent
import unittest

from hivo.hybrid import compositional_linker as linker
from hivo.hybrid.compositional_linker import (
    extract_artifact_certificate,
    format_certificate_summary,
    verify_compositional_links,
    verify_declared_module_dependencies,
    verify_spec_certificate_alignment,
)
from hivo.hybrid.swarm_types import LayerVerdict, ModuleSpec


class CertificateExtractionTests(unittest.TestCase):
    def test_python_certificate_exports_signatures_and_purity(self) -> None:
        source = (
            b'__all__ = ["PUBLIC_CONST"]\n'
            b"PUBLIC_CONST = 42\n\n"
            b"def _private_helper(x):\n"
            b"    return x + 1\n\n"
            b"def compute_quote(subtotal, rate=0.08, *, currency='USD'):\n"
            b"    return {'total': round(subtotal * (1 + rate), 2), 'currency': currency}\n\n"
            b"async def fetch_item(sku, timeout=5.0):\n"
            b"    return {'sku': sku, 'timeout': timeout}\n\n"
            b"def mutate_list(items, value):\n"
            b"    items.append(value)\n"
            b"    return items\n\n"
            b"def mutate_subscript(grid, row, val):\n"
            b"    grid[row] = val\n"
            b"    return grid\n\n"
            b"def mutate_attr(state, count):\n"
            b"    state.count = count\n"
            b"    return state\n\n"
            b"def log_only(msg):\n"
            b"    print(msg)\n\n"
            b"class OrderBook:\n"
            b"    def __init__(self, symbol, depth=10):\n"
            b"        self.symbol = symbol\n"
            b"        self.depth = depth\n"
        )
        cert = extract_artifact_certificate("pricing.py", source)
        self.assertEqual(cert.language, "python")
        self.assertIn("compute_quote", cert.exports)
        self.assertIn("fetch_item", cert.exports)
        self.assertIn("OrderBook", cert.exports)
        self.assertIn("PUBLIC_CONST", cert.exports)
        self.assertNotIn("_private_helper", cert.exports)

        self.assertEqual(
            cert.signatures["compute_quote"],
            "(subtotal, rate=..., *, currency=...)",
        )
        self.assertEqual(cert.signatures["fetch_item"], "(sku, timeout=...)")
        self.assertEqual(cert.signatures["OrderBook"], "(symbol, depth=...)")

        self.assertEqual(cert.pure_functions, ("compute_quote", "fetch_item"))

    def test_javascript_certificate_ignores_comments_strings_and_detects_purity(self) -> None:
        source = (
            b"// globalThis.FakeComment = { bad(x) { return x; } };\n"
            b"/* window.BlockFake = { nope() { return 1; } }; */\n"
            b'const literal = "globalThis.StringFake = { ignored() { return 2; } }";\n'
            b"globalThis.Cart = {\n"
            b"  change(items, sku, delta = 1) {\n"
            b"    return items.map((it) => (it.sku === sku ? { ...it, qty: it.qty + delta } : it));\n"
            b"  },\n"
            b"  total: (items) => items.reduce((acc, it) => acc + it.qty, 0),\n"
            b"  pushMut(items, item) {\n"
            b"    items.push(item);\n"
            b"    return items;\n"
            b"  },\n"
            b"  assignIdx(items, idx, item) {\n"
            b"    items[idx] = item;\n"
            b"    return items;\n"
            b"  },\n"
            b"  assignProp(state, next) {\n"
            b"    state.current = next;\n"
            b"    return state;\n"
            b"  },\n"
            b"  renderOnly(items) {\n"
            b"    console.log(items.length);\n"
            b"  }\n"
            b"};\n"
            b"module.exports = { helperFn: (a, b = 2) => { return a * b; } };\n"
            b"exports.extra = function(flag) { return !flag; };\n"
        )
        cert = extract_artifact_certificate("cart.js", source)
        self.assertEqual(cert.language, "javascript")
        self.assertEqual(cert.namespaces, ("Cart",))
        self.assertNotIn("FakeComment", cert.namespaces)
        self.assertNotIn("BlockFake", cert.namespaces)
        self.assertNotIn("StringFake", cert.namespaces)

        for expected_export in (
            "Cart.change",
            "Cart.total",
            "Cart.pushMut",
            "Cart.assignIdx",
            "Cart.assignProp",
            "Cart.renderOnly",
            "helperFn",
            "extra",
        ):
            self.assertIn(expected_export, cert.exports)

        self.assertEqual(cert.signatures["Cart.change"], "(items, sku, delta=...)")
        self.assertEqual(cert.signatures["helperFn"], "(a, b=...)")
        self.assertEqual(
            cert.pure_functions,
            ("Cart.change", "Cart.total", "helperFn", "extra"),
        )

    def test_html_certificate_dom_ids_labels_viewport_main_and_refs(self) -> None:
        html = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            b"  <script src=\"model.js\" defer></script>\n"
            b"  <script type=\"module\" src=\"app.mjs\"></script>\n"
            b"</head>\n"
            b"<body>\n"
            b"  <main id=\"app-root\">\n"
            b"    <h1>Inventory</h1>\n"
            b"    <label for=\"sku-input\">SKU</label>\n"
            b"    <input id=\"sku-input\" type=\"text\">\n"
            b"    <label>Qty <input id=\"qty-input\" type=\"number\"></label>\n"
            b"    <input id=\"orphan-search\" type=\"search\" aria-label=\"Search\">\n"
            b"    <select id=\"orphan-filter\"><option>All</option></select>\n"
            b"    <input id=\"csrf\" type=\"hidden\" value=\"1\">\n"
            b"    <input id=\"go-submit\" type=\"submit\" value=\"Go\">\n"
            b"    <button id=\"add-btn\" type=\"button\">Add</button>\n"
            b"  </main>\n"
            b"</body>\n"
            b"</html>\n"
        )
        cert = extract_artifact_certificate("index.html", html)
        self.assertEqual(cert.language, "html")
        self.assertTrue(cert.has_main)
        self.assertTrue(cert.has_viewport)
        self.assertEqual(
            cert.dom_ids,
            (
                "app-root",
                "sku-input",
                "qty-input",
                "orphan-search",
                "orphan-filter",
                "csrf",
                "go-submit",
                "add-btn",
            ),
        )
        self.assertEqual(cert.unlabeled_inputs, ("orphan-search", "orphan-filter"))
        self.assertEqual(
            cert.script_refs,
            (("model.js", True), ("app.mjs", True)),
        )
        self.assertEqual(cert.style_refs, ("styles.css",))

    def test_css_certificate_and_summary_budget(self) -> None:
        css_cert = extract_artifact_certificate("styles.css", b"body { margin: 0; }\n")
        self.assertEqual(css_cert.language, "css")
        self.assertEqual(css_cert.exports, ())

        many_fns = "\n".join(
            f"def transform_value_{i:02d}(alpha_{i}, beta_{i}=0):\n    return alpha_{i} + beta_{i}\n"
            for i in range(30)
        ).encode("utf-8")
        big_cert = extract_artifact_certificate("many.py", many_fns)
        summary = format_certificate_summary(big_cert)
        self.assertLessEqual(len(summary), 800)
        self.assertIn("returns new value; caller must capture return value", summary)


class Layer1SyntaxAndStructuralTests(unittest.TestCase):
    def test_rejects_non_utf8_empty_and_unified_diff(self) -> None:
        l1_bad_utf8, _ = verify_compositional_links({"a.py": b"\xff\xfe\x81"}, "a.py")
        self.assertFalse(l1_bad_utf8.passed)
        self.assertEqual(l1_bad_utf8.layer, "layer1_syntax")

        l1_empty, _ = verify_compositional_links({"a.py": b"   \n\t  "}, "a.py")
        self.assertFalse(l1_empty.passed)

        diff_patch = (
            b"diff --git a/a.py b/a.py\n"
            b"--- a/a.py\n"
            b"+++ b/a.py\n"
            b"@@ -1 +1 @@\n"
            b"-x = 1\n"
            b"+x = 2\n"
        )
        l1_diff, _ = verify_compositional_links({"a.py": diff_patch}, "a.py")
        self.assertFalse(l1_diff.passed)

    def test_python_return_outside_function_and_unbound_symbol_caught(self) -> None:
        l1_ret, _ = verify_compositional_links({"bad.py": b"x = 1\nreturn x\n"}, "bad.py")
        self.assertFalse(l1_ret.passed)
        self.assertTrue(any("return" in issue.lower() for issue in l1_ret.issues))

        unbound_src = (
            b"def other(only_in_other):\n"
            b"    return only_in_other\n\n"
            b"def compute(price):\n"
            b"    return price * missing_tax_rate + only_in_other\n"
        )
        l1_unbound, _ = verify_compositional_links({"calc.py": unbound_src}, "calc.py")
        self.assertFalse(l1_unbound.passed)
        joined = "\n".join(l1_unbound.issues)
        self.assertIn("missing_tax_rate", joined)
        self.assertIn("only_in_other", joined)

    def test_js_switch_unbraced_redeclaration_and_const_reassignment(self) -> None:
        switch_dup = (
            b"function handle(action) {\n"
            b"  switch (action) {\n"
            b"    case 'a':\n"
            b"      const next = 1;\n"
            b"      return next;\n"
            b"    case 'b':\n"
            b"      const next = 2;\n"
            b"      return next;\n"
            b"  }\n"
            b"}\n"
        )
        l1_sw, _ = verify_compositional_links({"app.js": switch_dup}, "app.js")
        self.assertFalse(l1_sw.passed)
        self.assertTrue(any("next" in msg for msg in l1_sw.issues))

        const_reassign = (
            b"function counter(items) {\n"
            b"  const total = 0;\n"
            b"  for (const item of items) {\n"
            b"    total += item;\n"
            b"  }\n"
            b"  return total;\n"
            b"}\n"
        )
        l1_const, _ = verify_compositional_links({"counter.js": const_reassign}, "counter.js")
        self.assertFalse(l1_const.passed)
        self.assertIn(
            "Constant variable 'total' is reassigned; declare mutable state with 'let'.",
            l1_const.issues,
        )

        # Shadowed params and destructuring defaults must NOT false-positive.
        clean_js = (
            b"const step = 1;\n"
            b"function bump(step = 2, opts = {}) {\n"
            b"  const { count = 0 } = opts;\n"
            b"  step += count;\n"
            b"  return step;\n"
            b"}\n"
            b"module.exports = { bump };\n"
        )
        l1_ok, l2_ok = verify_compositional_links({"clean.js": clean_js}, "clean.js")
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_html_layer1_rejects_inline_script_missing_viewport_and_blocking_script(self) -> None:
        bad_html = (
            b"<html>\n"
            b"<head><script src=\"app.js\"></script></head>\n"
            b"<body>\n"
            b"  <main><h1>Title</h1>\n"
            b"  <script>console.log('inline');</script>\n"
            b"</body>\n"
            b"</html>\n"
        )
        l1, _ = verify_compositional_links({"index.html": bad_html, "app.js": b"const x = 1;\n"}, "index.html")
        self.assertFalse(l1.passed)
        joined = "\n".join(l1.issues)
        self.assertIn("Inline <script>", joined)
        self.assertIn("Unbalanced", joined)
        self.assertIn("DOCTYPE", joined)
        self.assertIn("viewport", joined)
        self.assertIn("defer", joined)


        # End-of-body scripts without `defer` should pass Layer 1; `<h1>` outside `<main>` sets `has_main=False`.
        end_body_html = (
            b"<!DOCTYPE html>\n"
            b"<html>\n"
            b"<head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>\n"
            b"<body>\n"
            b"  <header><h1>Outside Main</h1></header>\n"
            b"  <main><div id=\"slot\"></div></main>\n"
            b"  <script src=\"model.js\"></script>\n"
            b"  <script src=\"app.js\"></script>\n"
            b"</body>\n"
            b"</html>\n"
        )
        cert = extract_artifact_certificate("index.html", end_body_html)
        self.assertFalse(cert.has_main)
        l1_end, l2_end = verify_compositional_links({"index.html": end_body_html}, "index.html")
        self.assertTrue(l1_end.passed, l1_end.issues)
        self.assertTrue(l2_end.passed, l2_end.issues)


class Layer2CompositionalLinkerTests(unittest.TestCase):
    def test_python_missing_export_and_arity_mismatch(self) -> None:
        pricing_py = (
            b"def apply_discount(subtotal, rate=0.1):\n"
            b"    return subtotal * (1.0 - rate)\n"
        )
        bad_import_py = (
            b"from pricing import calc_discount\n\n"
            b"def run():\n"
            b"    return calc_discount(100)\n"
        )
        l1, l2 = verify_compositional_links(
            {"pricing.py": pricing_py, "cli.py": bad_import_py},
            "cli.py",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertFalse(l2.passed)
        self.assertTrue(
            any(
                "ImportError: 'pricing.py' does not export 'calc_discount'; available exports: apply_discount"
                in msg
                for msg in l2.issues
            ),
            l2.issues,
        )

        bad_arity_too_many = (
            b"from pricing import apply_discount\n\n"
            b"def run():\n"
            b"    return apply_discount(100, 0.2, 'extra')\n"
        )
        l1_many, l2_many = verify_compositional_links(
            {"pricing.py": pricing_py, "cli.py": bad_arity_too_many},
            "cli.py",
        )
        self.assertTrue(l1_many.passed, l1_many.issues)
        self.assertFalse(l2_many.passed)
        self.assertIn(
            "Arity mismatch calling 'apply_discount': expected 1..2 args, got 3.",
            l2_many.issues,
        )

        bad_arity_too_few = (
            b"from pricing import apply_discount\n\n"
            b"def run():\n"
            b"    return apply_discount()\n"
        )
        _, l2_few = verify_compositional_links(
            {"pricing.py": pricing_py, "cli.py": bad_arity_too_few},
            "cli.py",
        )
        self.assertFalse(l2_few.passed)
        self.assertIn(
            "Arity mismatch calling 'apply_discount': expected 1..2 args, got 0.",
            l2_few.issues,
        )

        # Keyword call satisfying required positional parameter should pass.
        kw_valid = (
            b"from pricing import apply_discount\n\n"
            b"def run():\n"
            b"    return apply_discount(subtotal=100)\n"
        )
        l1_kw, l2_kw = verify_compositional_links(
            {"pricing.py": pricing_py, "cli.py": kw_valid},
            "cli.py",
        )
        self.assertTrue(l1_kw.passed, l1_kw.issues)
        self.assertTrue(l2_kw.passed, l2_kw.issues)

    def test_js_shadowing_globalthis_board_and_require_exports(self) -> None:
        model_js = (
            b"globalThis.Board = {\n"
            b"  create(size = 3) {\n"
            b"    return Array(size * size).fill(null);\n"
            b"  },\n"
            b"  place(cells, idx, mark) {\n"
            b"    const copy = cells.slice();\n"
            b"    copy[idx] = mark;\n"
            b"    return copy;\n"
            b"  }\n"
            b"};\n"
            b"module.exports = { create: (size = 3) => Array(size).fill(null) };\n"
        )
        shadowing_app_js = (
            b"const Board = { create() { return []; } };\n"
            b"const { create, nonexistent } = require('./model');\n"
            b"const state = Board.unknownMethod();\n"
            b"console.log(create, nonexistent, state);\n"
        )
        l1, l2 = verify_compositional_links(
            {"model.js": model_js, "app.js": shadowing_app_js},
            "app.js",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertFalse(l2.passed)
        self.assertIn(
            "Global namespace 'Board' from 'model.js' is redefined/shadowed in 'app.js'; use globalThis.Board directly!",
            l2.issues,
        )
        self.assertTrue(any("nonexistent" in msg for msg in l2.issues), l2.issues)
        self.assertTrue(any("Board.unknownMethod" in msg for msg in l2.issues), l2.issues)

    def test_js_globalthis_namespace_aliases_accepted_and_redefinitions_flagged(self) -> None:
        board_engine_js = (
            b"globalThis.KanbanEngine = {\n"
            b"  createBoard() { return { columns: [] }; },\n"
            b"  addCard(board, card) { return { ...board, columns: [...board.columns, card] }; }\n"
            b"};\n"
        )
        for valid_consumer in (
            (
                b"const KanbanEngine = globalThis.KanbanEngine;\n"
                b"const b0 = KanbanEngine.createBoard();\n"
                b"const b1 = KanbanEngine.addCard(b0, 'c1');\n"
                b"globalThis.Metrics = { count: () => b1.columns.length };\n"
            ),
            (
                b"const KanbanEngine = window.KanbanEngine;\n"
                b"const next = KanbanEngine.createBoard();\n"
                b"globalThis.Metrics = { count: () => next.columns.length };\n"
            ),
            (
                b"const { addCard } = globalThis.KanbanEngine;\n"
                b"globalThis.Metrics = { step: (b) => addCard(b, 'c1') };\n"
            ),
            (
                b"const KanbanEngine = globalThis.KanbanEngine || window.KanbanEngine;\n"
                b"const next = KanbanEngine.createBoard();\n"
                b"globalThis.Metrics = { count: () => next.columns.length };\n"
            ),
        ):
            l1, l2 = verify_compositional_links(
                {"board_engine.js": board_engine_js, "metrics.js": valid_consumer},
                "metrics.js",
            )
            self.assertTrue(l1.passed, l1.issues)
            self.assertTrue(l2.passed, l2.issues)

        for bad_consumer in (
            b"const KanbanEngine = { createBoard() { return {}; } };\nconsole.log(KanbanEngine);\n",
            b"globalThis.KanbanEngine = { createBoard() { return {}; } };\n",
            b"function KanbanEngine() { return {}; }\nKanbanEngine();\n",
            b"class KanbanEngine {}\nconsole.log(new KanbanEngine());\n",
            b"const KanbanEngine = globalThis.KanbanEngine || { createBoard() { return {}; } };\nconsole.log(KanbanEngine);\n",
        ):
            _, l2_bad = verify_compositional_links(
                {"board_engine.js": board_engine_js, "metrics.js": bad_consumer},
                "metrics.js",
            )
            self.assertFalse(l2_bad.passed)
            self.assertTrue(
                any("KanbanEngine" in issue and "redefined/shadowed" in issue for issue in l2_bad.issues),
                l2_bad.issues,
            )

    def test_io_and_side_effect_functions_excluded_from_pure_functions(self) -> None:
        storage_js = (
            b"const fs = require('node:fs');\n"
            b"function writeJsonAtomic(file, data) {\n"
            b"  const tmp = file + '.tmp';\n"
            b"  fs.writeFileSync(tmp, JSON.stringify(data));\n"
            b"  fs.renameSync(tmp, file);\n"
            b"  return file;\n"
            b"}\n"
            b"function persistBrowser(key, val) {\n"
            b"  localStorage.setItem(key, JSON.stringify(val));\n"
            b"  return true;\n"
            b"}\n"
            b"function computeChecksum(payload) {\n"
            b"  return String(payload).length;\n"
            b"}\n"
            b"globalThis.Storage = { writeJsonAtomic, persistBrowser, computeChecksum };\n"
            b"module.exports = { writeJsonAtomic, persistBrowser, computeChecksum };\n"
        )
        js_cert = extract_artifact_certificate("storage.js", storage_js)
        self.assertIn("Storage.writeJsonAtomic", js_cert.exports)
        self.assertIn("writeJsonAtomic", js_cert.exports)
        self.assertNotIn("Storage.writeJsonAtomic", js_cert.pure_functions)
        self.assertNotIn("writeJsonAtomic", js_cert.pure_functions)
        self.assertNotIn("Storage.persistBrowser", js_cert.pure_functions)
        self.assertIn("Storage.computeChecksum", js_cert.pure_functions)

        caller_js = (
            b"const { writeJsonAtomic } = require('./storage');\n"
            b"function runSave(file, data) {\n"
            b"  writeJsonAtomic(file, data);\n"
            b"  globalThis.Storage.writeJsonAtomic(file, data);\n"
            b"  globalThis.Storage.persistBrowser('k', data);\n"
            b"}\n"
            b"runSave('board.json', { ok: true });\n"
        )
        l1, l2 = verify_compositional_links(
            {"storage.js": storage_js, "cli.js": caller_js},
            "cli.js",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertTrue(l2.passed, l2.issues)

        storage_py = (
            b"import json\n"
            b"from pathlib import Path\n\n"
            b"def write_json_atomic(path, data):\n"
            b"    target = Path(path)\n"
            b"    tmp = target.with_suffix('.tmp')\n"
            b"    tmp.write_text(json.dumps(data), encoding='utf-8')\n"
            b"    tmp.replace(target)\n"
            b"    return target\n\n"
            b"def persist_via_open(path, text):\n"
            b"    with open(path, 'w', encoding='utf-8') as fh:\n"
            b"        fh.write(text)\n"
            b"    return path\n\n"
            b"def compute_total(values):\n"
            b"    return sum(values)\n"
        )
        py_cert = extract_artifact_certificate("storage.py", storage_py)
        self.assertEqual(py_cert.pure_functions, ("compute_total",))

    def test_python_top_level_import_from_reexports(self) -> None:
        clock_py = (
            b"def parse_minutes(hhmm):\n"
            b"    h, m = hhmm.split(':')\n"
            b"    return int(h) * 60 + int(m)\n\n"
            b"def format_minutes(total):\n"
            b"    return f'{total // 60:02d}:{total % 60:02d}'\n"
        )
        facade_py = (
            b"from __future__ import annotations\n"
            b"from clock import parse_minutes, format_minutes as fmt_min, parse_minutes as _hidden\n"
        )
        facade_cert = extract_artifact_certificate("facade.py", facade_py)
        self.assertEqual(facade_cert.exports, ("parse_minutes", "fmt_min"))

        consumer_py = (
            b"from facade import parse_minutes, fmt_min\n\n"
            b"def roundtrip(raw):\n"
            b"    return fmt_min(parse_minutes(raw))\n"
        )
        l1, l2 = verify_compositional_links(
            {"clock.py": clock_py, "facade.py": facade_py, "app.py": consumer_py},
            "app.py",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertTrue(l2.passed, l2.issues)

        restricted_py = (
            b"__all__ = ['parse_minutes']\n"
            b"from clock import parse_minutes, format_minutes\n"
        )
        restricted_cert = extract_artifact_certificate("restricted.py", restricted_py)
        self.assertEqual(restricted_cert.exports, ("parse_minutes",))

    def test_js_discarded_pure_function_return_caught(self) -> None:
        cart_js = (
            b"globalThis.Cart = {\n"
            b"  change(items, sku, delta) {\n"
            b"    return [...items, { sku, qty: delta }];\n"
            b"  }\n"
            b"};\n"
        )
        bad_ui_js = (
            b"let items = [];\n"
            b"function onAdd() {\n"
            b"  Cart.change(items, 'apple', 1);\n"
            b"}\n"
            b"onAdd();\n"
        )
        l1, l2 = verify_compositional_links(
            {"cart.js": cart_js, "ui.js": bad_ui_js},
            "ui.js",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertFalse(l2.passed)
        self.assertIn(
            "Pure function 'Cart.change(...)' returns a new state without mutating arguments, but its return value is ignored!",
            l2.issues,
        )

        good_ui_js = (
            b"let items = [];\n"
            b"function onAdd() {\n"
            b"  items = globalThis.Cart.change(items, 'apple', 1);\n"
            b"  return items;\n"
            b"}\n"
            b"onAdd();\n"
        )
        l1_ok, l2_ok = verify_compositional_links(
            {"cart.js": cart_js, "ui.js": good_ui_js},
            "ui.js",
        )
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_js_dom_id_lookup_flags_missing_and_allows_dynamic_ids(self) -> None:
        index_html = (
            b"<!DOCTYPE html>\n"
            b"<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>\n"
            b"<body><main><h1>Shop</h1><div id=\"cart-list\"></div><button id=\"add-btn\">Add</button></main>\n"
            b"<script src=\"app.js\" defer></script></body></html>\n"
        )
        bad_js = (
            b"const row = document.createElement('div');\n"
            b"row.id = 'dynamic-row';\n"
            b"const okEl = document.getElementById('dynamic-row');\n"
            b"const listEl = document.getElementById('cart-list');\n"
            b"const missingBtn = document.getElementById('checkout-btn');\n"
            b"const missingPanel = document.querySelector('#summary-box');\n"
            b"console.log(okEl, listEl, missingBtn, missingPanel);\n"
        )
        l1, l2 = verify_compositional_links(
            {"index.html": index_html, "app.js": bad_js},
            "app.js",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertFalse(l2.passed)
        joined = "\n".join(l2.issues)
        self.assertIn("checkout-btn", joined)
        self.assertIn("summary-box", joined)
        self.assertNotIn("'dynamic-row' queried", joined)
        self.assertIn("cart-list", joined)
        self.assertIn("add-btn", joined)

    def test_css_hex_colors_and_dynamic_ids_allowed_while_main_overflow_caught(self) -> None:
        index_html = (
            b"<!DOCTYPE html>\n"
            b"<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>\n"
            b"<body><main id=\"shell\"><h1>Board</h1><div id=\"board\"></div></main></body></html>\n"
        )
        bad_css = (
            b"body {\n"
            b"  color: #fff;\n"
            b"  background: linear-gradient(90deg, #112233, #abcdef);\n"
            b"}\n"
            b"a[href=\"#ignored-anchor\"] { color: #09f; }\n"
            b".card { box-sizing: border-box; }\n"
            b"main {\n"
            b"  max-width: 720px;\n"
            b"  padding: 24px;\n"
            b"}\n"
            b"#board { border: 1px solid #ccc; }\n"
            b"@media (max-width: 600px) {\n"
            b"  #future-js-card-id { background-color: #fafafa; }\n"
            b"}\n"
        )
        l1, l2 = verify_compositional_links(
            {"index.html": index_html, "styles.css": bad_css},
            "styles.css",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertFalse(l2.passed)
        joined = "\n".join(l2.issues)
        self.assertNotIn("#future-js-card-id", joined)
        self.assertIn("box-sizing: border-box", joined)
        for hex_token in ("#fff", "#112233", "#abcdef", "#09f", "#ccc", "#fafafa", "#ignored-anchor"):
            self.assertNotIn(f"'{hex_token}'", joined)

        # CSS `#id` selectors targeting dynamically created JS elements pass before `app.js` exists.
        _, l2_future_id = verify_compositional_links(
            {"index.html": index_html, "styles.css": b"#future-id { color: #123; }\n"},
            "styles.css",
        )
        self.assertTrue(l2_future_id.passed, l2_future_id.issues)

    def test_js_asi_iife_template_literal_and_postfix_division_boundaries(self) -> None:
        iife_model = (
            b"(function () {\n"
            b"  function nextState(items, sku) {\n"
            b"    let idx = 0;\n"
            b"    const half = idx++ / 2 + items.length / 2;\n"
            b"    return half >= 0 ? items.concat([sku]) : items;\n"
            b"  }\n"
            b"  globalThis.Cart = { nextState };\n"
            b"})();\n"
        )
        cert = extract_artifact_certificate("cart.js", iife_model)
        self.assertEqual(cert.namespaces, ("Cart",))
        self.assertEqual(cert.exports, ("Cart.nextState",))
        self.assertEqual(cert.pure_functions, ("Cart.nextState",))

        index_html = b"<div id=\"present\"></div>\n"
        asi_app = (
            b"let items = []\n"
            b"const msg = `${document.getElementById('missing-in-tpl')}`\n"
            b"console.log(msg)\n"
            b"Cart.nextState(items, 'pear')\n"
        )
        l1, l2 = verify_compositional_links(
            {"index.html": index_html, "cart.js": iife_model, "app.js": asi_app},
            "app.js",
        )
        self.assertTrue(l1.passed, l1.issues)
        self.assertFalse(l2.passed)
        joined = "\n".join(l2.issues)
        self.assertIn("Pure function 'Cart.nextState(...)'", joined)
        self.assertIn("missing-in-tpl", joined)

    def test_valid_multi_file_python_and_web_bundles_pass_cleanly(self) -> None:
        py_bundle = {
            "discount.py": (
                b"def apply_rate(amount, rate=0.05):\n"
                b"    return round(amount * (1.0 - rate), 2)\n"
            ),
            "quote.py": (
                b"from discount import apply_rate\n\n"
                b"def build_quote(items, vip=False):\n"
                b"    subtotal = sum(items)\n"
                b"    total = apply_rate(subtotal, 0.15 if vip else 0.05)\n"
                b"    return {'subtotal': subtotal, 'total': total}\n"
            ),
        }
        for target in py_bundle:
            l1, l2 = verify_compositional_links(py_bundle, target)
            self.assertEqual((l1.passed, l2.passed), (True, True), (target, l1.issues, l2.issues))

        web_bundle = {
            "index.html": (
                b"<!DOCTYPE html>\n"
                b"<html lang=\"en\">\n"
                b"<head>\n"
                b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
                b"  <link rel=\"stylesheet\" href=\"styles.css\">\n"
                b"  <script src=\"cart.js\" defer></script>\n"
                b"  <script src=\"app.js\" defer></script>\n"
                b"</head>\n"
                b"<body>\n"
                b"  <main id=\"app\">\n"
                b"    <h1>Cart</h1>\n"
                b"    <label for=\"sku\">Item</label>\n"
                b"    <input id=\"sku\" type=\"text\">\n"
                b"    <button id=\"add-btn\" type=\"button\">Add</button>\n"
                b"    <ul id=\"items-list\"></ul>\n"
                b"  </main>\n"
                b"</body>\n"
                b"</html>\n"
            ),
            "styles.css": (
                b"*, *::before, *::after { box-sizing: border-box; }\n"
                b"main { max-width: 640px; padding: 16px; background: #ffffff; }\n"
                b"#app { color: #222222; }\n"
                b"#add-btn:hover { background: #0055cc; color: #fff; }\n"
            ),
            "cart.js": (
                b"globalThis.Cart = {\n"
                b"  change(items, sku, delta = 1) {\n"
                b"    return [...items, { sku, delta }];\n"
                b"  }\n"
                b"};\n"
            ),
            "app.js": (
                b"let items = [];\n"
                b"const input = document.getElementById('sku');\n"
                b"const btn = document.getElementById('add-btn');\n"
                b"const list = document.querySelector('#items-list');\n"
                b"btn.addEventListener('click', () => {\n"
                b"  items = globalThis.Cart.change(items, input.value, 1);\n"
                b"  list.textContent = String(items.length);\n"
                b"});\n"
            ),
        }
        for target in web_bundle:
            l1, l2 = verify_compositional_links(web_bundle, target)
            self.assertEqual((l1.passed, l2.passed), (True, True), (target, l1.issues, l2.issues))


class LinkerV3LanguageAndCompositionalInvariantsTests(unittest.TestCase):
    def test_python_comprehension_lexical_scope_and_sequential_binding(self) -> None:
        # 1) Comprehension referencing a local variable only bound in a LATER statement -> caught!
        later_bound_src = (
            b"def post_entry(lines):\n"
            b"    if len(set(account_code for _, _, _ in lines)) != len(lines):\n"
            b"        raise ValueError('duplicate')\n"
            b"    for account_code, side, amt in lines:\n"
            b"        pass\n"
        )
        l1_post, _ = verify_compositional_links({"ledger.py": later_bound_src}, "ledger.py")
        self.assertFalse(l1_post.passed)
        joined_post = "\n".join(l1_post.issues)
        self.assertIn("'account_code'", joined_post)
        self.assertIn("comprehension", joined_post)
        self.assertIn("line 2", joined_post)

        # 2) Comprehension target does NOT leak into enclosing scope (even if bound again later).
        leaked_comp_target = (
            b"def collect_codes(lines):\n"
            b"    codes = [account_code for account_code, _ in lines]\n"
            b"    first = account_code\n"
            b"    for account_code, _ in lines:\n"
            b"        pass\n"
            b"    return codes, first\n"
        )
        l1_leak, _ = verify_compositional_links({"ledger.py": leaked_comp_target}, "ledger.py")
        self.assertFalse(l1_leak.passed)
        self.assertTrue(any("'account_code'" in msg and "line 3" in msg for msg in l1_leak.issues), l1_leak.issues)

        # 3) Out-of-order multi-clause comprehension (`row` used in iter before binding) -> caught!
        bad_multiclause = (
            b"def flatten(grid):\n"
            b"    return [cell for cell in row for row in grid]\n"
        )
        l1_mc, _ = verify_compositional_links({"grid.py": bad_multiclause}, "grid.py")
        self.assertFalse(l1_mc.passed)
        self.assertTrue(any("'row'" in msg for msg in l1_mc.issues), l1_mc.issues)

        # 4) False-positive checks: nested closures, late module defs, multi-clause/nested comps,
        #    PEP 572 walrus `:=` binding into enclosing scope, same target name reused in later loop,
        #    property setters, and implicit dunders must ALL pass!
        valid_complex_py = (
            b"from __future__ import annotations\n\n"
            b"def outer(grid: list[list[int]], scale: int = 2) -> tuple[list[int], int, str]:\n"
            b"    offset = scale + 1\n"
            b"    def closure_helper(val: int) -> int:\n"
            b"        return (val + offset) * later_module_factor()\n\n"
            b"    flattened = [\n"
            b"        closure_helper(cell)\n"
            b"        for row in grid\n"
            b"        if row\n"
            b"        for cell in row\n"
            b"        if cell > 0\n"
            b"    ]\n"
            b"    nested_matrix = [[c + offset for c in r] for r in grid]\n"
            b"    dict_comp = {idx: (half := v // 2) for idx, v in enumerate(flattened) if v >= 2}\n"
            b"    reused = [row_item for row_item in flattened]\n"
            b"    for row_item in flattened:\n"
            b"        pass\n"
            b"    meta = f'{__name__}:{__package__}:{__doc__}:{len(nested_matrix)}:{len(dict_comp)}:{len(reused)}'\n"
            b"    return flattened, half, meta\n\n"
            b"class Box:\n"
            b"    RAW = (1, 2, 3)\n"
            b"    DOUBLED = [x * 2 for x in RAW]\n"
            b"    def __init__(self, v: int) -> None:\n"
            b"        self._v = v\n"
            b"    @property\n"
            b"    def value(self) -> int:\n"
            b"        return self._v\n"
            b"    @value.setter\n"
            b"    def value(self, nxt: int) -> None:\n"
            b"        self._v = nxt\n\n"
            b"def later_module_factor() -> int:\n"
            b"    return 3\n"
        )
        l1_ok, l2_ok = verify_compositional_links({"valid_py.py": valid_complex_py}, "valid_py.py")
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_python_tautological_comparison_check_and_impure_call_exclusions(self) -> None:
        buggy_py = (
            b"def verify_balanced(lines):\n"
            b"    if sum(amount_cents for _, _, amount_cents in lines) != sum(amount_cents for _, _, amount_cents in lines):\n"
            b"        raise ValueError('unbalanced')\n"
            b"    if len(lines) < len(lines):\n"
            b"        return False\n"
            b"    return lines[0] == lines[0]\n"
        )
        l1, _ = verify_compositional_links({"journal.py": buggy_py}, "journal.py")
        self.assertFalse(l1.passed)
        self.assertIn(
            "Tautological/contradictory comparison at line 2: left and right sides are identical expressions.",
            l1.issues,
        )
        self.assertIn(
            "Tautological/contradictory comparison at line 4: left and right sides are identical expressions.",
            l1.issues,
        )
        self.assertIn(
            "Tautological/contradictory comparison at line 6: left and right sides are identical expressions.",
            l1.issues,
        )

        # Impure / stateful calls and distinct comparisons must NOT be flagged.
        valid_py = (
            b"def check_stream(queue, iterator, fh, lines):\n"
            b"    same_pop = queue.pop() == queue.pop()\n"
            b"    same_next = next(iterator) == next(iterator)\n"
            b"    same_chunk = fh.read(4) == fh.read(4)\n"
            b"    debits = sum(a for s, a in lines if s == 'D') == sum(a for s, a in lines if s == 'C')\n"
            b"    return same_pop and same_next and same_chunk and debits\n"
        )
        l1_ok, l2_ok = verify_compositional_links({"stream_check.py": valid_py}, "stream_check.py")
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_js_builtin_constructor_shadowing_and_undeclared_bare_calls(self) -> None:
        # 3a) Destructuring standard ECMAScript constructors/objects from require(...) -> caught!
        shadow_js = (
            b"const { Map, Set, promisify } = require('util');\n"
            b"const cache = new Map();\n"
            b"module.exports = { cache, Set, promisify };\n"
        )
        l1_sh, _ = verify_compositional_links({"cache.js": shadow_js}, "cache.js")
        self.assertFalse(l1_sh.passed)
        self.assertIn(
            "Destructuring 'Map' from require(...) shadows standard JS global 'Map' with an incompatible/undefined binding; use global 'Map' directly.",
            l1_sh.issues,
        )
        self.assertIn(
            "Destructuring 'Set' from require(...) shadows standard JS global 'Set' with an incompatible/undefined binding; use global 'Set' directly.",
            l1_sh.issues,
        )

        # 3b) Undeclared bare function calls (`isNumber`, `isObject`, and property-key in rename destructuring) -> caught!
        validators_js = (
            b"function isString(v) { return typeof v === 'string'; }\n"
            b"function isArray(v) { return Array.isArray(v); }\n"
            b"function isObject(v) { return v !== null && typeof v === 'object'; }\n"
            b"function isNumber(v) { return typeof v === 'number' && !Number.isNaN(v); }\n"
            b"module.exports = { isString, isArray, isObject, isNumber };\n"
        )
        pool_js = (
            b"const { isString, isArray, isObject: checkObj } = require('./validators');\n"
            b"function createPool(maxWorkers, meta) {\n"
            b"  if (!isNumber(maxWorkers)) throw new TypeError('bad workers');\n"
            b"  if (!isObject(meta)) throw new TypeError('used prop key instead of checkObj');\n"
            b"  return { ok: isString('x') && isArray([]) && checkObj({}) };\n"
            b"}\n"
            b"module.exports = { createPool };\n"
        )
        l1_pool, _ = verify_compositional_links(
            {"validators.js": validators_js, "pool.js": pool_js},
            "pool.js",
        )
        self.assertFalse(l1_pool.passed)
        self.assertIn(
            "Undeclared function call 'isNumber(...)' in 'pool.js': 'isNumber' is never defined or imported in this module.",
            l1_pool.issues,
        )
        self.assertIn(
            "Undeclared function call 'isObject(...)' in 'pool.js': 'isObject' is never defined or imported in this module.",
            l1_pool.issues,
        )
        self.assertFalse(any("'checkObj'" in msg for msg in l1_pool.issues), l1_pool.issues)

        # False-positive checks: object method shorthand `{ render() {} }`, class methods,
        # `{ a: localA }` destructuring, parameter destructuring with default arrows,
        # standard JS/DOM/Node globals, and upstream `globalThis` namespaces must ALL pass!
        upstream_ns_js = b"globalThis.SharedBus = function SharedBus(evt) { return evt; };\n"
        rich_valid_js = (
            b"const { URL } = require('node:url');\n"
            b"const api = { a: (x) => x + 1, nested: { fn: (y) => y * 2 } };\n"
            b"const { a: localA, c = 1, nested: { fn: localFn = (z) => z } } = api;\n"
            b"function execute(seed, { onStep: stepFn = (v) => v } = {}, [firstHook = () => 0] = [], ...rest) {\n"
            b"  const view = {\n"
            b"    render(state) {\n"
            b"      return stepFn(localA(state) + localFn(c) + firstHook() + rest.length);\n"
            b"    },\n"
            b"    async refresh(cb = () => 1) {\n"
            b"      return await Promise.resolve(cb());\n"
            b"    }\n"
            b"  };\n"
            b"  class Widget {\n"
            b"    constructor(el) { this.el = el; }\n"
            b"    mount(transform) { return transform(this.el); }\n"
            b"  }\n"
            b"  const singleArrow = item => item(seed);\n"
            b"  try {\n"
            b"    const u = new URL('https://example.com');\n"
            b"    const cloned = structuredClone({ n: parseInt('42', 10), u: u.href });\n"
            b"    SharedBus(new CustomEvent('ready'));\n"
            b"    return view.render(cloned.n) + new Widget(seed).mount(x => x) + singleArrow(x => x);\n"
            b"  } catch (errHandler) {\n"
            b"    return typeof errHandler === 'function' ? errHandler() : 0;\n"
            b"  }\n"
            b"}\n"
            b"module.exports = { execute };\n"
        )
        l1_valid, l2_valid = verify_compositional_links(
            {"bus.js": upstream_ns_js, "widget.js": rich_valid_js},
            "widget.js",
        )
        self.assertTrue(l1_valid.passed, l1_valid.issues)
        self.assertTrue(l2_valid.passed, l2_valid.issues)

    def test_html_incremental_vs_whole_project_asset_inclusion_and_script_order(self) -> None:
        html_shell_only = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <link rel=\"stylesheet\" href=\"./styles.css\">\n"
            b"  <script defer src=\"./model.js\"></script>\n"
            b"  <script defer src=\"./app.js\"></script>\n"
            b"</head>\n"
            b"<body><main><h1>Budget</h1><div id=\"out\"></div></main></body>\n"
            b"</html>\n"
        )
        # 1) Incremental leaf build when ONLY index.html is in files_map -> passes cleanly!
        l1_inc, l2_inc = verify_compositional_links({"index.html": html_shell_only}, "index.html")
        self.assertTrue(l1_inc.passed, l1_inc.issues)
        self.assertTrue(l2_inc.passed, l2_inc.issues)

        styles_css = b"* { box-sizing: border-box; }\nmain { max-width: 600px; padding: 12px; }\n"
        model_js = (
            b"globalThis.EnvelopeModel = {\n"
            b"  parseCents(raw) { return Number(raw) * 100; },\n"
            b"  formatCents(c) { return '$' + (c / 100).toFixed(2); }\n"
            b"};\n"
        )
        app_js = (
            b"const out = document.getElementById('out');\n"
            b"out.textContent = EnvelopeModel.formatCents(EnvelopeModel.parseCents('5'));\n"
        )

        # 2) Whole-project with `./` normalized links and topological script order -> passes cleanly!
        l1_full_ok, l2_full_ok = verify_compositional_links(
            {
                "index.html": html_shell_only,
                "styles.css": styles_css,
                "model.js": model_js,
                "app.js": app_js,
            },
            "index.html",
        )
        self.assertTrue(l1_full_ok.passed, l1_full_ok.issues)
        self.assertTrue(l2_full_ok.passed, l2_full_ok.issues)

        # 3) Missing <link> for styles.css and missing <script> for model.js -> caught in Layer 2!
        html_missing_assets = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <script defer src=\"app.js\"></script>\n"
            b"</head>\n"
            b"<body><main><h1>Budget</h1><div id=\"out\"></div></main></body>\n"
            b"</html>\n"
        )
        l1_miss, l2_miss = verify_compositional_links(
            {
                "index.html": html_missing_assets,
                "styles.css": styles_css,
                "model.js": model_js,
                "app.js": app_js,
            },
            "index.html",
        )
        self.assertTrue(l1_miss.passed, l1_miss.issues)
        self.assertFalse(l2_miss.passed)
        self.assertIn(
            'HTML entry \'index.html\' is missing <link rel="stylesheet" href="styles.css">.',
            l2_miss.issues,
        )
        self.assertIn(
            'HTML entry \'index.html\' is missing <script defer src="model.js"></script>.',
            l2_miss.issues,
        )

        # 4) Reversed script order (`app.js` before `model.js`) -> caught in Layer 2!
        html_wrong_order = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            b"  <script defer src=\"app.js\"></script>\n"
            b"  <script defer src=\"model.js\"></script>\n"
            b"</head>\n"
            b"<body><main><h1>Budget</h1><div id=\"out\"></div></main></body>\n"
            b"</html>\n"
        )
        l1_ord, l2_ord = verify_compositional_links(
            {
                "index.html": html_wrong_order,
                "styles.css": styles_css,
                "model.js": model_js,
                "app.js": app_js,
            },
            "index.html",
        )
        self.assertTrue(l1_ord.passed, l1_ord.issues)
        self.assertFalse(l2_ord.passed)
        self.assertIn(
            'Script load order error in \'index.html\': \'app.js\' references \'EnvelopeModel\' from \'model.js\', so <script defer src="model.js"> must appear before <script defer src="app.js">.',
            l2_ord.issues,
        )

    def test_js_duplicate_reimplementation_of_upstream_globalthis_exports(self) -> None:
        model_js = (
            b"globalThis.EnvelopeModel = {\n"
            b"  parseCents(raw) { return Math.round(Number(raw) * 100); },\n"
            b"  formatCents(cents) { return '$' + (cents / 100).toFixed(2); },\n"
            b"  allocate(total, pct) { return Math.floor((total * pct) / 100); }\n"
            b"};\n"
        )
        dup_app_js = (
            b"document.addEventListener('DOMContentLoaded', () => {\n"
            b"  function parseCents(raw) {\n"
            b"    return parseInt(raw, 10) * 100;\n"
            b"  }\n"
            b"  function formatCents(cents) {\n"
            b"    return String(cents);\n"
            b"  }\n"
            b"  const share = globalThis.EnvelopeModel.allocate(parseCents('10'), 50);\n"
            b"  console.log(formatCents(share));\n"
            b"});\n"
        )
        l1_dup, l2_dup = verify_compositional_links(
            {"model.js": model_js, "app.js": dup_app_js},
            "app.js",
        )
        self.assertTrue(l1_dup.passed, l1_dup.issues)
        self.assertFalse(l2_dup.passed)
        self.assertIn(
            "Duplicate re-implementation in 'app.js': local function(s) 'parseCents', 'formatCents' duplicate upstream 'EnvelopeModel' exports without calling 'EnvelopeModel'. Remove the duplicate function definitions and call 'EnvelopeModel.parseCents(...)' instead.",
            l2_dup.issues,
        )

        # Delegating wrappers that DO call `EnvelopeModel.<method>(...)` must NOT false-positive.
        delegating_app_js = (
            b"function parseCents(raw) { return globalThis.EnvelopeModel.parseCents(raw); }\n"
            b"function formatCents(cents) { return EnvelopeModel.formatCents(cents); }\n"
            b"console.log(formatCents(parseCents('12.34')));\n"
        )
        l1_del, l2_del = verify_compositional_links(
            {"model.js": model_js, "app.js": delegating_app_js},
            "app.js",
        )
        self.assertTrue(l1_del.passed, l1_del.issues)
        self.assertTrue(l2_del.passed, l2_del.issues)

        # A sibling namespace module exporting its OWN `globalThis.LedgerModel` methods must NOT false-positive.
        sibling_model_js = (
            b"function parseCents(raw) { return Number(raw); }\n"
            b"function formatCents(cents) { return String(cents); }\n"
            b"globalThis.LedgerModel = { parseCents, formatCents };\n"
        )
        l1_sib, l2_sib = verify_compositional_links(
            {"model.js": model_js, "ledger_model.js": sibling_model_js},
            "ledger_model.js",
        )
        self.assertTrue(l1_sib.passed, l1_sib.issues)
        self.assertTrue(l2_sib.passed, l2_sib.issues)

    def test_html_parent_container_overwrite_caught_and_leaf_or_dynamic_updates_allowed(self) -> None:
        budget_html = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <base href=\"./\">\n"
            b"  <meta charset=\"utf-8\">\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            b"  <script defer src=\"app.js\"></script>\n"
            b"</head>\n"
            b"<body>\n"
            b"  <main>\n"
            b"    <h1>Budget<wbr>Envelopes</h1>\n"
            b"    <div id=\"void-banner\"><img id=\"logo-img\" src=\"logo.png\" alt=\"Logo\"><br><hr></div>\n"
            b"    <map name=\"m\"><area shape=\"default\" href=\"#\"></map>\n"
            b"    <table><colgroup><col span=\"1\"></colgroup><tbody><tr><td>Cell</td></tr></tbody></table>\n"
            b"    <object data=\"x\"><param name=\"p\" value=\"1\"></object>\n"
            b"    <embed src=\"clip.swf\">\n"
            b"    <video><source src=\"v.mp4\"><track kind=\"captions\" src=\"c.vtt\"></video>\n"
            b"    <div id=\"plain-banner\"><input type=\"hidden\" value=\"1\"><hr></div>\n"
            b"    <label for=\"amount-input\">Amount</label>\n"
            b"    <input id=\"amount-input\" type=\"number\">\n"
            b"    <hr>\n"
            b"    <div id=\"budget-status\" aria-live=\"polite\">\n"
            b"      <span id=\"total-spent\">$0.00</span>\n"
            b"      <br>\n"
            b"      <span id=\"remaining-budget\">$1000.00</span>\n"
            b"      <span id=\"over-cap-count\">0</span>\n"
            b"    </div>\n"
            b"    <div id=\"board\">\n"
            b"      <section id=\"col-todo\"></section>\n"
            b"      <section id=\"col-doing\"></section>\n"
            b"      <section id=\"col-done\"></section>\n"
            b"    </div>\n"
            b"    <ul id=\"tx-list\"></ul>\n"
            b"    <ul id=\"notes-list\"><li class=\"empty\">No notes yet</li></ul>\n"
            b"  </main>\n"
            b"</body>\n"
            b"</html>\n"
        )

        # 1) Variable `.textContent =`, direct `getElementById(...).innerHTML = ''`,
        #    `querySelector('#...').innerText =`, and `.replaceChildren(...)` are all caught with exact line numbers!
        destructive_app_js = (
            b"const budgetStatus = document.getElementById('budget-status');\n"
            b"const board = document.querySelector('#board');\n"
            b"budgetStatus.textContent = 'Spent: $10.00';\n"
            b"document.getElementById('budget-status').innerHTML = '';\n"
            b"document.querySelector('#budget-status').innerText = 'Reset';\n"
            b"board.innerHTML = '';\n"
            b"budgetStatus.replaceChildren();\n"
        )
        l1_bad, l2_bad = verify_compositional_links(
            {"index.html": budget_html, "app.js": destructive_app_js},
            "app.js",
        )
        self.assertTrue(l1_bad.passed, l1_bad.issues)
        self.assertFalse(l2_bad.passed)
        self.assertEqual(
            l2_bad.issues,
            (
                "Destructive DOM container overwrite in 'app.js' at line 3: assigning '.textContent' on '#budget-status' destroys its static child element(s) ('#total-spent', '#remaining-budget', '#over-cap-count'); update those child elements directly instead.",
                "Destructive DOM container overwrite in 'app.js' at line 4: assigning '.innerHTML' on '#budget-status' destroys its static child element(s) ('#total-spent', '#remaining-budget', '#over-cap-count'); update those child elements directly instead.",
                "Destructive DOM container overwrite in 'app.js' at line 5: assigning '.innerText' on '#budget-status' destroys its static child element(s) ('#total-spent', '#remaining-budget', '#over-cap-count'); update those child elements directly instead.",
                "Destructive DOM container overwrite in 'app.js' at line 6: assigning '.innerHTML' on '#board' destroys its static child element(s) ('#col-todo', '#col-doing', '#col-done'); update those child elements directly instead.",
                "Destructive DOM container overwrite in 'app.js' at line 7: assigning '.replaceChildren' on '#budget-status' destroys its static child element(s) ('#total-spent', '#remaining-budget', '#over-cap-count'); update those child elements directly instead.",
            ),
        )

        # 2) Partial `.innerHTML` recreating only `#total-spent` flags ONLY the missing static children.
        partial_inner_html_js = (
            b"const statusEl = document.querySelector('#budget-status');\n"
            b"statusEl.innerHTML = '<span id=\"total-spent\">$12.00</span>';\n"
        )
        l1_part, l2_part = verify_compositional_links(
            {"index.html": budget_html, "app.js": partial_inner_html_js},
            "app.js",
        )
        self.assertTrue(l1_part.passed, l1_part.issues)
        self.assertFalse(l2_part.passed)
        self.assertEqual(
            l2_part.issues,
            (
                "Destructive DOM container overwrite in 'app.js' at line 2: assigning '.innerHTML' on '#budget-status' destroys its static child element(s) ('#remaining-budget', '#over-cap-count'); update those child elements directly instead.",
            ),
        )

        # 3) Zero-false-positive verification:
        #    - Void tags (`<input id="amount-input">`, `<img id="logo-img">`, `<meta>`, `<link>`, `<hr>`, `<br>`, `<wbr>`, `<base>`)
        #      never linger on the open-element stack.
        #    - Leaf `#id` updates (`totalSpent.textContent = '$10.00'`) pass cleanly.
        #    - Dynamic list containers with NO static `#id` children (`txList.innerHTML = ''`, `notesList.replaceChildren()`) pass cleanly.
        #    - `.innerHTML = ...` that DOES recreate all child `#id` elements passes cleanly.
        #    - Comparisons (`===`, `==`, `!=`, `!==`), descendant `querySelector('#budget-status span')`,
        #      shadowed parameters, sibling local scopes, and reassigned `let` bindings pass cleanly.
        valid_app_js = (
            b"const budgetStatus = document.getElementById('budget-status');\n"
            b"const totalSpent = document.getElementById('total-spent');\n"
            b"const remainingBudget = document.querySelector('#remaining-budget');\n"
            b"const overCapCount = document.getElementById('over-cap-count');\n"
            b"const txList = document.getElementById('tx-list');\n"
            b"const notesList = document.querySelector('#notes-list');\n"
            b"const plainBanner = document.getElementById('plain-banner');\n"
            b"const board = document.getElementById('board');\n"
            b"\n"
            b"if (budgetStatus.textContent !== '' && budgetStatus.innerHTML != '' && budgetStatus.textContent == 'x' || budgetStatus.textContent === 'y') {\n"
            b"  budgetStatus.classList.add('ready');\n"
            b"}\n"
            b"totalSpent.textContent = '$10.00';\n"
            b"remainingBudget.innerText = '$990.00';\n"
            b"overCapCount.textContent = '1';\n"
            b"txList.innerHTML = '';\n"
            b"notesList.replaceChildren();\n"
            b"plainBanner.textContent = 'Updated banner after void tags';\n"
            b"\n"
            b"const firstBadge = document.querySelector('#budget-status span');\n"
            b"if (firstBadge) firstBadge.textContent = '$10.00';\n"
            b"\n"
            b"board.innerHTML = `\n"
            b"  <section id=\"col-todo\">Todo</section>\n"
            b"  <section id=\"col-doing\">Doing</section>\n"
            b"  <section id=\"col-done\">Done</section>\n"
            b"`;\n"
            b"\n"
            b"function setNodeLabel(budgetStatus, label) {\n"
            b"  budgetStatus.textContent = label;\n"
            b"}\n"
            b"function buildRow() {\n"
            b"  const el = document.createElement('li');\n"
            b"  el.textContent = 'Groceries';\n"
            b"  return el;\n"
            b"}\n"
            b"let target = document.getElementById('budget-status');\n"
            b"target = document.getElementById('total-spent');\n"
            b"target.textContent = '$25.00';\n"
            b"setNodeLabel(buildRow(), 'Groceries');\n"
        )
        l1_ok, l2_ok = verify_compositional_links(
            {"index.html": budget_html, "styles.css": b"* { box-sizing: border-box; }\n", "app.js": valid_app_js},
            "app.js",
        )
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_python_stale_for_loop_variable_in_comprehension_and_zero_fp_boundaries(self) -> None:
        # 1) Exact live 3B `journal.py` bug: exhausted `for` loop variable read inside generator expression.
        stale_gen_src = (
            b"def post_entry(ledger, accounts, tx_id, lines):\n"
            b"    for account_code, side, amount_cents in lines:\n"
            b"        if side not in ('DEBIT', 'CREDIT'):\n"
            b"            raise ValueError()\n"
            b"    total_debits = sum(amount_cents for _, _, amount_cents in lines if side == 'DEBIT')\n"
            b"    return total_debits\n"
        )
        l1_bad, _ = verify_compositional_links({"journal.py": stale_gen_src}, "journal.py")
        self.assertFalse(l1_bad.passed)
        self.assertEqual(
            l1_bad.issues,
            (
                "Stale loop variable 'side' read inside comprehension at line 5: 'side' retains only the final value from an earlier 'for' loop (bind 'side' in the comprehension target instead of '_').",
            ),
        )

        # 2) Inner-loop `break` does NOT exit outer `for` loop; list/set/dict comps & async for also caught.
        stale_comp_variants = (
            b"async def summarize_async(stream, lines):\n"
            b"    async for code, side, amt in stream:\n"
            b"        for ch in code:\n"
            b"            if ch == ':':\n"
            b"                break\n"
            b"    by_code = {c: amt for c, _, _ in lines if side == 'CREDIT'}\n"
            b"    side = [a for _, _, a in lines if side == 'DEBIT']\n"
            b"    return by_code, side\n"
        )
        l1_var, _ = verify_compositional_links({"journal_async.py": stale_comp_variants}, "journal_async.py")
        self.assertFalse(l1_var.passed)
        self.assertEqual(
            l1_var.issues,
            (
                "Stale loop variable 'amt' read inside comprehension at line 6: 'amt' retains only the final value from an earlier 'for' loop (bind 'amt' in the comprehension target instead of '_').",
                "Stale loop variable 'side' read inside comprehension at line 6: 'side' retains only the final value from an earlier 'for' loop (bind 'side' in the comprehension target instead of '_').",
                "Stale loop variable 'side' read inside comprehension at line 7: 'side' retains only the final value from an earlier 'for' loop (bind 'side' in the comprehension target instead of '_').",
            ),
        )

        # 3) Valid `for item in items: if match(item): break` search pattern -> NOT flagged!
        search_break_src = (
            b"def match(x):\n"
            b"    return x > 0\n\n"
            b"def related_after_search(items, candidates):\n"
            b"    for item in items:\n"
            b"        if match(item):\n"
            b"            break\n"
            b"    return [c for c in candidates if c == item]\n"
        )
        l1_brk, l2_brk = verify_compositional_links({"search.py": search_break_src}, "search.py")
        self.assertTrue(l1_brk.passed, l1_brk.issues)
        self.assertTrue(l2_brk.passed, l2_brk.issues)

        # 4) Valid nested comprehension INSIDE an active outer `for` loop, plus params/globals/imports/
        #    Assign/AnnAssign/AugAssign/NamedExpr/`with`/`except` bindings -> NOT flagged!
        valid_active_and_bound_src = (
            b"import math\n"
            b"CREDIT_LABEL = 'CREDIT'\n\n"
            b"def compute_totals(lines, default_side='DEBIT'):\n"
            b"    for side in ('DEBIT', 'CREDIT'):\n"
            b"        pass\n"
            b"    totals = {}\n"
            b"    for side in ('DEBIT', 'CREDIT'):\n"
            b"        total = sum(amt for _, s, amt in lines if s == side)\n"
            b"        totals[side] = total\n"
            b"    rebound = 'DEBIT'\n"
            b"    for rebound in ('DEBIT', 'CREDIT'):\n"
            b"        pass\n"
            b"    typed_tag: str = 'CREDIT'\n"
            b"    acc = 0\n"
            b"    acc += 1\n"
            b"    if (walrus_side := CREDIT_LABEL):\n"
            b"        pass\n"
            b"    checked = [\n"
            b"        math.fabs(amt)\n"
            b"        for _, s, amt in lines\n"
            b"        if s in (default_side, CREDIT_LABEL, rebound, typed_tag, walrus_side) and acc > 0\n"
            b"    ]\n"
            b"    try:\n"
            b"        with open('ledger.txt') as handle:\n"
            b"            names = [ln for ln in handle if handle is not None]\n"
            b"    except OSError as err:\n"
            b"        names = [str(err) for _ in (1,)]\n"
            b"    return totals, checked, names\n"
        )
        l1_valid, l2_valid = verify_compositional_links({"totals.py": valid_active_and_bound_src}, "totals.py")
        self.assertTrue(l1_valid.passed, l1_valid.issues)
        self.assertTrue(l2_valid.passed, l2_valid.issues)

    def test_python_alien_js_exports_flagged_and_valid_exports_dicts_allowed(self) -> None:
        alien_ident_dict_src = (
            b"def create_account(code, name):\n"
            b"    return {'code': code, 'name': name}\n\n"
            b"def account_balance(ledger, code):\n"
            b"    return ledger.get(code, 0)\n\n"
            b"exports = {\n"
            b"    create_account: create_account,\n"
            b"    account_balance: account_balance,\n"
            b"}\n"
        )
        l1_ident, _ = verify_compositional_links({"accounts.py": alien_ident_dict_src}, "accounts.py")
        self.assertFalse(l1_ident.passed)
        self.assertEqual(
            l1_ident.issues,
            (
                "JavaScript-style 'exports' assignment at line 7 in Python module 'accounts.py'; Python modules export top-level functions/classes directly without 'exports = {...}'.",
            ),
        )

        alien_module_exports_src = (
            b"def create_account(code):\n"
            b"    return code\n\n"
            b"module.exports = {'create_account': create_account}\n"
        )
        l1_mod, _ = verify_compositional_links({"accounts.py": alien_module_exports_src}, "accounts.py")
        self.assertFalse(l1_mod.passed)
        self.assertIn(
            "JavaScript-style 'exports' assignment at line 4 in Python module 'accounts.py'; Python modules export top-level functions/classes directly without 'exports = {...}'.",
            l1_mod.issues,
        )

        # Valid Python string-keyed `exports = {"csv": handle_csv}` and empty dict `exports = {}` -> NOT flagged!
        valid_exports_src = (
            b"def handle_csv(rows):\n"
            b"    return ','.join(rows)\n\n"
            b"exports = {\"csv\": handle_csv}\n"
        )
        l1_ok, l2_ok = verify_compositional_links({"formatters.py": valid_exports_src}, "formatters.py")
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

        empty_exports_src = b"exports = {}\n"
        l1_empty_dict, l2_empty_dict = verify_compositional_links(
            {"registry.py": empty_exports_src},
            "registry.py",
        )
        self.assertTrue(l1_empty_dict.passed, l1_empty_dict.issues)
        self.assertTrue(l2_empty_dict.passed, l2_empty_dict.issues)


class LinkerV6Run13RegressionAndBoundaryTests(unittest.TestCase):
    def test_html_script_load_order_ignores_local_param_and_non_exported_global_state(self) -> None:
        index_html = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            b"  <script defer src=\"model.js\"></script>\n"
            b"  <script defer src=\"ledger_model.js\"></script>\n"
            b"  <script defer src=\"app.js\"></script>\n"
            b"</head>\n"
            b"<body><main><h1>Budget Envelopes</h1><div id=\"summary\"></div></main></body>\n"
            b"</html>\n"
        )
        styles_css = b"* { box-sizing: border-box; }\nmain { max-width: 720px; padding: 16px; }\n"
        model_js = (
            b"globalThis.EnvelopeModel = {\n"
            b"  parseCents(raw) { return Math.round(Number(raw) * 100); }\n"
            b"};\n"
        )
        ledger_model_js = (
            b"function addExpense(items, id, title, category, cents) {\n"
            b"  return items.concat([{ id, title, category, cents }]);\n"
            b"}\n"
            b"function passthrough(items) {\n"
            b"  return items;\n"
            b"}\n"
            b"function nestedCount(state) {\n"
            b"  return state\n"
            b"    .items.slice(0);\n"
            b"}\n"
            b"function injectedHelper(EnvelopeModel) {\n"
            b"  return EnvelopeModel.parseCents('1');\n"
            b"}\n"
            b"globalThis.LedgerModel = { addExpense, passthrough, nestedCount, injectedHelper };\n"
        )
        app_js = (
            b"globalThis.EnvelopeModel.items = [];\n"
            b"globalThis.items = [];\n"
            b"const next = globalThis.LedgerModel.addExpense([], 'e1', 'Groceries', 'Food', 2500);\n"
            b"document.getElementById('summary').textContent = String(next.length);\n"
        )
        bundle = {
            "index.html": index_html,
            "styles.css": styles_css,
            "model.js": model_js,
            "ledger_model.js": ledger_model_js,
            "app.js": app_js,
        }
        for path in bundle:
            l1, l2 = verify_compositional_links(bundle, path)
            self.assertTrue(l1.passed, (path, l1.issues))
            self.assertTrue(l2.passed, (path, l2.issues))

        # Genuine reversed load order (`app.js` before `ledger_model.js`, or destructuring from globalThis/window)
        # MUST still be caught in Layer 2!
        reversed_html = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head>\n"
            b"  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            b"  <link rel=\"stylesheet\" href=\"styles.css\">\n"
            b"  <script defer src=\"model.js\"></script>\n"
            b"  <script defer src=\"app.js\"></script>\n"
            b"  <script defer src=\"ledger_model.js\"></script>\n"
            b"</head>\n"
            b"<body><main><h1>Budget Envelopes</h1><div id=\"summary\"></div></main></body>\n"
            b"</html>\n"
        )
        l1_rev, l2_rev = verify_compositional_links(
            {**bundle, "index.html": reversed_html},
            "index.html",
        )
        self.assertTrue(l1_rev.passed, l1_rev.issues)
        self.assertFalse(l2_rev.passed)
        self.assertIn(
            'Script load order error in \'index.html\': \'app.js\' references \'LedgerModel\' from \'ledger_model.js\', so <script defer src="ledger_model.js"> must appear before <script defer src="app.js">.',
            l2_rev.issues,
        )

        # Destructuring `{ LedgerModel: LM } = window` before `ledger_model.js` is also caught,
        # while `{ other: items } = globalThis` does NOT match local alias `items`.
        destruct_consumer_js = (
            b"const { LedgerModel: LM } = window;\n"
            b"document.getElementById('summary').textContent = String(typeof LM.addExpense);\n"
        )
        _, l2_destruct = verify_compositional_links(
            {**bundle, "index.html": reversed_html, "app.js": destruct_consumer_js},
            "index.html",
        )
        self.assertFalse(l2_destruct.passed)
        self.assertTrue(any("LedgerModel" in msg for msg in l2_destruct.issues), l2_destruct.issues)

    def test_html_layer1_duplicate_id_detection_and_unique_id_boundaries(self) -> None:
        dup_kanban_html = (
            b"<!DOCTYPE html>\n"
            b"<html lang=\"en\">\n"
            b"<head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\"></head>\n"
            b"<body>\n"
            b"  <main>\n"
            b"    <h1 id=\"card-title\">Add a Card</h1>\n"
            b"    <label for=\"card-title\">Card Title</label>\n"
            b"    <input type=\"text\" id=\"card-title\">\n"
            b"  </main>\n"
            b"</body>\n"
            b"</html>\n"
        )
        l1_dup, _ = verify_compositional_links({"index.html": dup_kanban_html}, "index.html")
        self.assertFalse(l1_dup.passed)
        self.assertIn(
            "Duplicate HTML id attribute(s) 'card-title': every element id in an HTML document must be unique so document.getElementById(...) targets the intended element.",
            l1_dup.issues,
        )

        multi_dup_html = (
            b"<!DOCTYPE html>\n"
            b"<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>\n"
            b"<body><main><h1>Board</h1>"
            b"<div id=\"col-a\"></div><div id=\"col-b\"></div>"
            b"<section id=\"col-a\"></section><section id=\"col-a\"></section><span id=\"col-b\"></span>"
            b"</main></body></html>\n"
        )
        l1_multi, _ = verify_compositional_links({"index.html": multi_dup_html}, "index.html")
        self.assertFalse(l1_multi.passed)
        self.assertIn(
            "Duplicate HTML id attribute(s) 'col-a', 'col-b': every element id in an HTML document must be unique so document.getElementById(...) targets the intended element.",
            l1_multi.issues,
        )

        # Commented-out duplicate IDs and case-distinct IDs must NOT false-positive.
        clean_html = (
            b"<!DOCTYPE html>\n"
            b"<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>\n"
            b"<body><main>\n"
            b"  <!-- <div id=\"card-title\">commented</div> -->\n"
            b"  <h1 id=\"Card-Title\">Add a Card</h1>\n"
            b"  <label for=\"card-title\">Title</label>\n"
            b"  <input type=\"text\" id=\"card-title\">\n"
            b"</main></body></html>\n"
        )
        l1_ok, l2_ok = verify_compositional_links({"index.html": clean_html}, "index.html")
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_css_layer1_anti_zeroed_button_and_missing_focus_indicator(self) -> None:
        run13_kanban_css = (
            b"button, input, select {\n"
            b"    margin: 0;\n"
            b"    padding: 0;\n"
            b"    border: none;\n"
            b"    outline: none;\n"
            b"}\n"
        )
        l1_bad, _ = verify_compositional_links({"styles.css": run13_kanban_css}, "styles.css")
        self.assertFalse(l1_bad.passed)
        self.assertIn(
            "Accessibility/layout defect in 'styles.css': removing 'outline: none' on interactive controls without a ':focus-visible' indicator breaks keyboard focus visibility.",
            l1_bad.issues,
        )
        self.assertIn(
            "Collapsed control styling in 'styles.css': setting both 'padding: 0' and 'border: none' on 'button' collapses interactive click targets; give buttons visible padding and border.",
            l1_bad.issues,
        )

        # Universal `* { outline: 0; }` with only `border-radius` on `:focus` (no real focus ring) -> caught!
        universal_no_ring_css = (
            b"* { outline: 0; }\n"
            b"button:focus { outline: none; border-radius: 4px; }\n"
        )
        l1_univ, _ = verify_compositional_links({"app.css": universal_no_ring_css}, "app.css")
        self.assertFalse(l1_univ.passed)
        self.assertIn(
            "Accessibility/layout defect in 'app.css': removing 'outline: none' on interactive controls without a ':focus-visible' indicator breaks keyboard focus visibility.",
            l1_univ.issues,
        )

        # Valid focus replacements (`:focus-visible` outline, `:focus` box-shadow, `:focus` border-color),
        # `:focus:not(:focus-visible)`, `:disabled`, `::placeholder`, horizontal padding `0 12px`,
        # class-scoped icon buttons, and reset+theme override must ALL pass Layer 1!
        for valid_css in (
            (
                b"button, input, select { outline: none; }\n"
                b"button:focus-visible, input:focus-visible, select:focus-visible {\n"
                b"  outline: 2px solid #2563eb;\n"
                b"  outline-offset: 2px;\n"
                b"}\n"
                b"button { padding: 8px 14px; border: 1px solid #cbd5e1; }\n"
            ),
            (
                b"input, select { outline: 0; }\n"
                b"input:focus, select:focus { box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.35); }\n"
            ),
            (
                b"input { outline: none; border: 1px solid #94a3b8; }\n"
                b"input:focus { border-color: #2563eb; }\n"
            ),
            (
                b"/* button { padding: 0; border: none; outline: none; } */\n"
                b"button:focus:not(:focus-visible) { outline: none; }\n"
                b"button:disabled { outline: none; padding: 0; border: none; }\n"
                b"input::placeholder { outline: none; }\n"
                b"button { padding: 0 12px; border: none; background: #1e293b; color: #fff; }\n"
                b"button.close-icon { padding: 0; border: none; }\n"
            ),
            (
                b"button, input { padding: 0; border: none; }\n"
                b"button { padding: 0.5rem 1rem; border: 1px solid #334155; }\n"
            ),
        ):
            l1_ok, l2_ok = verify_compositional_links({"styles.css": valid_css}, "styles.css")
            self.assertTrue(l1_ok.passed, (valid_css, l1_ok.issues))
            self.assertTrue(l2_ok.passed, (valid_css, l2_ok.issues))

    def test_js_layer1_undeclared_receiver_and_object_shorthand_with_zero_fp_boundaries(self) -> None:
        # 1) Exact Run 13 `build_cli.js` defects: `fs.readFileSync` without `require('fs')`,
        #    plus un-required `path`, `os`, `child_process`, `util`, `assert`, and `JSON.stringify({ dirty })`.
        buggy_cli_js = (
            b"function runBuild(manifestPath) {\n"
            b"  const raw = fs.readFileSync(manifestPath, 'utf8');\n"
            b"  const full = path.resolve(manifestPath);\n"
            b"  const plat = os.platform();\n"
            b"  const out = child_process.execSync('echo ok');\n"
            b"  const fmt = util.format('%s', plat);\n"
            b"  assert.strictEqual(raw.length > 0, true);\n"
            b"  const dirtySet = [full, out, fmt];\n"
            b"  return JSON.stringify({ dirty });\n"
            b"}\n"
            b"module.exports = { runBuild };\n"
        )
        l1_cli, _ = verify_compositional_links({"build_cli.js": buggy_cli_js}, "build_cli.js")
        self.assertFalse(l1_cli.passed)
        for mod_name, prop_name in (
            ("fs", "readFileSync"),
            ("path", "resolve"),
            ("os", "platform"),
            ("child_process", "execSync"),
            ("util", "format"),
            ("assert", "strictEqual"),
        ):
            self.assertIn(
                f"Undeclared identifier '{mod_name}' in '{mod_name}.{prop_name}' in 'build_cli.js' (import/declare '{mod_name}' before use).",
                l1_cli.issues,
            )
        self.assertIn(
            "Undeclared identifier 'dirty' in object literal shorthand '{ dirty }' in 'build_cli.js'.",
            l1_cli.issues,
        )
        self.assertFalse(any("'dirtySet'" in msg for msg in l1_cli.issues), l1_cli.issues)

        # 2) Object literal shorthand detection across `return`, `=`, `[`, `,`, `:`, and `=> (`.
        shorthand_contexts_js = (
            b"function summarize(cards, ok) {\n"
            b"  const out = { missingWaves };\n"
            b"  const list = [{ missingRow }];\n"
            b"  const nested = { meta: { missingNested } };\n"
            b"  const tern = ok ? { cards } : { missingAlt };\n"
            b"  const mapper = (x) => ({ x, missingArrow });\n"
            b"  console.log(out, list, nested, tern, mapper(1), { missingArg });\n"
            b"  return { cards, blocked };\n"
            b"}\n"
            b"module.exports = { summarize };\n"
        )
        l1_sh, _ = verify_compositional_links({"summary.js": shorthand_contexts_js}, "summary.js")
        self.assertFalse(l1_sh.passed)
        for bad_name in (
            "missingWaves",
            "missingRow",
            "missingNested",
            "missingAlt",
            "missingArrow",
            "missingArg",
            "blocked",
        ):
            self.assertIn(
                f"Undeclared identifier '{bad_name}' in object literal shorthand '{{ {bad_name} }}' in 'summary.js'.",
                l1_sh.issues,
            )
        self.assertFalse(any("'cards'" in msg or "'x'" in msg for msg in l1_sh.issues), l1_sh.issues)

        # 3) Zero-false-positive verification:
        #    - Proper `require('node:fs')` & `{ dirtySet }` shorthand
        #    - Browser/DOM/Node ambient globals (`globalThis`, `window`, `document`, `localStorage`,
        #      `sessionStorage`, `navigator`, `location`, `history`, `performance`, `screen`, `crypto`,
        #      `process`, `module`, `exports`, `__dirname`, `__filename`, `console`, `Math`, `JSON`,
        #      `Reflect`, `Intl`, `CSS`)
        #    - Upstream `globalThis.EnvelopeModel` in `files_map`
        #    - Destructuring LHS, parameter destructuring, `for..of` destructuring with `in` in default,
        #      `switch`/`case` blocks, labeled blocks, class private fields, fluent newline `.method`, and `typeof` UMD guards.
        upstream_js = (
            b"globalThis.EnvelopeModel = {\n"
            b"  format(cents) { return String(cents); }\n"
            b"};\n"
        )
        valid_js = (
            b"const fs = require('node:fs');\n"
            b"const path = require('node:path');\n"
            b"function buildReport({ root = __dirname }, [first, { tag = ('k' in globalThis) }] = [null, {}]) {\n"
            b"  const dirtySet = [root, first, tag, __filename];\n"
            b"  let assigned = 0;\n"
            b"  ({ assigned } = { assigned: 1 });\n"
            b"  for (const { item = ('x' in window) } of [{ item: true }]) {\n"
            b"    if (!item) break;\n"
            b"  }\n"
            b"  outerLoop: {\n"
            b"    switch (process.platform) {\n"
            b"      case 'win32': {\n"
            b"        const sep = path.sep;\n"
            b"        if (sep) break outerLoop;\n"
            b"        break;\n"
            b"      }\n"
            b"      default: {\n"
            b"        break;\n"
            b"      }\n"
            b"    }\n"
            b"  }\n"
            b"  class Tracker {\n"
            b"    #cache = new Map();\n"
            b"    read(k) { return this.#cache.get(k); }\n"
            b"  }\n"
            b"  const chain = dirtySet\n"
            b"    .filter(Boolean)\n"
            b"    .map(v => String(v).trim());\n"
            b"  const globalsProbe = [\n"
            b"    typeof document !== 'undefined' ? document.title : '',\n"
            b"    typeof localStorage !== 'undefined' ? localStorage.length : 0,\n"
            b"    typeof sessionStorage !== 'undefined' ? sessionStorage.length : 0,\n"
            b"    typeof navigator !== 'undefined' ? navigator.userAgent : '',\n"
            b"    typeof location !== 'undefined' ? location.href : '',\n"
            b"    typeof history !== 'undefined' ? history.length : 0,\n"
            b"    performance.now(),\n"
            b"    typeof screen !== 'undefined' ? screen.width : 0,\n"
            b"    typeof crypto.randomUUID === 'function' ? crypto.randomUUID() : '',\n"
            b"    Math.max(1, 2),\n"
            b"    Reflect.ownKeys({ a: 1 }).length,\n"
            b"    new Intl.NumberFormat('en-US').format(10),\n"
            b"    typeof CSS !== 'undefined' ? CSS.escape('a') : '',\n"
            b"    typeof define === 'function' && define.amd ? 'amd' : 'cjs',\n"
            b"    EnvelopeModel.format(assigned + chain.length + Number(fs.existsSync('.'))),\n"
            b"    new Tracker().read('x'),\n"
            b"  ];\n"
            b"  console.log(globalsProbe.length);\n"
            b"  return JSON.stringify({ dirtySet, EnvelopeModel });\n"
            b"}\n"
            b"exports.helper = buildReport;\n"
            b"module.exports = { buildReport };\n"
        )
        # Direct un-guarded receiver usage of all ambient Browser/DOM/Node globals (no `typeof` guard!).
        browser_globals_js = (
            b"function probeAmbientGlobals() {\n"
            b"  return [\n"
            b"    globalThis.Object,\n"
            b"    window.innerWidth,\n"
            b"    document.title,\n"
            b"    localStorage.getItem('k'),\n"
            b"    sessionStorage.getItem('k'),\n"
            b"    navigator.userAgent,\n"
            b"    location.href,\n"
            b"    history.length,\n"
            b"    performance.now(),\n"
            b"    screen.width,\n"
            b"    crypto.randomUUID(),\n"
            b"    process.cwd(),\n"
            b"    console.error,\n"
            b"    Math.PI,\n"
            b"    JSON.parse('{}'),\n"
            b"    Reflect.ownKeys({}),\n"
            b"    Intl.DateTimeFormat,\n"
            b"    CSS.escape('id'),\n"
            b"    __dirname,\n"
            b"    __filename,\n"
            b"  ];\n"
            b"}\n"
            b"exports.probe = probeAmbientGlobals;\n"
            b"module.exports = { probeAmbientGlobals };\n"
        )
        l1_amb, l2_amb = verify_compositional_links(
            {"ambient.js": browser_globals_js},
            "ambient.js",
        )
        self.assertTrue(l1_amb.passed, l1_amb.issues)
        self.assertTrue(l2_amb.passed, l2_amb.issues)

        l1_ok, l2_ok = verify_compositional_links(
            {"model.js": upstream_js, "build_cli.js": valid_js},
            "build_cli.js",
        )
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)


class SpecCertificateAlignmentTests(unittest.TestCase):
    def test_empty_or_non_code_responsibility_returns_clean_layer2_verdict(self) -> None:
        html = b"<!doctype html><html><body><main><h1>App</h1></main></body></html>"
        cert = extract_artifact_certificate("index.html", html)
        for resp in ("", "   \n\t  "):
            verdict = verify_spec_certificate_alignment("index.html", resp, html, cert)
            self.assertEqual(verdict.layer, "layer2_linker")
            self.assertTrue(verdict.passed)
            self.assertEqual(verdict.issues, ())
            self.assertEqual(verdict.target_file, "index.html")

        css = b"body { background: #f6f8fa; color: #1f2328; }"
        css_cert = extract_artifact_certificate("styles.css", css)
        css_verdict = verify_spec_certificate_alignment(
            "styles.css",
            "Style #main-panel with #f6f8fa background.",
            css,
            css_cert,
        )
        self.assertTrue(css_verdict.passed, css_verdict.issues)

    def test_budget_envelopes_html_catches_invented_ids_and_passes_when_exact(self) -> None:
        responsibility = (
            "Provide semantic HTML markup containing `<main>` with `<h1>Budget Envelopes</h1>`, "
            "labeled `#tx-title` input, labeled `#tx-amount` input, `#tx-category` `<select>` "
            "(`Food`, `Housing`, `Transit`), `#add-expense` button, `#category-filter` "
            "`<select>` (`all`, `Food`, `Housing`, `Transit`), `#reset-ledger` button, "
            "`#budget-status` with `aria-live=\"polite\"`, summary spans `#total-spent` "
            "(`$0.00`), `#remaining-budget` (`$1000.00`), and `#over-cap-count` (`0`), and "
            "`<ul id=\"tx-list\"></ul>`."
        )
        invented_html = (
            b"<!doctype html><html><body><main>"
            b"<h1>Budget Envelopes</h1>"
            b"<label for='title-input'>Title</label><input id='title-input'>"
            b"<label for='amount-input'>Amount</label><input id='amount-input'>"
            b"<select id='category-select'><option value='Food'>Food</option></select>"
            b"<button id='add-expense' type='button'>Add</button>"
            b"<select id='filter-select'><option value='all'>all</option></select>"
            b"<button id='reset-ledger' type='button'>Reset</button>"
            b"<p id='budget-status' aria-live='polite'></p>"
            b"<span id='total-spent'>$0.00</span>"
            b"<span id='remaining-budget'>$1000.00</span>"
            b"<span id='over-cap-count'>0</span>"
            b"<ul id='tx-list'></ul>"
            b"</main></body></html>"
        )
        bad_cert = extract_artifact_certificate("budget-envelopes/index.html", invented_html)
        bad_verdict = verify_spec_certificate_alignment(
            "budget-envelopes/index.html",
            responsibility,
            invented_html,
            bad_cert,
        )
        self.assertFalse(bad_verdict.passed)
        self.assertEqual(bad_verdict.layer, "layer2_linker")
        self.assertEqual(bad_verdict.target_file, "budget-envelopes/index.html")
        joined = "\n".join(bad_verdict.issues)
        self.assertIn("is missing required element id(s) specified in Module Responsibility", joined)
        for missing_id in ("#tx-title", "#tx-amount", "#tx-category", "#category-filter"):
            self.assertIn(missing_id, joined)

        exact_html = (
            b"<!doctype html><html><body><main>"
            b"<h1>Budget Envelopes</h1>"
            b"<label for='tx-title'>Title</label><input id='tx-title'>"
            b"<label for='tx-amount'>Amount</label><input id='tx-amount'>"
            b"<label for='tx-category'>Category</label>"
            b"<select id='tx-category'><option value='Food'>Food</option></select>"
            b"<button id='add-expense' type='button'>Add</button>"
            b"<label for='category-filter'>Filter</label>"
            b"<select id='category-filter'><option value='all'>all</option></select>"
            b"<button id='reset-ledger' type='button'>Reset</button>"
            b"<p id='budget-status' aria-live='polite'></p>"
            b"<span id='total-spent'>$0.00</span>"
            b"<span id='remaining-budget'>$1000.00</span>"
            b"<span id='over-cap-count'>0</span>"
            b"<ul id='tx-list'></ul>"
            b"</main></body></html>"
        )
        ok_cert = extract_artifact_certificate("budget-envelopes/index.html", exact_html)
        ok_verdict = verify_spec_certificate_alignment(
            "budget-envelopes/index.html",
            responsibility,
            exact_html,
            ok_cert,
        )
        self.assertTrue(ok_verdict.passed, ok_verdict.issues)

    def test_sprint_kanban_html_catches_wrong_tag_wrong_h1_and_missing_label(self) -> None:
        responsibility = (
            "Provide semantic HTML markup containing `<main>` with `<h1>Sprint Kanban</h1>`, "
            "labeled `#card-title` input, `#card-priority` `<select>` (`P1`, `P2`, `P3`), "
            "`#add-card` button, labeled `#search-input` input, `#column-filter` `<select>` "
            "(`all`, `todo`, `doing`, `done`), `#clear-done` button, `#wip-alert` with "
            "`aria-live=\"polite\"`, metrics spans `#metric-total` (`0`), `#metric-doing` (`0`), "
            "and `#metric-pct` (`0%`), and `#board-cards` container."
        )
        # Buggy draft puts id="card-title" on <h1>, wrong <h1> text, omits <label for="card-title">
        # and <label for="search-input">, uses <div> for #card-priority and <a> for #add-card.
        buggy_html = (
            b"<!doctype html><html><body><main>"
            b"<h1 id='card-title'>Kanban Tracker</h1>"
            b"<input id='card-title-input' type='text'>"
            b"<div id='card-priority'>P1</div>"
            b"<a id='add-card' href='#'>Add</a>"
            b"<input id='search-input' type='search'>"
            b"<select id='column-filter'><option value='all'>all</option></select>"
            b"<button id='clear-done' type='button'>Clear</button>"
            b"<p id='wip-alert' aria-live='polite'></p>"
            b"<span id='metric-total'>0</span>"
            b"<span id='metric-doing'>0</span>"
            b"<span id='metric-pct'>0%</span>"
            b"<section id='board-cards'></section>"
            b"</main></body></html>"
        )
        cert = extract_artifact_certificate("sprint-kanban/index.html", buggy_html)
        verdict = verify_spec_certificate_alignment(
            "sprint-kanban/index.html",
            responsibility,
            buggy_html,
            cert,
        )
        self.assertFalse(verdict.passed)
        self.assertIn(
            "HTML '#card-title' in 'sprint-kanban/index.html' must be an <input> element, but found <h1>.",
            verdict.issues,
        )
        self.assertIn(
            "HTML '#card-priority' in 'sprint-kanban/index.html' must be a <select> element, but found <div>.",
            verdict.issues,
        )
        self.assertIn(
            "HTML '#add-card' in 'sprint-kanban/index.html' must be a <button> element, but found <a>.",
            verdict.issues,
        )
        self.assertIn(
            "HTML 'sprint-kanban/index.html' <h1> text does not match required '<h1>Sprint Kanban</h1>'.",
            verdict.issues,
        )
        label_issues = [msg for msg in verdict.issues if "missing a <label" in msg]
        self.assertEqual(len(label_issues), 1, verdict.issues)
        self.assertIn("#card-title", label_issues[0])
        self.assertIn("#search-input", label_issues[0])

        # Wrapping <label> and whitespace/case-normalized <h1> both satisfy alignment.
        valid_html = (
            b"<!doctype html><html><body><main>"
            b"<h1>\n  sprint   kanban \n</h1>"
            b"<label>Title <input id='card-title' type='text'></label>"
            b"<label for='card-priority'>Priority</label>"
            b"<select id='card-priority'><option value='P1'>P1</option></select>"
            b"<button id='add-card' type='button'>Add</button>"
            b"<label for='search-input'>Search</label>"
            b"<input id='search-input' type='search'>"
            b"<label for='column-filter'>Column</label>"
            b"<select id='column-filter'><option value='all'>all</option></select>"
            b"<button id='clear-done' type='button'>Clear</button>"
            b"<p id='wip-alert' aria-live='polite'></p>"
            b"<span id='metric-total'>0</span>"
            b"<span id='metric-doing'>0</span>"
            b"<span id='metric-pct'>0%</span>"
            b"<section id='board-cards'></section>"
            b"</main></body></html>"
        )
        ok_cert = extract_artifact_certificate("sprint-kanban/index.html", valid_html)
        ok_verdict = verify_spec_certificate_alignment(
            "sprint-kanban/index.html",
            responsibility,
            valid_html,
            ok_cert,
        )
        self.assertTrue(ok_verdict.passed, ok_verdict.issues)

    def test_html_responsibility_ignores_hex_colors_and_generic_id_placeholders(self) -> None:
        responsibility = (
            "Provide `<main>` with `<h1>Theme Preview</h1>`, labeled `<input id=\"query-box\">`, "
            "palette swatches for `#f6f8fa`, `#1f2328`, `#fff`, `#ffffff`, and `#d0d7de`, "
            "and ensure every generic `#id` or `#selector` (see `docs/guide.html#overview`) is unique."
        )
        html = (
            b"<!doctype html><html><body><main>"
            b"<h1>Theme Preview</h1>"
            b"<label for='query-box'>Query</label>"
            b"<input id='query-box' type='text'>"
            b"</main></body></html>"
        )
        cert = extract_artifact_certificate("index.html", html)
        verdict = verify_spec_certificate_alignment("index.html", responsibility, html, cert)
        self.assertTrue(verdict.passed, verdict.issues)

    def test_python_and_js_enforce_declared_exports_and_namespaces_without_builtin_false_positives(
        self,
    ) -> None:
        # 1. Python module missing `verify_audit_chain` while mentioning `sum(debits)`, `list`, `ValueError`.
        py_resp = (
            "Implement a SHA-256 hash-chained audit log via `build_audit_chain(entries)` and "
            "`verify_audit_chain(chain)`. Enforce conservation `sum(debits)` and `sum(debits) == sum(credits)`, "
            "validate `isinstance(entries, list)`, and raise `ValueError` on malformed `dict` records."
        )
        incomplete_py = (
            b"def build_audit_chain(entries):\n"
            b"    return list(entries)\n\n"
            b"def _verify_audit_chain(chain):\n"
            b"    return True\n"
        )
        py_bad_cert = extract_artifact_certificate("audit.py", incomplete_py)
        py_bad = verify_spec_certificate_alignment("audit.py", py_resp, incomplete_py, py_bad_cert)
        self.assertFalse(py_bad.passed)
        self.assertEqual(
            py_bad.issues,
            (
                "Module 'audit.py' is missing required exported function 'verify_audit_chain' "
                "specified in Module Responsibility.",
            ),
        )

        complete_py = (
            b"def build_audit_chain(entries):\n"
            b"    return list(entries)\n\n"
            b"def verify_audit_chain(chain):\n"
            b"    return True\n"
        )
        py_ok_cert = extract_artifact_certificate("audit.py", complete_py)
        py_ok = verify_spec_certificate_alignment("audit.py", py_resp, complete_py, py_ok_cert)
        self.assertTrue(py_ok.passed, py_ok.issues)

        # 2. JS module missing `globalThis.EnvelopeModel` and `filterExpenses`, while mentioning
        # `Math.round((done / total) * 100)`, `sum(debits)`, and `fs.renameSync(tmp, file)`.
        js_resp = (
            "Attach `globalThis.EnvelopeModel` exposing `parseCents(amountText)` and "
            "`filterExpenses(items, categoryMode)`, computing percentages via "
            "`Math.round((done / total) * 100)`, checking `sum(debits)`, and avoiding "
            "`fs.renameSync(tmp, file)` in browser mode."
        )
        wrong_ns_js = (
            b"globalThis.WrongEnvelope = {\n"
            b"  parseCents(amountText) { return Number(amountText); }\n"
            b"};\n"
        )
        js_bad_cert = extract_artifact_certificate("ledger_model.js", wrong_ns_js)
        js_bad = verify_spec_certificate_alignment(
            "ledger_model.js",
            js_resp,
            wrong_ns_js,
            js_bad_cert,
        )
        self.assertFalse(js_bad.passed)
        self.assertEqual(
            js_bad.issues,
            (
                "Module 'ledger_model.js' must attach namespace 'globalThis.EnvelopeModel' "
                "as specified in Module Responsibility.",
                "Module 'ledger_model.js' is missing required exported function 'filterExpenses' "
                "specified in Module Responsibility.",
            ),
        )

        valid_js = (
            b"globalThis.EnvelopeModel = {\n"
            b"  parseCents(amountText) { return Number(amountText); },\n"
            b"  filterExpenses(items, categoryMode) { return items; }\n"
            b"};\n"
        )
        js_ok_cert = extract_artifact_certificate("ledger_model.js", valid_js)
        js_ok = verify_spec_certificate_alignment("ledger_model.js", js_resp, valid_js, js_ok_cert)
        self.assertTrue(js_ok.passed, js_ok.issues)

        # 3. IIFE browser DOM controller with zero exports and CLI entrypoint are not falsely flagged.
        iife_app_js = (
            b"(() => {\n"
            b"  const el = document.getElementById('tx-list');\n"
            b"  if (el) el.textContent = '';\n"
            b"})();\n"
        )
        app_cert = extract_artifact_certificate("app.js", iife_app_js)
        app_verdict = verify_spec_certificate_alignment(
            "app.js",
            "Wire the Budget Envelopes controls to `EnvelopeModel` and `EnvelopeInsights` when `moveCard(cards)` updates.",
            iife_app_js,
            app_cert,
        )
        self.assertTrue(app_verdict.passed, app_verdict.issues)

        cli_py = b"import sys\nif __name__ == '__main__':\n    sys.exit(0)\n"
        cli_cert = extract_artifact_certificate("ledger_cli.py", cli_py)
        cli_verdict = verify_spec_certificate_alignment(
            "ledger_cli.py",
            "Implement the CLI `python ledger_cli.py FILE COMMAND` calling `verify_audit_chain(chain)`.",
            cli_py,
            cli_cert,
        )
        self.assertTrue(cli_verdict.passed, cli_verdict.issues)


class LinkerRun15JSTDZAndLexicalScopingTests(unittest.TestCase):
    def test_js_tdz_self_reference_in_const_and_let_initializers(self) -> None:
        kanban_engine_js = (
            b"globalThis.KanbanEngine = {\n"
            b"  moveCard(cards, id, nextStatus) {\n"
            b"    return { cards: cards.slice(), blocked: nextStatus === 'blocked' && Boolean(id) };\n"
            b"  }\n"
            b"};\n"
        )
        # 1) Exact Run 15 `sprint-kanban/app.js` TDZ bug -> flagged!
        tdz_kanban_app = (
            b"let cards = [];\n"
            b"function handleMove(id) {\n"
            b"  const { cards, blocked } = KanbanEngine.moveCard(cards, id, 'doing');\n"
            b"  return blocked ? [] : cards;\n"
            b"}\n"
            b"module.exports = { handleMove };\n"
        )
        l1_bad, _ = verify_compositional_links(
            {"engine.js": kanban_engine_js, "app.js": tdz_kanban_app},
            "app.js",
        )
        self.assertFalse(l1_bad.passed)
        self.assertEqual(
            l1_bad.issues,
            (
                "Temporal Dead Zone ReferenceError in 'app.js': 'const' declaration of 'cards' "
                "references 'cards' in its own initializer before initialization "
                "(use a distinct variable name such as 'result' or 'nextCards').",
            ),
        )

        # 2) Renamed destructuring `{ cards: nextCards, blocked }` -> valid, NOT flagged!
        fixed_kanban_app = (
            b"let cards = [];\n"
            b"function handleMove(id) {\n"
            b"  const { cards: nextCards, blocked } = KanbanEngine.moveCard(cards, id, 'doing');\n"
            b"  if (!blocked) cards = nextCards;\n"
            b"  return cards;\n"
            b"}\n"
            b"module.exports = { handleMove };\n"
        )
        l1_ok, l2_ok = verify_compositional_links(
            {"engine.js": kanban_engine_js, "app.js": fixed_kanban_app},
            "app.js",
        )
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

        # 3) Additional TDZ forms: `let x = fn(x)`, `const [items] = update(items)`,
        #    synchronous receiver before arrow `cards.map(c => c.id)`, spread `[...list]`, shorthand `{ val }`.
        more_tdz_js = (
            b"function fn(v) { return v; }\n"
            b"function update(arr) { return [arr]; }\n"
            b"function run(seed, flag) {\n"
            b"  let x = fn(x);\n"
            b"  const [items] = update(items);\n"
            b"  const cards = cards.map(c => c.id);\n"
            b"  const list = [...list, seed];\n"
            b"  const val = flag ? val : { val };\n"
            b"  return [x, items, cards, list, val];\n"
            b"}\n"
            b"module.exports = { run };\n"
        )
        l1_more, _ = verify_compositional_links({"tdz_cases.js": more_tdz_js}, "tdz_cases.js")
        self.assertFalse(l1_more.passed)
        for expected_kind, expected_name, expected_cap in (
            ("let", "x", "X"),
            ("const", "items", "Items"),
            ("const", "cards", "Cards"),
            ("const", "list", "List"),
            ("const", "val", "Val"),
        ):
            self.assertIn(
                f"Temporal Dead Zone ReferenceError in 'tdz_cases.js': '{expected_kind}' declaration "
                f"of '{expected_name}' references '{expected_name}' in its own initializer before "
                f"initialization (use a distinct variable name such as 'result' or 'next{expected_cap}').",
                l1_more.issues,
            )

        # 4) Deferred callbacks, property accesses, object keys, method names, and `var` must NOT false-positive.
        valid_non_tdz_js = (
            b"function makeStore(obj, items) {\n"
            b"  const self = () => self();\n"
            b"  const fact = function(n) { return n <= 1 ? 1 : n * fact(n - 1); };\n"
            b"  const c = items.map(c => c.id);\n"
            b"  const cards = obj.cards || obj?.cards || { cards: [] }.cards;\n"
            b"  const api = { api() { return api; } };\n"
            b"  const a = 1, b = a + 1;\n"
            b"  var legacy = legacy || 0;\n"
            b"  return { self, fact, c, cards, api, b, legacy };\n"
            b"}\n"
            b"module.exports = { makeStore };\n"
        )
        l1_valid, l2_valid = verify_compositional_links({"store.js": valid_non_tdz_js}, "store.js")
        self.assertTrue(l1_valid.passed, l1_valid.issues)
        self.assertTrue(l2_valid.passed, l2_valid.issues)

    def test_js_out_of_block_const_let_references_caught(self) -> None:
        # 1) Exact Run 15 `dag-build-scheduler/build_cli.js`: `try { const graph = build(); } catch (e) {} planWaves(graph, 2);`
        dag_cli_js = (
            b"function build() { return { nodes: [] }; }\n"
            b"function planWaves(g, workers) { return [g, workers]; }\n"
            b"try { const graph = build(); } catch (e) {}\n"
            b"const waves = planWaves(graph, 2);\n"
            b"module.exports = { waves };\n"
        )
        l1_dag, _ = verify_compositional_links({"build_cli.js": dag_cli_js}, "build_cli.js")
        self.assertFalse(l1_dag.passed)
        self.assertEqual(
            l1_dag.issues,
            (
                "Out-of-scope identifier 'graph' in 'build_cli.js' at line 4: "
                "'graph' is declared with const/let inside a separate block/function and is undefined in this scope.",
            ),
        )

        # 2) Exact Run 15 `sprint-kanban/app.js`: `wipAlert` inside `renderBoard` used in sibling listener.
        kanban_app_js = (
            b"const button = document.getElementById('add-card');\n"
            b"function renderBoard(cards) {\n"
            b"  const wipAlert = document.getElementById('wip-alert');\n"
            b"  wipAlert.textContent = String(cards.length);\n"
            b"}\n"
            b"button.addEventListener('click', () => {\n"
            b"  wipAlert.textContent = 'Blocked';\n"
            b"});\n"
            b"renderBoard([]);\n"
        )
        l1_kanban, _ = verify_compositional_links({"app.js": kanban_app_js}, "app.js")
        self.assertFalse(l1_kanban.passed)
        self.assertEqual(
            l1_kanban.issues,
            (
                "Out-of-scope identifier 'wipAlert' in 'app.js' at line 7: "
                "'wipAlert' is declared with const/let inside a separate block/function and is undefined in this scope.",
            ),
        )

        # 3) Bare calls, object shorthands, loop-scoped `const`, `catch` param, and braceless arrow param leak.
        mixed_out_of_scope_js = (
            b"function init() {\n"
            b"  const localFn = () => 1;\n"
            b"  const draft = { ok: true };\n"
            b"  return localFn() && draft.ok;\n"
            b"}\n"
            b"function run(items) {\n"
            b"  for (const entry of items) { entry.trim(); }\n"
            b"  try { init(); } catch (catchErr) { console.error(catchErr); }\n"
            b"  const ids = items.map(row => row.id);\n"
            b"  localFn();\n"
            b"  console.log(entry.length, catchErr, row.id, ids);\n"
            b"  return { draft };\n"
            b"}\n"
            b"module.exports = { init, run };\n"
        )
        l1_mix, _ = verify_compositional_links({"mixed.js": mixed_out_of_scope_js}, "mixed.js")
        self.assertFalse(l1_mix.passed)
        self.assertEqual(
            l1_mix.issues,
            (
                "Out-of-scope identifier 'localFn' in 'mixed.js' at line 10: 'localFn' is declared with const/let inside a separate block/function and is undefined in this scope.",
                "Out-of-scope identifier 'entry' in 'mixed.js' at line 11: 'entry' is declared with const/let inside a separate block/function and is undefined in this scope.",
                "Out-of-scope identifier 'catchErr' in 'mixed.js' at line 11: 'catchErr' is declared with const/let inside a separate block/function and is undefined in this scope.",
                "Out-of-scope identifier 'row' in 'mixed.js' at line 11: 'row' is declared with const/let inside a separate block/function and is undefined in this scope.",
                "Out-of-scope identifier 'draft' in 'mixed.js' at line 12: 'draft' is declared with const/let inside a separate block/function and is undefined in this scope.",
            ),
        )

    def test_js_lexical_scoping_closures_hoisting_for_loops_and_braceless_arrows_zero_fp(self) -> None:
        upstream_engine_js = (
            b"globalThis.KanbanEngine = {\n"
            b"  moveCard(cards, id, status) { return { cards, blocked: false, id, status }; }\n"
            b"};\n"
        )
        valid_complex_js = (
            b"const preHoistResult = helper(4);\n"
            b"\n"
            b"function setupBoard(items, id, flag) {\n"
            b"  const wipAlert = document.getElementById('wip-alert');\n"
            b"  const onClick = () => {\n"
            b"    wipAlert.textContent = formatCount(sharedState.length);\n"
            b"  };\n"
            b"  let sharedState = items.slice();\n"
            b"  function formatCount(n) {\n"
            b"    return String(n);\n"
            b"  }\n"
            b"\n"
            b"  const trimmed = [];\n"
            b"  for (const item of items) {\n"
            b"    trimmed.push(item.trim());\n"
            b"  }\n"
            b"  for (let i = 0; i < trimmed.length; i++) {\n"
            b"    if (/^card/gi.test(trimmed[i])) trimmed[i] = trimmed[i].toLowerCase();\n"
            b"  }\n"
            b"  for (const single of trimmed) single.toUpperCase();\n"
            b"  if (flag) {\n"
            b"    var hoistedVar = 10;\n"
            b"  }\n"
            b"\n"
            b"  const active = sharedState.filter(item => item.id !== id);\n"
            b"  const summed = active.map((a, b) => a.x + b);\n"
            b"  const wrapped = active.map((entry, idx) => ({ id: entry.id, idx, label: `${entry.id}` }));\n"
            b"  const nested = active.flatMap(group => group.sub.filter(subItem => subItem.parentId === group.id));\n"
            b"  const picker = flag ? x => x + 1 : y => y - 1;\n"
            b"  const multilineArrow = candidate =>\n"
            b"    candidate.score\n"
            b"    + (hoistedVar || 0)\n"
            b"  const { wipAlert: renamedAlert = null } = { wipAlert: wipAlert };\n"
            b"  class CardView {\n"
            b"    wipAlert = null;\n"
            b"    render(cards) {\n"
            b"      return KanbanEngine.moveCard(cards, id, 'doing');\n"
            b"    }\n"
            b"  }\n"
            b"  onClick();\n"
            b"  return {\n"
            b"    preHoistResult,\n"
            b"    summed,\n"
            b"    wrapped,\n"
            b"    nested,\n"
            b"    picked: picker(1),\n"
            b"    score: multilineArrow({ score: 2 }),\n"
            b"    renamedAlert,\n"
            b"    view: new CardView(),\n"
            b"  };\n"
            b"}\n"
            b"\n"
            b"function siblingConsumer(rawObj) {\n"
            b"  const { wipAlert: localAlert } = rawObj;\n"
            b"  return { wipAlert: localAlert };\n"
            b"}\n"
            b"\n"
            b"function helper(n) {\n"
            b"  return n * 2;\n"
            b"}\n"
            b"\n"
            b"module.exports = { setupBoard, siblingConsumer };\n"
        )
        index_html = (
            b"<!DOCTYPE html>\n"
            b"<html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>\n"
            b"<body><main><h1>Board</h1><p id=\"wip-alert\"></p></main>\n"
            b"<script defer src=\"engine.js\"></script><script defer src=\"app.js\"></script></body></html>\n"
        )
        l1_ok, l2_ok = verify_compositional_links(
            {"index.html": index_html, "engine.js": upstream_engine_js, "app.js": valid_complex_js},
            "app.js",
        )
        self.assertTrue(l1_ok.passed, l1_ok.issues)
        self.assertTrue(l2_ok.passed, l2_ok.issues)

    def test_js_uninitialized_let_shadowing_and_declared_dependency_composition(self) -> None:
        graph_js = b"function buildTaskGraph(tasks) { return new Map(tasks.map(t => [t.id, t])); }\nmodule.exports = { buildTaskGraph };\n"
        shadowed_cli_js = (
            b"const graph = require('./graph');\n"
            b"function main(tasks) {\n"
            b"  let graph;\n"
            b"  try {\n"
            b"    graph = graph.buildTaskGraph(tasks);\n"
            b"  } catch (e) { return null; }\n"
            b"  return graph;\n"
            b"}\n"
            b"module.exports = { main };\n"
        )
        l1_bad, _ = verify_compositional_links(
            {"graph.js": graph_js, "build_cli.js": shadowed_cli_js},
            "build_cli.js",
        )
        self.assertFalse(l1_bad.passed)
        self.assertTrue(any("let graph;" in msg and "shadows outer module binding" in msg for msg in l1_bad.issues))

        # Valid conditional assignment and deferred closure must NOT false-positive.
        valid_let_js = (
            b"const graph = require('./graph');\n"
            b"function main(tasks, flag) {\n"
            b"  let builtGraph;\n"
            b"  const getSize = () => builtGraph.size;\n"
            b"  if (flag) { builtGraph = graph.buildTaskGraph(tasks); } else { builtGraph = new Map(); }\n"
            b"  return getSize() + builtGraph.size;\n"
            b"}\n"
            b"module.exports = { main };\n"
        )
        l1_valid, l2_valid = verify_compositional_links(
            {"graph.js": graph_js, "build_cli.js": valid_let_js},
            "build_cli.js",
        )
        self.assertTrue(l1_valid.passed, l1_valid.issues)
        self.assertTrue(l2_valid.passed, l2_valid.issues)

        # Declared Python dependencies must be imported rather than mocked inline.
        accounts_py = b"def create_account(reg, code, kind):\n    return {**reg, code: kind}\n\ndef account_balance(kind, d, c):\n    return d - c\n"
        mocked_reports_py = (
            b"def account_balance(kind, d, c):\n"
            b"    return 0\n\n"
            b"def trial_balance(accounts, ledger):\n"
            b"    return {k: account_balance(v, 0, 0) for k, v in accounts.items()}\n"
        )
        mod_spec = ModuleSpec(path="reports.py", responsibility="Compute trial_balance.", deps=("accounts.py",))
        dep_bad = verify_declared_module_dependencies(
            mod_spec,
            {"accounts.py": accounts_py, "reports.py": mocked_reports_py},
        )
        self.assertFalse(dep_bad.passed)
        self.assertEqual(len(dep_bad.issues), 2)

        clean_reports_py = (
            b"from accounts import account_balance\n\n"
            b"def trial_balance(accounts, ledger):\n"
            b"    return {k: account_balance(v, 0, 0) for k, v in accounts.items()}\n"
        )
        dep_ok = verify_declared_module_dependencies(
            mod_spec,
            {"accounts.py": accounts_py, "reports.py": clean_reports_py},
        )
        self.assertTrue(dep_ok.passed, dep_ok.issues)

        # Destructured upstream globalThis namespace calls with extra helper methods pass cleanly.
        html_bytes = (
            b"<!DOCTYPE html><html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>"
            b"<body><main><h1>Budget</h1><form id=\"f\"><label for=\"t\">T</label><input id=\"t\"><button id=\"add-btn\" type=\"submit\">Add</button></form></main>"
            b"<script defer src=\"model.js\"></script><script defer src=\"app.js\"></script></body></html>"
        )
        model_bytes = (
            b"globalThis.EnvelopeModel = {\n"
            b"  validateTitle(t) { return String(t).trim(); },\n"
            b"  parseCents(s) { return Number(s); },\n"
            b"  addExpense(items, tx) { return [...items, tx]; },\n"
            b"  removeExpense(items, id) { return items.filter(x => x.id !== id); },\n"
            b"  filterExpenses(items, cat) { return cat === 'all' ? items : items; }\n"
            b"};\n"
        )
        app_bytes = (
            b"const { addExpense, filterExpenses } = globalThis.EnvelopeModel;\n"
            b"document.getElementById('add-btn').addEventListener('click', (e) => {\n"
            b"  e.preventDefault();\n"
            b"  const next = addExpense([], { id: '1', cents: 100 });\n"
            b"  const shown = filterExpenses(next, 'all');\n"
            b"  document.getElementById('t').value = String(shown.length);\n"
            b"});\n"
        )
        l1_app, l2_app = verify_compositional_links(
            {"index.html": html_bytes, "model.js": model_bytes, "app.js": app_bytes},
            "app.js",
        )
        self.assertTrue(l1_app.passed, l1_app.issues)
        self.assertTrue(l2_app.passed, l2_app.issues)

        # Destructured arity mismatch (`addExpense(items, {id, cents})` with 2 args when 5 required) is caught!
        bad_arity_model = (
            b"globalThis.EnvelopeModel = {\n"
            b"  addExpense(items, id, title, category, cents) { return [...items, { id, title, category, cents }]; },\n"
            b"  filterExpenses(items, cat) { return cat === 'all' ? items : items; }\n"
            b"};\n"
        )
        bad_arity_app = (
            b"const { addExpense, filterExpenses } = globalThis.EnvelopeModel;\n"
            b"document.getElementById('add-btn').addEventListener('click', (e) => {\n"
            b"  e.preventDefault();\n"
            b"  const next = addExpense([], { id: '1', cents: 100 });\n"
            b"  filterExpenses(next, 'all');\n"
            b"});\n"
        )
        _, l2_arity = verify_compositional_links(
            {"index.html": html_bytes, "model.js": bad_arity_model, "app.js": bad_arity_app},
            "app.js",
        )
        self.assertFalse(l2_arity.passed)
        self.assertTrue(any("Arity mismatch calling 'EnvelopeModel.addExpense" in m for m in l2_arity.issues))

        # Python CLI `len(sys.argv) != 4` off-by-one when only reading `sys.argv[1]` and `sys.argv[2]` is caught!
        off_by_one_cli = (
            b"import sys\n"
            b"if len(sys.argv) != 4:\n"
            b"    sys.exit(2)\n"
            b"path, cmd = sys.argv[1], sys.argv[2]\n"
        )
        l1_argv, _ = verify_compositional_links({"cli.py": off_by_one_cli}, "cli.py")
        self.assertFalse(l1_argv.passed)
        self.assertTrue(any("sys.argv off-by-one" in m for m in l1_argv.issues))

        # HTML `<select>` option case mismatch (`value="food"` when spec specifies `Food`) is caught!
        bad_select_html = (
            b"<!DOCTYPE html><html><head><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head>"
            b"<body><main><h1>Budget</h1><label for=\"tx-category\">Cat</label>"
            b"<select id=\"tx-category\"><option value=\"food\">Food</option><option value=\"Housing\">Housing</option></select>"
            b"</main></body></html>"
        )
        bad_sel_cert = extract_artifact_certificate("index.html", bad_select_html)
        sel_align = verify_spec_certificate_alignment(
            "index.html",
            "Provide `<main>` with `<h1>Budget</h1>` and labeled `#tx-category` `<select>` (`Food`, `Housing`).",
            bad_select_html,
            bad_sel_cert,
        )
        self.assertFalse(sel_align.passed)
        self.assertTrue(any("wrong-case" in m or "missing exact case-sensitive" in m for m in sel_align.issues))

        # Object-destructuring an array-returning upstream method (`const { cards: next } = EnvelopeModel.addExpense(...)`) is caught!
        destruct_arr_app = (
            b"const { addExpense, filterExpenses } = globalThis.EnvelopeModel;\n"
            b"document.getElementById('add-btn').addEventListener('click', (e) => {\n"
            b"  e.preventDefault();\n"
            b"  const { items: next } = addExpense([], '1', 'Coffee', 'Food', 500);\n"
            b"  const shown = filterExpenses(next, 'all');\n"
            b"  document.getElementById('t').value = String(shown.length);\n"
            b"});\n"
        )
        _, l2_destruct_arr = verify_compositional_links(
            {"index.html": html_bytes, "model.js": bad_arity_model, "app.js": destruct_arr_app},
            "app.js",
        )
        self.assertFalse(l2_destruct_arr.passed)
        self.assertTrue(any("Return-shape mismatch" in m for m in l2_destruct_arr.issues))


class LinkerModuleSplitTests(unittest.TestCase):
    def test_submodules_import_without_loading_higher_linker_layers(self) -> None:
        code = dedent("""
            import importlib
            from pathlib import Path
            import sys
            from types import ModuleType

            # The normal package initializer imports the facade via local_swarm.
            # Skip it here so it cannot hide a reverse linker dependency.
            package = ModuleType("hivo.hybrid")
            package.__path__ = [str(Path("hivo", "hybrid").resolve())]
            sys.modules[package.__name__] = package
            layers = (
                "_linker_common", "_linker_python", "_linker_web", "_linker_cross_module",
                "compositional_linker",
            )
            for i, layer in enumerate(layers[:-1]):
                importlib.import_module(f".{layer}", package.__name__)
                higher_layers = {f"{package.__name__}.{name}" for name in layers[i + 1:]}
                unexpected = higher_layers.intersection(sys.modules)
                assert not unexpected, (layer, unexpected)
            """)
        proc = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_facade_keeps_public_exports_and_private_helper_imports(self) -> None:
        from hivo.hybrid import _linker_cross_module, _linker_python, _linker_web
        from hivo.hybrid.compositional_linker import (
            _check_js_undeclared_bare_calls,
            _check_python_unbound_names,
            _scrub_javascript,
        )

        self.assertEqual(linker.__all__, [
            "extract_artifact_certificate",
            "format_certificate_summary",
            "verify_compositional_links",
            "verify_declared_module_dependencies",
            "verify_spec_certificate_alignment",
        ])
        self.assertIs(verify_declared_module_dependencies, _linker_cross_module.verify_declared_module_dependencies)
        self.assertIs(_check_python_unbound_names, _linker_python._check_python_unbound_symbols)
        self.assertIs(_scrub_javascript, _linker_web._scrub_javascript)
        self.assertFalse(hasattr(linker, "_not_a_linker_helper"))
        self.assertEqual(_check_js_undeclared_bare_calls("missing();", "app.js", {}), [
            "Undeclared function call 'missing(...)' in 'app.js': "
            "'missing' is never defined or imported in this module.",
        ])

    def test_python_verdicts_preserve_issue_order_deduplication_and_compile_gate(self) -> None:
        files = {
            "helpers.py": b"def compute(x):\n    return x\n",
            "cli.py": (
                b"from helpers import unavailable, compute\n"
                b"first_missing()\nsecond_missing\ncompute()\ncompute()\n"
            ),
        }
        self.assertEqual(verify_compositional_links(files, "cli.py"), (
            LayerVerdict("layer1_syntax", False, (
                "Undefined symbol 'first_missing' at line 2 is referenced without being defined or imported.",
                "Undefined symbol 'second_missing' at line 3 is referenced without being defined or imported.",
            ), "cli.py"),
            LayerVerdict("layer2_linker", False, (
                "ImportError: 'helpers.py' does not export 'unavailable'; available exports: compute",
                "Arity mismatch calling 'compute': expected 1..1 args, got 0.",
            ), "cli.py"),
        ))

        files["cli.py"] = b"from helpers import unavailable\nreturn 1\n"
        self.assertEqual(verify_compositional_links(files, "cli.py"), (
            LayerVerdict("layer1_syntax", False, ("Python SyntaxError at line 2: 'return' outside function",), "cli.py"),
            LayerVerdict("layer2_linker", True, (), "cli.py"),
        ))

    def test_html_verdicts_preserve_issue_order_and_target_path(self) -> None:
        target = r".\web\index.html"
        files = {
            "web/index.html": (
                b'<!DOCTYPE html><html><head><script src="app.js"></script></head>'
                b'<body><main><h1>Page</h1><p id="same"></p><p id="same"></p></main></body></html>'
            ),
            "web/style.css": b"main {}",
            "web/app.js": b'console.log("page");',
            "web/other.js": b'console.log("other");',
        }
        self.assertEqual(verify_compositional_links(files, target), (
            LayerVerdict("layer1_syntax", False, (
                "Missing responsive '<meta name=\"viewport\" content=\"width=device-width, ...\">' tag.",
                "External script '<script src=\"app.js\">' lacks 'defer' (and is neither "
                "type='module' nor placed at the end of <body>).",
                "Duplicate HTML id attribute(s) 'same': every element id in an HTML document "
                "must be unique so document.getElementById(...) targets the intended element.",
            ), target),
            LayerVerdict("layer2_linker", False, (
                f"HTML entry '{target}' is missing <link rel=\"stylesheet\" href=\"style.css\">.",
                f"HTML entry '{target}' is missing <script defer src=\"other.js\"></script>.",
            ), target),
        ))

    def test_js_verdicts_preserve_cross_module_export_order_after_layer1_failure(self) -> None:
        files = {
            "app.js": (
                b'const { absent, missing, good } = require("./lib.js");\n'
                b"unknownFn();\nconst app = absent();\nconst val = missing();\n"
            ),
            "lib.js": b"module.exports = { good: 1 };\n",
        }
        self.assertEqual(verify_compositional_links(files, "app.js"), (
            LayerVerdict("layer1_syntax", False, (
                "Undeclared function call 'unknownFn(...)' in 'app.js': "
                "'unknownFn' is never defined or imported in this module.",
            ), "app.js"),
            LayerVerdict("layer2_linker", False, (
                "ImportError: 'lib.js' does not export 'absent'; available exports: good",
                "ImportError: 'lib.js' does not export 'missing'; available exports: good",
            ), "app.js"),
        ))


if __name__ == "__main__":
    unittest.main()
