"""The captain surfaces against the framework (M4-Task-Plan.md Task 18 Step 3; api-surface.md §2.2,
§2.5; adr/0007): a code a captain issues, shown once and held nowhere afterwards, with which the
player activates; and a rename that reaches a teammate. Each walk has a team and accounts of its
own, so neither depends on the other or on another module (PLAN-T18-010)."""

import re

import pytest
from playwright.sync_api import Locator, Page, Response, Route

from ..integration.h7.event import DISPLAY_NAMES
from ..integration.h7.secret import Secret
from .conftest import Arrives
from .harness import (
    ACTION_MS,
    BASE,
    FRAMEWORK,
    NAVIGATION_MS,
    BrowserStack,
    Person,
    Setup,
    act,
    api,
)
from .screens import CODES
from .test_auth_runs import change, forced_form
from .test_auth_screens import CLEAN, PROBE, at, probed, shown, sign_in

pytestmark = pytest.mark.browser

# The first of each team is its captain.
SETUP = Setup(BASE, roster=(("willi", "xeno"), ("yara", "zeno")))

ISSUE = "Issue access code"
RENAME = "Rename team"
ACTIVATED, WAITING = "Activated", "Not activated"

# Where the page holds the text given: its document, a form's field, its address and history, and
# each of the four stores a script can write to (Global Constraints, "Browser storage"). The text
# goes in and only the names of the places come back.
HELD = """async (text) => {
  const places = [];
  const has = (value) => String(value).includes(text);
  if (has(document.documentElement.outerHTML)) places.push("document");
  const fields = [...document.querySelectorAll("input, textarea, select")];
  if (fields.some((field) => has(field.value))) places.push("field");
  if (has(location.href) || has(JSON.stringify(history.state))) places.push("address");
  if (has(JSON.stringify(Object.entries(localStorage)))) places.push("local");
  if (has(JSON.stringify(Object.entries(sessionStorage)))) places.push("session");
  const done = (request) => new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  for (const {name} of await indexedDB.databases()) {
    const database = await done(indexedDB.open(name));
    for (const store of database.objectStoreNames) {
      const rows = database.transaction(store).objectStore(store);
      const [keys, values] = await Promise.all([done(rows.getAllKeys()), done(rows.getAll())]);
      if (has(JSON.stringify([keys, values])) && !places.includes("indexeddb"))
        places.push("indexeddb");
    }
    database.close();
  }
  for (const name of await caches.keys()) {
    const cache = await caches.open(name);
    for (const request of await cache.keys()) {
      const answer = await cache.match(request);
      if ((has(request.url) || has(await answer.text())) && !places.includes("cache"))
        places.push("cache");
    }
  }
  return places;
}"""
# The face of the dialog's visible element that reads exactly the text given, null where none does.
FACE = """(text) => {
  const shown = [...document.querySelectorAll("[role=dialog] *")]
    .find((element) => element.textContent === text);
  return shown?.checkVisibility({visibilityProperty: true, opacityProperty: true})
    ? getComputedStyle(shown).fontFamily : null;
}"""
# The searcher's control: the text put into every one of those places.
PLANT = """async (text) => {
  document.body.append(Object.assign(document.createElement("p"), {textContent: text}));
  const field = document.createElement("input");
  document.body.append(field);
  field.value = text;
  history.replaceState({planted: text}, "");
  localStorage.setItem("planted", text);
  sessionStorage.setItem("planted", text);
  await new Promise((resolve, reject) => {
    const opening = indexedDB.open("planted");
    opening.onupgradeneeded = () => opening.result.createObjectStore("rows");
    opening.onerror = () => reject(opening.error);
    opening.onsuccess = () => {
      const writing = opening.result.transaction("rows", "readwrite");
      writing.objectStore("rows").put(text, "key");
      writing.oncomplete = () => { opening.result.close(); resolve(); };
    };
  });
  await (await caches.open("planted")).put("/planted", new Response(text));
}"""
PLACES = ["document", "field", "address", "local", "session", "indexeddb", "cache"]


def searched(person: Person, code: Secret[str]) -> list[str]:
    return act("searching the page", lambda: person.page.evaluate(HELD, code.value))


def in_a_cookie(person: Person, code: Secret[str]) -> bool:
    return any(code.value in str(each.get("value")) for each in person.context.cookies())


def join(browser_stack: BrowserStack, person: Person) -> None:
    """A player who is no captain, signed in: activated through the routes, where it has not been,
    with a code of the staff's."""
    account = person.account
    person.open(f"{FRAMEWORK}/")
    credentials = {"username": account.name, "password": account.password}
    if account.changed:
        api(person.page, "POST", "/auth/login", json=credentials)
        return
    code = Secret(browser_stack.staff.code_for(account.user_id))
    api(person.page, "POST", "/auth/login", json=credentials)
    own = Secret(f"a password of {account.name}")
    change_to = {"old_password": account.password, "new_password": own, "otp": code}
    api(person.page, "POST", "/auth/password", json=change_to)
    account.password, account.changed = own, True


def team_block(page: Page) -> Locator:
    return page.get_by_role("region", name="Team", exact=True)


def row(page: Page, name: str) -> Locator:
    return team_block(page).get_by_role("listitem").filter(has_text=DISPLAY_NAMES[name])


