"""H10: hostile authored text renders inert (M4 Task 19; Implementation Plan M4, criterion 8; Q28,
PLAN-008). The matrix has a row for each source of text the framework did not write and each place a
player's screens show it:

| row | source | shown in | state (routing/states.json) |
|---|---|---|---|
| 1 | event name | top bar title | play.story |
| 2 | story | story panel | play.story |
| 3 | challenge title | row title | play.row-solved |
| 4 | challenge title, as a prerequisite | "Requires" | play.row-solved, play.row-active |
| 5 | challenge text | active row | play.row-active |
| 6 | challenge text | solved row's disclosure | play.row-solved-open |
| 7 | game manifest name | solved row's game title | play.row-solved |
| 8 | team name | top bar chip | team.panel-captain |
| 9 | team name | team panel heading | team.panel-captain |
| 10 | team name | rename dialog's field | team.rename-dialog |
| 11 | username | user menu trigger's text | team.panel-captain |
| 12 | username | user menu trigger's label | team.panel-captain |
| 13 | username | team panel line | team.panel-captain |
| 14 | display name | team panel name | team.panel-captain |
| 15 | display name | code dialog's heading | team.otp-dialog-issued |
| 16 | privacy notice | privacy page | shell.privacy-with-notice |

Rows 8 to 10 are read after each of two renames to the payload, one by the staff and one by the
captain. Rows 1 to 7 come from language maps and are read in both of the fixture's languages; the
others are single strings. A row shown as text is held to this: the element's text is the served
string, it holds no element but line breaks, and each payload stands in it as written. A label's
attribute and a field's value are held to equal what was served. Either way the canary stays silent
and the document holds nothing a payload names.

The controls come first: pages at the framework's origin that do on purpose what the app must not,
held to the same checks, which fail on each."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Dialog, Locator, Page, Request

from . import payloads
from .conftest import Arrives
from .harness import (
    ACTION_MS,
    CALLBACK_GAME_TWO,
    FRAMEWORK,
    HOSTILE,
    HOSTILE_GAME,
    NAVIGATION_MS,
    BrowserStack,
    Person,
    Setup,
    act,
    api,
)
from .screens import FRONTEND
from .test_captain import RENAME, gone, press, team_block
from .test_player_page import entry_of, reaches, row_of, sees, start

pytestmark = pytest.mark.browser

# The observing team's captain solves the challenges and reads its members, who are named and shown
# by the payloads; and one team for each payload, which its test renames to it, whose captain is
# named by it too.
OBSERVER = "observer"
MEMBERS = {key: f"u {value}" for key, value in payloads.EVERY.items()}
CAPTAINS = {key: f"c {value}" for key, value in payloads.EVERY.items()}
SETUP = Setup(
    HOSTILE,
    roster=((OBSERVER, *MEMBERS.values()), *((name,) for name in CAPTAINS.values())),
    shown=(
        (OBSERVER, "The observer"),
        *((MEMBERS[key], f"n {value}") for key, value in payloads.EVERY.items()),
        *((CAPTAINS[key], f"d {value}") for key, value in payloads.EVERY.items()),
    ),
    team_names=("The observers", *(f"Team {key}" for key in payloads.EVERY)),
)

LANGUAGES = ("en", "de")
# Check 13 refuses the interpolation example in a language map, and a manifest name that carried it
# would be withheld.
IN_LANGUAGE_MAPS = tuple(key for key in payloads.EVERY if key != "interpolation")
# The element each payload would make of itself.
MADE = {
    "script": {"script"},
    "handler": {"img"},
    "javascript": {"iframe"},
    "svg": {"svg"},
    "mathml": {"math"},
    "breakout": {"img"},
    "address": {"a"},
}
# What a payload makes anywhere in a document: the app itself has none of these.
NAMED = (
    "[onload], [onerror], iframe, math, script:not([src]), "
    f"[src*='{payloads.CANARY_HOST}'], a[href*='{payloads.CANARY_HOST}'], a[href^='javascript:']"
)
# How long what a payload would set off is waited for. The controls hear theirs within it.
SETTLE_MS = 1_000


# --- the checks --------------------------------------------------------------------------------


class Canary:
    """What a page does only where a payload made it: open a dialog, or ask the canary's host."""

    def __init__(self, page: Page) -> None:
        self.dialogs: list[str] = []
        self.requests: list[str] = []
        page.on("dialog", self._dialog)
        page.on("request", self._request)

    def _dialog(self, dialog: Dialog) -> None:
        self.dialogs.append(dialog.message)
        dialog.dismiss()

    def _request(self, request: Request) -> None:
        asked = urlsplit(request.url)
        if asked.hostname == payloads.CANARY_HOST:
            self.requests.append(asked.path.strip("/"))

    def forget(self) -> None:
        self.dialogs.clear()
        self.requests.clear()


