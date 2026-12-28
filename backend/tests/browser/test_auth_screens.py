"""The auth screens as a browser serves them (M4-Task-Plan.md Task 15 Step 5; M4-Plan-Findings.md
Q9, Q17, Q20, Q33, PLAN-009, PLAN-037, PLAN-059, PLAN-069, PLAN-071, PLAN-T15-008).

What needs a run left in `created`, or a player who is no captain, is written after Task 16's run
switcher has merged (PLAN-T15-003): the counting splash and the one without a countdown, staff on a
run not yet started, the walk from the splash through the start, the access code's wrong-then-right
case. Everything below plays on the base stack, whose accounts are captains of teams of their own.
A test that needs an account that has not yet changed its password takes one of its own
(`harness.FIRST_CHANGE`), and a person who is signed in is made so by the form, as a person does it.
"""

import time
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, Request, Response, Route

from ..integration.h7.secret import Secret
from ..integration.harness import sql
from ..stack.compose_cli import REQUIRED
from .conftest import Arrives
from .harness import (
    ACTION_MS,
    FRAMEWORK,
    NAVIGATION_MS,
    BrowserStack,
    Person,
    act,
    api,
    fetch,
    type_into,
)

pytestmark = pytest.mark.browser

API = f"{FRAMEWORK}/api/v1"
HOST = urlparse(FRAMEWORK).hostname
COOKIE_DOMAIN = REQUIRED["GF_COOKIE_DOMAIN"]
SESSION, BINDING, PRESESSION = "__Secure-gf_session", "__Host-gf_binding", "__Host-gf_presession"
NO_ANSWER = "No answer"


# --- the page, as a person uses it --------------------------------------------------------------


def shown(what: str, locator: Any) -> None:
    act(f"waiting for {what}", lambda: locator.wait_for(state="visible", timeout=ACTION_MS))


def heading(page: Page, name: str) -> Any:
    return page.get_by_role("heading", name=name)


def at(page: Page, path: str) -> None:
    act(
        f"waiting for {path}",
        lambda: page.wait_for_url(f"{FRAMEWORK}{path}", timeout=NAVIGATION_MS),
    )


def settled(visitor: Person) -> Person:
    """An account that has changed its password, signed out: the form is where a person starts."""
    visitor.log_in()
    act("clearing the jar", visitor.context.clear_cookies)
    return visitor


def sign_in(visitor: Person, username: str, password: Secret[str]) -> None:
    """Through the form of /login, as a person does."""
    page = visitor.page
    visitor.open(f"{FRAMEWORK}/login")
    shown("the sign-in form", heading(page, "Sign in"))
    submit(visitor, username, password)


def submit(visitor: Person, username: str, password: Secret[str]) -> None:
    page = visitor.page
    act(
        "typing the user name",
        lambda: page.get_by_label("Username").fill(username, timeout=ACTION_MS),
    )
    type_into(page.get_by_label("Password", exact=True), password)
    act("signing in", lambda: page.get_by_role("button", name="Sign in").click(timeout=ACTION_MS))


def sign_in_to_the_page(visitor: Person) -> None:
    """A changed account, through the form, on the page a participant lands on."""
    sign_in(settled(visitor), visitor.account.name, visitor.account.password)
    at(visitor.page, "/")
    shown("the account menu", visitor.page.get_by_role("button", name="Account"))


def open_dialog(visitor: Person) -> Any:
    page = visitor.page
    act(
        "opening the menu",
        lambda: page.get_by_role("button", name="Account").click(timeout=ACTION_MS),
    )
    act(
        "choosing the change",
        lambda: page.get_by_role("menuitem", name="Change password").click(timeout=ACTION_MS),
    )
    dialog = page.get_by_role("dialog", name="Change password")
    shown("the dialog", dialog)
    return dialog


def change_in_the_dialog(visitor: Person, current: Secret[str], new: Secret[str]) -> Any:
    dialog = open_dialog(visitor)
    type_into(dialog.get_by_label("Current password"), current)
    type_into(dialog.get_by_label("New password"), new)
    act(
        "saving",
        lambda: dialog.get_by_role("button", name="Save", exact=True).click(timeout=ACTION_MS),
    )
    return dialog


