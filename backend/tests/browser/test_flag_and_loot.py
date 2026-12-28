"""A flag and the team's loot as the browser holds them (M4-Task-Plan.md Task 17 Step 4;
M4-Plan-Findings.md Q6, Q16 and the storage constraint).

The flag game is the lifecycle image installed a second time (`harness.LOOT`): its own test hook
hands back the flag a team was provisioned with. Each test plays a team of its own, and every team
leaves its second row unsolved, so that no solve finishes the run."""

import json
import subprocess
from collections.abc import Callable, Iterator
from typing import Any, cast
from urllib.parse import unquote, unquote_plus

import pytest
from playwright.sync_api import Locator, Page, Playwright

from ..integration.h7.event import ROUTED_SECONDS
from ..integration.h7.person import until
from ..integration.h7.secret import Secret
from ..stack.compose_cli import REQUIRED
from .conftest import Arrives
from .harness import (
    ACTION_MS,
    FRAMEWORK,
    FULL_CHROMIUM,
    LOOT,
    LOOT_GAME,
    NAVIGATION_MS,
    BrowserActionFailed,
    BrowserStack,
    Person,
    Setup,
    act,
    api,
    chromium,
    type_into,
)
from .test_auth_screens import log_out
from .test_player_page import entry_of, reaches, row_of, sees, start

pytestmark = pytest.mark.browser

SETUP = Setup(LOOT, roster=(("anna",), ("ben",), ("cora",), ("dora",)))


def provisioned(person: Person, browser_stack: BrowserStack) -> Secret[str]:
    """The person signed in and the first challenge provisioned; gives its flag."""
    person.log_in()
    return handed_flag(person, browser_stack)


def handed_flag(person: Person, browser_stack: BrowserStack) -> Secret[str]:
    """The first challenge started and active, and the flag its game was handed for this team."""
    start(person, 1)
    reaches(person, 1, "active")
    team = person.session()["team_id"]
    answer = browser_stack.switcher.in_game(LOOT_GAME, f"/internal/test/flag?team_id={team}")
    assert answer["status"] == 200, answer["status"]
    return Secret(answer["body"]["flag"])


def shown(what: str, locator: Locator) -> None:
    """Waited for through `act`, not `expect`: a failed `expect` prints the page, and these pages
    hold a flag or the loot."""
    act(f"waiting for {what}", lambda: locator.wait_for(state="visible", timeout=NAVIGATION_MS))


def submit_on_the_page(page: Page, flag: Secret[str]) -> None:
    row = row_of(page, 1)
    type_into(row.get_by_role("textbox", name="Flag"), flag)
    act("submitting", lambda: row.get_by_role("button", name="Submit").click(timeout=ACTION_MS))


def open_the_loot(page: Page) -> None:
    """By the rail's way (Q16)."""
    link = page.get_by_role("complementary").get_by_role("link", name="Team loot")
    act("following the rail", lambda: link.click(timeout=ACTION_MS))
    shown("the loot", page.get_by_role("heading", name="player_key"))


def allow_the_clipboard(person: Person) -> None:
    permissions = ["clipboard-read", "clipboard-write"]
    act(
        "allowing the clipboard",
        lambda: person.context.grant_permissions(permissions, origin=FRAMEWORK),
    )


def copy_the_private_half(page: Page) -> None:
    """The key pair's own copy action, confirmed once the browser has taken the value."""
    card = page.get_by_role("listitem").filter(has=page.get_by_role("heading", name="player_key"))
    member = card.locator("dl > div").filter(has=page.get_by_text("private_key", exact=True))
    button = member.get_by_role("button", name="Copy")
    act("copying the private half", lambda: button.click(timeout=ACTION_MS))
    shown("the confirmation", member.get_by_role("button", name="Copied"))


def loot_of(person: Person) -> dict[str, Secret[Any]]:
    """The loot as the route serves it to the person, by name, each value closed."""
    items = api(person.page, "GET", "/me/team/rewards")["items"]
    return {item["name"]: Secret(item["value"]) for item in items}


def test_a_flag_solves_and_the_page_shows_it(person: Arrives, browser_stack: BrowserStack) -> None:
    anna = person("anna")
    flag = provisioned(anna, browser_stack)
    page = sees(anna)
    submit_on_the_page(page, flag)
    row = row_of(page, 1)
    shown("the row to be solved", row.get_by_text("Solved", exact=True))
    assert row.get_by_role("textbox").count() == 0
    shown("the rail's count", page.get_by_role("complementary").get_by_text("1/2"))
    assert (entry_of(anna, 1)["state"], entry_of(anna, 2)["state"]) == ("solved", "startable")


