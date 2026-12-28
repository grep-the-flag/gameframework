"""Kept from the M4 security gate, claims (a) and (b): what a browser context wrote to its stores
and its jar, and where it put a value: an address, a history entry, a `Referer`.

A context is watched from before its first page, and each of its tabs from before its first
navigation. Nothing the recorder reports or raises holds a value: values are kept as `Secret`, and
what it reports is built from names alone. That it finds each thing it looks for is shown in
`test_recorder.py`."""

import base64
import json
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cache
from typing import Any, cast
from urllib.parse import unquote, unquote_plus, urlsplit

from playwright.sync_api import Browser, BrowserContext, CDPSession, Page

from ..integration.h7.secret import Secret
from ..stack.compose_cli import REQUIRED

FRAMEWORK = REQUIRED["GF_FRONTEND_ORIGIN"]
OWN_HOST = urlsplit(FRAMEWORK).hostname or ""
EVENT_DOMAIN = REQUIRED["GF_COOKIE_DOMAIN"].lstrip(".")
SESSION, BINDING, PRESESSION = "__Secure-gf_session", "__Host-gf_binding", "__Host-gf_presession"
THE_THREE = {SESSION, BINDING, PRESESSION}
API = "/api/v1"

# What the browser's own events do not report, told by the page itself: a record, a cached answer, a
# cookie, a history call, a worker; and each answer of the API that hands out a value.
IN_PAGE = """(() => {
  const tell = (kind, detail) => {
    try { window.h8Told(JSON.stringify({kind, origin: location.origin, ...detail})); } catch {}
  };
  const text = (value) => {
    if (typeof value === "string") return value;
    try { return String(JSON.stringify(value)); } catch { return String(value); }
  };
  const wrap = (owner, name, kind, detail) => {
    if (!owner || typeof owner[name] !== "function") return;
    const real = owner[name];
    owner[name] = function (...args) {
      tell(kind, detail(args));
      return real.apply(this, args);
    };
  };
  const all = (args) => ({value: args.map(text).join("\\n")});
  wrap(window.IDBFactory?.prototype, "open", "IndexedDB", (a) => ({value: String(a[0])}));
  for (const name of ["add", "put"]) wrap(window.IDBObjectStore?.prototype, name, "IndexedDB", all);
  wrap(window.IDBCursor?.prototype, "update", "IndexedDB", all);
  wrap(window.CacheStorage?.prototype, "open", "Cache API", (a) => ({value: String(a[0])}));
  const asked = (request) =>
    typeof request === "string" ? request : request?.url ?? String(request);
  wrap(window.Cache?.prototype, "add", "Cache API", (a) => ({value: asked(a[0])}));
  wrap(window.Cache?.prototype, "addAll", "Cache API",
    (a) => ({value: [...a[0]].map(asked).join("\\n")}));
  if (window.Cache) {
    const put = Cache.prototype.put;
    Cache.prototype.put = function (request, response) {
      const where = asked(request);
      response.clone().text().then(
        (body) => tell("Cache API", {value: where + "\\n" + body}), () => {});
      return put.call(this, request, response);
    };
  }
  for (const name of ["pushState", "replaceState"])
    wrap(History.prototype, name, "history call",
      (a) => ({value: text(a[0]) + "\\n" + (a[2] == null ? "" : String(a[2]))}));
  const cookie = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
  Object.defineProperty(Document.prototype, "cookie", {
    ...cookie,
    set(value) { tell("script cookie", {value: String(value)}); cookie.set.call(this, value); },
  });
  wrap(window.CookieStore?.prototype, "set", "script cookie", (a) => {
    const one = typeof a[0] === "object" ? a[0] : {name: a[0], value: a[1]};
    const domain = one.domain ? "; Domain=" + one.domain : "";
    return {value: one.name + "=" + one.value + domain};
  });
  wrap(window.ServiceWorkerContainer?.prototype, "register", "service worker",
    (a) => ({value: String(a[0])}));
  // A worker runs no init script, so what it writes goes unheard: that it was started is told.
  for (const name of ["Worker", "SharedWorker"]) {
    const Real = window[name];
    if (!Real) continue;
    window[name] = class extends Real {
      constructor(...args) { tell("worker", {value: String(args[0])}); super(...args); }
    };
  }
  const HANDS =
    [/^GET .*\\/auth\\/csrf$/, /^POST .*\\/auth\\/otp$/, /^GET .*\\/me\\/team\\/rewards$/];
  const real = window.fetch;
  window.fetch = async function (input, init) {
    const answer = await real.call(this, input, init);
    try {
      const url = new URL(asked(input), location.href);
      const method = String(init?.method ?? input?.method ?? "GET").toUpperCase();
      const named = method + " " + url.pathname;
      if (answer.ok && url.origin === location.origin && HANDS.some((each) => each.test(named))) {
        answer.clone().text().then(
          (body) => tell("answered", {method, path: url.pathname, body}), () => {});
      }
    } catch {}
    return answer;
  };
})()"""