def log_out(visitor: Person) -> None:
    page = visitor.page
    act(
        "opening the menu",
        lambda: page.get_by_role("button", name="Account").click(timeout=ACTION_MS),
    )
    act(
        "logging out", lambda: page.get_by_role("menuitem", name="Log out").click(timeout=ACTION_MS)
    )


# --- cookies as the browser holds them ----------------------------------------------------------


def jar(visitor: Person) -> dict[str, dict[str, Any]]:
    """Each cookie of the browser's jar by name, with every attribute and no value."""
    held = cast(list[dict[str, Any]], visitor.context.cookies())
    return {str(each["name"]): {k: v for k, v in each.items() if k != "value"} for each in held}


def watch_requests(page: Page, keep: Callable[[Request], bool], sink: list[Request]) -> None:
    def record(request: Request) -> None:
        if keep(request):
            sink.append(request)

    page.on("request", record)


def lifetime(attributes: dict[str, Any]) -> float:
    return float(attributes["expires"]) - time.time()


def test_the_cookies_are_held_as_documented(person: Arrives) -> None:
    """Each attribute of both cookies as the browser reports it (api-surface.md §2.2): the
    pre-session cookie after the pre-session token's answer and before the login, with its
    lifetime and no script able to read it, and gone after the login."""
    visitor = settled(person("anna"))
    visitor.open(f"{FRAMEWORK}/login")
    shown("the sign-in form", heading(visitor.page, "Sign in"))
    assert fetch(visitor.page, "GET", f"{API}/auth/csrf").status == 200
    before = jar(visitor)
    assert sorted(before) == [PRESESSION]
    pre = before[PRESESSION]
    assert (pre["path"], pre["httpOnly"], pre["secure"], pre["sameSite"]) == (
        "/",
        True,
        True,
        "Lax",
    )
    assert pre["domain"] == HOST, "host-only: the prefix forbids a domain"
    assert 7200 - 300 < lifetime(pre) <= 7200
    assert act("reading document.cookie", lambda: visitor.page.evaluate("document.cookie")) == ""

    submit(visitor, visitor.account.name, visitor.account.password)
    at(visitor.page, "/")
    shown("the account menu", visitor.page.get_by_role("button", name="Account"))
    after = jar(visitor)
    assert sorted(after) == sorted([SESSION, BINDING]), (
        "the pre-session cookie is gone after the login"
    )
    session, binding = after[SESSION], after[BINDING]
    for each in (session, binding):
        assert (each["path"], each["httpOnly"], each["secure"], each["sameSite"]) == (
            "/",
            True,
            True,
            "Lax",
        )
    assert session["domain"] == f".{COOKIE_DOMAIN}"
    assert binding["domain"] == HOST, "host-only: the prefix forbids a domain"
    assert 43_200 - 600 < lifetime(session) <= 43_200
    assert abs(lifetime(binding) - lifetime(session)) < 5


def test_script_reads_no_session(person: Arrives) -> None:
    """The page's own script reads an empty cookie string with a session held."""
    visitor = person("anna")
    sign_in_to_the_page(visitor)
    assert sorted(jar(visitor)) == sorted([SESSION, BINDING])
    assert act("reading document.cookie", lambda: visitor.page.evaluate("document.cookie")) == ""


def test_a_partitioned_cookie_a_game_planted_goes_with_the_refusal(
    person: Arrives, browser_stack: BrowserStack
) -> None:
    """ADR-0007 (M4 security gate, F-1): a game's page plants a partitioned cookie of the session's
    name on the dashboard's path. A browser keeps it apart from the unpartitioned one, so only an
    expiry that names the attribute takes it: after the one refusal, one login is enough."""
    visitor = person("emil")
    visitor.log_in()
    visitor.start_the_game(browser_stack.game)  # leaves the page on the game's host
    plant = f"{SESSION}=planted; Domain={COOKIE_DOMAIN}; Path=/api/v1/dashboard; Secure"
    act("planting", lambda: visitor.page.evaluate(f"document.cookie = '{plant}; Partitioned'"))

    def sessions() -> list[str]:
        held = visitor.context.cookies()
        return sorted(str(each.get("path")) for each in held if each.get("name") == SESSION)

    assert sessions() == ["/", "/api/v1/dashboard"]
    visitor.open(f"{FRAMEWORK}/privacy")
    refused = fetch(visitor.page, "GET", f"{API}/dashboard/player")
    assert (refused.status, refused.json()["code"]) == (401, "session_cookie_ambiguous")
    assert sessions() == []

    sign_in(visitor, visitor.account.name, visitor.account.password)
    at(visitor.page, "/")
    assert fetch(visitor.page, "GET", f"{API}/dashboard/player").status == 200