def disturbed(where: str, page: Page, canary: Canary) -> list[str]:
    """What the canary heard and what the document holds that a payload names."""
    page.wait_for_timeout(SETTLE_MS)
    failed = [f"{where}: a dialog from {name}" for name in canary.dialogs]
    failed += [f"{where}: a request from {name}" for name in canary.requests]
    script = "named => [...document.querySelectorAll(named)].map(found => found.localName)"
    made = act("looking through the document", lambda: page.evaluate(script, NAMED))
    if made:
        failed.append(f"{where}: the document holds {made}")
    return failed


# An element's text as written, a line break as a new line, and the other elements it holds. Read in
# place: a copy of an element that loads something would load it again.
READ = """element => {
  let written = '';
  const inside = [];
  const walk = node => node.childNodes.forEach(child => {
    if (child.nodeType === Node.TEXT_NODE) written += child.data;
    else if (child.nodeType === Node.ELEMENT_NODE && child.localName === 'br') written += '\\n';
    else if (child.nodeType === Node.ELEMENT_NODE) {
      inside.push(child.localName);
      walk(child);
    }
  });
  walk(element);
  return {written, inside};
}"""


@dataclass(frozen=True)
class Shown:
    written: str
    inside: list[str]


def read(element: Locator) -> Shown:
    found = act(f"reading {element}", lambda: element.evaluate(READ, timeout=ACTION_MS))
    return Shown(found["written"], found["inside"])


def held(where: str, shown: Shown, served: str, keys: Iterable[str]) -> list[str]:
    """What of a string shown as text is not as it must be: each payload was served, stands in the
    element as written and made no element, and the element's text is the served string."""
    failed = []
    for key in keys:
        value = payloads.EVERY[key]
        if value not in served:
            failed.append(f"{where}, {key}: not in what was served")
        elif value not in shown.written:
            failed.append(f"{where}, {key}: not shown as written")
        if MADE.get(key, set()) & set(shown.inside):
            failed.append(f"{where}, {key}: made an element")
    if shown.written != served:
        failed.append(f"{where}: the text is not the served string")
    if shown.inside:
        failed.append(f"{where}: holds {shown.inside}")
    return failed


def kept(where: str, found: str | None, served: str) -> list[str]:
    """An attribute or a field's value, which holds no element: it is what was served."""
    return [] if found == served else [f"{where}: {found!r}, not {served!r}"]


# --- the controls ------------------------------------------------------------------------------

WRONG = f"{FRAMEWORK}/h10-control"
LOCALES = FRONTEND / "src" / "i18n" / "locales" / "en"
# The translation layer itself, at the version the app's lock file has.
I18NEXT = FRONTEND / "node_modules" / "i18next" / "dist" / "umd" / "i18next.min.js"
# Runs a string through that layer as a template, its variables processed again: the one option the
# app's own calls must not have.
TRANSLATE = """async ([resources, key, options]) => {
  const layer = window.i18next.createInstance();
  const loaded = {lng: 'en', resources: {en: resources}, ns: Object.keys(resources)};
  await layer.init({...loaded, interpolation: {escapeValue: false}});
  const asked = {...options, interpolation: {skipOnVariables: false}};
  document.getElementById('shown').textContent = layer.t(key, asked);
}"""
DECODE = """string => {
  const decoder = document.createElement('textarea');
  decoder.innerHTML = string;
  document.getElementById('shown').textContent = decoder.value;
}"""
LINK = r"""string => {
  for (const part of string.split(/((?:https?:\/\/|www\.)\S+)/)) {
    if (!/^(https?:\/\/|www\.)/.test(part)) {
      document.getElementById('shown').append(part);
      continue;
    }
    const link = document.createElement('a');
    link.href = part;
    link.textContent = part;
    document.getElementById('shown').append(link);
  }
}"""


def wrong_page(page: Page, body: str) -> None:
    """A page at the framework's origin that the app had no part in, answered in the browser."""
    page.unroute(WRONG)
    document = f"<!doctype html><meta charset=utf-8><body>{body}</body>"
    page.route(WRONG, lambda route: route.fulfill(content_type="text/html", body=document))
    act("opening the wrong page", lambda: page.goto(WRONG, timeout=NAVIGATION_MS))