SECOND_LOOK = """async () => ({
  databases: (await indexedDB.databases()).map((each) => each.name),
  caches: await caches.keys(),
  workers: (await navigator.serviceWorker.getRegistrations()).map((each) => each.scope),
  local: Object.keys(localStorage), session: Object.keys(sessionStorage),
})"""


@dataclass
class Told:
    """One record: its kind, where, and what it holds, closed."""

    kind: str
    origin: str
    key: str = field(default="", repr=False)
    value: Secret[str] = field(default_factory=lambda: Secret(""), repr=False)
    route: tuple[str, str] = ("", "")


@dataclass
class Asked:
    """One request as the network sent it, a redirect's each step apart."""

    url: Secret[str]
    host: str
    path: str = field(repr=False)
    method: str
    headers: dict[str, Secret[str]] = field(default_factory=dict[str, Secret[str]], repr=False)
    status: int | None = None
    set_cookies: list[Secret[str]] = field(default_factory=list[Secret[str]], repr=False)


class Tab:
    """One page of a watched context."""

    def __init__(self, watched: "Watched", page: Page) -> None:
        self.page = page
        self.blank = page.url in ("about:blank", "", ":")
        self.told = watched.told
        self.requests: list[Asked] = []
        self.entries: list[Secret[str]] = []  # address, typed address and title of a history entry
        self.sockets: list[Secret[str]] = []
        self._by_id: dict[str, list[Asked]] = {}
        self._early: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.cdp: CDPSession = watched.context.new_cdp_session(page)
        heard: dict[str, Callable[[dict[str, Any]], None]] = {
            "DOMStorage.domStorageItemAdded": self._stored,
            "DOMStorage.domStorageItemUpdated": self._stored,
            "Network.requestWillBeSent": self._sent,
            "Network.requestWillBeSentExtraInfo": lambda p: self._extra("request", p),
            "Network.responseReceived": self._received,
            "Network.responseReceivedExtraInfo": lambda p: self._extra("response", p),
            "Network.webSocketCreated": lambda p: self.sockets.append(Secret(str(p["url"]))),
        }
        for event, hears in heard.items():
            self.cdp.on(event, watched.guarded(event, hears))
        self.cdp.send("DOMStorage.enable")
        self.cdp.send("Network.enable", {"maxPostDataSize": 0})
        self.cdp.send("Page.enable")
        self._close = page.close
        page.close = self._looked_at_and_closed

    def _looked_at_and_closed(
        self, *, reason: str | None = None, run_before_unload: bool | None = None
    ) -> None:
        """`Page.close`, after a last look: a closed tab's history is gone with it."""
        if not self.page.is_closed():
            self.look()
        self._close(reason=reason, run_before_unload=run_before_unload)

    def _stored(self, params: dict[str, Any]) -> None:
        store = params["storageId"]
        origin = str(store.get("securityOrigin") or store.get("storageKey", "")).rstrip("/")
        kind = "localStorage" if store["isLocalStorage"] else "sessionStorage"
        value = Secret(str(params["newValue"]))
        self.told.append(Told(kind, origin, str(params["key"]), value))

    def _sent(self, params: dict[str, Any]) -> None:
        request, identity = params["request"], str(params["requestId"])
        chain = self._by_id.setdefault(identity, [])
        redirect = params.get("redirectResponse")
        if redirect and chain and chain[-1].status is None:
            chain[-1].status = int(redirect["status"])
        url = str(request["url"]) + str(request.get("urlFragment") or "")
        parts = urlsplit(url)
        asked = Asked(Secret(url), parts.hostname or "", parts.path, str(request["method"]))
        for name, value in request["headers"].items():
            asked.headers[str(name).lower()] = Secret(str(value))
        chain.append(asked)
        self.requests.append(asked)
        for which in ("request", "response"):
            for late in self._early.pop((which, identity), []):
                self._extra(which, late)

    def _extra(self, which: str, params: dict[str, Any]) -> None:
        identity = str(params["requestId"])
        chain = self._by_id.get(identity)
        if not chain:
            self._early.setdefault((which, identity), []).append(params)
            return
        for name, value in params["headers"].items():
            if which == "request":
                chain[-1].headers[str(name).lower()] = Secret(str(value))
            elif str(name).lower() == "set-cookie":
                chain[-1].set_cookies.extend(
                    Secret(each) for each in str(value).split("\n") if each
                )

    def _received(self, params: dict[str, Any]) -> None:
        chain = self._by_id.get(str(params["requestId"]))
        if chain:
            chain[-1].status = int(params["response"]["status"])

    def look(self) -> None:
        """The browser's own list of entries for this tab."""
        held = cast(dict[str, Any], self.cdp.send("Page.getNavigationHistory"))
        for each in held["entries"]:
            said = "\n".join(str(each.get(k, "")) for k in ("url", "userTypedURL", "title"))
            self.entries.append(Secret(said))


