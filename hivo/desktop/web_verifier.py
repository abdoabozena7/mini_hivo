"""Offline, prompt-derived behavioral checks for static web workspaces."""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, fields
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4
import mimetypes
import os
import re
import shutil
import unicodedata

from .protocol import VerificationCheckRecord, VerificationStatus

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Locator, Page, Response, Route

_FilterMode = Literal["auto", "search", "status", "both"]
_State = Literal["all", "active", "completed"]


@dataclass(frozen=True)
class WebBehaviorSpec:
    """Override only non-None fields; base filesystem/browser checks are mandatory.

    ``expected_text`` accepts one string or a tuple of alternatives (empty to
    disable the greeting check). Selectors target the app's public DOM, not its
    storage or JavaScript internals. ``items_selector`` should select whole rows.
    """

    entry_html: str | None = None
    expected_text: str | tuple[str, ...] | None = None
    require_persistence: bool | None = None
    require_filter: bool | None = None
    filter_mode: _FilterMode | None = None
    filter_states: tuple[_State, ...] | None = None
    input_selector: str | None = None
    submit_selector: str | None = None
    items_selector: str | None = None
    search_selector: str | None = None
    all_filter_selector: str | None = None
    active_filter_selector: str | None = None
    completed_filter_selector: str | None = None


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[\u0640\u064b-\u065f\u0670]", "", text).translate(str.maketrans("أإآ", "ااا"))
    return " ".join(text.split())


_STATE_LABELS = {
    "all": r"(?:show )?all(?: (?:items|tasks|todos))?|(?:عرض )?الكل|الجميع|كل المهام",
    "active": r"(?:show )?(?:active|pending|incomplete|not completed|remaining)(?: (?:items|tasks|todos))?"
              r"|(?:ال)?نشطة|(?:ال)?متبقية|غير (?:ال)?مكتملة|قيد التنفيذ",
    "completed": r"(?:show )?(?:completed|done|finished)(?: (?:items|tasks|todos))?"
                 r"|(?:ال)?مكتملة|(?:ال)?منجزة|تمت",
}


def derive_web_spec_from_prompt(prompt: str, entry_html: str) -> WebBehaviorSpec:
    """Recognize supported English/Arabic obligations without evaluating model prose."""
    text = _normalize(prompt)
    hello = (
        entry_html.replace("\\", "/").rsplit("/", 1)[-1].casefold() == "hello.html"
        or bool(re.search(r"\bhello[\s-]+world\b|(?:اهلا|مرحبا)\s+(?:ب)?العالم", text))
    )
    persistence = bool(re.search(
        r"\b(?:persist\w*|reload\w*|reopen\w*|local\s*storage|to-?dos?|to do list)\b"
        r"|اعادة (?:الفتح|التحميل)|بعد فتح|يحفظ|تحفظ|حفظ المهمة|مهام", text,
    ))
    states = tuple(
        state for state, pattern in (
            ("active", r"\b(?:active|incomplete|pending|not completed)\b|نشطة|غير (?:ال)?مكتملة|قيد التنفيذ"),
            ("completed", r"\bcompleted\b|مكتملة|منجزة"),
        ) if re.search(pattern, re.sub(r"\bnot completed\b|غير (?:ال)?مكتملة", "", text)
                       if state == "completed" else text)
    )
    search = bool(re.search(r"\bsearch\w*\b|بحث", text))
    filtering = bool(states or search or re.search(r"\bfilter\w*\b|فلتر|تصفية", text))
    mode = "both" if search and states else "search" if search else "status" if states else "auto"
    return WebBehaviorSpec(
        entry_html=entry_html,
        expected_text=("hello world", "أهلا", "مرحبا", "العالم") if hello else (),
        require_persistence=persistence, require_filter=filtering, filter_mode=mode, filter_states=states,
    )


def _effective_spec(prompt: str, entry_html: str, override: WebBehaviorSpec | None) -> WebBehaviorSpec:
    if override is None:
        return derive_web_spec_from_prompt(prompt, entry_html)
    base = derive_web_spec_from_prompt(prompt, override.entry_html if override.entry_html is not None else entry_html)
    return WebBehaviorSpec(**{
        field.name: getattr(base, field.name) if getattr(override, field.name) is None else getattr(override, field.name)
        for field in fields(WebBehaviorSpec)
    })


class _Failed(Exception):
    pass


class _Unavailable(Exception):
    pass


