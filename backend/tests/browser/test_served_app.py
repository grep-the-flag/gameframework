"""The app as it stands, through H8 (M4-Task-Plan.md Task 11 Step 4; M3 Task 20, E-a-1;
M4-Plan-Findings.md "Task 11, ruled at its section review", the framing control)."""

from urllib.parse import urlsplit

import pytest

from ..integration.h7.person import until
from .conftest import Arrives
from .harness import FRAMEWORK, NAVIGATION_MS, BrowserStack, act, titled
from .people import controls
from .recorder import EVENT_DOMAIN
from .test_demo_event import planted

pytestmark = pytest.mark.browser

# What Chromium shows in a frame it refused to fill.
REFUSED_FRAME = "chrome-error://chromewebdata/"


# The approved policy of the app's document (M4 security gate, (n)).
APP_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)
# A script written into the page: whether it ran, and what the browser said it refused.
PLANT_SCRIPT = """() => new Promise((done) => {
  let refused = null;
  addEventListener("securitypolicyviolation", (event) => {
    refused = event.effectiveDirective;
  }, true);
  const script = document.createElement("script");
  script.textContent = "window.h8Planted = true";
  document.body.append(script);
  setTimeout(() => done({ran: window.h8Planted === true, refused}), 500);
})"""


# What the browser refuses from here on, kept in the page to be asked for.
HEARD = """() => {
  window.h8Refused = [];
  addEventListener("securitypolicyviolation", (event) => {
    window.h8Refused.push(event.effectiveDirective);
  }, true);
}"""


def test_the_apps_document_runs_no_script_written_into_it(person: Arrives) -> None:
    """The header the browser got, and a script planted into the page it holds for."""
    emil = person("emil")

    served = emil.open(f"{FRAMEWORK}/login")

    planted = act("planting a script", lambda: emil.page.evaluate(PLANT_SCRIPT))
    assert planted == {"ran": False, "refused": "script-src-elem"}
    headers = act("reading the headers", served.all_headers)
    assert headers.get("content-security-policy") == APP_POLICY


def test_the_walks_planted_button_opens_its_tab_under_the_apps_policy(person: Arrives) -> None:
    """The walk plants a button to show that its checks find one (M4 security gate, (n)): under the
    policy the browser got, it is listed, it opens its tab, the policy refuses nothing, and it is
    gone afterwards."""
    emil = person("emil")
    served = emil.open(f"{FRAMEWORK}/login")
    headers = act("reading the headers", served.all_headers)
    assert headers.get("content-security-policy") == APP_POLICY
    page = emil.page
    act("listening for refusals", lambda: page.evaluate(HEARD))
    # A game's host that no run routes: the edge answers it.
    door = f"https://cabin.{EVENT_DOMAIN}/"
    button = f'<button id="planted" data-opens="{door}">planted</button>'

    with planted(page, button):
        assert "button:planted" in controls(page)
        assert urlsplit(door).netloc in act("reading the page", page.content)
        act("pressing it", page.locator("#planted").click)

        def said() -> tuple[list[str], list[str]]:
            refused = act("asking what was refused", lambda: page.evaluate("window.h8Refused"))
            return list(refused), [tab.url for tab in emil.context.pages[1:]]

        def settled() -> bool:
            """The policy said no, or the new tab has got to an address."""
            refused, tabs = said()
            return bool(refused) or any(url not in ("", "about:blank") for url in tabs)

        until("the tab or a refusal", settled, NAVIGATION_MS / 1000)
        assert said() == ([], [door])

    assert page.locator("#planted").count() == 0


def test_the_app_is_served_through_the_edge_and_cannot_be_framed(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    """The scaffold's page loads on the framework's host, and a page on a game's host that frames
    it shows nothing. The positive control first: a frame of a page that allows framing, the game's
    own, renders in the same page."""
    emil = person("emil")
    emil.log_in()
    emil.start_the_game(browser_stack.game)

    served = emil.open(f"{FRAMEWORK}/")
    assert served.status == 200
    assert titled(emil.page, "Browser harness · Gameframework")

    page = f"{browser_stack.game}/plant?later=1"
    assert emil.open(page).status == 200
    allowed = emil.framed(f"{page}&framed=1")
    assert (allowed.url, allowed.title()) == (f"{page}&framed=1", "plant")

    refused = emil.framed(f"{FRAMEWORK}/")
    assert refused.url == REFUSED_FRAME
    assert emil.refused_to_frame(f"{FRAMEWORK}/")


def test_the_apps_document_is_never_stored_and_its_files_are(person: Arrives) -> None:
    """The document is sent `no-store`, by whichever of its addresses it is reached (M4 security
    gate, F-2), read from what the browser received. The build's files, named after their content,
    carry no such header, and a missing one is no document."""
    emil = person("emil")
    for path in ("/", "/login", "/loot", "/privacy", "/index.html", "/nowhere"):
        served = emil.open(f"{FRAMEWORK}{path}")
        assert served.status == 200, path
        assert served.all_headers().get("cache-control") == "no-store", path

    emil.open(f"{FRAMEWORK}/")
    script = "document.querySelector('script[src]').src"
    address = str(act("reading the script's address", lambda: emil.page.evaluate(script)))
    built = emil.open(address)
    assert built.status == 200 and "/assets/" in address
    assert "cache-control" not in built.all_headers()
    assert emil.open(f"{FRAMEWORK}/assets/nothing").status == 404
