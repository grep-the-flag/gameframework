"""H8's fixtures (M4-Task-Plan.md Task 11): the stack a browser test plays on, once per test
session — compose.yaml pins its container names, so one stack runs per daemon — and a person: a page
in a browser context of its own, on the players' network, for one named account."""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from playwright.sync_api import Playwright, sync_playwright

from .harness import BrowserStack, Person
from .harness import browser_stack as prepared

Tell = Callable[[str], None]
Arrives = Callable[[str], Person]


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
def person(browser_stack: BrowserStack, driver: Playwright) -> Iterator[Arrives]:
    """Whoever a test names, each in a browser context of their own, closed after the test."""
    browser = driver.chromium.connect_over_cdp(browser_stack.chromium.endpoint)
    people: list[Person] = []

    def arrives(name: str) -> Person:
        somebody = Person(browser.new_context(), browser_stack.accounts[name])
        people.append(somebody)
        return somebody

    yield arrives
    for somebody in people:
        somebody.leave()
    browser.close()
