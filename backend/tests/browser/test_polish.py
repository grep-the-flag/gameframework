"""The player screens against their layout source (M4 Task 21), read from what the browser
computes: the token, type and layout rows that the WCAG 2.1 AA scan cannot judge. The states are
`screens.py`'s; a token is compared with what the same browser computes it to, and an undefined one
computes to nothing that a page would draw."""

import json
import re
from typing import Any

import pytest
from playwright.sync_api import Page, Route, expect

from .conftest import Arrives, Scheme
from .harness import ACTION_MS, act
from .screens import CODES, MADE_UP_CODE, panel_captain, reach, states

pytestmark = pytest.mark.browser

SCHEMES: list[Scheme] = ["dark", "light"]
STATES = {state["id"]: state for state in states()}

# What the reads share: a token as a colour, two colours' WCAG contrast, an element's style.
SHARED = """
  const probe = (property, value) => {
    const i = document.createElement("i");
    i.style.setProperty(property, value);
    document.body.appendChild(i);
    const out = getComputedStyle(i).getPropertyValue(property);
    i.remove();
    return out;
  };
  const token = name => probe("color", `var(${name}, transparent)`);
  const fill = name => probe("background-color", `var(${name}, transparent)`);
  const channel = v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  const luminance = colour => {
    const c = document.createElement("canvas").getContext("2d");
    c.fillStyle = colour;
    c.fillRect(0, 0, 1, 1);
    const [r, g, b] = [...c.getImageData(0, 0, 1, 1).data].slice(0, 3).map(channel);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const contrast = (a, b) => {
    const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p);
    return (x + 0.05) / (y + 0.05);
  };
  const style = element => getComputedStyle(element);
  const size = element => element.getBoundingClientRect();
  const leaf = (root, text) => [...document.querySelectorAll(`${root} *`)]
    .find(e => e.children.length === 0 && e.textContent.trim() === text);
"""


def read(page: Page, script: str) -> Any:
    return act("reading what the page draws", lambda: page.evaluate(f"() => {{{SHARED}{script}}}"))


def shown(person: Arrives, state: str, scheme: Scheme | None = None) -> Page:
    visitor = person("emil", color_scheme=scheme)
    reach(visitor, STATES[state])
    return visitor.page


@pytest.mark.parametrize("scheme", SCHEMES)
def test_the_focus_ring_is_the_accent_and_can_be_seen(person: Arrives, scheme: Scheme) -> None:
    page = shown(person, "shell.privacy-with-notice", scheme)
    act("tabbing to the first control", lambda: page.keyboard.press("Tab"))
    drawn = read(
        page,
        """
        const ring = style(document.activeElement);
        const accent = ring.outlineColor === token("--accent-text");
        return {
          ring: [ring.outlineStyle, ring.outlineWidth, accent],
          contrasts: ["--background", "--card"].map(n => contrast(ring.outlineColor, fill(n))),
        };
        """,
    )
    assert drawn["ring"] == ["solid", "2px", True]
    assert min(drawn["contrasts"]) >= 3, drawn


@pytest.mark.parametrize("scheme", SCHEMES)
def test_a_fields_border_can_be_seen(person: Arrives, scheme: Scheme) -> None:
    page = shown(person, "auth.login-form", scheme)
    contrasts = read(
        page,
        """
        const field = document.querySelector("input[type=password]");
        return [style(field).backgroundColor, fill("--card")]
          .map(behind => contrast(style(field).borderTopColor, behind));
        """,
    )
    assert min(contrasts) >= 3, contrasts


@pytest.mark.parametrize("scheme", SCHEMES)
def test_a_refusal_is_red(person: Arrives, scheme: Scheme) -> None:
    page = shown(person, "auth.login-form", scheme)
    drawn = read(
        page,
        """
        const banner = style(document.querySelector("[role=alert]"));
        return {
          tokens: [banner.color === token("--err"), banner.backgroundColor === fill("--err-bg")],
          contrast: contrast(banner.color, banner.backgroundColor),
        };
        """,
    )
    assert drawn["tokens"] == [True, True]
    assert drawn["contrast"] >= 4.5, drawn


def test_buttons_and_the_card_have_the_layout_sources_measures(person: Arrives) -> None:
    page = shown(person, "auth.login-form")
    drawn = read(
        page,
        """
        const send = [...document.querySelectorAll("button")]
          .find(b => b.textContent.trim() === "Sign in");
        const toggle = document.querySelector('button[aria-label="Dark mode"]');
        const round = parseFloat(style(toggle).borderRadius) >= 17;
        const card = send.closest("section");
        return {
          send: [style(send).fontSize, style(send).fontWeight, style(send).borderTopLeftRadius],
          tall: size(send).height,
          semibold: [...document.fonts]
            .some(f => f.family.includes("Fira Sans") && f.weight === "600"),
          card: card && size(card).width,
          toggle: [size(toggle).width, size(toggle).height, round],
        };
        """,
    )
    assert drawn["send"] == ["13px", "600", "7px"]
    assert drawn["tall"] >= 36
    assert drawn["semibold"], "no semibold face is served"
    assert drawn["card"] == 430
    assert drawn["toggle"] == [34, 34, True]