def press(what: str, locator: Locator) -> None:
    act(what, lambda: locator.click(timeout=ACTION_MS))


def gone(what: str, locator: Locator) -> None:
    act(f"waiting for {what} to go", lambda: locator.wait_for(state="detached", timeout=ACTION_MS))


def test_a_captain_issues_a_code_and_the_player_activates_with_it(
    person: Arrives,
) -> None:
    captain, player = person("willi"), person("xeno")
    page = captain.page
    captain.log_in()
    act("installing the probe", lambda: captain.context.add_init_script(f"({PROBE})()"))
    captain.open(f"{FRAMEWORK}/")
    shown("the player's row", row(page, "xeno").get_by_text(WAITING, exact=True))
    dialog = page.get_by_role("dialog", name=f"Access code for {DISPLAY_NAMES['xeno']}")

    answers: list[Response] = []

    def keep(response: Response) -> None:
        if response.url.endswith("/api/v1/auth/otp"):
            answers.append(response)

    page.on("response", keep)
    press("asking for a code", row(page, "xeno").get_by_role("button", name=ISSUE))
    shown("the dialog's expiry", dialog.get_by_text(re.compile("Valid until")))
    [answer] = answers
    code = Secret(str(act("reading the answer", answer.json)["otp"]))
    length = len(code.value)
    assert length == 8

    # The control: the code the server issued is what the page shows, in the mono face. The code
    # goes into no locator, whose repr a traceback would print.
    face = act("reading the face", lambda: page.evaluate(FACE, code.value))
    assert face is not None and "Fira Code" in face
    assert "document" in searched(captain, code)

    press("closing", dialog.get_by_role("button", name="Close"))
    gone("the dialog", dialog)
    assert searched(captain, code) == []
    assert not in_a_cookie(captain, code)

    # Opened again, with the next answer held back: the code of before is not shown meanwhile.
    asked: list[Route] = []

    def hold(route: Route) -> None:
        asked.append(route)

    act("holding the next issue", lambda: page.route(CODES, hold))
    press("asking again", row(page, "xeno").get_by_role("button", name=ISSUE))
    shown("the dialog", dialog)
    act("waiting", lambda: page.wait_for_timeout(500))
    assert len(asked) == 1, "the dialog asks for a code once"
    assert searched(captain, code) == []
    press("closing", dialog.get_by_role("button", name="Close"))

    # The page revisited, within the application and by a reload.
    footer = page.get_by_role("contentinfo")
    press("going to the notice", footer.get_by_role("link", name=re.compile("privacy", re.I)))
    at(page, "/privacy")
    act("going back", lambda: page.go_back(timeout=NAVIGATION_MS))
    at(page, "/")
    shown("the team", row(page, "xeno"))
    assert searched(captain, code) == []
    assert probed(captain) == CLEAN
    act("reloading", lambda: page.reload(timeout=NAVIGATION_MS))
    shown("the team", row(page, "xeno"))
    assert searched(captain, code) == []
    assert probed(captain) == CLEAN

    # The player, with the code handed to them.
    sign_in(player, player.account.name, player.account.password)
    forced_form(player.page)
    own = Secret("a password of xeno")
    change(player.page, code=code, new=own)
    at(player.page, "/")
    player.account.password, player.account.changed = own, True
    shown("the player's own team", row(player.page, "xeno").get_by_text(ACTIVATED, exact=True))

    # The captain's next read: nothing left to issue.
    press("reading again", page.get_by_role("button", name="Refresh"))
    shown("the activation", row(page, "xeno").get_by_text(ACTIVATED, exact=True))
    assert row(page, "xeno").get_by_role("button", name=ISSUE).count() == 0

    act("planting", lambda: page.evaluate(PLANT, code.value))
    assert searched(captain, code) == PLACES


def test_a_rename_reaches_the_teammate(browser_stack: BrowserStack, person: Arrives) -> None:
    captain, mate = person("yara"), person("zeno")
    join(browser_stack, mate)
    captain.log_in()
    captain.open(f"{FRAMEWORK}/")
    mate.open(f"{FRAMEWORK}/")
    before, after = "Team yara", "The Yodelling Marmots"
    old = team_block(mate.page).get_by_text(before, exact=True)
    new = team_block(mate.page).get_by_text(after, exact=True)
    shown("the name before", old)
    assert team_block(mate.page).get_by_role("button", name=RENAME).count() == 0
    assert team_block(mate.page).get_by_role("button", name=ISSUE).count() == 0

    page = captain.page
    press("opening the rename", team_block(page).get_by_role("button", name=RENAME))
    dialog = page.get_by_role("dialog", name=RENAME)
    act("typing", lambda: dialog.get_by_label("Team name").fill(f" {after} ", timeout=ACTION_MS))
    press("saving", dialog.get_by_role("button", name="Save"))
    gone("the dialog", dialog)
    shown("the captain's new name", team_block(page).get_by_text(after, exact=True))

    # The teammate's page has not read since.
    assert (old.count(), new.count()) == (1, 0)
    press("reading again", mate.page.get_by_role("button", name="Refresh"))
    shown("the new name", new)
    assert old.count() == 0
