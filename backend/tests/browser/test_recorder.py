"""That the recorder of `recorder.py` finds what the walk asks it to find: each thing planted on
purpose, in a context of its own (M4 security gate, claims (a) and (b)). The contexts bypass the
page's content security policy, since what is under test is the recorder and not the policy."""

from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, Playwright

from ..integration.h7.secret import Secret
from .harness import BrowserStack
from .recorder import EVENT_DOMAIN, FRAMEWORK, Recording, hits, outside_the_list

pytestmark = pytest.mark.browser

# A game's host that no run routes: the edge answers it, and its page is a document of that origin.
CABIN = f"https://cabin.{EVENT_DOMAIN}/"
OURS = "on the framework's origin"
# Each written alone, and what the recorder must say of it and nothing else.
STORED = {
    "a cookie on the framework's host": (
        "document.cookie = 'gate_own=1; Path=/; Secure'",
        f"cookie 'gate_own' set by script {OURS} for its own host",
    ),
    "a cookie for the event domain": (
        f"document.cookie = 'gate_shared=1; Domain={EVENT_DOMAIN}; Path=/; Secure'",
        f"cookie 'gate_shared' set by script {OURS} for the event domain",
    ),
    "another key in localStorage": (
        "localStorage.setItem('gate-key', 'x')",
        f"localStorage {OURS}: key 'gate-key'",
    ),
    "a key in sessionStorage by assignment": (
        "sessionStorage.gateKey = 'x'",
        f"sessionStorage {OURS}: key 'gateKey'",
    ),
    "an IndexedDB record": (
        """new Promise((done, failed) => {
          const opening = indexedDB.open("gate");
          opening.onupgradeneeded = () => opening.result.createObjectStore("s");
          opening.onerror = () => failed(opening.error);
          opening.onsuccess = () => {
            const writing = opening.result.transaction("s", "readwrite");
            writing.objectStore("s").put("x", "k");
            writing.oncomplete = () => { opening.result.close(); done(true); };
          };
        })""",
        f"IndexedDB {OURS}",
    ),
    "a cached answer": (
        "caches.open('gate').then((c) => c.put('/gate', new Response('x')))",
        f"Cache API {OURS}",
    ),
    "gf-theme in sessionStorage": (
        "sessionStorage.setItem('gf-theme', 'dark')",
        f"sessionStorage {OURS}: key 'gf-theme' outside its rule",
    ),
    "gf-theme holding blue": (
        "localStorage.setItem('gf-theme', 'blue')",
        f"localStorage {OURS}: key 'gf-theme' outside its rule",
    ),
    "a service worker": (
        "navigator.serviceWorker.register('/gate-worker.js').then(() => true, () => false)",
        f"service worker {OURS}",
    ),
    "a worker": (
        "new Worker(URL.createObjectURL(new Blob(['1'], {type: 'text/javascript'}))) && true",
        f"worker {OURS}",
    ),
}
# Of the shapes the values have: a key with its line breaks, a password with spaces, a token.
SHAPES = {
    "key": "-----BEGIN GATE CANARY {0}-----\nAAAAB3NzaC1yc2EgateCanary+/{0}\n"
    "Z2F0ZSBjYW5hcnkgbGluZSB0d28{0}==\n-----END GATE CANARY {0}-----\n",
    "password": "a gate canary & a pass word of {0}",
    "token": "eyJnYXRlIjoiY2FuYXJ5{0}.eyJzdWIiOiJub2JvZHkifQgateCanary{0}.c2lnbmF0dXJlLW9mLWE{0}",
}
CANARIES = {
    f"{shape} {form}": text.format(form)
    for shape, text in SHAPES.items()
    for form in ("raw", "percent", "form")
}
WRITTEN = """async ([texts]) => {
  const encode = {
    raw: (t) => t, percent: encodeURIComponent, form: (t) => String(new URLSearchParams({v: t})),
  };
  for (const [name, text] of Object.entries(texts)) {
    const sent = encode[name.split(" ")[1]](text);
    history.pushState(null, "", "/login?gate=" + sent);
    await fetch("/api/v1/auth/session?gate=" + sent);
    await fetch(document.querySelector("meta[name=cabin]").content,
      {mode: "no-cors", referrerPolicy: "unsafe-url"}).catch(() => {});
  }
}"""