def _blocked_part(part: str) -> bool:
    name = part.rstrip(" .").casefold()
    return (
        not name or name == ".git" or name.startswith(".env")
        or any(char in part for char in "\\:") or any(ord(char) < 32 for char in part)
    )


def _workspace_file(root: Path, relative: str) -> Path:
    parts = relative.split("/")
    if any(_blocked_part(part) for part in parts):
        raise ValueError("Invalid or private workspace path")
    path = root.joinpath(*parts).resolve(strict=True)
    resolved_parts = path.relative_to(root).parts
    if any(_blocked_part(part) for part in resolved_parts):
        raise ValueError("Invalid or private workspace path")
    if not path.is_file():
        raise FileNotFoundError("Not a workspace file")
    return path


@contextmanager
def _serve_workspace(root: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self._send_file(with_body=True)

        def do_HEAD(self):
            self._send_file(with_body=False)

        def _send_file(self, *, with_body: bool):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            try:
                url = urlsplit(self.path)
                if url.scheme or url.netloc or not url.path.startswith("/"):
                    raise ValueError("Not a workspace URL")
                relative = unquote(url.path[1:], errors="strict")
                if not relative or relative.endswith("/"):
                    relative += "index.html"
                path = _workspace_file(root, relative)
                stream = path.open("rb")
            except (OSError, ValueError, RuntimeError):
                self.send_error(404)
                return
            with stream:
                media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", media_type + ("; charset=utf-8" if media_type == "text/html" else ""))
                self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                if with_body:
                    try:
                        shutil.copyfileobj(stream, self.wfile)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError as exc:
        raise _Unavailable("Could not start the loopback web server.") from exc
    with server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


_HTML_TAGS = frozenset(
    "html head body title meta link style script noscript template main section header footer article aside nav "
    "h1 h2 h3 h4 h5 h6 div span p pre strong em b i a br hr label form input textarea button select option "
    "fieldset legend ul ol li dl dt dd table thead tbody tr td th figure figcaption img picture video audio "
    "canvas svg math details summary dialog".split()
)


class _HTMLSource(HTMLParser):
    has_markup = False

    def handle_decl(self, decl: str) -> None:
        self.has_markup |= bool(re.match(r"doctype\s+html(?:\s|$)", decl, re.IGNORECASE))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.has_markup |= tag in _HTML_TAGS or "-" in tag


def _assert_html_file(root: Path, relative: str) -> None:
    try:
        path = _workspace_file(root, relative)
        source = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, RuntimeError) as exc:
        raise _Failed("Entry HTML is missing, unreadable, or outside the public workspace.") from exc
    parser = _HTMLSource()
    parser.feed(source)
    # HTMLParser does not report an unfinished tag or raw-text element as an error.
    unfinished = parser.cdata_elem is not None or bool(re.match(r"^<(?:[a-zA-Z/!?])", parser.rawdata))
    parser.close()
    if path.suffix.casefold() not in {".htm", ".html"} or "\0" in source or unfinished or not parser.has_markup:
        raise _Failed("Entry must contain non-empty HTML markup.")


@contextmanager
def _headless_chromium(timeout_ms: int):
    with ExitStack() as stack:
        try:
            from playwright.sync_api import sync_playwright

            playwright = stack.enter_context(sync_playwright())
            browser = playwright.chromium.launch(headless=True, timeout=max(timeout_ms, 15_000))
        except Exception as exc:
            raise _Unavailable(f"Playwright Chromium could not start ({type(exc).__name__}).") from exc
        def close_browser() -> None:
            # A teardown error must never replace the verification outcome being propagated.
            try:
                browser.close()
            except Exception:
                pass

        stack.callback(close_browser)
        yield browser


def _new_context(browser: Browser, origin: str, timeout_ms: int, **options) -> BrowserContext:
    def guard(route: Route) -> None:
        request = route.request
        if request.url.startswith(origin + "/") and request.method in {"GET", "HEAD"}:
            route.continue_()
        else:
            route.abort()

    context = browser.new_context(service_workers="block", **options)
    try:
        context.set_default_timeout(timeout_ms)
        context.set_default_navigation_timeout(max(timeout_ms, 8_000))
        context.route("**/*", guard)
        if hasattr(context, "route_web_socket"):
            context.route_web_socket("**/*", lambda socket: socket.close())
    except Exception:
        context.close()
        raise
    return context