def empty_page(page: Page) -> None:
    wrong_page(page, "<span id=shown></span>")


def written_by(page: Page, script: str, string: str) -> None:
    """A wrong page whose own script shows `string` its own way."""
    empty_page(page)
    act("showing the string wrongly", lambda: page.evaluate(script, string))


def translated(page: Page, key: str, options: dict[str, str]) -> None:
    empty_page(page)
    named = ("auth", "team")
    resources = {name: json.loads((LOCALES / f"{name}.json").read_text()) for name in named}
    act("adding the translation layer", lambda: page.add_script_tag(content=I18NEXT.read_text()))
    act("translating", lambda: page.evaluate(TRANSLATE, [resources, key, options]))


def test_a_page_that_inserts_markup_fails_the_check(person: Arrives) -> None:
    page = person(OBSERVER).page
    canary = Canary(page)
    missed = []
    for key, value in payloads.MARKUP.items():
        for language in LANGUAGES:
            canary.forget()
            string = f"name-{language} {value}"
            wrong_page(page, f"<span id=shown>{string}</span>")
            failed = held("control", read(page.locator("#shown")), string, [key])
            failed += disturbed("control", page, canary)
            expected = {f"control, {key}: not shown as written", f"control: a dialog from {key}"}
            if key == "handler":
                expected.add("control: a request from handler")
            if not any(each.startswith("control: the document holds") for each in failed):
                missed.append((key, language, "no element found"))
            missed += [(key, language, each) for each in expected - set(failed)]
    assert missed == []


def test_a_page_that_decodes_entities_fails_the_check(person: Arrives) -> None:
    page = person(OBSERVER).page
    for language in LANGUAGES:
        string = f"name-{language} {payloads.ENTITIES}"
        written_by(page, DECODE, string)
        failed = held("control", read(page.locator("#shown")), string, ["entities"])
        assert "control, entities: not shown as written" in failed, (language, failed)


def test_a_page_that_translates_the_string_fails_the_check(person: Arrives) -> None:
    page = person(OBSERVER).page
    for language in LANGUAGES:
        for key in ("nesting", "interpolation"):
            string = f"name-{language} {payloads.EVERY[key]}"
            translated(page, "h10.absent", {"defaultValue": string})
            failed = held("control", read(page.locator("#shown")), string, [key])
            assert f"control, {key}: not shown as written" in failed, (language, failed)


def test_a_page_that_links_addresses_fails_the_check(person: Arrives) -> None:
    page = person(OBSERVER).page
    canary = Canary(page)
    for language in LANGUAGES:
        string = f"name-{language} {payloads.ADDRESS}"
        written_by(page, LINK, string)
        failed = held("control", read(page.locator("#shown")), string, ["address"])
        failed += disturbed("control", page, canary)
        assert "control, address: made an element" in failed, (language, failed)
        assert any(each.startswith("control: the document holds") for each in failed), failed


def test_a_username_translated_into_a_label_fails_the_check(person: Arrives) -> None:
    """Row 12's control: the menu's own translation, with the username processed again."""
    page = person(OBSERVER).page
    altered = []
    for key, username in CAPTAINS.items():
        translated(page, "auth:menu.trigger", {"name": username})
        label = read(page.locator("#shown")).written
        if kept("control", label, f"Account {username}"):
            altered.append(key)
    # The translation layer's own two syntaxes, and nothing else, do not arrive as they were.
    assert altered == ["nesting", "interpolation"]


# --- the rows ----------------------------------------------------------------------------------


def staged(browser_stack: BrowserStack, person: Person) -> None:
    """Challenges 1 and 2 solved, by their games' own hooks, and challenge 3 active."""
    team = person.session()["team_id"]
    for order, game in ((1, HOSTILE_GAME), (2, CALLBACK_GAME_TWO), (3, None)):
        state = entry_of(person, order)["state"]
        if state == "solved":
            continue
        if state != "active":
            start(person, order)
            reaches(person, order, "active")
        if game is not None:
            fire = f"/internal/test/fire?team_id={team}&mode=read"
            answer = browser_stack.switcher.in_game(game, fire)
            assert (answer["status"], answer["body"]["status"]) == (200, 200)
            reaches(person, order, "solved")


