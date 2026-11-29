"""Offline browser-oracle tests and an opt-in synthetic Playwright smoke.

Set HIVO_TEST_BROWSER_ORACLE=1 only with existing Python Playwright and
cached Chromium. The smoke never loads candidate files or external URLs.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import unittest
from unittest import mock

from hivo.benchmarks.browser_oracle import BrowserOracleFixture, Viewport, run_browser_oracle


_CONTROLS = {
    # Interaction, mobile layout, regression, overall acceptance.
    "reference": (True, True, True, True),
    "visual_only": (False, True, True, False),
    "behavior_only": (True, False, True, False),
    "unpatched": (False, False, True, False),
    "regressed": (True, True, False, False),
}


def _interaction(page):
    count = page.locator("#count")
    before = count.inner_text()
    page.locator("#increment").click()
    return (before, count.inner_text()) == ("0", "1")


def _layout(page):
    size = page.viewport_size
    if page.evaluate("document.documentElement.scrollWidth") > size["width"]:
        return False
    for selector in ("main", "#increment", "#help-toggle"):
        box = page.locator(selector).bounding_box()
        if not box or not (
            0 <= box["x"] < box["x"] + box["width"] <= size["width"]
            and 0 <= box["y"] < box["y"] + box["height"] <= size["height"]
        ):
            return False
    return True


def _regression(page):
    count = page.locator("#count")
    panel = page.locator("#help")
    toggle = page.locator("#help-toggle")
    if count.inner_text() != "0" or panel.is_visible():
        return False
    toggle.click()
    if not panel.is_visible() or panel.inner_text() != "Keyboard shortcuts":
        return False
    toggle.click()
    return not panel.is_visible() and count.inner_text() == "0"


_FIXTURE = BrowserOracleFixture(_interaction, _layout, _regression)


def _size(viewport):
    return {"width": viewport.width, "height": viewport.height}


def _mock_page(viewport, interaction, responsive, regression):
    count, help_visible = 0, False

    def click_increment():
        nonlocal count
        if interaction:
            count += 1

    def click_help():
        nonlocal help_visible
        if regression:
            help_visible = not help_visible

    width = min(viewport.width, 600) if responsive else 600
    locators = {
        "main": mock.Mock(),
        "#count": mock.Mock(),
        "#increment": mock.Mock(),
        "#help": mock.Mock(),
        "#help-toggle": mock.Mock(),
    }
    locators["#count"].inner_text.side_effect = lambda: str(count)
    locators["#increment"].click.side_effect = click_increment
    locators["#help"].is_visible.side_effect = lambda: help_visible
    locators["#help"].inner_text.return_value = "Keyboard shortcuts"
    locators["#help-toggle"].click.side_effect = click_help
    locators["main"].bounding_box.return_value = {"x": 0, "y": 0, "width": width, "height": 100}
    for selector in ("#increment", "#help-toggle"):
        locators[selector].bounding_box.return_value = {"x": 12, "y": 30, "width": 80, "height": 24}
    page = mock.Mock(viewport_size=_size(viewport))
    page.locator.side_effect = locators.__getitem__
    page.evaluate.return_value = max(width, viewport.width)
    return page


def _synthetic_html(interaction, responsive, regression):
    width = "min(100%, 600px)" if responsive else "600px"
    increment = 'increment.onclick = () => count.textContent = Number(count.textContent) + 1;' if interaction else ""
    help_toggle = 'helpToggle.onclick = () => help.hidden = !help.hidden;' if regression else ""
    return f"""<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
<style>
body {{ margin: 0 }}
main {{ box-sizing: border-box; padding: 16px; width: {width}; }}
</style>
<main>
  <output id="count">0</output>
  <button id="increment">Add one</button>
  <button id="help-toggle">Help</button>
  <p id="help" hidden>Keyboard shortcuts</p>
</main>
<script>
const count = document.querySelector('#count');
const increment = document.querySelector('#increment');
const help = document.querySelector('#help');
const helpToggle = document.querySelector('#help-toggle');
{increment}
{help_toggle}
</script>"""


class BrowserOracleTests(unittest.TestCase):
    def assert_control_results(self, result, expected):
        interaction, mobile_layout, regression, accepted = expected
        checks = (result.interaction, *result.responsive_layout, result.regression)
        self.assertEqual(
            tuple(check.status for check in checks),
            tuple("passed" if passed else "failed" for passed in (interaction, True, mobile_layout, regression)),
        )
        self.assertIs(result.passed, accepted)

    def test_independent_checks_reject_partial_repairs_and_regressions(self):
        for case, expected in _CONTROLS.items():
            with self.subTest(case=case):
                opened, closed = [], []

                @contextmanager
                def open_page(viewport):
                    opened.append(viewport)
                    try:
                        yield _mock_page(viewport, *expected[:3])
                    finally:
                        closed.append(viewport)

                self.assert_control_results(run_browser_oracle(open_page, _FIXTURE), expected)
                self.assertEqual(opened, [_FIXTURE.desktop, _FIXTURE.desktop, _FIXTURE.mobile, _FIXTURE.desktop])
                self.assertEqual(closed, opened)

    def test_bad_observations_and_session_errors_do_not_pass(self):
        layout = mock.Mock(return_value=True)
        regression = mock.Mock(return_value=True)
        fixture = BrowserOracleFixture(lambda page: "not a boolean", layout, regression)
        opened = []

        @contextmanager
        def open_page(viewport):
            opened.append(viewport)
            yield mock.Mock(viewport_size=_size(fixture.desktop))
            if len(opened) == 4:
                raise TimeoutError("private browser teardown detail")

        result = run_browser_oracle(open_page, fixture)
        self.assertFalse(result.passed)
        self.assertEqual(result.interaction.error, "invalid_check_result")
        self.assertTrue(result.responsive_layout[0].passed)
        self.assertEqual(result.responsive_layout[1].error, "viewport_mismatch")
        self.assertEqual(result.regression.error, "execution_error")
        self.assertNotIn("private browser teardown detail", repr(result))
        layout.assert_called_once()
        regression.assert_called_once()

    def test_fixture_cannot_omit_a_check_or_reuse_desktop_width(self):
        with self.assertRaisesRegex(TypeError, "all three"):
            BrowserOracleFixture(_interaction, _layout, None)
        with self.assertRaisesRegex(ValueError, "narrower"):
            BrowserOracleFixture(_interaction, _layout, _regression, mobile=Viewport(1280, 844))
        with self.assertRaisesRegex(ValueError, "positive"):
            Viewport(0, 844)

    @unittest.skipUnless(os.environ.get("HIVO_TEST_BROWSER_ORACLE") == "1", "opt-in synthetic browser smoke")
    def test_real_playwright_synthetic_controls(self):
        from playwright.sync_api import sync_playwright

        root = str(Path(__file__).resolve().parents[1])
        temp_paths = {name: root for name in ("TEMP", "TMP", "TMPDIR")}
        with mock.patch.dict(os.environ, temp_paths), sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server", "--disable-quic"],
            )
            try:
                for case, expected in _CONTROLS.items():
                    with self.subTest(case=case):
                        html = _synthetic_html(*expected[:3])

                        @contextmanager
                        def open_page(viewport):
                            context = browser.new_context(
                                viewport=_size(viewport), offline=True, service_workers="block",
                            )
                            try:
                                context.route("**/*", lambda route: route.abort())
                                page = context.new_page()
                                page.set_default_timeout(2000)
                                page.set_content(html)
                                yield page
                            finally:
                                context.close()

                        self.assert_control_results(run_browser_oracle(open_page, _FIXTURE), expected)
            finally:
                browser.close()