class Watched:
    """One browser context, from before its first page."""

    def __init__(self, recording: "Recording", context: BrowserContext) -> None:
        self.recording, self.context = recording, context
        self.tabs: list[Tab] = []
        # By context and not by tab: a tab a page opened may tell before the browser announces it.
        self.told: list[Told] = []
        self.jar: list[dict[str, Any]] = []  # every cookie ever held, its value closed
        self.opening = False
        context.expose_binding("h8Told", self.guarded("h8Told", self._told))
        context.add_init_script(IN_PAGE)
        context.on("page", self.guarded("page", self._appeared))
        # Every tab the harness opens is watched before it is handed out, however it is asked for.
        self._new_page = context.new_page
        context.new_page = self.page

    def guarded[**P](self, what: str, hears: Callable[P, None]) -> Callable[P, None]:
        """A listener whose failure is told by its kind alone, and by nothing it was given."""

        def safely(*args: P.args, **kwargs: P.kwargs) -> None:
            try:
                hears(*args, **kwargs)
            except Exception:
                kind = sys.exc_info()[0]
                self.recording.failures.append(f"{what}: {kind.__name__ if kind else 'nothing'}")

        return safely

    def page(self) -> Page:
        """A new tab, watched while it still stands at about:blank."""
        self.opening = True
        try:
            page = self._new_page()
            self.tabs.append(Tab(self, page))
        finally:
            self.opening = False
        return page

    def _appeared(self, page: Page) -> None:
        # `page` above watches its own; what is left was opened by a page.
        if not self.opening and all(tab.page != page for tab in self.tabs):
            self.tabs.append(Tab(self, page))

    def _told(self, _source: object, payload: str) -> None:
        said = json.loads(payload)
        value = str(said.get("body") or said.get("value") or "")
        route = (str(said.get("method", "")), str(said.get("path", "")))
        key = str(said.get("key", ""))
        self.told.append(Told(str(said["kind"]), str(said["origin"]), key, Secret(value), route))

    def look(self) -> None:
        for tab in self.tabs:
            if not tab.page.is_closed():
                tab.look()
        for each in self.context.cookies():
            cookie = {str(k): v for k, v in dict(each).items()}
            cookie["value"] = Secret(str(cookie["value"]))
            self.jar.append(cookie)