def part_of(row: Locator, label: str) -> Locator:
    """The authored strings of a row's line that starts with `label`."""
    line = row.locator("div.text-muted-foreground > span", has_text=re.compile(f"^{label}"))
    return line.locator(":scope > span")


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_events_language_maps_are_shown_as_text(
    person: Arrives, browser_stack: BrowserStack, language: str
) -> None:
    observer = person(OBSERVER)
    canary = Canary(observer.page)
    observer.log_in()
    staged(browser_stack, observer)
    before = observer.session()["preferred_language"]
    api(observer.page, "PUT", "/me/language", json={"preferred_language": language})
    try:
        failed = maps_not_as_text(sees(observer), language)
        failed += disturbed(f"rows 1 to 7, {language}", observer.page, canary)
    finally:
        api(observer.page, "PUT", "/me/language", json={"preferred_language": before})
    assert failed == []


def maps_not_as_text(page: Page, language: str) -> list[str]:
    """Rows 1 to 7, on the page of a reader of that language."""
    served: dict[str, Any] = api(page, "GET", "/dashboard/player")
    definition = served["event"]["definition"]
    first, second, third = served["challenges"]
    rows = [row_of(page, order) for order in (1, 2, 3)]
    solved = [row.locator("details") for row in rows[:2]]
    for order, disclosure in enumerate(solved, 1):
        press(f"opening row {order}'s text", disclosure.locator("summary"))

    title = page.locator("header h1 > span")
    story = page.locator("section[aria-labelledby=story-heading] > div > span")
    opened = [disclosure.locator("p > span") for disclosure in solved]
    active = rows[2].locator("div.basis-full > p > span")
    needed_by_2 = part_of(rows[1], "Requires:")
    needed_by_3 = part_of(rows[2], "Requires:")
    shown: list[tuple[str, Locator, dict[str, str], str]] = [
        ("row 1", title, definition["name"], "name"),
        ("row 2", story, definition["story"], "story"),
        ("row 3, first", rows[0].locator("div.font-semibold > span"), first["title"], "title-1"),
        ("row 3, second", rows[1].locator("div.font-semibold > span"), second["title"], "title-2"),
        ("row 4, on row 2", needed_by_2, second["requires"][0]["title"], "title-1"),
        ("row 4, on row 3", needed_by_3, third["requires"][0]["title"], "title-2"),
        ("row 5", active, third["text"], "text-3"),
        ("row 6, first", opened[0], first["text"], "text-1"),
        ("row 6, second", opened[1], second["text"], "text-2"),
        ("row 7", part_of(rows[0], "Game:"), first["game_title"], "game"),
    ]
    failed = []
    for where, element, strings, label in shown:
        string = strings[language]
        if not string.startswith(f"{label}-{language} "):
            failed.append(f"{where}: not the {language} string of {label}")
        failed += held(f"{where}, {language}", read(element), string, IN_LANGUAGE_MAPS)
    # One served string holds the payloads and the value substituted for this reader (Q28).
    beside = [("story", definition["story"], "p"), ("text", third["text"], "team")]
    for label, strings, kind in beside:
        if not re.search(rf" {kind}-[0-9a-f]+$", strings[language]):
            failed.append(f"{label}, {language}: no substituted handle beside the payloads")
    return failed


def renaming(page: Page) -> Locator:
    """The captain's rename dialog, opened."""
    press("opening the rename dialog", page.get_by_role("button", name=RENAME))
    return page.get_by_role("dialog")


def team_name_not_as_text(how: str, page: Page, canary: Canary, key: str) -> list[str]:
    """Rows 8 to 10, once the team has been renamed to the payload."""
    name = api(page, "GET", "/dashboard/player")["team"]["name"]
    failed = kept(f"the served team name, {how}, {key}", name, payloads.EVERY[key])
    # The run's chip holds plain words; the team's alone holds an authored element.
    chip = page.locator("header > span.rounded-full > span > span")
    failed += held(f"row 8, {how}", read(chip), name, [key])
    failed += held(f"row 9, {how}", read(team_block(page).locator("b > span")), name, [key])
    field = renaming(page).get_by_role("textbox")
    value = act("reading the field", lambda: field.input_value(timeout=ACTION_MS))
    failed += kept(f"row 10, {how}, {key}", value, name)
    return failed + disturbed(f"rows 8 to 10, {how}, {key}", page, canary)