class _BrowserEvidence:
    def __init__(self, origin: str, timeout_ms: int):
        self.origin = origin
        self.timeout_ms = timeout_ms
        self.http_statuses: list[int] = []
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []
        self.failed_local_requests: list[str] = []
        self.ran = False
        self.stage = "browser setup"

    def new_page(self, context: BrowserContext) -> Page:
        page = context.new_page()

        def record_response(response: Response) -> None:
            if response.url.startswith(self.origin + "/") and response.status >= 400:
                self.failed_local_requests.append(f"HTTP {response.status}: {urlsplit(response.url).path}")

        def record_failed_request(request) -> None:
            if request.url.startswith(self.origin + "/"):
                self.failed_local_requests.append(f"{request.failure}: {urlsplit(request.url).path}")

        page.on("pageerror", lambda error: self.page_errors.append(str(error)[:500]))
        page.on("console", lambda message: self.console_errors.append(message.text[:500])
                if message.type == "error" else None)
        page.on("response", record_response)
        page.on("requestfailed", record_failed_request)
        return page

    def assert_clean(self) -> None:
        if self.page_errors or self.console_errors or self.failed_local_requests:
            raise _Failed(
                f"Browser reported {len(self.page_errors)} page errors, {len(self.console_errors)} console errors, "
                f"and {len(self.failed_local_requests)} failed local requests."
            )

    def check_load(self, page: Page, response: Response | None) -> None:
        if response is not None:
            self.http_statuses.append(response.status)
        if response is None or response.status != 200 or not page.url.startswith(self.origin + "/"):
            raise _Failed("Entry page did not load from the workspace with HTTP 200.")
        self.assert_clean()
        _wait_for(page, lambda: bool(_visible_inner_text(page.locator("body")).strip()),
                  self.timeout_ms, "Entry page has no visible text.")


def _visible_inner_text(locator: Locator) -> str:
    # innerText already handles display/visibility CSS, but includes opacity-zero descendants.
    return locator.evaluate("""element => {
        const options = {checkOpacity: true, checkVisibilityCSS: true};
        if (element.checkVisibility(options) &&
            !Array.from(element.querySelectorAll('*')).some(el => getComputedStyle(el).opacity === '0')) {
            return element.innerText;
        }
        const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        const range = document.createRange();
        const fragments = [];
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            let parent = node.parentElement;
            while (parent && getComputedStyle(parent).display === 'contents') parent = parent.parentElement;
            if (!parent?.checkVisibility(options)) continue;
            range.selectNodeContents(node);
            if (Array.from(range.getClientRects()).some(({width, height}) => width && height)) {
                fragments.push(node.textContent);
            }
        }
        return fragments.join(' ');
    }""")


def _wait_for(page: Page, predicate, timeout_ms: int, message: str) -> None:
    deadline = monotonic() + timeout_ms / 1000
    while not predicate():
        remaining_ms = (deadline - monotonic()) * 1000
        if remaining_ms <= 0:
            raise _Failed(message)
        page.wait_for_timeout(min(50, remaining_ms))


def _visible(*locators: Locator) -> Locator | None:
    return next((element for locator in locators for element in locator.all() if element.is_visible()), None)


_SEARCH_INPUT = (
    'input[type="search" i], input[role="searchbox"], input[id*="search" i], input[name*="search" i], '
    'input[data-testid*="search" i], input[placeholder*="search" i], input[placeholder*="بحث"], '
    'input[id*="filter" i], input[data-testid*="filter" i]'
)
_TEXT_INPUT = f':is(input:not([type]), input[type="text" i], textarea):not(:is({_SEARCH_INPUT}))'
_TASK_FIELDS = ('[data-testid="task-input"], [data-testid="todo-input"], [data-testid="new-task"], '
                '[data-testid="new-todo"], input[id*="task" i], input[id*="todo" i], input[name*="task" i]')
_ADD_NAME = re.compile(r"\b(?:add|save|create|submit)\b|أضف|اضف|[إا]ضاف|حفظ", re.IGNORECASE)
_SUBMIT = 'button[type="submit" i], input[type="submit" i]'


