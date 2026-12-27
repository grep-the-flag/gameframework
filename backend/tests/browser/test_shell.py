"""The shell as the browser serves it (M4-Task-Plan.md Task 13 Step 7; M4-Plan-Findings.md Q15,
Q17, Q19, Q24, PLAN-032, PLAN-059): the served paths, both token sets and the toggle and the
accessibility scan to WCAG 2.1 AA over every state `screens.py` reaches, and the logo.
`test_auth_runs.py` reads the states of its own runs the same way, and compares the registry with
both (PLAN-T15-014)."""

import re
from collections.abc import Callable
from functools import partial

import pytest
from playwright.sync_api import Page

from . import scan
from .conftest import Arrives, Scheme
from .harness import FRAMEWORK, NAVIGATION_MS, Person, act
from .screens import DIALOG_STATES, STATES_FILE, WAYS, account_for, reach, routes, states

pytestmark = pytest.mark.browser

SHELL_STATES = [state for state in states() if state["id"] in WAYS]

INDEX_CSS = STATES_FILE.parents[1] / "index.css"
TOGGLE = "Dark mode"
SCHEMES: list[Scheme] = ["dark", "light"]
OPPOSITE: dict[Scheme, Scheme] = {"dark": "light", "light": "dark"}
ASSET_PATHS = ["/assets/not-there-0123456789.js", "/assets/not-there.css", "/not-there.png"]


def the_app_is_shown(page: Page) -> None:
    """The shell's top bar: its logo, on every route and for every session."""
    act(
        "waiting for the app's logo",
        lambda: page.get_by_role("img", name="grep-the-flag").wait_for(timeout=NAVIGATION_MS),
    )


def test_a_reload_on_any_route_serves_the_app(person: Arrives) -> None:
    """Over `routes.json`, and one path no route names: each answers with the app, not a 404."""
    visitor = person("anna")
    paths = [route["path"] for route in routes()] + ["/not/a/route"]
    assert "/privacy" in paths
    for path in paths:
        response = visitor.open(f"{FRAMEWORK}{path}")
        assert response.status == 200, path
        assert "text/html" in response.headers.get("content-type", ""), path
        the_app_is_shown(visitor.page)


def test_a_missing_asset_is_not_answered_with_the_app(person: Arrives) -> None:
    """The positive control first: the page's own script is served as a script. Then what is not
    there is a 404, and no HTML."""
    visitor = person("anna")
    app = act("reading the app", visitor.open(f"{FRAMEWORK}/privacy").text)
    script = act(
        "reading the page's script",
        lambda: visitor.page.locator("script[src]").first.get_attribute("src"),
    )
    assert script is not None
    assert script in app, "the control's own marker: the app's page names its script"
    served = visitor.open(f"{FRAMEWORK}{script}")
    assert served.status == 200
    assert "javascript" in served.headers.get("content-type", "")
    for path in ASSET_PATHS:
        missing = visitor.open(f"{FRAMEWORK}{path}")
        assert missing.status == 404, path
        assert script not in act("reading the answer", missing.text), path


def tokens() -> dict[Scheme, tuple[str, str]]:
    """The background and text colours of Alptag (`:root`) and Alpnacht (`.dark`), from the
    stylesheet the app is built from."""
    css = INDEX_CSS.read_text()

    def of(selector: str) -> tuple[str, str]:
        [block] = re.findall(selector + r"\s*\{([^}]*)\}", css)
        [background] = re.findall(r"--background:\s*([^;]+);", block)
        [foreground] = re.findall(r"--foreground:\s*([^;]+);", block)
        return background, foreground

    return {"light": of(r":root"), "dark": of(r"\.dark")}


# The page's computed colours, and what each token computes to in the same browser.
COLOURS = """([background, foreground]) => {
  const computed = (property, value) => {
    const probe = document.createElement("i");
    probe.style.setProperty(property, value);
    document.body.appendChild(probe);
    const out = getComputedStyle(probe).getPropertyValue(property);
    probe.remove();
    return out;
  };
  const body = getComputedStyle(document.body);
  return {
    shown: [body.backgroundColor, body.color],
    expected: [computed("background-color", background), computed("color", foreground)],
  };
}"""
STORAGE = """() => {
  const held = (storage) => Object.fromEntries(Object.entries(storage));
  return [held(localStorage), held(sessionStorage), document.cookie];
}"""


def shows_tokens_of(page: Page, scheme: Scheme) -> bool:
    """Whether the page's computed background and text are the scheme's tokens'."""
    seen = act("reading the page's colours", lambda: page.evaluate(COLOURS, list(tokens()[scheme])))
    return seen["shown"] == seen["expected"]


def toggle(visitor: Person) -> None:
    act(
        "pressing the toggle",
        lambda: visitor.page.get_by_role("button", name=TOGGLE).click(timeout=10_000),
    )


def test_the_two_token_sets_differ() -> None:
    """The control of the colour checks: the two schemes' tokens are not the same."""
    assert tokens()["dark"] != tokens()["light"]


