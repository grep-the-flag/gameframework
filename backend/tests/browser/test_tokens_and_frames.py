"""Kept from the M4 security gate: a page on a game's host can frame none of the framework's routes
and can read no CSRF token from it (claim (e)), and the token of before a change of password is
refused (claim (d))."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import ConsoleMessage, Page

from ..integration.h7.secret import Secret
from .conftest import Arrives
from .harness import FRAMEWORK, NAVIGATION_MS, BrowserStack, Person, act, api, fetch
from .screens import routes
from .test_auth_screens import change_in_the_dialog, log_out, shown

pytestmark = pytest.mark.browser

API = f"{FRAMEWORK}/api/v1"
# What Chromium shows in a frame it refused to fill.
ERROR_PAGE = "chrome-error://chromewebdata/"


def at_the_game(person: Person, browser_stack: BrowserStack) -> str:
    """Signed in, the game started, and its page open."""
    person.log_in()
    person.start_the_game(browser_stack.game)
    page = f"{browser_stack.game}/plant?later=1"
    assert person.open(page).status == 200
    return page


# --- framing ------------------------------------------------------------------------------------

EMBEDDED = """([kind, url]) => new Promise((done) => {
  const e = document.createElement(kind);
  e[kind === "object" ? "data" : "src"] = url;
  e.onload = () => done("load"); e.onerror = () => done("error");
  setTimeout(() => done("nothing"), 5000);
  document.body.append(e);
})"""


def embed(page: Page, kind: str, url: str) -> None:
    act(f"embedding by {kind}", lambda: page.evaluate(EMBEDDED, [kind, url]))


def test_no_route_can_be_framed_by_a_game(person: Arrives, browser_stack: BrowserStack) -> None:
    """Every route of the app, signed in and signed out, and by `object` and `embed` too. The
    control first: the game's own page does render in a frame."""
    emil = person("emil")
    game = at_the_game(emil, browser_stack)
    allowed = emil.framed(f"{game}&framed=1")
    assert (allowed.url, allowed.title()) == (f"{game}&framed=1", "plant")

    # The browser names a frame's origin alone, whatever path was asked for: what tells one refusal
    # from another is that each frame brings exactly one more.
    named = f"Framing '{FRAMEWORK}/' violates the following Content Security Policy directive: "
    named += "\"frame-ancestors 'none'\""
    refusals: list[str] = []

    def heard(message: ConsoleMessage) -> None:
        if message.text.startswith(named):
            refusals.append(message.text)

    emil.page.on("console", heard)

    def framed(url: str) -> tuple[bool, bool]:
        """Whether the frame shows the browser's error page, and one refusal more was said."""
        before = len(refusals)
        frame = emil.framed(url)
        emil.page.wait_for_timeout(200)
        return frame.url == ERROR_PAGE, len(refusals) - before == 1

    paths = [str(route["path"]) for route in routes()]
    assert len(paths) == len(set(paths)) == 6, "a route was lost or doubled"
    said = {path: framed(f"{FRAMEWORK}{path}") for path in paths}
    for kind in ("object", "embed"):
        before = len(refusals)
        frames = len(emil.page.frames)
        embed(emil.page, kind, f"{FRAMEWORK}/?{kind}")
        emil.page.wait_for_timeout(500)
        opened = any(frame.url.startswith(FRAMEWORK) for frame in emil.page.frames[frames:])
        said[kind] = (not opened, len(refusals) - before == 1)

    game_tab, emil.page = emil.page, emil.context.new_page()
    act("opening the app", lambda: emil.page.goto(f"{FRAMEWORK}/", timeout=NAVIGATION_MS))
    log_out(emil)
    shown("the sign-in form", emil.page.get_by_role("heading", name="Sign in", exact=True))
    assert urlsplit(emil.page.url).path == "/login"
    emil.page = game_tab
    said["/login, signed out"] = framed(f"{FRAMEWORK}/login?out")

    assert said == dict.fromkeys([*paths, "object", "embed", "/login, signed out"], (True, True))


# --- the CSRF token -----------------------------------------------------------------------------