def _add_task(page: Page, spec: WebBehaviorSpec, timeout_ms: int) -> str:
    field = _visible(page.locator(spec.input_selector)) if spec.input_selector else _visible(
        page.locator(f":is({_TASK_FIELDS}):is({_TEXT_INPUT})"),
        page.locator(f"form {_TEXT_INPUT}"),
        page.locator(_TEXT_INPUT),
    )
    if field is None:
        raise _Failed("No visible task text input was found.")
    marker = f"مهمة اختبار {uuid4().hex[:8]}"
    field.fill(marker)
    form = field.locator("xpath=ancestor::form[1]")
    if spec.submit_selector:
        button = _visible(page.locator(spec.submit_selector))
        if button is None:
            raise _Failed("The specified task submit control is not visible.")
    else:
        button = _visible(
            page.locator('[data-testid="add-task"], [data-testid="add-todo"], [data-testid="todo-submit"]'),
            form.locator(_SUBMIT),
            form.get_by_role("button", name=_ADD_NAME),
            page.get_by_role("button", name=_ADD_NAME),
            page.locator(_SUBMIT),
        )
        if button is None:
            buttons = page.get_by_role("button").all()
            if len(buttons) == 1:
                button = _visible(buttons[0])
    if button is not None:
        button.click()
    elif form.count():
        field.press("Enter")
    else:
        raise _Failed("No visible task submit control or form was found.")
    _assert_task(page, marker, timeout_ms, "was not visible after submission")
    return marker


def _assert_task(page: Page, marker: str, timeout_ms: int, failure: str) -> None:
    task = page.get_by_text(marker)
    _wait_for(page, lambda: any(marker in _visible_inner_text(element) for element in task.all()),
              timeout_ms, f"Created task {failure}.")


_ITEM_SELECTORS = (
    '[data-testid$="-item" i], [data-testid="item" i], [data-item]',
    '#items > *, #tasks > *, #todos > *, #todo-list > *, #task-list > *, #results > *, '
    '.todo-list > *, .task-list > *, .item-list > *',
    'main li, main article, main [role="listitem"], table > tbody > tr',
    'ul > li, ol > li, [role="listitem"], article',
    'div[data-status], div[data-completed], .todo-item, .task-item, .filter-item, .item',
)
_ITEM_SNAPSHOT = """rows => rows.flatMap(row => {
    if (!row.getClientRects().length || !row.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return [];
    if (row.matches('[role="status"], [data-empty], .empty-state')) return [];
    const text = row.innerText.trim().replace(/\\s+/g, ' ');
    if (!text) return [];
    const checkbox = row.querySelector('input[type="checkbox"], [role="checkbox"]');
    const state = (row.dataset.completed ?? row.dataset.status ?? row.dataset.state ?? '').trim().toLowerCase();
    const flag = checkbox?.getAttribute('aria-checked');
    let completed = null;
    if (typeof checkbox?.checked === 'boolean') completed = checkbox.checked;
    else if (flag === 'true' || flag === 'false') completed = flag === 'true';
    else if (/^(true|1|completed|complete|done|finished)$/.test(state)) completed = true;
    else if (/^(false|0|active|pending|incomplete|open|todo)$/.test(state)) completed = false;
    else if (row.matches('.completed, .complete, .done, .is-completed, .is-done')) completed = true;
    else if (row.matches('.active, .pending, .incomplete')) completed = false;
    return [[text, completed]];
})"""


def _rows(page: Page, spec: WebBehaviorSpec) -> Locator:
    if spec.items_selector:
        return page.locator(spec.items_selector)
    for selector in _ITEM_SELECTORS:
        rows = page.locator(selector)
        if _items(rows):
            return rows
    return page.locator(", ".join(_ITEM_SELECTORS))


def _items(rows: Locator) -> Counter[tuple[str, bool | None]]:
    return Counter(tuple(item) for item in rows.evaluate_all(_ITEM_SNAPSHOT))


def _state_label(state: _State):
    return re.compile(rf"^(?:{_STATE_LABELS[state]})(?:\s*\(\d+\))?$", re.IGNORECASE)


def _status_controls(page: Page, spec: WebBehaviorSpec) -> dict[_State, tuple[Locator, int | None]]:
    controls = {}
    for select in page.locator("select").all():
        if not select.is_visible():
            continue
        choices = {}
        for index, option in enumerate(select.locator("option").all()):
            labels = (_normalize(option.get_attribute("value") or ""), _normalize(option.inner_text()))
            for state in _STATE_LABELS:
                if any(_state_label(state).fullmatch(label) for label in labels):
                    choices[state] = (select, index)
        if "all" in choices and len(choices) > len(controls):
            controls = choices
    for state, selector in (
        ("all", spec.all_filter_selector), ("active", spec.active_filter_selector),
        ("completed", spec.completed_filter_selector),
    ):
        label = _state_label(state)
        if selector:
            button = _visible(page.locator(selector))
            if button is None:
                raise _Failed(f"Specified '{state}' filter control is not visible.")
        else:
            button = _visible(
                page.locator(f'[data-testid="filter-{state}" i], :is(button, a, [role="tab"])[data-filter="{state}" i]'),
                page.get_by_role("button", name=label), page.get_by_role("tab", name=label),
                page.get_by_role("radio", name=label), page.get_by_role("link", name=label),
            )
        if button is not None:
            controls[state] = (button, None)
    return controls