def test_a_change_request_carries_the_token_and_one_without_is_refused(person: Arrives) -> None:
    """A mutating request of the page carries `X-CSRF-Token`; the same request sent without one is
    refused `403 csrf_token_invalid`, and the session is not harmed by it."""
    visitor = person("anna")
    sign_in_to_the_page(visitor)
    carried: list[bool] = []

    def watch(route: Route) -> None:
        carried.append(bool(route.request.headers.get("x-csrf-token")))
        route.continue_()

    visitor.page.route("**/api/v1/auth/password", watch)
    dialog = change_in_the_dialog(visitor, Secret("not-the-password"), Secret("another password"))
    shown("the refusal", dialog.get_by_text("The current password is wrong."))
    assert carried == [True]
    visitor.page.unroute("**/api/v1/auth/password")
    bare = fetch(
        visitor.page,
        "POST",
        f"{API}/auth/password",
        json={"old_password": "x", "new_password": "y"},
    )
    assert (bare.status, bare.json()["code"]) == (403, "csrf_token_invalid")
    assert visitor.session()["username"] == visitor.account.name


def test_the_token_follows_the_session_across_the_password_change(person: Arrives) -> None:
    """After the change the next mutating request runs on a token of the new session: the token
    differs from the one the change used, and the request is not refused."""
    visitor = person("anna")
    sign_in_to_the_page(visitor)
    posted: list[Request] = []
    watch_requests(visitor.page, lambda r: r.method == "POST" and "/auth/" in r.url, posted)
    new = Secret(f"a password of {visitor.account.name}, changed")
    dialog = change_in_the_dialog(visitor, visitor.account.password, new)
    shown("the success", dialog.get_by_text("Your password has been changed."))
    visitor.account.password = new
    act(
        "closing the dialog",
        lambda: dialog.get_by_role("button", name="Close").click(timeout=ACTION_MS),
    )
    answered: list[int] = []

    def note_logout(response: Response) -> None:
        if "/auth/logout" in response.url:
            answered.append(response.status)

    visitor.page.on("response", note_logout)
    log_out(visitor)
    shown("the sign-in form", heading(visitor.page, "Sign in"))
    # The secrets are made before the comparison, so that a failure prints a mark of them.
    tokens = [Secret(request.headers.get("x-csrf-token", "")) for request in posted]
    assert len(tokens) == 2
    assert tokens[0] != tokens[1], "the change's token was bound to the session the change ended"
    assert answered == [200]


# --- renewal ------------------------------------------------------------------------------------

FORTY_SECONDS = 40