# Whether script gets the body, by each of the ways; what it holds is told by one word alone.
READS = """async ([url, sandboxed]) => {
  const word = (text) => text.includes("csrf_token") ? "the token" : text ? "a body" : "nothing";
  const said = {};
  const ways = {
    "fetch": () => fetch(url, {credentials: "include"}).then((r) => r.text()),
    "XMLHttpRequest": () => new Promise((done, failed) => {
      const x = new XMLHttpRequest(); x.open("GET", url); x.withCredentials = true;
      x.onload = () => done(x.responseText); x.onerror = () => failed(new Error("refused"));
      x.send();
    }),
    "no-cors": () => fetch(url, {credentials: "include", mode: "no-cors"}).then((r) => r.text()),
    "a sandboxed frame": () => new Promise((done, failed) => {
      const frame = document.createElement("iframe");
      frame.setAttribute("sandbox", "allow-scripts");
      const inner = `fetch(${JSON.stringify(sandboxed)}, {credentials: "include"})
        .then((r) => r.text())
        .then((t) => parent.postMessage({read: t, origin: origin}, "*"),
              () => parent.postMessage({read: null, origin: origin}, "*"))`;
      frame.srcdoc = `<script>${inner}</` + `script>`;
      addEventListener("message", (e) => {
        if (!e.data || !("read" in e.data)) return;
        said["the frame's origin"] = String(e.data.origin);
        e.data.read === null ? failed(new Error("refused")) : done(e.data.read);
      });
      setTimeout(() => failed(new Error("silent")), 8000);
      document.body.append(frame);
    }),
  };
  for (const [name, way] of Object.entries(ways)) {
    try { said[name] = word(await way()); }
    catch (e) { said[name] = e.message === "silent" ? "silent" : "refused"; }
  }
  return said;
}"""


def reads(page: Page, url: str, sandboxed: str) -> dict[str, str]:
    return dict(act("reading by script", lambda: page.evaluate(READS, [url, sandboxed])))


def test_a_game_reads_no_token(person: Arrives, browser_stack: BrowserStack) -> None:
    """By no way a game's page has. The controls: the same ways read the game's own answer from the
    game, and the token from the framework's page."""
    emil = person("emil")
    at_the_game(emil, browser_stack)
    token = f"{API}/auth/csrf"
    anywhere = "data:text/plain,hello"

    from_the_game = reads(emil.page, token, token)
    games_own = reads(emil.page, f"{browser_stack.game}/headers", anywhere)
    emil.open(f"{FRAMEWORK}/")
    from_the_framework = reads(emil.page, token, anywhere)

    ways = ("fetch", "XMLHttpRequest", "no-cors")
    assert games_own == {
        **dict.fromkeys((*ways, "a sandboxed frame"), "a body"),
        "the frame's origin": "null",
    }
    assert [from_the_framework[way] for way in ways] == ["the token"] * 3
    assert from_the_game == {
        "fetch": "refused",
        "XMLHttpRequest": "refused",
        "no-cors": "nothing",
        "a sandboxed frame": "refused",
        "the frame's origin": "null",
    }


def test_the_token_of_before_a_change_is_refused(person: Arrives) -> None:
    dora = person("dora")
    dora.log_in()
    dora.open(f"{FRAMEWORK}/")
    page, team = dora.page, dora.session()["team_id"]
    name = api(page, "GET", "/dashboard/player")["team"]["name"]
    old = fetch(page, "GET", f"{API}/auth/csrf").json()["csrf_token"]
    new = Secret("another password of dora")
    dialog = change_in_the_dialog(dora, dora.account.password, new)
    shown("the change", dialog.get_by_text("Your password has been changed."))
    dora.account.password = new

    def rename(token: str, to: str) -> tuple[int, str | None]:
        url = f"{API}/teams/{team}"
        answer = fetch(page, "PATCH", url, json={"name": to}, headers={"X-CSRF-Token": token})
        return answer.status, None if answer.status == 200 else str(answer.json()["code"])

    refused = rename(old, "Renamed with the old one")
    kept = api(page, "GET", "/dashboard/player")["team"]["name"]
    fresh = fetch(page, "GET", f"{API}/auth/csrf").json()["csrf_token"]
    went = rename(fresh, "Renamed with the new one")
    api(page, "PATCH", f"/teams/{team}", json={"name": name})

    assert (refused, kept, went) == ((403, "csrf_token_invalid"), name, (200, None))