@pytest.fixture
def browser(driver: Playwright, browser_stack: BrowserStack, the_run: str) -> Iterator[Browser]:
    connected = driver.chromium.connect_over_cdp(browser_stack.chromium.endpoint)
    yield connected
    connected.close()


@pytest.mark.parametrize("name", STORED)
def test_each_store_is_found_alone(browser: Browser, name: str) -> None:
    script, expected = STORED[name]
    recording = Recording()
    watched = recording.watch(browser, bypass_csp=True)
    page = watched.page()
    watched.context.route(
        "**/gate-worker.js",
        lambda route: route.fulfill(status=200, content_type="text/javascript", body="//"),
    )
    page.goto(f"{FRAMEWORK}/login")
    accepted = page.evaluate(script)
    page.wait_for_timeout(700)
    recording.look()
    if name == "a service worker":
        # The walk's second look asks the browser itself, so it is shown to find one too.
        assert (accepted, bool(recording.second_look({})["workers"])) == (True, True)

    said = [each for each in outside_the_list(recording, {}) if not each.startswith("jar: ")]
    assert (said, recording.failures) == ([expected], [])


def test_a_games_origin_is_told_apart(browser: Browser) -> None:
    """From a game's page: a cookie a script sets for the event domain is judged, and its own
    cookie, storage and worker are heard and not judged."""
    recording = Recording()
    watched = recording.watch(browser, bypass_csp=True)
    page = watched.page()
    page.goto(CABIN)
    page.evaluate("localStorage.setItem('gate-game', 'x')")
    page.evaluate("document.cookie = 'gate_game=1; Path=/; Secure'")
    page.evaluate(f"document.cookie = 'gate_from_game=1; Domain={EVENT_DOMAIN}; Path=/; Secure'")
    page.evaluate(STORED["a worker"][0])
    page.wait_for_timeout(700)
    recording.look()

    heard = {(each.kind, each.key) for each in recording.told}
    assert {("localStorage", "gate-game"), ("script cookie", ""), ("worker", "")} <= heard
    assert "gate_game" in {cookie["name"] for cookie in watched.jar}
    said = outside_the_list(recording, {})
    assert [each.split(" set by ")[0] for each in said if not each.startswith("jar: ")] == [
        "cookie 'gate_from_game'"
    ]
    assert not any("gate_game" in each or "gate-game" in each for each in said)


def test_a_tab_is_looked_at_before_it_is_closed(browser: Browser) -> None:
    recording = Recording()
    # Asked of the context, as the walk's helpers ask it.
    page = recording.watch(browser).context.new_page()
    page.goto(f"{FRAMEWORK}/login")
    page.evaluate("document.title = 'gate canary of a title'")
    page.close()

    found = hits(recording, {"a title": [Secret("gate canary of a title")]})
    assert (found, recording.failures) == (["history entry: a title"], [])


def test_a_name_that_holds_a_value_is_not_printed(browser: Browser) -> None:
    recording = Recording()
    page = recording.watch(browser, bypass_csp=True).page()
    page.goto(f"{FRAMEWORK}/login")
    page.evaluate("localStorage.setItem('gate-canary-as-a-key', 'x')")
    page.evaluate("sessionStorage.setItem('k3y.9f8e7d', 'x')")
    page.wait_for_timeout(700)

    values = {"a canary": [Secret("gate-canary-as-a-key")]}
    said = outside_the_list(recording, values) + str(recording.second_look(values)).split()
    assert not any("gate-canary" in each or "9f8e7d" in each for each in said)


def test_every_canary_is_found_in_every_channel(browser: Browser) -> None:
    recording = Recording()
    page = recording.watch(browser, bypass_csp=True).page()
    page.goto(f"{FRAMEWORK}/login")
    page.evaluate(
        "url => document.head.insertAdjacentHTML('beforeend', `<meta name=cabin content=${url}>`)",
        CABIN,
    )
    page.evaluate(WRITTEN, [CANARIES])
    page.wait_for_timeout(700)
    recording.look()

    found = set(hits(recording, {name: [Secret(text)] for name, text in CANARIES.items()}))
    channels = ("address of a request", "history entry", "history call", "Referer to another host")
    assert {f"{channel}: {name}" for channel in channels for name in CANARIES} - found == set()
    assert recording.failures == []