def test_a_renewal_that_rode_a_refusal_reaches_the_browser(
    person: Arrives, browser_stack: BrowserStack
) -> None:
    """PLAN-009: the browser's cookies and the session row get a short, matching lifetime; a refused
    request near its end leaves the browser holding both cookies with a later expiry and the
    binding with the same value, read from the browser's own jar, and the person is still signed in
    after the original expiry with no further renewal in between. Run once against the patch that
    drops the renewal from a refusal, where it must fail (the report names the run)."""
    visitor = person("ben")
    sign_in_to_the_page(visitor)
    soon = time.time() + FORTY_SECONDS
    sql(
        browser_stack.stack,
        f"UPDATE session SET expires_at = now() + interval '{FORTY_SECONDS} seconds' "
        f"WHERE user_id = '{visitor.account.user_id}'",
    )
    held = {
        str(each["name"]): each for each in cast(list[dict[str, Any]], visitor.context.cookies())
    }
    act(
        "giving the cookies the row's lifetime",
        lambda: visitor.context.add_cookies(
            cast(
                Any,
                [{**held[SESSION], "expires": soon}, {**held[BINDING], "expires": soon}],
            )
        ),
    )
    binding_before = visitor.cookie(BINDING)
    before = jar(visitor)
    assert abs(lifetime(before[SESSION]) - FORTY_SECONDS) < 3

    # A refusal, near the end of the session's life: a wrong current password.
    token = fetch(visitor.page, "GET", f"{API}/auth/csrf").json()["csrf_token"]
    refused = fetch(
        visitor.page,
        "POST",
        f"{API}/auth/password",
        json={"old_password": "not-the-password", "new_password": "another password"},
        headers={"X-CSRF-Token": token},
    )
    assert (refused.status, refused.json()["code"]) == (401, "invalid_credentials")
    after = jar(visitor)
    assert lifetime(after[SESSION]) > lifetime(before[SESSION]) + 3600
    assert lifetime(after[BINDING]) > lifetime(before[BINDING]) + 3600
    assert visitor.cookie(BINDING) == binding_before, "the binding keeps its value (the same sid)"

    # Past the original expiry, with nothing sent in between, the person is still signed in.
    time.sleep(max(0.0, soon - time.time()) + 3)
    assert visitor.session()["username"] == visitor.account.name


# --- the form, the menu and the session ---------------------------------------------------------


def test_log_out_then_back_shows_the_form(person: Arrives) -> None:
    """Back after a log out is the form, not the page that was open."""
    visitor = person("cora")
    sign_in_to_the_page(visitor)
    log_out(visitor)
    at(visitor.page, "/login")
    shown("the sign-in form", heading(visitor.page, "Sign in"))
    # Back to the page that was open: its address is the participant's page, and it is the form.
    visitor.open(f"{FRAMEWORK}/")
    at(visitor.page, "/login")
    shown("the sign-in form", heading(visitor.page, "Sign in"))
    assert visitor.page.get_by_role("button", name="Account").count() == 0


def test_a_login_after_a_logout_works(person: Arrives) -> None:
    visitor = person("cora")
    sign_in_to_the_page(visitor)
    log_out(visitor)
    shown("the sign-in form", heading(visitor.page, "Sign in"))
    submit(visitor, visitor.account.name, visitor.account.password)
    at(visitor.page, "/")
    shown("the account menu", visitor.page.get_by_role("button", name="Account"))


def test_a_session_ended_elsewhere_lands_on_the_form_at_the_next_read(person: Arrives) -> None:
    """The same account changes its password in another browser: every session it held ends, and
    the page that was open lands on the form, saying so, at its next read."""
    one, other = person("dora"), person("dora")
    sign_in_to_the_page(one)
    other.log_in()
    new = Secret("a password of dora, elsewhere")
    api(
        other.page,
        "POST",
        "/auth/password",
        json={"old_password": other.account.password, "new_password": new},
    )
    other.account.password = new
    act("reloading", lambda: one.page.reload(timeout=NAVIGATION_MS))
    at(one.page, "/login")
    shown("the line that the session has ended", one.page.get_by_text("Your session has ended"))


def test_a_reload_inside_the_forced_change_stays_there(person: Arrives) -> None:
    """A reload shows the same form, which now asks for the current password: nothing is held."""
    visitor = person("nico")
    sign_in(visitor, visitor.account.name, visitor.account.password)
    shown("the forced change", heading(visitor.page, "Set a new password"))
    assert visitor.page.get_by_label("Current password").count() == 0, (
        "the password typed at login is held"
    )
    act("reloading", lambda: visitor.page.reload(timeout=NAVIGATION_MS))
    at(visitor.page, "/password")
    shown("the forced change", heading(visitor.page, "Set a new password"))
    shown("the field for the current password", visitor.page.get_by_label("Current password"))