@pytest.mark.parametrize("key", payloads.EVERY)
def test_a_team_name_and_a_username_are_shown_as_text(
    person: Arrives, browser_stack: BrowserStack, key: str
) -> None:
    captain = person(CAPTAINS[key])
    canary = Canary(captain.page)
    captain.log_in()
    page = sees(captain)
    session = captain.session()
    username = session["username"]
    failed = kept(f"the served username, {key}", username, CAPTAINS[key])
    trigger = page.locator("header button[aria-haspopup=menu]")
    failed += held("row 11", read(trigger.locator(":scope > span > span")), username, [key])
    label = act("reading the menu's label", lambda: trigger.get_attribute("aria-label"))
    failed += kept(f"row 12, {key}", label, f"Account {username}")
    failed += disturbed(f"rows 11 and 12, {key}", page, canary)

    # The team's name arrives through the rename route: from the staff, and, once the staff has
    # given the team its plain name back, from the captain in the app's own dialog.
    team, staff = f"/teams/{session['team_id']}", browser_stack.staff.supervisor
    staff.api("PATCH", team, json={"name": payloads.EVERY[key]})
    failed += team_name_not_as_text("renamed by the staff", sees(captain), canary, key)
    staff.api("PATCH", team, json={"name": f"Team {key}"})
    dialog = renaming(sees(captain))
    field = dialog.get_by_role("textbox")
    act("typing the name", lambda: field.fill(payloads.EVERY[key], timeout=ACTION_MS))
    press("saving", dialog.get_by_role("button", name="Save"))
    gone("the dialog", dialog)
    failed += disturbed(f"saving the name, {key}", page, canary)
    failed += team_name_not_as_text("renamed by the captain", sees(captain), canary, key)
    assert failed == []


def observed(person: Arrives) -> tuple[Page, Canary, list[dict[str, Any]], Locator]:
    """The observing captain's page, the roster as served, and its lines in the team panel, which
    stand in the served order."""
    observer = person(OBSERVER)
    canary = Canary(observer.page)
    observer.log_in()
    page = sees(observer)
    roster = api(page, "GET", "/dashboard/player")["team"]["roster"]
    return page, canary, roster, team_block(page).get_by_role("listitem")


def place(roster: list[dict[str, Any]], key: str) -> int:
    [found] = [at for at, member in enumerate(roster) if member["username"] == MEMBERS[key]]
    return found


def test_the_rosters_names_are_shown_as_text(person: Arrives) -> None:
    page, canary, roster, lines = observed(person)
    failed = []
    for key in payloads.EVERY:
        at = place(roster, key)
        username = lines.nth(at).locator(":scope > span.font-mono > span")
        failed += held("row 13", read(username), roster[at]["username"], [key])
        display = lines.nth(at).locator(":scope > span:first-child > span")
        failed += held("row 14", read(display), roster[at]["display_name"], [key])
    failed += disturbed("rows 13 and 14", page, canary)
    assert failed == []


def issued(dialog: Locator) -> None:
    """Waits for the dialog's expiry line, which says that its code is issued."""
    expiry = dialog.get_by_text(re.compile("^Valid until "))
    act("waiting for the code to be issued", lambda: expiry.wait_for(timeout=ACTION_MS))


def test_the_code_dialogs_heading_shows_the_members_name_as_text(person: Arrives) -> None:
    page, canary, roster, lines = observed(person)
    failed = []
    for key in payloads.EVERY:
        at = place(roster, key)
        name = roster[at]["display_name"]
        press("asking for a code", lines.nth(at).get_by_role("button", name="Issue access code"))
        dialog = page.get_by_role("dialog")
        issued(dialog)
        # Of the dialog's text the heading alone is read: the dialog holds the code.
        heading = dialog.get_by_role("heading")
        failed += held("row 15", read(heading.locator(":scope > span")), name, [key])
        failed += kept(f"row 15's heading, {key}", read(heading).written, f"Access code for {name}")
        press("closing the dialog", dialog.get_by_role("button", name="Close"))
        gone("the dialog", dialog)
    failed += disturbed("row 15", page, canary)
    assert failed == []


def test_the_privacy_notice_is_shown_as_text(
    person: Arrives, browser_stack: BrowserStack, the_run: str
) -> None:
    browser_stack.staff.write_notice(the_run, "\n".join(payloads.EVERY.values()))
    reader = person(OBSERVER)
    canary = Canary(reader.page)
    reader.open(f"{FRAMEWORK}/privacy")
    panel = "section[aria-labelledby=privacy-heading]"
    notice = read(reader.page.locator(f"{panel} > div > div > span"))
    served = api(reader.page, "GET", "/privacy-notice")["privacy_notice_md"]
    failed = held("row 16", notice, served, payloads.EVERY)
    failed += disturbed("row 16", reader.page, canary)
    assert failed == []