def test_the_story_is_read_in_the_serif_with_its_frieze(person: Arrives) -> None:
    page = shown(person, "play.story")
    drawn = read(
        page,
        """
        const story = 'section[aria-labelledby="story-heading"]';
        const text = document.querySelector(`${story} span`);
        const frieze = document.querySelector(`${story} svg[preserveAspectRatio="none"]`);
        return {
          text: [style(text).fontFamily.includes("Source Serif 4"), style(text).fontSize,
                 style(text).color === token("--story-ink")],
          frieze: frieze !== null && style(frieze).color === token("--frieze"),
        };
        """,
    )
    assert drawn["text"] == [True, "16.5px", True]
    assert drawn["frieze"]


def test_the_panels_the_rows_and_the_rail_are_the_layout_sources(person: Arrives) -> None:
    page = shown(person, "play.rail")
    drawn = read(
        page,
        """
        const holds = (tag, text) => [...document.querySelectorAll(tag)]
          .find(e => e.textContent.includes(text));
        const head = holds("h2", "Challenges");
        const row = holds("li", "Challenge 3");
        const count = leaf("aside", "2/5");
        return {
          head: [style(head).fontFamily.includes("Fira Code"), style(head).textTransform,
                 style(head).fontSize, style(head).letterSpacing],
          row: [style(row).borderLeftWidth, style(row).borderLeftColor === token("--primary")],
          count: [style(count).fontFamily.includes("Fira Code"), style(count).fontSize,
                  style(count).color === token("--accent-text")],
        };
        """,
    )
    assert drawn["head"] == [True, "uppercase", "11.5px", "1.38px"]
    assert drawn["row"] == ["3px", True]
    assert drawn["count"] == [True, "22px", True]


def test_the_page_is_two_columns_and_one_on_a_narrow_screen(person: Arrives) -> None:
    page = shown(person, "play.rail")
    measures = """
        const main = document.querySelector("main");
        const rail = document.querySelector("aside");
        const story = main.querySelector("section");
        const foot = document.querySelector("footer");
        return {
          main: [style(main).maxWidth, style(main).paddingLeft],
          foot: [style(foot).maxWidth, style(foot).borderTopWidth],
          rail: size(rail).width,
          beside: size(rail).left >= size(story).right,
        };
    """
    wide = read(page, measures)
    assert wide["main"] == ["1200px", "22px"]
    assert wide["foot"] == ["1200px", "0px"]
    assert [wide["rail"], wide["beside"]] == [350, True]
    act("narrowing the window", lambda: page.set_viewport_size({"width": 900, "height": 800}))
    assert not read(page, measures)["beside"]


def test_a_dialog_stands_on_the_scrim(person: Arrives) -> None:
    page = shown(person, "team.rename-dialog")
    # The dialog library lays a clear layer of its own over the page: the scrim is the one that
    # is coloured, and an undefined token computes to clear.
    assert read(
        page,
        """
        const scrim = fill("--scrim");
        return scrim !== "rgba(0, 0, 0, 0)" && [...document.querySelectorAll("div")].some(d =>
          style(d).position === "fixed" && style(d).backgroundColor === scrim
          && size(d).width === innerWidth && size(d).height === innerHeight);
        """,
    )