def _select(control: tuple[Locator, int | None]) -> None:
    locator, index = control
    if index is None:
        locator.click()
    else:
        locator.select_option(index=index)


def _status_filter(page: Page, spec: WebBehaviorSpec, controls: dict, timeout_ms: int, marker: str | None) -> None:
    states = tuple(state for state in (spec.filter_states or ("active", "completed"))
                   if state != "all" and (spec.filter_states or state in controls))
    if "all" not in controls or not states or any(state not in controls for state in states):
        raise _Failed("Status filtering needs an All control and the requested Active/Completed controls.")
    original = _items(_rows(page, spec))
    _select(controls["all"])
    rows = _rows(page, spec)
    _wait_for(page, lambda: original <= _items(rows), timeout_ms, "All filter removed existing items.")
    baseline = _items(rows)
    if marker and not any(state is True for _, state in baseline):
        created = rows.filter(has_text=marker)
        toggle = _visible(created.locator('input[type="checkbox"], [role="checkbox"]'),
                          created.get_by_role("button", name=re.compile(r"complete|done|إكمال|تمت", re.IGNORECASE)))
        if toggle is not None:
            if len(baseline) < 2:
                _add_task(page, spec, timeout_ms)
            toggle.click()
            _wait_for(page, lambda: any(marker in text and state is True for text, state in _items(rows)),
                      timeout_ms, "Could not mark the test task completed for the filter check.")
            baseline = _items(rows)
    if not any(state is True for _, state in baseline) or not any(state is not True for _, state in baseline):
        raise _Failed("Status filtering needs distinguishable Active and Completed items.")
    for state in states:
        expected = Counter({item: count for item, count in baseline.items() if (item[1] is True) == (state == "completed")})
        _select(controls[state])
        _wait_for(page, lambda: _items(rows) == expected, timeout_ms,
                  f"'{state}' filter did not show exactly the expected items.")
        _select(controls["all"])
        _wait_for(page, lambda: _items(rows) == baseline, timeout_ms, "All filter did not restore the original items.")


def _search_filter(page: Page, spec: WebBehaviorSpec, search: Locator, timeout_ms: int, marker: str | None) -> None:
    def search_for(value: str) -> None:
        search.fill(value)
        search.blur()
        button = _visible(search.locator("xpath=ancestor::form[1]").get_by_role(
            "button", name=re.compile(r"\bsearch\b|بحث", re.IGNORECASE),
        ))
        if button is not None:
            button.click()

    original = _items(_rows(page, spec))
    search_for("")
    rows = _rows(page, spec)
    _wait_for(page, lambda: original <= _items(rows), timeout_ms, "Clear search removed existing items.")
    baseline = _items(rows)
    if len(baseline) < 2 and marker:
        _add_task(page, spec, timeout_ms)
        rows = _rows(page, spec)
        baseline = _items(rows)
    for text, _ in baseline:
        for term in re.findall(r"\w+", text):
            expected = Counter({item: count for item, count in baseline.items() if _normalize(term) in _normalize(item[0])})
            if 0 < expected.total() < baseline.total():
                search_for(term)
                _wait_for(page, lambda: _items(rows) == expected, timeout_ms,
                          "Search filter did not show exactly the matching items.")
                search_for("")
                _wait_for(page, lambda: _items(rows) == baseline, timeout_ms,
                          "Clearing search did not restore the original items.")
                return
    raise _Failed("Search filtering needs visible items with distinguishable text.")


def _check_filter(page: Page, spec: WebBehaviorSpec, timeout_ms: int, marker: str | None) -> None:
    mode = spec.filter_mode or "auto"
    controls = _status_controls(page, spec) if mode != "search" else {}
    use_status = mode in {"status", "both"} or (mode == "auto" and "all" in controls and len(controls) > 1)
    if use_status:
        _status_filter(page, spec, controls, timeout_ms, marker)
    if not use_status or mode == "both":
        search = _visible(page.locator(spec.search_selector or _SEARCH_INPUT))
        if search is None:
            raise _Failed("No visible search input or usable status filter controls were found.")
        _search_filter(page, spec, search, timeout_ms, marker)