class Recording:
    """Every context watched for one purpose."""

    def __init__(self) -> None:
        self.contexts: list[Watched] = []
        self.failures: list[str] = []
        self._closed: list[Watched] = []

    def watch(self, browser: Browser, *, bypass_csp: bool = False) -> Watched:
        watched = Watched(self, browser.new_context(bypass_csp=bypass_csp))
        self.contexts.append(watched)
        return watched

    def look(self) -> None:
        """Each open context's history and jar as they stand."""
        for watched in self.contexts:
            if watched not in self._closed:
                watched.look()

    def close(self, watched: Watched) -> None:
        watched.look()
        self._closed.append(watched)
        watched.context.close()

    @property
    def tabs(self) -> Iterator[Tab]:
        return (tab for watched in self.contexts for tab in watched.tabs)

    @property
    def told(self) -> Iterator[Told]:
        return (each for watched in self.contexts for each in watched.told)

    @property
    def requests(self) -> Iterator[Asked]:
        return (each for tab in self.tabs for each in tab.requests)

    def watched_late(self) -> int:
        """How many tabs asked something of the framework that were watched only once they had
        left about:blank."""
        return sum(
            not tab.blank and any(a.host == OWN_HOST for a in tab.requests) for tab in self.tabs
        )

    def second_look(self, values: "Values") -> dict[str, list[str]]:
        """What the framework's pages still open hold, asked of the browser itself. A name is told
        as `_named` tells it."""
        seen: dict[str, set[str]] = {}
        for tab in self.tabs:
            if tab.page.is_closed() or not tab.page.url.startswith(FRAMEWORK):
                continue
            for name, held in tab.page.evaluate(SECOND_LOOK).items():
                seen.setdefault(str(name), set()).update(_named(str(each), values) for each in held)
        return {name: sorted(held) for name, held in seen.items()}


# --- the search ----------------------------------------------------------------------------------

Values = dict[str, list[Secret[str]]]


def _flat(text: str) -> str:
    return text.replace("\r", "").replace("\n", "")


@cache
def _forms_of(value: str) -> tuple[str, ...]:
    """The value as something may hold it: whole and without its line breaks, inside a JSON string,
    any long line of it, any long part of a token, and in base64."""
    long = [line for line in value.splitlines() if len(line) >= 20]
    parts = [part for part in value.split(".") if len(part) >= 20] if "\n" not in value else []
    raw = base64.b64encode(value.encode()).decode().rstrip("=")
    coded = [raw, raw.replace("+", "-").replace("/", "_")] if len(value) >= 8 else []
    forms = {_flat(value), json.dumps(value)[1:-1], *long, *parts, *coded}
    return tuple(each for each in forms if each)


@cache
def _readings_of(text: str) -> tuple[str, ...]:
    said = (text, unquote(text), unquote_plus(text), unquote(unquote(text)))
    return tuple({_flat(each) for each in said})


def _held_by(text: str, values: Values) -> list[str]:
    """The names of the values a text holds."""
    return [
        name
        for name, held in values.items()
        if any(
            v.value and any(f in r for f in _forms_of(v.value) for r in _readings_of(text))
            for v in held
        )
    ]


def _named(name: str, values: Values) -> str:
    """A name a page chose, as it may be printed in a public log. A value may be used as a name, and
    not every value is among the known: one is shown only if it reads as a name and holds none."""
    if re.fullmatch(r"[A-Za-z_.-]{1,32}", name) and not _held_by(name, values):
        return name
    return f"<a name of {len(name)} characters>"