def test_the_user_menu_takes_the_focus_and_gives_it_back(person: Arrives) -> None:
    """A7 of the ruled table, as only a browser can judge it: real keys and a real pointer."""
    page = shown(person, "play.story")
    trigger = page.get_by_role("button", name=re.compile("^Account "))
    focus_inside = page.locator("[role=menu]:focus-within")
    change = page.get_by_role("menuitem", name="Change password")
    leave = page.get_by_role("menuitem", name="Log out")
    dialog = page.get_by_role("dialog")

    def opened() -> None:
        act("opening the menu", lambda: trigger.click(timeout=ACTION_MS))
        expect(focus_inside).to_have_count(1, timeout=ACTION_MS)

    def closed() -> None:
        expect(page.get_by_role("menu")).to_have_count(0, timeout=ACTION_MS)
        expect(trigger).to_be_focused(timeout=ACTION_MS)

    # By the keyboard: the focus goes to the first item, and the arrows move it.
    act("focusing the trigger", lambda: trigger.focus(timeout=ACTION_MS))
    act("opening it by the keyboard", lambda: page.keyboard.press("Enter"))
    expect(change).to_be_focused(timeout=ACTION_MS)
    act("arrowing down", lambda: page.keyboard.press("ArrowDown"))
    expect(leave).to_be_focused(timeout=ACTION_MS)
    act("arrowing up", lambda: page.keyboard.press("ArrowUp"))
    expect(change).to_be_focused(timeout=ACTION_MS)
    act("pressing Escape", lambda: page.keyboard.press("Escape"))
    closed()

    # By the pointer: the focus goes in, and a press outside closes it.
    opened()
    act("pressing outside the menu", lambda: page.mouse.click(20, 400))
    closed()

    # axe files the library's focus guards for review (`aria-hidden-focus`): Tab leaves the menu
    # and ends on a control of the page, on none of them.
    opened()
    act("tabbing on", lambda: page.keyboard.press("Tab"))
    expect(page.get_by_role("menu")).to_have_count(0, timeout=ACTION_MS)
    expect(page.locator(":focus:not([aria-hidden=true])")).to_have_count(1, timeout=ACTION_MS)

    # The dialog an item opens hands the focus back too.
    opened()
    act("opening the change of password", lambda: change.click(timeout=ACTION_MS))
    expect(dialog).to_be_visible(timeout=ACTION_MS)
    act("closing the dialog", lambda: page.keyboard.press("Escape"))
    expect(dialog).to_have_count(0, timeout=ACTION_MS)
    expect(trigger).to_be_focused(timeout=ACTION_MS)


@pytest.mark.parametrize("state", ["play.no-team", "play.no-run", "play.first-read-failed"])
def test_a_page_without_a_team_hides_its_level_one_heading(person: Arrives, state: str) -> None:
    drawn = read(
        shown(person, state),
        """
        return [...document.querySelectorAll("h1")]
          .map(h => [h.textContent, size(h).width <= 1 && size(h).height <= 1]);
        """,
    )
    assert drawn == [["Your page", True]]


@pytest.mark.parametrize("scheme", SCHEMES)
def test_a_refused_fields_border_can_be_seen(person: Arrives, scheme: Scheme) -> None:
    page = shown(person, "play.row-active-flag-field", scheme)
    contrasts = read(
        page,
        """
        const field = document.querySelector("input[aria-invalid=true]");
        return [style(field).backgroundColor, fill("--muted")]
          .map(behind => contrast(style(field).borderTopColor, behind));
        """,
    )
    assert min(contrasts) >= 3, contrasts


def test_a_solved_challenges_text_stands_in_a_box(person: Arrives) -> None:
    page = shown(person, "play.row-solved-open")
    assert read(
        page,
        """
        const box = style(document.querySelector("details[open] p"));
        return [box.borderTopWidth, box.borderTopColor === token("--border"),
          box.borderTopLeftRadius, box.padding, box.backgroundColor === fill("--muted")];
        """,
    ) == ["1px", True, "8px", "12px 14px", True]


def test_a_code_dialog_closed_before_the_answer_gives_the_focus_back(person: Arrives) -> None:
    """A6 of the ruled table: the member's button is disabled while the code is asked for, so a
    dialog closed early has nowhere to put the focus until the answer."""
    visitor = person("emil")
    page = visitor.page
    held: list[Route] = []

    def hold(route: Route) -> None:
        held.append(route)

    act("holding the code", lambda: page.route(CODES, hold))
    panel_captain(visitor, "/")
    issue = page.get_by_role("listitem").filter(has_text="Reto Keller").get_by_role("button")

    def ask() -> None:
        # The request leaves after its CSRF read: closing sooner would hold nothing.
        with page.expect_request(CODES, timeout=ACTION_MS):
            issue.click(timeout=ACTION_MS)

    act("asking for a code", ask)
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible(timeout=ACTION_MS)
    act("closing before the answer", lambda: page.keyboard.press("Escape"))
    expect(dialog).to_have_count(0, timeout=ACTION_MS)
    expect(issue).to_be_disabled(timeout=ACTION_MS)
    answer = json.dumps({"otp": MADE_UP_CODE, "expires_at": "2999-01-01T00:00:00Z"})
    act("answering", lambda: held[0].fulfill(content_type="application/json", body=answer))
    expect(issue).to_be_enabled(timeout=ACTION_MS)
    expect(issue).to_be_focused(timeout=ACTION_MS)


def test_the_access_code_is_large_and_spaced(person: Arrives) -> None:
    page = shown(person, "team.otp-dialog-issued")
    assert read(
        page,
        """
        const code = style(document.querySelector("[role=dialog] p.font-mono"));
        return [code.fontSize, code.letterSpacing, code.color === token("--accent-text")];
        """,
    ) == ["30px", "6.6px", True]