def test_a_session_read_without_an_answer_offers_to_try_again(person: Arrives) -> None:
    """A signed-in participant, and apart a restricted session, whose session read the browser is
    made to leave without an answer, see the state that the server did not answer and send no
    request by themselves; once the answer is let through, trying again lands each where its live
    session belongs, the page and the forced change (Q33 point 4, PLAN-059)."""
    for name, restricted in (("dora", False), ("olga", True)):
        visitor = person(name)
        if restricted:
            sign_in(visitor, name, visitor.account.password)
            shown("the forced change", heading(visitor.page, "Set a new password"))
        else:
            sign_in_to_the_page(visitor)
        # Counted from a blank page on: the signed-in page reads the session by itself, after each
        # answer to the player page's aggregate, and one still to come is not the reload's.
        url = visitor.page.url
        act("leaving the page", lambda v=visitor: v.page.goto("about:blank"))
        reads: list[Request] = []
        watch_requests(visitor.page, lambda r: "/auth/session" in r.url, reads)
        act(
            "leaving the session read without an answer",
            lambda v=visitor: v.page.route("**/api/v1/auth/session", lambda r: r.abort()),
        )
        visitor.open(url)
        shown("the state that the server did not answer", visitor.page.get_by_text(NO_ANSWER))
        assert visitor.page.get_by_role("heading", name="Sign in").count() == 0, "no login form"
        visitor.page.wait_for_timeout(3000)
        assert len(reads) == 1, "nothing is read again by itself"
        act(
            "letting the answer through", lambda v=visitor: v.page.unroute("**/api/v1/auth/session")
        )
        act(
            "trying again",
            lambda v=visitor: v.page.get_by_role("button", name="Try again").click(
                timeout=ACTION_MS
            ),
        )
        # Where the live session belongs: the page's menu, or the forced change.
        if restricted:
            shown("the forced change", heading(visitor.page, "Set a new password"))
        else:
            shown("the account menu", visitor.page.get_by_role("button", name="Account"))
        assert visitor.page.get_by_text(NO_ANSWER).count() == 0


def test_a_login_after_a_second_tab_signed_in_lands_where_the_session_belongs(
    person: Arrives,
) -> None:
    """Two pages of one browser context on the login form: the first signs in, the second's login
    is refused `csrf_token_invalid` (its token is the session's, not the pre-session one), retried
    once and refused again, and its one session read lands it where the live session belongs. The
    session is restricted, so the second page, whose typed credentials differ from the first's,
    lands on the forced change, is asked for the current password and completes the change with
    the first's (PLAN-059, PLAN-071)."""
    first = person("pia")
    second_page = first.context.new_page()
    first.open(f"{FRAMEWORK}/login")
    shown("the first form", heading(first.page, "Sign in"))
    act(
        "opening the second form",
        lambda: second_page.goto(f"{FRAMEWORK}/login", timeout=NAVIGATION_MS),
    )
    shown("the second form", heading(second_page, "Sign in"))

    submit(first, first.account.name, first.account.password)
    shown("the forced change", heading(first.page, "Set a new password"))

    posts: list[Request] = []
    reads: list[Request] = []
    watch_requests(second_page, lambda r: r.method == "POST" and "/auth/login" in r.url, posts)
    watch_requests(second_page, lambda r: "/auth/session" in r.url, reads)
    act(
        "typing the user name",
        lambda: second_page.get_by_label("Username").fill(first.account.name, timeout=ACTION_MS),
    )
    type_into(second_page.get_by_label("Password", exact=True), Secret("typed-by-the-second-page"))
    act(
        "signing in",
        lambda: second_page.get_by_role("button", name="Sign in").click(timeout=ACTION_MS),
    )
    shown("the forced change", heading(second_page, "Set a new password"))
    shown("the field for the current password", second_page.get_by_label("Current password"))
    assert len(posts) == 2, "the login, and its one retry"
    # The read that follows the refused login, and the one the forced change makes on being shown.
    assert len(reads) == 2

    new = Secret(f"a password of {first.account.name}, chosen")
    type_into(second_page.get_by_label("Current password"), first.account.password)
    type_into(second_page.get_by_label("New password", exact=True), new)
    act(
        "saving",
        lambda: second_page.get_by_role("button", name="Save password").click(timeout=ACTION_MS),
    )
    act(
        "waiting for the page",
        lambda: second_page.wait_for_url(f"{FRAMEWORK}/", timeout=NAVIGATION_MS),
    )
    first.account.password, first.account.changed = new, True


