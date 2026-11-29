"""Grader-only browser acceptance; this module does not provide isolation.

Keep the fixture and verdict on the grader side, outside agent workspaces,
tools and prompts. The caller must supply a trusted, already scoped session
that loads only the intended artifact with appropriate isolation and timeouts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Generic, Literal, Protocol, TypeVar


class ScopedPage(Protocol):
    """Browser-provided viewport metadata, not a value reported by app code."""

    @property
    def viewport_size(self) -> Mapping[str, object] | None: ...


_Page = TypeVar("_Page", bound=ScopedPage)


@dataclass(frozen=True)
class Viewport:
    width: int
    height: int

    def __post_init__(self) -> None:
        if any(type(size) is not int or size <= 0 for size in (self.width, self.height)):
            raise ValueError("viewport dimensions must be positive integers")


@dataclass(frozen=True)
class BrowserOracleFixture(Generic[_Page]):
    """Trusted checks of a user flow, rendered layout, and preserved behavior.

    Each check must return a literal bool derived from browser observations.
    The layout check is run at both desktop and mobile widths; interaction
    and regression each start independently at desktop width.
    """

    interaction: Callable[[_Page], bool]
    responsive_layout: Callable[[_Page], bool]
    regression: Callable[[_Page], bool]
    desktop: Viewport = Viewport(1280, 800)
    mobile: Viewport = Viewport(390, 844)

    def __post_init__(self) -> None:
        if not all(callable(probe) for probe in (self.interaction, self.responsive_layout, self.regression)):
            raise TypeError("all three browser oracle checks are required")
        if self.mobile.width >= self.desktop.width:
            raise ValueError("mobile viewport must be narrower than desktop")


@dataclass(frozen=True)
class BrowserCheckResult:
    viewport: Viewport
    status: Literal["passed", "failed", "error"]
    error: Literal["viewport_mismatch", "invalid_check_result", "execution_error"] | None = None

    @property
    def passed(self) -> bool:
        return self.status == "passed"


@dataclass(frozen=True)
class BrowserOracleResult:
    interaction: BrowserCheckResult
    responsive_layout: tuple[BrowserCheckResult, BrowserCheckResult]
    regression: BrowserCheckResult

    @property
    def passed(self) -> bool:
        desktop, mobile = self.responsive_layout
        return all(check.passed for check in (self.interaction, desktop, mobile, self.regression))


def _run_check(
    open_page: Callable[[Viewport], AbstractContextManager[_Page]],
    viewport: Viewport,
    probe: Callable[[_Page], bool],
) -> BrowserCheckResult:
    try:
        with open_page(viewport) as page:
            size = page.viewport_size
            if size is None or size.get("width") != viewport.width or size.get("height") != viewport.height:
                return BrowserCheckResult(viewport, "error", "viewport_mismatch")
            verdict = probe(page)
            if type(verdict) is not bool:
                return BrowserCheckResult(viewport, "error", "invalid_check_result")
            return BrowserCheckResult(viewport, "passed" if verdict else "failed")
    except Exception:
        # Browser errors can contain application text, URLs, or host paths.
        pass
    return BrowserCheckResult(viewport, "error", "execution_error")


def run_browser_oracle(
    open_page: Callable[[Viewport], AbstractContextManager[_Page]],
    fixture: BrowserOracleFixture[_Page],
) -> BrowserOracleResult:
    """Run all required checks; a missing observation or session error cannot pass.

    For each call, ``open_page`` must set the requested viewport before loading
    the artifact, yield a fresh page with clean state, then dispose of it. The
    driver neither launches a browser nor accepts a URL or workspace path.
    """
    return BrowserOracleResult(
        interaction=_run_check(open_page, fixture.desktop, fixture.interaction),
        responsive_layout=(
            _run_check(open_page, fixture.desktop, fixture.responsive_layout),
            _run_check(open_page, fixture.mobile, fixture.responsive_layout),
        ),
        regression=_run_check(open_page, fixture.desktop, fixture.regression),
    )