class WebBehavioralVerifier:
    """Verify a workspace over loopback in a clean browser; never write to it.

    Verification is bounded, using only local assets and actual browser DOM and
    storage transitions. Pass an explicit spec when prompt heuristics or common
    control labels do not match the application.
    """

    def __init__(self, workspace_root: str | Path, *, timeout_ms: int = 5_000):
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        self.workspace_root = Path(workspace_root)
        self.timeout_ms = timeout_ms

    def verify(self, entry_html: str = "index.html", prompt: str = "", *,
               spec: WebBehaviorSpec | None = None) -> VerificationCheckRecord:
        spec = _effective_spec(prompt, entry_html, spec)
        relative = (spec.entry_html if spec.entry_html is not None else entry_html).replace("\\", "/")
        checks: list[str] = []
        evidence = _BrowserEvidence("", self.timeout_ms)
        status: VerificationStatus = "verified_failed"
        try:
            root = self.workspace_root.resolve(strict=True)
            _assert_html_file(root, relative)
            checks.append("entry_html")
            with _serve_workspace(root) as origin, _headless_chromium(self.timeout_ms) as browser:
                evidence.origin = origin
                self._run(browser, origin + "/" + quote(relative), spec, evidence, checks)
            status, summary = "verified_passed", "Required web behaviors passed in headless Chromium."
        except _Unavailable as exc:
            status, summary = "verification_unavailable", str(exc)
        except _Failed as exc:
            summary = str(exc)
        except Exception as exc:
            if checks and not evidence.ran:
                status = "verification_unavailable"
            summary = f"Web verification could not complete {evidence.stage} ({type(exc).__name__})."
        return VerificationCheckRecord(
            check_id=f"web-{uuid4().hex}", kind="web_behavior", name="Web behavioral verification",
            status=status, summary=summary, artifacts=(),
            details={
                "entry_html": relative, "checks": checks, "browser_checks_ran": evidence.ran,
                "http_statuses": evidence.http_statuses, "page_errors": evidence.page_errors,
                "console_errors": evidence.console_errors, "failed_local_requests": evidence.failed_local_requests,
                "stage": evidence.stage,
            },
        )

    def _run(self, browser: Browser, url: str, spec: WebBehaviorSpec, evidence: _BrowserEvidence,
             checks: list[str]) -> None:
        marker = None
        with closing(_new_context(browser, evidence.origin, self.timeout_ms)) as context:
            page = evidence.new_page(context)
            evidence.stage = "initial page load"
            evidence.ran = True
            evidence.check_load(page, page.goto(url, wait_until="networkidle"))
            checks.append("initial_load")
            if spec.expected_text:
                expected = (spec.expected_text,) if isinstance(spec.expected_text, str) else spec.expected_text
                terms = tuple(filter(None, map(_normalize, expected)))

                def has_expected_text() -> bool:
                    rendered = _normalize(_visible_inner_text(page.locator("body")))
                    return any(term in rendered for term in terms)

                _wait_for(page, has_expected_text, self.timeout_ms, "Expected greeting or required text was not visible.")
                checks.append("expected_text")
            if spec.require_persistence:
                evidence.stage = "task creation"
                marker = _add_task(page, spec, self.timeout_ms)
                checks.append("task_creation")
                evidence.stage = "reload"
                evidence.check_load(page, page.reload(wait_until="networkidle"))
                _assert_task(page, marker, self.timeout_ms, "disappeared after reload")
                checks.append("reload")
                try:
                    storage = context.storage_state(indexed_db=True)
                except TypeError:
                    storage = context.storage_state()
            elif spec.require_filter:
                evidence.stage = "filtering"
                _check_filter(page, spec, self.timeout_ms, marker)
                checks.append("filter")
            evidence.assert_clean()
        if marker is not None:
            evidence.stage = "reopen"
            with closing(_new_context(browser, evidence.origin, self.timeout_ms, storage_state=storage)) as context:
                page = evidence.new_page(context)
                evidence.check_load(page, page.goto(url, wait_until="networkidle"))
                _assert_task(page, marker, self.timeout_ms, "disappeared after reopening in a new browser context")
                checks.append("reopen")
                if spec.require_filter:
                    evidence.stage = "filtering"
                    _check_filter(page, spec, self.timeout_ms, marker)
                    checks.append("filter")
                evidence.assert_clean()
        checks.append("browser_health")