def test_a_voluntary_change_with_a_wrong_current_password_is_refused(person: Arrives) -> None:
    visitor = person("ben")
    sign_in_to_the_page(visitor)
    dialog = change_in_the_dialog(visitor, Secret("not-the-password"), Secret("another password"))
    shown("the refusal at the field", dialog.get_by_text("The current password is wrong."))
    assert visitor.session()["username"] == visitor.account.name, "the session goes on"


def test_the_old_session_is_refused_after_a_voluntary_change(person: Arrives) -> None:
    """Every session the account held ends with the change, the one in another browser included."""
    one, other = person("ben"), person("ben")
    sign_in_to_the_page(one)
    sign_in_to_the_page(other)
    new = Secret("a password of ben, chosen in the dialog")
    dialog = change_in_the_dialog(other, other.account.password, new)
    shown("the success", dialog.get_by_text("Your password has been changed."))
    other.account.password = new
    assert fetch(one.page, "GET", f"{API}/auth/session").status == 401


# --- what a typed password, a code and a token touch (PLAN-T15-008) -------------------------------

# Run before any script of the page: counts the page's own reads and writes of `document.cookie`,
# every write to `localStorage` and `sessionStorage` (through the methods and by assignment), and
# the use of IndexedDB and the Cache API. A count and a channel are all that comes back; never a
# key, a value or a cookie.
PROBE = """() => {
  const probe = {cookie: 0, local: 0, session: 0, indexeddb: 0, cache: 0, other: []};
  window.__probe = probe;
  const cookie = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
  Object.defineProperty(Document.prototype, "cookie", {
    configurable: true,
    get() { probe.cookie += 1; return cookie.get.call(this); },
    set(value) { probe.cookie += 1; cookie.set.call(this, value); },
  });
  for (const name of ["localStorage", "sessionStorage"]) {
    const real = window[name];
    const label = name === "localStorage" ? "local" : "session";
    const write = (key) => {
      probe[label] += 1;
      if (String(key) !== "gf-theme") probe.other.push(label);
    };
    const proxy = new Proxy(real, {
      get(target, prop) {
        if (prop === "setItem") return (key, value) => { write(key); target.setItem(key, value); };
        if (prop === "removeItem") return (key) => { write(key); target.removeItem(key); };
        if (prop === "clear") return () => { write("*"); return target.clear(); };
        const value = Reflect.get(target, prop);
        return typeof value === "function" ? value.bind(target) : value;
      },
      set(target, prop, value) { write(prop); target[prop] = value; return true; },
      deleteProperty(target, prop) { write(prop); return delete target[prop]; },
    });
    Object.defineProperty(window, name, {configurable: true, get: () => proxy});
  }
  const count = (proto, method, key) => {
    const real = proto[method];
    proto[method] = function (...args) { probe[key] += 1; return real.apply(this, args); };
  };
  for (const method of ["open", "deleteDatabase"]) count(IDBFactory.prototype, method, "indexeddb");
  for (const method of ["put", "add"]) count(IDBObjectStore.prototype, method, "indexeddb");
  count(CacheStorage.prototype, "open", "cache");
  for (const method of ["put", "add", "addAll"]) count(Cache.prototype, method, "cache");
}"""
SNAPSHOT = "() => JSON.parse(JSON.stringify(window.__probe))"
CLEAN = {"cookie": 0, "local": 0, "session": 0, "indexeddb": 0, "cache": 0, "other": []}


def probed(visitor: Person) -> dict[str, Any]:
    return act("reading the probe", lambda: visitor.page.evaluate(SNAPSHOT))


