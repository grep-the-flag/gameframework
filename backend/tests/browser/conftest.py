"""H8's fixtures (M4-Task-Plan.md Task 11): the stack a browser test plays on, once per test
session — compose.yaml pins its container names, so one stack runs per daemon — and a person: a page
in a browser context of its own, on the players' network, for one named account."""

from collections.abc import Callable, Iterator
from typing import Any, Literal, Protocol

import pytest
from playwright.sync_api import Playwright, sync_playwright

from .harness import BASE_SETUP, BrowserStack, Person, Setup
from .harness import browser_stack as prepared

Tell = Callable[[str], None]
Scheme = Literal["light", "dark"]


class Arrives(Protocol):
    def __call__(self, name: str, *, color_scheme: Scheme | None = None) -> Person: ...


@pytest.fixture(scope="session")
def tell(request: pytest.FixtureRequest) -> Tell:
    """Says something in the output of the run itself, whether it passes or not."""
    capture: Any = request.config.pluginmanager.getplugin("capturemanager")

    def say(text: str) -> None:
        with capture.global_and_fixture_disabled():
            print(f"\n{text}", flush=True)

    return say


@pytest.fixture(scope="session")
def browser_stack(tell: Tell) -> Iterator[BrowserStack]:
    with prepared(tell) as ready:
        yield ready


@pytest.fixture(scope="session")
def driver() -> Iterator[Playwright]:
    """The Playwright client, once: its sync API runs one of itself per thread."""
    with sync_playwright() as playwright:
        yield playwright


@pytest.fixture
def the_run(request: pytest.FixtureRequest, browser_stack: BrowserStack) -> str:
    """The run the module names, as `SETUP` (its event, its phase and its roster): the current run
    when it is that, otherwise it is finished and a new one starts from the named setup. A module
    that names none plays on the base event, running, one team for each of the five names (M4
    Task 16, PLAN-T16-004): modules stay independent of their order."""
    marked = request.node.get_closest_marker("run_setup")
    setup = marked.args[0] if marked is not None else getattr(request.module, "SETUP", BASE_SETUP)
    assert isinstance(setup, Setup), setup
    return browser_stack.switcher.to(setup)


@pytest.fixture
def person(browser_stack: BrowserStack, driver: Playwright, the_run: str) -> Iterator[Arrives]:
    """Whoever a test names, each in a browser context of their own, closed after the test."""
    browser = driver.chromium.connect_over_cdp(browser_stack.chromium.endpoint)
    people: list[Person] = []

    def arrives(name: str, *, color_scheme: Scheme | None = None) -> Person:
        # The system's setting, as the page's `prefers-color-scheme` sees it (Q19).
        options: dict[str, Any] = {} if color_scheme is None else {"color_scheme": color_scheme}
        somebody = Person(browser.new_context(**options), browser_stack.accounts[name])
        people.append(somebody)
        return somebody

    yield arrives
    for somebody in people:
        somebody.leave()
    browser.close()