# --- the copied key ------------------------------------------------------------------------------

# The key in a file nobody else may read, gone again whatever `ssh-keygen` said of it.
DERIVE = 'umask 077; f=$(mktemp); cat > "$f"; ssh-keygen -y -f "$f"; s=$?; rm -f "$f"; exit $s'


def public_half_of(
    browser_stack: BrowserStack, private: Secret[str]
) -> subprocess.CompletedProcess[str]:
    """What `ssh-keygen -y` derives, on the players' machine, from a private key handed to it."""
    return subprocess.run(
        [*browser_stack.machine.run, "sh", "-c", DERIVE],
        input=private.value,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_copied_key_is_the_served_key(person: Arrives, browser_stack: BrowserStack) -> None:
    ben = person("ben")
    flag = provisioned(ben, browser_stack)
    challenge = entry_of(ben, 1)["id"]
    api(ben.page, "POST", f"/challenges/{challenge}/flag", json={"flag": flag})
    allow_the_clipboard(ben)
    page = sees(ben)
    open_the_loot(page)
    served = loot_of(ben)["player_key"]
    copy_the_private_half(page)
    read = "() => navigator.clipboard.readText()"
    copied = Secret(act("reading the clipboard", lambda: page.evaluate(read)))
    assert copied == served.part("private_key")
    derived = public_half_of(browser_stack, copied)
    assert derived.returncode == 0, derived.stderr
    # Closed before they are compared: a failed assertion shows what its parts were read from.
    printed, expected = Secret(derived.stdout), Secret(served.value["public_key"] + "\n")
    assert printed == expected


# --- what is written -----------------------------------------------------------------------------

# Every write a script can make that the browser's own events do not report: a record, a cached
# answer, a cookie and a history entry. DOM storage and requests are the browser's to report.
WRAP = """(() => {
  const told = (channel, value) =>
    window.h8Written(channel, typeof value === "string" ? value : String(JSON.stringify(value)));
  const wrap = (owner, name, channel) => {
    const real = owner[name];
    owner[name] = function (...args) {
      for (const each of args) told(channel, each);
      return real.apply(this, args);
    };
  };
  wrap(IDBFactory.prototype, "open", "IndexedDB");
  wrap(IDBObjectStore.prototype, "add", "IndexedDB");
  wrap(IDBObjectStore.prototype, "put", "IndexedDB");
  wrap(IDBCursor.prototype, "update", "IndexedDB");
  wrap(CacheStorage.prototype, "open", "Cache API");
  wrap(History.prototype, "pushState", "history");
  wrap(History.prototype, "replaceState", "history");
  const put = Cache.prototype.put;
  Cache.prototype.put = function (request, response) {
    told("Cache API", typeof request === "string" ? request : request.url);
    response.clone().text().then((text) => told("Cache API", text));
    return put.call(this, request, response);
  };
  const cookie = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
  Object.defineProperty(Document.prototype, "cookie", {
    ...cookie,
    set(value) {
      told("cookie", value);
      cookie.set.call(this, value);
    },
  });
})()"""

# A value of its own for each form, written on purpose through every channel and taken away again
# at once, as a passing write would be: as it is, percent-encoded, and encoded as a form's field.
PLANT = """async ({raw, encoded, form}) => {
  const texts = [raw, encodeURIComponent(encoded), String(new URLSearchParams({v: form}))];
  const cache = await caches.open("h8-canary");
  for (const text of texts) {
    localStorage.setItem("h8-canary", text);
    localStorage.removeItem("h8-canary");
    sessionStorage.h8canary = text;
    delete sessionStorage.h8canary;
    document.cookie = "h8canary=" + text + "; Max-Age=0; Secure";
    history.replaceState(history.state, "", "?h8=" + text);
    history.replaceState(history.state, "", location.pathname);
    await fetch("/api/v1/auth/session?h8=" + text);
    await new Promise((done, failed) => {
      const opening = indexedDB.open("h8-canary");
      opening.onupgradeneeded = () => opening.result.createObjectStore("s");
      opening.onerror = () => failed(opening.error);
      opening.onsuccess = () => {
        const writing = opening.result.transaction("s", "readwrite");
        writing.objectStore("s").put({note: text}, "k");
        writing.oncomplete = () => {
          opening.result.close();
          done();
        };
      };
    });
    await cache.put("/h8-canary", new Response(text));
  }
  indexedDB.deleteDatabase("h8-canary");
  await caches.delete("h8-canary");
}"""

CHANNELS = (
    "localStorage",
    "sessionStorage",
    "IndexedDB",
    "Cache API",
    "cookie",
    "history",
    "address",
)
CANARIES = {
    form: f"a canary written {form} +/= line one\nand its second line, {form} too\n"
    for form in ("raw", "encoded", "form")
}
WRONG_FLAG = "h8 not the flag of any team"


class Recorder:
    """What a page writes to a store and what addresses it asks for, as `(channel, text)`."""

    def __init__(self, person: Person) -> None:
        self.seen: list[tuple[str, str]] = []
        context, page = person.context, person.page
        context.expose_binding("h8Written", self._written)
        context.add_init_script(WRAP)
        context.on("request", lambda request: self.seen.append(("address", request.url)))
        page.on("framenavigated", lambda frame: self.seen.append(("address", frame.url)))
        session = context.new_cdp_session(page)
        session.send("DOMStorage.enable")
        for event in ("domStorageItemAdded", "domStorageItemUpdated"):
            session.on(f"DOMStorage.{event}", self._stored)

    def _written(self, _source: object, channel: str, text: str) -> None:
        self.seen.append((channel, text))

    def _stored(self, params: dict[str, Any]) -> None:
        area = "localStorage" if params["storageId"]["isLocalStorage"] else "sessionStorage"
        self.seen.append((area, f"{params['key']}\n{params['newValue']}"))


def holds(recorded: str, value: str) -> bool:
    """Whether a recorded text holds the value: raw or as an address encodes it, whole, without the
    line breaks an address drops, inside a JSON string, or any long line of it."""
    lines = [line for line in value.splitlines() if len(line) >= 20]
    forms = [value, value.replace("\n", ""), json.dumps(value)[1:-1], *lines]
    readings = (recorded, unquote(recorded), unquote_plus(recorded))
    return any(form in reading for form in forms for reading in readings)


def channels_holding(seen: list[tuple[str, str]], values: dict[str, Secret[str]]) -> set[str]:
    """Which channel held which value, by the two names: never the value itself."""
    return {
        f"{channel}: {name}"
        for channel, text in seen
        for name, value in values.items()
        if holds(text, value.value)
    }


def test_no_loot_value_is_written_anywhere(person: Arrives, browser_stack: BrowserStack) -> None:
    """The recorder runs from before the page with the flag field is opened, through a wrong flag
    and the right one, the loot view and a copy from it, until after that view is left. First it is
    shown canaries, written on purpose in each form."""
    cora = person("cora")
    flag = provisioned(cora, browser_stack)
    allow_the_clipboard(cora)
    recorder = Recorder(cora)
    page = sees(cora)
    act("writing the canaries", lambda: page.evaluate(PLANT, CANARIES))
    page.wait_for_timeout(1_000)
    planted = channels_holding(
        recorder.seen, {form: Secret(canary) for form, canary in CANARIES.items()}
    )
    assert planted == {f"{channel}: {form}" for channel in CHANNELS for form in CANARIES}

    recorder.seen.clear()
    page = sees(cora)
    submit_on_the_page(page, Secret(WRONG_FLAG))
    refusal = page.get_by_text("That is not the right flag.")
    shown("the refusal at the field", refusal)
    submit_on_the_page(page, flag)
    reaches(cora, 1, "solved")
    open_the_loot(page)
    copy_the_private_half(page)
    back = page.get_by_role("link", name="Back to the page")
    act("leaving the loot", lambda: back.click(timeout=ACTION_MS))
    shown("the page again", row_of(page, 1).get_by_text("Solved", exact=True))
    page.wait_for_timeout(1_000)

    for cookie in cora.context.cookies():
        recorder.seen.append(("cookie", f"{cookie.get('name')}={cookie.get('value')}"))
    assert any(text.endswith("/api/v1/me/team/rewards") for _, text in recorder.seen)
    served = loot_of(cora)
    values = {
        "wrong flag": Secret(WRONG_FLAG),
        "flag": served["flag"],
        "private half": served["player_key"].part("private_key"),
        "public half": served["player_key"].part("public_key"),
    }
    assert values["flag"] == flag
    written = channels_holding(recorder.seen, values)
    assert written == set()


# --- going back after a log out (M4 security gate, F-2) -------------------------------------------

# A game's page of this event: the second row's, routed while that challenge is active.
LOFT = f"https://loft.{REQUIRED['GF_EVENT_DOMAIN']}/"

# Marks a document the browser brought back whole, instead of loading it again.
BROUGHT_BACK = """addEventListener("pageshow", (event) => {
  if (event.persisted) window.h8BroughtBack = true;
});"""


@pytest.fixture
def keeping(
    browser_stack: BrowserStack, driver: Playwright, the_run: str
) -> Iterator[Callable[[str], Person]]:
    """`person`, in a browser that keeps a page that was left and brings it back whole."""
    players = browser_stack.players
    name = f"{browser_stack.chromium.container}-keeping"
    with chromium(
        name, players.network, players.proxy_address, executable=FULL_CHROMIUM
    ) as started:
        browser = driver.chromium.connect_over_cdp(started.endpoint)
        yield lambda who: Person(browser.new_context(), browser_stack.accounts[who])
        browser.close()


def solved_with_loot(person: Person, browser_stack: BrowserStack) -> dict[str, Secret[str]]:
    """The first challenge solved, which leaves the team its loot, and the second active, so that
    its game has a page. Gives the loot's values, by name."""
    person.log_in()
    if entry_of(person, 1)["state"] != "solved":
        flag = handed_flag(person, browser_stack)
        challenge = entry_of(person, 1)["id"]
        api(person.page, "POST", f"/challenges/{challenge}/flag", json={"flag": flag})
    if entry_of(person, 2)["state"] == "startable":
        start(person, 2)
    reaches(person, 2, "active")
    served = loot_of(person)
    until(
        "the loft to be routed",
        lambda: person.open(LOFT).status == 200,
        ROUTED_SECONDS,
        not_yet=(BrowserActionFailed,),  # the edge is still taking the route
    )
    return {
        "flag": served["flag"],
        "private half": served["player_key"].part("private_key"),
        "public half": served["player_key"].part("public_key"),
    }


def go_back(page: Page) -> bool:
    """One step back in the tab's history; whether the browser brought the page back whole."""
    act("going back", lambda: page.evaluate("history.back()"))
    page.wait_for_timeout(2_000)
    return bool(act("asking the page", lambda: page.evaluate("window.h8BroughtBack === true")))


def tab_history(page: Page) -> tuple[int, list[str]]:
    """Where the tab stands in its history, and the addresses the history holds."""
    session = page.context.new_cdp_session(page)
    history = act(
        "reading the history",
        lambda: cast(dict[str, Any], session.send("Page.getNavigationHistory")),
    )
    session.detach()
    return history["currentIndex"], [entry["url"] for entry in history["entries"]]


def shown_values(page: Page, values: dict[str, Secret[str]]) -> list[str]:
    """The names of the values the page holds; a failure names them and shows none."""
    body = str(act("reading the page", lambda: page.evaluate("document.body.textContent")))
    return sorted(name for name, value in values.items() if value.value in body)


@pytest.mark.parametrize("where", ["logged-out-here", "logged-out-in-another-tab"])
def test_going_back_after_a_log_out_shows_nothing_of_the_loot(
    keeping: Callable[[str], Person], browser_stack: BrowserStack, where: str
) -> None:
    """The next person at the same browser presses back. Nothing of the ended session's loot shows,
    and no page of the app is brought back whole: it is never stored."""
    dora = keeping("dora")
    dora.context.add_init_script(BROUGHT_BACK)
    values = solved_with_loot(dora, browser_stack)
    page = dora.page

    # The control: this browser does bring a whole page back, shown with a game's page, one of the
    # test's own. Without it, the app's page not coming back would prove nothing.
    dora.open(f"{LOFT}?elsewhere")
    assert go_back(page), "the browser brought no page back"
    assert page.url == LOFT

    dora.open(f"{FRAMEWORK}/")
    open_the_loot(page)
    assert shown_values(page, values) == sorted(values)
    dora.open(LOFT)
    if where == "logged-out-here":
        dora.open(f"{FRAMEWORK}/")
        log_out(dora)
        shown("the sign-in form", page.get_by_role("heading", name="Sign in"))
    else:
        dora.page = dora.context.new_page()
        dora.open(f"{FRAMEWORK}/")
        log_out(dora)
        shown("the sign-in form", dora.page.get_by_role("heading", name="Sign in"))
        dora.page = page

    # The page that showed the loot is two steps back, behind the game: the log out replaced the
    # entry it was made on. In the other tab it is one step back. Both are read off the tab's own
    # history, so that a step that did not happen is not taken for a clean page.
    back = 2 if where == "logged-out-here" else 1
    at, entries = tab_history(page)
    assert entries[at - back] == f"{FRAMEWORK}/loot"
    for _ in range(back - 1):
        go_back(page)
    brought_back = go_back(page)
    assert tab_history(page)[0] == at - back
    assert shown_values(page, values) == []
    assert not brought_back, "a page of the app was brought back whole"
    shown("the sign-in form", page.get_by_role("heading", name="Sign in"))
    assert page.url == f"{FRAMEWORK}/login"