def _places(recording: Recording) -> Iterator[tuple[str, Secret[str]]]:
    """Everywhere (b) looks: the channel by its name, and what it held."""
    for asked in recording.requests:
        yield ("address of a request", asked.url)
        if "referer" in asked.headers:
            whom = "the framework" if asked.host == OWN_HOST else "another host"
            yield (f"Referer to {whom}", asked.headers["referer"])
    for tab in recording.tabs:
        yield from (("history entry", entry) for entry in tab.entries)
        yield from (("address of a socket", socket) for socket in tab.sockets)
    for told in recording.told:
        if told.kind == "history call":
            yield ("history call", told.value)


def hits(recording: Recording, values: Values) -> list[str]:
    """(b): which channel held which value, by the two names alone."""
    seen = {(channel, text.value) for channel, text in _places(recording)}
    return sorted(
        {f"{channel}: {name}" for channel, text in seen for name in _held_by(text, values)}
    )


# --- (a), judged ---------------------------------------------------------------------------------


def _cookie_said(text: str) -> tuple[str, str, str]:
    """A cookie as somebody set it: its name, its value and the domain it asks for."""
    first, *rest = text.split(";")
    name, _, value = first.strip().partition("=")
    pairs = (each.partition("=") for each in rest)
    attributes = {key.strip().lower(): held.strip() for key, _, held in pairs}
    return name, value, attributes.get("domain", "").lstrip(".").lower()


def _shared(domain: str) -> bool:
    """A domain attribute that reaches the framework's host."""
    return bool(domain) and (OWN_HOST == domain or OWN_HOST.endswith(f".{domain}"))


def outside_the_list(recording: Recording, values: Values) -> list[str]:
    """(a): every store, worker, worker registration and cookie that the framework's origin, or a
    cookie that reaches it, may not have. Permitted: `gf-theme` in `localStorage` holding `light` or
    `dark`, and the three cookies of api-surface.md §2.2. A game's own are not judged. The name of a
    key or a cookie is told as `_named` tells it, a value never: what it holds is told by the names
    of the values known."""
    red: set[str] = set()

    def carrying(value: str) -> str:
        found = _held_by(value, values)
        return f", holding {', '.join(found)}" if found else ""

    for told in recording.told:
        ours = told.origin == FRAMEWORK
        where = "the framework's origin" if ours else "another origin"
        if told.kind in ("localStorage", "sessionStorage"):
            theme = told.key == "gf-theme"
            light_or_dark = told.value.value in ("light", "dark")
            if ours and not (theme and told.kind == "localStorage" and light_or_dark):
                key = _named(told.key, values)
                said = f"{told.kind} on {where}: key {key!r}{carrying(told.value.value)}"
                red.add(said + (" outside its rule" if theme else ""))
        elif told.kind in ("IndexedDB", "Cache API", "service worker", "worker"):
            if ours:
                red.add(f"{told.kind} on {where}{carrying(told.value.value)}")
        elif told.kind == "script cookie":
            name, value, domain = _cookie_said(told.value.value)
            if ours or _shared(domain) or name in THE_THREE:
                whom = "the event domain" if _shared(domain) else "its own host"
                said = f"cookie {_named(name, values)!r} set by script on {where} for {whom}"
                red.add(said + carrying(value))
    for asked in recording.requests:
        for each in asked.set_cookies:
            name, _, domain = _cookie_said(each.value)
            ours = asked.host == OWN_HOST
            if (ours or _shared(domain)) is (name not in THE_THREE):
                by = "the framework" if ours else "a game's host"
                whom = "the event domain" if _shared(domain) else "its own host"
                red.add(f"cookie {_named(name, values)!r} set by an answer of {by} for {whom}")
    for cookie in (each for watched in recording.contexts for each in watched.jar):
        name, domain = str(cookie["name"]), str(cookie["domain"])
        reaches = domain == OWN_HOST or (domain.startswith(".") and _shared(domain[1:]))
        if reaches is (name not in THE_THREE):
            whom = "the framework's host or the event domain" if reaches else "another host"
            red.add(f"jar: {_named(name, values)!r} for {whom}")
    return sorted(red)


