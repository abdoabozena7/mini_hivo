"""Controlled browser and filesystem oracles for desktop web verification."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import SkipTest, TestCase, main, mock
import sys

from hivo.desktop.protocol import VerificationCheckRecord
from hivo.desktop.web_verifier import (
    WebBehavioralVerifier,
    WebBehaviorSpec,
    _Unavailable,
    _headless_chromium,
    _serve_workspace,
    derive_web_spec_from_prompt,
)


def _html(body: str) -> str:
    return f'<!doctype html><html lang="ar"><head><meta charset="utf-8"><title>Fixture</title></head><body>{body}</body></html>'


def _todo(storage: str) -> str:
    return _html('''
        <h1>قائمة المهام</h1>
        <form><label for="task">المهمة</label><input id="task" type="text" required>
        <button type="submit">أضف المهمة</button></form>
        <ul id="tasks"></ul>
        <script>
          const storage = ''' + storage + ''';
          const tasks = JSON.parse(storage?.getItem('tasks') ?? '[]');
          const list = document.querySelector('#tasks');
          const input = document.querySelector('#task');
          function render() {
            list.replaceChildren(...tasks.map(task => {
              const item = document.createElement('li');
              item.textContent = task;
              return item;
            }));
          }
          document.querySelector('form').addEventListener('submit', event => {
            event.preventDefault();
            tasks.push(input.value);
            storage?.setItem('tasks', JSON.stringify(tasks));
            input.value = '';
            render();
          });
          render();
        </script>
    ''')


def _status_app(behavior: str, *, select: bool = False) -> str:
    controls = (
        '<select aria-label="Filter"><option value="all">الكل</option><option value="active">نشطة</option>'
        '<option value="completed">مكتملة</option></select>'
        if select else
        '<button data-filter="all">All</button><button data-filter="active">Active</button>'
        '<button data-filter="completed">Completed</button>'
    )
    return _html(controls + '''
        <ul id="items">
          <li data-status="active">First draft</li>
          <li data-status="completed">Published draft</li>
          <li data-status="active">Review tests</li>
        </ul>
        <script>
          function applyFilter(state) {
            for (const row of document.querySelectorAll('#items > li')) {
              const hide = state !== 'all' && row.dataset.status !== state;
              ''' + behavior + '''
            }
          }
          for (const button of document.querySelectorAll('[data-filter]')) {
            button.onclick = () => applyFilter(button.dataset.filter);
          }
          const selector = document.querySelector('select');
          if (selector) selector.onchange = () => applyFilter(selector.value);
        </script>
    ''')


class _WorkspaceTest(TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory(dir=Path.cwd(), prefix=".web-verifier-fixtures-")
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.workspace = self.scratch / "workspace"
        self.workspace.mkdir()
        self.verifier = WebBehavioralVerifier(self.workspace, timeout_ms=2_000)

    def write(self, name: str, content: str) -> Path:
        path = self.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def assert_status(self, result: VerificationCheckRecord, expected: str) -> dict:
        self.assertIsInstance(result, VerificationCheckRecord)
        self.assertEqual(result.status, expected, result.to_dict())
        self.assertIsInstance(result.details, dict)
        return result.details


class SpecAndServerTests(_WorkspaceTest):
    def test_derives_english_and_arabic_obligations_without_requiring_them_on_unrelated_prompts(self) -> None:
        en = derive_web_spec_from_prompt("Persist the todo list on reload; filter active and completed tasks", "index.html")
        ar = derive_web_spec_from_prompt("أضف مهامًا تفضل موجودة بعد إعادة الفتح وأضف بحث", "index.html")
        self.assertTrue(en.require_persistence)
        self.assertEqual(en.filter_mode, "status")
        self.assertEqual(en.filter_states, ("active", "completed"))
        self.assertTrue(ar.require_persistence)
        self.assertTrue(ar.require_filter)
        self.assertEqual(ar.filter_mode, "search")
        plain = derive_web_spec_from_prompt("Update the design of the homepage", "index.html")
        self.assertFalse(plain.require_persistence)
        self.assertFalse(plain.require_filter)
        self.assertEqual(plain.expected_text, ())
        greeting = derive_web_spec_from_prompt("", r"pages\hello.html")
        self.assertIn("hello world", greeting.expected_text)
        self.assertIn("مرحبا", greeting.expected_text)

    def test_requires_existing_nonempty_html_even_without_a_browser(self) -> None:
        for content in (None, " ", "Hello world without markup", "<h1 Hello world"):
            with self.subTest(content=content):
                if content is not None:
                    self.write("index.html", content)
                with mock.patch("hivo.desktop.web_verifier._headless_chromium") as launch:
                    details = self.assert_status(self.verifier.verify(), "verified_failed")
                launch.assert_not_called()
                self.assertFalse(details["browser_checks_ran"])
                self.assertNotIn("entry_html", details["checks"])

    def test_loopback_server_reads_only_public_workspace_files(self) -> None:
        index = self.write("index.html", _html("Public page"))
        self.write("assets/site.css", "h1 {color: navy}")
        self.write(".env", "SYNTHETIC_TEST_VALUE")
        self.write("assets/.Env.local", "SYNTHETIC_NESTED_VALUE")
        (self.scratch / "outside.txt").write_text("Outside workspace fixture", encoding="utf-8")
        before = index.read_bytes()

        with _serve_workspace(self.workspace) as origin:
            self.assertTrue(origin.startswith("http://127.0.0.1:"))
            self.assertGreater(int(origin.rsplit(":", 1)[1]), 0)

            def request(method: str, path: str) -> tuple[int, bytes]:
                conn = HTTPConnection(origin.removeprefix("http://"), timeout=2)
                try:
                    conn.request(method, path)
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            self.assertEqual(request("GET", "/"), (200, before))
            self.assertEqual(request("HEAD", "/assets/site.css"), (200, b""))
            for invalid in ("/.env", "/assets/%2eEnv.local", "/../outside.txt", "/%2e%2e/outside.txt",
                            "/assets/%2e%2e/index.html", "/assets/..%5cindex.html", "/assets/"):
                with self.subTest(invalid=invalid):
                    status, payload = request("GET", invalid)
                    self.assertEqual(status, 404)
                    self.assertNotIn(b"SYNTHETIC", payload)
            self.assertGreaterEqual(request("POST", "/index.html")[0], 400)
        self.assertEqual(index.read_bytes(), before)

    def test_missing_playwright_is_unavailable_not_passed(self) -> None:
        self.write("index.html", _html("Browser required"))
        with mock.patch.dict(sys.modules, {"playwright.sync_api": None}):
            result = self.verifier.verify()
        details = self.assert_status(result, "verification_unavailable")
        self.assertFalse(details["browser_checks_ran"])
        self.assertEqual(details["checks"], ["entry_html"])

    def test_missing_chromium_is_unavailable_not_passed(self) -> None:
        self.write("index.html", _html("Browser required"))
        launch = mock.Mock(side_effect=RuntimeError("Chromium is not installed"))
        manager = mock.MagicMock()
        manager.__enter__.return_value = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
        module = SimpleNamespace(sync_playwright=mock.Mock(return_value=manager))
        with mock.patch.dict(sys.modules, {"playwright.sync_api": module}):
            result = self.verifier.verify()
        details = self.assert_status(result, "verification_unavailable")
        self.assertFalse(details["browser_checks_ran"])
        self.assertIn("Chromium could not start", result.summary)
        self.assertTrue(launch.call_args.kwargs["headless"])
        manager.__exit__.assert_called_once()


class ChromiumBehaviorTests(_WorkspaceTest):
    @classmethod
    def setUpClass(cls) -> None:
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        try:
            browser = stack.enter_context(_headless_chromium(5_000))
        except _Unavailable as exc:
            raise SkipTest(str(exc)) from exc

        @contextmanager
        def reuse_chromium(timeout_ms):
            yield browser

        # Reuse the real Chromium process; each verification still creates its own contexts.
        stack.enter_context(mock.patch("hivo.desktop.web_verifier._headless_chromium", reuse_chromium))

    def test_hello_world_requires_a_visible_english_or_arabic_greeting(self) -> None:
        self.write("assets/style.css", "h1 {color: navy}")
        for greeting in ("HeLLo <span>WORLD</span>", "مَرْحَبًا بالعالَم", "أهلًا بالعالم"):
            with self.subTest(greeting=greeting):
                path = self.write("hello.html", _html(f'<link rel="stylesheet" href="assets/style.css"><h1>{greeting}</h1>'))
                before = path.read_bytes()
                result = self.verifier.verify("hello.html")
                details = self.assert_status(result, "verified_passed")
                self.assertTrue(details["browser_checks_ran"])
                self.assertEqual(details["http_statuses"], [200])
                self.assertIn("expected_text", details["checks"])
                for key in ("page_errors", "console_errors", "failed_local_requests"):
                    self.assertEqual(details[key], [])
                self.assertEqual(path.read_bytes(), before)
        self.write("hello.html", _html('<h1 style="opacity: 0">Hello world</h1><p>Different text</p>'))
        result = self.verifier.verify("hello.html")
        self.assert_status(result, "verified_failed")
        self.assertIn("Expected greeting", result.summary)

    def test_hello_world_fails_with_page_console_or_local_asset_errors(self) -> None:
        examples = (
            ('<script>setTimeout(() => {throw Error("detected failure")}, 50)</script>', "page_errors", "detected failure"),
            ('<script>console.error("console-only failure")</script>', "console_errors", "console-only failure"),
            ('<link rel="stylesheet" href="missing.css">', "failed_local_requests", "HTTP 404: /missing.css"),
        )
        for extra, field, expected in examples:
            with self.subTest(field=field):
                self.write("hello.html", _html("<h1>Hello world</h1>" + extra))
                details = self.assert_status(self.verifier.verify("hello.html"), "verified_failed")
                self.assertTrue(details["browser_checks_ran"])
                self.assertEqual(details["http_statuses"], [200])
                self.assertTrue(any(expected in error for error in details[field]), details)

    def test_even_an_explicit_spec_cannot_bypass_visible_text(self) -> None:
        spec = WebBehaviorSpec(entry_html="other.htm", expected_text="Catalog ready",
                               require_persistence=False, require_filter=False)
        path = self.write("other.htm", _html("<main>Catalog ready</main>"))
        result = self.verifier.verify(prompt="hello world with todo persistence and search", spec=spec)
        details = self.assert_status(result, "verified_passed")
        self.assertEqual(details["entry_html"], "other.htm")
        self.assertNotIn("task_creation", details["checks"])
        self.assertNotIn("filter", details["checks"])
        path.write_text(_html('<main hidden>Catalog ready</main>'), encoding="utf-8")
        result = self.verifier.verify(spec=spec)
        self.assert_status(result, "verified_failed")
        self.assertIn("no visible text", result.summary)

    def test_arabic_todo_must_persist_on_reload_and_in_a_fresh_context(self) -> None:
        prompt = "تطبيق مهام يحفظ المهمة وتفضل موجودة بعد إعادة الفتح"
        cases = (
            ("localStorage", "verified_passed", "reopen", 3, ""),
            ("null", "verified_failed", "reload", 2, "disappeared after reload"),
            ("sessionStorage", "verified_failed", "reopen", 3, "disappeared after reopening"),
        )
        for storage, verdict, stage, loads, message in cases:
            with self.subTest(storage=storage):
                path = self.write("index.html", _todo(storage))
                before = path.read_bytes()
                result = self.verifier.verify(prompt=prompt)
                details = self.assert_status(result, verdict)
                self.assertTrue(details["browser_checks_ran"])
                self.assertIn("task_creation", details["checks"])
                self.assertEqual(details["stage"], stage)
                self.assertEqual(details["http_statuses"], [200] * loads)
                if verdict == "verified_passed":
                    self.assertIn("reload", details["checks"])
                    self.assertIn("reopen", details["checks"])
                else:
                    self.assertIn(message, result.summary)
                    self.assertNotIn("reopen", details["checks"])
                self.assertEqual(path.read_bytes(), before)

    def test_brownfield_status_filters_show_only_expected_items_and_restore_all(self) -> None:
        prompt = "Filter the existing list by active or completed and preserve all items."
        for select in (False, True):
            with self.subTest(select=select):
                path = self.write("index.html", _status_app("row.hidden = hide;", select=select))
                before = path.read_bytes()
                result = self.verifier.verify(prompt=prompt)
                details = self.assert_status(result, "verified_passed")
                self.assertIn("filter", details["checks"])
                self.assertEqual(path.read_bytes(), before)
        for behavior, error in (("", "exactly the expected items"),
                                ("row.hidden = state !== 'all' && !hide;", "exactly the expected items"),
                                ("if (hide) row.remove();", "did not restore the original items")):
            with self.subTest(behavior=behavior):
                self.write("index.html", _status_app(behavior))
                result = self.verifier.verify(prompt=prompt)
                details = self.assert_status(result, "verified_failed")
                self.assertNotIn("filter", details["checks"])
                self.assertIn(error, result.summary)

    def test_search_filter_handles_re_rendered_items_and_explicit_selectors(self) -> None:
        spec = WebBehaviorSpec(search_selector="#query", items_selector=".record")
        page = '''
          <label>البحث <input id="query"></label><section id="results"></section>
          <script>
            const query = document.querySelector('#query');
            const results = document.querySelector('#results');
            const records = ['Amber lamp', 'Jade lamp', 'Amber shade'];
            function render(term) {
              results.replaceChildren(...records.filter(text => text.toLowerCase().includes(term.toLowerCase()))
                .map(text => {
                  const record = document.createElement('div');
                  record.className = 'record';
                  record.textContent = text;
                  return record;
                }));
            }
            query.addEventListener('input', () => render(QUERY));
            render('');
          </script>
        '''
        self.write("index.html", _html(page.replace("QUERY", "query.value")))
        result = self.verifier.verify(prompt="أضف بحث", spec=spec)
        details = self.assert_status(result, "verified_passed")
        self.assertIn("filter", details["checks"])
        self.write("index.html", _html(page.replace("QUERY", "''")))
        result = self.verifier.verify(prompt="أضف بحث", spec=spec)
        self.assert_status(result, "verified_failed")
        self.assertIn("Search filter did not show exactly the matching items", result.summary)


if __name__ == "__main__":
    main()