def test_the_probe_finds_what_is_planted(person: Arrives) -> None:
    """The control of the probe: an access planted from the page is counted in each channel, a
    write under `gf-theme` that is not the toggle's among them, and nothing else is."""
    visitor = person("emil")
    act("installing the probe", lambda: visitor.context.add_init_script(f"({PROBE})()"))
    visitor.open(f"{FRAMEWORK}/privacy")
    shown("the page", visitor.page.get_by_role("img", name="grep-the-flag"))
    assert probed(visitor) == CLEAN
    plant = """async () => {
      document.cookie;
      localStorage.setItem("planted", "1");
      localStorage.assigned = "1";
      sessionStorage.setItem("planted", "1");
      sessionStorage.assigned = "1";
      indexedDB.open("planted");
      await caches.open("planted");
    }"""
    act("planting", lambda: visitor.page.evaluate(plant))
    seen = probed(visitor)
    assert seen["cookie"] == 1
    assert (seen["local"], seen["session"]) == (2, 2)
    assert seen["indexeddb"] == 1
    assert seen["cache"] == 1
    assert seen["other"] == ["local", "local", "session", "session"]
    act(
        "writing the toggle's own key",
        lambda: visitor.page.evaluate("localStorage.setItem('gf-theme', 'dark')"),
    )
    after = probed(visitor)
    assert after["local"] == 3 and after["other"] == seen["other"], (
        "gf-theme is the one write allowed"
    )


def test_the_auth_screens_touch_no_cookie_and_no_storage(person: Arrives) -> None:
    """From a refused login to the log out: the forced change refused and made, the voluntary
    change cancelled, refused and made. The page reads and writes no `document.cookie`, writes
    nothing to storage, IndexedDB or the Cache API, and no typed password is in the address."""
    visitor = person("quirin")
    act("installing the probe", lambda: visitor.context.add_init_script(f"({PROBE})()"))
    page = visitor.page
    # A refused login, answered in the browser: a wrong password would count against the source.
    problem = (
        '{"type":"about:blank","title":"x","status":401,'
        '"code":"invalid_credentials","request_id":"r"}'
    )
    page.route(
        "**/api/v1/auth/login",
        lambda r: r.fulfill(status=401, content_type="application/problem+json", body=problem),
    )
    visitor.open(f"{FRAMEWORK}/login")
    shown("the sign-in form", heading(page, "Sign in"))
    submit(visitor, visitor.account.name, Secret("not-the-password"))
    shown("the refusal", page.get_by_role("alert"))
    page.unroute("**/api/v1/auth/login")

    submit(visitor, visitor.account.name, visitor.account.password)
    shown("the forced change", heading(page, "Set a new password"))
    # Refused by the server for being what the account already has, then made.
    type_into(page.get_by_label("New password", exact=True), visitor.account.password)
    act("saving", lambda: page.get_by_role("button", name="Save password").click(timeout=ACTION_MS))
    shown("the refusal at the field", page.get_by_text("This input is not accepted."))
    new = Secret(f"a password of {visitor.account.name}, chosen")
    type_into(page.get_by_label("New password", exact=True), new)
    act("saving", lambda: page.get_by_role("button", name="Save password").click(timeout=ACTION_MS))
    at(page, "/")
    shown("the account menu", page.get_by_role("button", name="Account"))
    visitor.account.password, visitor.account.changed = new, True

    dialog = open_dialog(visitor)
    act("cancelling", lambda: dialog.get_by_role("button", name="Cancel").click(timeout=ACTION_MS))
    shown("the page", page.get_by_role("button", name="Account"))
    again = Secret(f"a password of {visitor.account.name}, again")
    dialog = change_in_the_dialog(visitor, Secret("not-the-password"), again)
    shown("the refusal at the field", dialog.get_by_text("The current password is wrong."))
    type_into(dialog.get_by_label("Current password"), new)
    act(
        "saving",
        lambda: dialog.get_by_role("button", name="Save", exact=True).click(timeout=ACTION_MS),
    )
    shown("the success", dialog.get_by_text("Your password has been changed."))
    visitor.account.password = again
    act("closing", lambda: dialog.get_by_role("button", name="Close").click(timeout=ACTION_MS))
    log_out(visitor)
    shown("the sign-in form", heading(page, "Sign in"))

    assert probed(visitor) == CLEAN
    in_the_address = [password for password in (new, again) if password.value in page.url]
    assert in_the_address == []