# --- (b), the values and their counts ------------------------------------------------------------


def _strings_in(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for part in cast(dict[str, Any], value).values() for s in _strings_in(part)]
    if isinstance(value, list):
        return [s for part in cast(list[Any], value) for s in _strings_in(part)]
    return []


def _read(recording: Recording, method: str, path: str) -> list[Secret[Any]]:
    """The bodies the framework's pages read of one route's answers with success."""
    return [
        Secret(json.loads(told.value.value))
        for told in recording.told
        if (told.kind, told.origin, told.route) == ("answered", FRAMEWORK, (method, API + path))
    ]


def _on_the_wire(recording: Recording, method: str, path: str) -> list[Asked]:
    return [
        asked
        for asked in recording.requests
        if (asked.host, asked.method, asked.path) == (OWN_HOST, method, API + path)
        and asked.status is not None
        and 200 <= asked.status < 300
    ]


def _cookies_set(requests: list[Asked], name: str) -> list[Secret[str]]:
    said = [_cookie_said(c.value) for a in requests for c in a.set_cookies]
    return [Secret(value) for found, value, _ in said if found == name and value]


def handed_out(recording: Recording) -> tuple[Values, list[str]]:
    """Every value the framework handed the pages, by kind, and where a count of them differs from
    what the browser's network record says there should be. A count that differs means the search
    would look for too little, and finding nothing would say nothing."""
    requests = list(recording.requests)
    tokens = [Secret(str(b.value["csrf_token"])) for b in _read(recording, "GET", "/auth/csrf")]
    codes = [Secret(str(b.value["otp"])) for b in _read(recording, "POST", "/auth/otp")]
    rewards = _read(recording, "GET", "/me/team/rewards")
    items = rewards[-1].value["items"] if rewards else []
    values: Values = {
        "a session": _cookies_set(requests, SESSION),
        "a binding": _cookies_set(requests, BINDING),
        "a pre-session cookie": _cookies_set(requests, PRESESSION),
        "a CSRF token": tokens,
        "an access code": codes,
        "the loot": [Secret(s) for item in items for s in _strings_in(item["value"])],
    }
    differs: list[str] = []
    issued = _on_the_wire(recording, "POST", "/auth/login")
    issued += _on_the_wire(recording, "POST", "/auth/password")
    if len(issued) < 4 or any(not _cookies_set([a], SESSION) for a in issued):
        differs.append("sessions: not one for each login and change")
    kinds = {SESSION: "a session", BINDING: "a binding", PRESESSION: "a pre-session cookie"}
    for name, kind in kinds.items():
        held = [c["value"] for w in recording.contexts for c in w.jar if c["name"] == name]
        if not all(value in values[kind] for value in held):
            differs.append(f"{kind} in the jar was never handed out")
    for watched in recording.contexts:
        asked = [a for tab in watched.tabs for a in tab.requests]
        if not asked:
            differs.append("a context with no request recorded")
        logs_in = any(a.path == f"{API}/auth/login" for a in asked)
        if logs_in and not _cookies_set(asked, PRESESSION):
            differs.append("a context logged in without a pre-session cookie seen")
    if not len(tokens) == len(_on_the_wire(recording, "GET", "/auth/csrf")) >= 4:
        differs.append("CSRF tokens: read and on the wire differ, or too few")
    if not len(codes) == len(_on_the_wire(recording, "POST", "/auth/otp")) == 2:
        differs.append("access codes: not the two issued")
    return values, differs