def read_in_both_token_sets(
    visitor: Person, scheme: Scheme, way: Callable[[], None], *, dialog: bool = False
) -> None:
    """Under a system setting the page shows that setting's tokens and holds nothing in storage;
    the toggle switches to the other set, sends no request, writes no cookie, and leaves storage
    with the one key `gf-theme` in `localStorage`, holding the mode it switched to. Where a
    modal dialog stands over the page the toggle is not reachable, which is the dialog's doing:
    the colours are read under both system settings, one in each run, and the toggle is shown
    to be out of reach (PLAN-T15-006)."""
    sent: list[str] = []
    visitor.page.on("request", lambda request: sent.append(request.url))
    way()
    assert shows_tokens_of(visitor.page, scheme)
    assert not shows_tokens_of(visitor.page, OPPOSITE[scheme])
    assert act("reading storage", lambda: visitor.page.evaluate(STORAGE)) == [{}, {}, ""]
    if dialog:
        assert visitor.page.get_by_role("button", name=TOGGLE).count() == 0
        return

    jar = visitor.jar()
    sent.clear()
    toggle(visitor)
    visitor.page.wait_for_timeout(500)
    assert shows_tokens_of(visitor.page, OPPOSITE[scheme])
    assert sent == []
    assert visitor.jar() == jar
    assert act("reading storage", lambda: visitor.page.evaluate(STORAGE)) == [
        {"gf-theme": OPPOSITE[scheme]},
        {},
        "",
    ]


@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("state", SHELL_STATES, ids=lambda state: state["id"])
def test_both_token_sets_render_and_the_toggle_is_client_only(
    person: Arrives, state: dict[str, str], scheme: Scheme
) -> None:
    visitor = person(account_for(state, scheme, "tokens"), color_scheme=scheme)
    way = partial(reach, visitor, state)
    read_in_both_token_sets(visitor, scheme, way, dialog=state["id"] in DIALOG_STATES)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_a_mode_toggled_away_from_the_system_setting_holds_across_a_reload(
    person: Arrives, scheme: Scheme
) -> None:
    """In the same browser context, read from the computed colours; and the reload back to the
    system's own setting is not the page's doing: the choice stays until it is toggled again."""
    visitor = person("emil", color_scheme=scheme)
    visitor.open(f"{FRAMEWORK}/privacy")
    the_app_is_shown(visitor.page)
    assert shows_tokens_of(visitor.page, scheme)
    toggle(visitor)
    assert shows_tokens_of(visitor.page, OPPOSITE[scheme])
    act("reloading", lambda: visitor.page.reload(timeout=NAVIGATION_MS))
    the_app_is_shown(visitor.page)
    assert shows_tokens_of(visitor.page, OPPOSITE[scheme])
    assert not shows_tokens_of(visitor.page, scheme)


def test_the_scan_finds_a_planted_violation(person: Arrives) -> None:
    """The WCAG 2.1 AA scan's control: a clean state reports nothing blocking; the same page with
    an image that has no alternative text reports `image-alt`, critical."""
    visitor = person("anna")
    visitor.open(f"{FRAMEWORK}/privacy")
    the_app_is_shown(visitor.page)
    assert scan.blocking(scan.scan(visitor.page)) == []
    scan.plant(visitor.page)
    assert [(each.rule, each.impact) for each in scan.blocking(scan.scan(visitor.page))] == [
        ("image-alt", "critical")
    ]


def test_the_scan_holds_a_page_to_wcag_21_aa(person: Arrives) -> None:
    """PRODUCT.md's target is WCAG 2.1 AA: axe runs its four tag sets for it, and its
    best-practice rules beside them."""
    visitor = person("anna")
    visitor.open(f"{FRAMEWORK}/privacy")
    the_app_is_shown(visitor.page)
    standard = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"]
    assert scan.standard(visitor.page) == standard


# The page's level-one headings, and how wide what it draws is.
OUTLINE = """() => [document.querySelectorAll("h1").length, document.documentElement.scrollWidth]"""
NARROW = 320  # WCAG 1.4.10's width


def scan_state(visitor: Person, way: Callable[[], None]) -> None:
    way()
    if visitor.clock_stopped:
        # axe schedules its work on the page's timers: on a stopped clock the scan never ends.
        act("starting the page's clock again", visitor.page.clock.resume)
    assert scan.blocking(scan.scan(visitor.page)) == []
    # One level-one heading, and nothing off a narrow screen's side (M4 Task 21, A1 and A2): the
    # scan rates a missing heading below what blocks, and it judges no width.
    narrow = lambda: visitor.page.set_viewport_size({"width": NARROW, "height": 800})  # noqa: E731
    act("narrowing the window", narrow)
    headings, width = act("reading the page's outline", lambda: visitor.page.evaluate(OUTLINE))
    assert (headings, width <= NARROW) == (1, True), width


@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("state", SHELL_STATES, ids=lambda state: state["id"])
def test_no_state_has_a_serious_or_critical_violation(
    person: Arrives, state: dict[str, str], scheme: Scheme
) -> None:
    visitor = person(account_for(state, scheme, "scan"), color_scheme=scheme)
    scan_state(visitor, partial(reach, visitor, state))


def test_the_logo_is_served_with_the_app(person: Arrives) -> None:
    """The top bar's logo loads from the served frontend with a nonzero intrinsic size, which the
    missing asset's 404 alone cannot show."""
    visitor = person("anna")
    visitor.open(f"{FRAMEWORK}/privacy")
    logo = visitor.page.get_by_role("img", name="grep-the-flag")
    act("waiting for the logo", lambda: logo.wait_for(timeout=NAVIGATION_MS))
    act(
        "waiting for the logo to load",
        lambda: visitor.page.wait_for_function("document.querySelector('header img').complete"),
    )
    source, width, height = act(
        "reading the logo",
        lambda: logo.evaluate("e => [e.currentSrc, e.naturalWidth, e.naturalHeight]"),
    )
    assert source.startswith(f"{FRAMEWORK}/"), "the logo is served from another origin"
    assert width > 0
    assert height > 0
