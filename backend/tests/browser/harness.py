"""H8, the browser harness (M4-Task-Plan.md Task 11; M4-Plan-Findings.md Q11, Q23, PLAN-033 and
"Task 11, ruled at its section review").

A real Chromium — chrome-headless-shell from the pinned browser image, the build the Playwright
client of the backend's dev group expects — stands on the players' network and nowhere else, and
reaches the framework and the games by name through the edge, as a player's browser does. The
client runs here, in pytest, and attaches over the DevTools protocol. The browser's DevTools port
listens on the container's own loopback and is never published: on the players' network every
container could drive the browser and read its cookie jar. Pytest reaches the port through a relay
instead, a listener on the host's loopback whose every connection is a `docker exec -i` into the
browser container, piped to the port there.

The stack a browser test plays on is H4's production stack with the suites' own fixture images,
prepared over the routes by H7's operator: the fixture game `streaming-web`, its manifest and the
event it runs in generated here, its image preloaded through the agent, then install, import,
enrol, team, preflight and start. Each person starts their challenge through the public route.
The database is not touched. The teardown is the finish route: it waits for the finish job and
checks that nothing the agent manages for the run is left, and clears with H7's clearing
otherwise.

What a walk holds — passwords, codes, cookies, flags, keys — goes from hand to hand as H7's
`Secret`, and is opened only where it goes into the browser. A browser action that fails is told in
words of its own, without what it was handed and without Playwright's own trace, whose frames show
the values they were given (PLAN-033). A secret is made before the assertion that compares it:
pytest shows what the calls inside a failed assertion were given, `Secret(...)` among them."""

import ipaddress
import json
import os
import re
import secrets
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

import playwright
import yaml
from playwright.sync_api import BrowserContext, Frame, Locator, Page, Response
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from ..integration.h7.clearing import Images, clear, last_words, sweep
from ..integration.h7.event import (
    DISPLAY_NAMES,
    FINISH_SECONDS,
    PROVISIONED_SECONDS,
    ROUTED_SECONDS,
    Staff,
)
from ..integration.h7.look import Object, objects
from ..integration.h7.person import Answer, Machine, until
from ..integration.h7.person import Person as Seated
from ..integration.h7.released import PULLING_SECONDS, pull
from ..integration.h7.seat import players_machine
from ..integration.h7.secret import Secret, opened
from ..integration.harness import (
    BROWSER_IMAGE,
    CALLBACK_WEB,
    FIXTURES,
    LIFECYCLE_WEB,
    MANAGEMENT_PORT,
    REPO,
    STREAMING_WEB,
    STREAMING_WEB_PORT,
    Player,
    Stack,
    docker,
    player_network,
    production_stack,
)
from ..stack.compose_cli import REQUIRED

FRAMEWORK = REQUIRED["GF_FRONTEND_ORIGIN"]
PLAYERS = ipaddress.ip_network(REQUIRED["GF_PLAYER_NETWORK_CIDR"])

# --- the browser -------------------------------------------------------------------------------

DEVTOOLS_PORT = 9222
DEVTOOLS_SECONDS = 30
HEADLESS_SHELL = (
    "/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell"
)
# The full browser of the same image, the one people run. It keeps a page that was left and brings
# it back whole, which the headless shell does not: for what only such a page shows.
FULL_CHROMIUM = "/ms-playwright/chromium-*/chrome-linux*/chrome"
# Q11: the proxy's own certificate is accepted here and nowhere else, as M3's browser cases do.
# The operator's certificate, and the control that an untrusted one stops the browser, are M6's.
ACCEPT_THE_PROXYS_OWN_CERTIFICATE = "--ignore-certificate-errors"


def launch_flags(edge: str) -> list[str]:
    """M3's flags (integration/harness.py, BROWSER_PRELUDE): every name resolves to the edge at
    `edge`, and the DevTools port listens on the container's own loopback."""
    return [
        "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
        f"--remote-debugging-port={DEVTOOLS_PORT}", "--remote-debugging-address=127.0.0.1",
        "--user-data-dir=/tmp/profile", ACCEPT_THE_PROXYS_OWN_CERTIFICATE,
        f"--host-resolver-rules=MAP * {edge}", "about:blank",
    ]  # fmt: skip


# Run in the browser container as `python3 -c RELAY <port>`: what comes in on stdin goes to the
# port on the container's loopback, and what comes back goes out on stdout.
RELAY = r"""
import socket, sys, threading
port = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
def up():
    while data := sys.stdin.buffer.read1(65536):
        port.sendall(data)
    port.shutdown(socket.SHUT_WR)
threading.Thread(target=up, daemon=True).start()
while data := port.recv(65536):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
"""
CHUNK = 65536


def _copy_back(source: IO[bytes], connection: socket.socket) -> None:
    with suppress(OSError):
        while chunk := os.read(source.fileno(), CHUNK):
            connection.sendall(chunk)
        connection.shutdown(socket.SHUT_WR)


def _pipe_into(container: str) -> type[socketserver.BaseRequestHandler]:
    class Pipe(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            connection: socket.socket = self.request
            piped = subprocess.Popen(
                ["docker", "exec", "-i", container, "python3", "-c", RELAY, str(DEVTOOLS_PORT)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )  # fmt: skip
            assert piped.stdin is not None and piped.stdout is not None
            back = threading.Thread(target=_copy_back, args=(piped.stdout, connection))
            back.start()
            try:
                while chunk := connection.recv(CHUNK):
                    piped.stdin.write(chunk)
                    piped.stdin.flush()
            except OSError:
                pass  # either end went away: what follows ends the other
            finally:
                with suppress(OSError):
                    piped.stdin.close()
                back.join(timeout=10)
                piped.kill()
                piped.wait()

    return Pipe


class Relay:
    """A listener on the host's loopback for the DevTools port of one browser container."""

    def __init__(self, container: str) -> None:
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _pipe_into(container))
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self._server.socket.getsockname()[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@dataclass(frozen=True)
class Chromium:
    """A browser container: its name, its network, its own address there (empty where it has none
    of its own), and where the client attaches."""

    container: str
    network: str
    address: str
    endpoint: str


def devtools(endpoint: str) -> dict[str, Any]:
    """What the browser says of itself."""
    with urllib.request.urlopen(f"{endpoint}/json/version", timeout=5) as answer:
        return json.loads(answer.read())


# What H8 makes on the daemon carries this label, with a value of its own for each thing: it
# removes by the label, so a name that was somebody else's first is never taken for its own.
OWNER = "gf.h8.owner"


def remove(kind: str, owner: str, *how: str) -> None:
    """What H8 made of a kind under `owner`, removed by its id, and the daemon's own list asked
    afterwards: one still listed fails, and so does a list the daemon could not give."""
    listing = [kind, "ls", "--quiet", "--filter", f"label={OWNER}={owner}"]
    if kind == "container":
        listing.append("--all")
    for found in docker(*listing).stdout.split():
        docker(kind, "rm", *how, found, check=False)
    left = docker(*listing).stdout.split()
    assert not left, f"the {kind} {left} of {owner} is still there"


@contextmanager
def chromium(
    container: str, network: str, edge: str, *, executable: str | None = None
) -> Generator[Chromium]:
    """A browser of the pinned image on `network` alone, every name resolving to `edge`; removed
    afterwards, a `docker run` that failed after creating it included. The headless shell, unless
    another `executable` of the image is named."""
    owner = secrets.token_hex(8)
    relay: Relay | None = None
    try:
        docker(
            "run", "--detach", "--name", container, "--label", f"{OWNER}={owner}",
            "--network", network, "--shm-size", "256m", "--entrypoint", "sh", BROWSER_IMAGE,
            "-c", f'exec {executable or HEADLESS_SHELL} "$@"', "chrome", *launch_flags(edge),
        )  # fmt: skip
        relay = Relay(container)
        endpoint = relay.endpoint
        until(
            "the browser's DevTools",
            lambda: devtools(endpoint),
            DEVTOOLS_SECONDS,
            not_yet=(OSError, ValueError),
        )
        inspected = json.loads(docker("inspect", container).stdout)[0]
        attached = inspected["NetworkSettings"]["Networks"].get(network) or {}
        yield Chromium(container, network, attached.get("IPAddress", ""), endpoint)
    finally:
        if relay is not None:
            relay.close()
        remove("container", owner, "--force")


def gateway_of(network: str) -> str:
    """The host's own address on a network: its bridge's gateway."""
    inspected = json.loads(docker("network", "inspect", network).stdout)[0]
    [config] = inspected["IPAM"]["Config"]
    return config["Gateway"]


@contextmanager
def outside_network(stack: Stack) -> Generator[tuple[str, str]]:
    """A network of no player, with the proxy on it: its name and the proxy's address there. The
    proxy keeps it when a start replaces it, at an address it is given anew (driver_docker.py,
    `_ENDPOINT_SETTINGS`): it is read once attached, and attached after the run has started."""
    network = f"{stack.project}-outside"
    proxy = stack.container("traefik")
    owner = secrets.token_hex(8)
    try:
        label = f"{OWNER}={owner}"
        docker("network", "create", "--label", label, "--subnet", "203.0.113.0/24", network)
        docker("network", "connect", network, proxy)
        attached = stack.inspect(proxy)["NetworkSettings"]["Networks"][network]
        yield network, attached["IPAddress"]
    finally:
        ours = docker("network", "ls", "--quiet", "--filter", f"label={OWNER}={owner}")
        for found in ours.stdout.split():
            docker("network", "disconnect", "--force", found, proxy, check=False)
        remove("network", owner)


# --- the browser's build ------------------------------------------------------------------------


@dataclass(frozen=True)
class Build:
    revision: str
    version: str


def expected_build() -> Build:
    """The chrome-headless-shell build the installed client was released with."""
    listed = Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
    browsers = json.loads(listed.read_text())["browsers"]
    [shell] = [each for each in browsers if each["name"] == "chromium-headless-shell"]
    return Build(shell["revision"], shell["browserVersion"])


def build_of(browser: Chromium) -> Build:
    """The build the browser container holds, by its directory, and runs, by its own word."""
    held = docker("exec", browser.container, "sh", "-c", f"ls -d {HEADLESS_SHELL}").stdout.split()
    [path] = held
    found = re.search(r"/chromium_headless_shell-(\d+)/", path)
    assert found, path
    product, _, version = devtools(browser.endpoint)["Browser"].partition("/")
    assert product == "HeadlessChrome", product
    return Build(found[1], version)


# --- acting in the browser, with what a walk holds (PLAN-033) ------------------------------------

ACTION_MS = 10_000
NAVIGATION_MS = 30_000


class BrowserActionFailed(AssertionError):
    """A browser action that did not happen, told without what it was handed."""


def act[T](what: str, action: Callable[[], T]) -> T:
    """`action`, which opens what it holds itself. A failure is told as the action this harness
    names and the kind of Playwright's error, raised from nowhere, and as nothing else, whatever
    the action held: Playwright's trace shows what its frames were handed, its call log repeats
    what an action was given, and its account of a failure may quote the page — a preview of the
    elements a locator found, a page's own error. Safe by default before helpful."""
    try:
        return action()
    except PlaywrightError as error:
        raise BrowserActionFailed(f"{what}: {type(error).__name__}") from None


def type_into(field: Locator, value: Secret[str]) -> None:
    act(f"typing into {field}", lambda: field.fill(value.value, timeout=ACTION_MS))


def value_of(field: Locator) -> Secret[str]:
    return Secret(act(f"reading {field}", lambda: field.input_value(timeout=ACTION_MS)))


# A request a page makes of its own origin, as the framework's frontend makes it. `evaluate` waits
# as long as the page does, so the deadline is the page's: an abort signal for the request and its
# body, and a timer against a `fetch` of the page's own that never settles. A page that replaced
# the timer as well is past what this guards.
FETCH = """async ([method, url, headers, body, milliseconds]) => {
  const signal = AbortSignal.timeout(milliseconds);
  const asked = (async () => {
    const answer = await fetch(url, {method, headers, body, credentials: "same-origin", signal});
    return {status: answer.status, body: await answer.text()};
  })();
  const late = new Promise((_, reject) =>
    setTimeout(() => reject(new Error("no answer in time")), milliseconds));
  return Promise.race([asked, late]);
}"""
FETCH_SECONDS = 30
TITLE_SECONDS = 10


def titled(page: Page, title: str, seconds: float = TITLE_SECONDS) -> bool:
    """Whether the page's title is `title` within the time: a script may set it after the load, as
    React's effect does the scaffold's."""
    try:
        page.wait_for_function("t => document.title === t", arg=title, timeout=seconds * 1000)
    except PlaywrightTimeoutError:
        return False
    return True


def fetch(
    page: Page,
    method: str,
    url: str,
    *,
    json: object = None,
    headers: dict[str, str] | None = None,
    seconds: float = FETCH_SECONDS,
) -> Answer:
    """What the page asks of the origin it is on, given `seconds` to the end of the answer's
    body."""
    sent = dict(headers or {})
    body: Secret[str] | None = None
    if json is not None:
        sent["Content-Type"] = "application/json"
        body = Secret(_json_of(json))

    def ask() -> Any:
        return page.evaluate(
            FETCH, [method, url, sent, None if body is None else body.value, int(seconds * 1000)]
        )

    answered = act(f"{method} {url}", ask)
    return Answer(answered["status"], [], answered["body"].encode())


def _json_of(document: object) -> str:
    return json.dumps(document, default=opened)


def api(page: Page, method: str, path: str, *, json: object = None) -> Any:
    """A route of the framework that is expected to succeed, asked from its own origin with the
    pre-session token a change needs (api-surface.md §2.2). A failure says the status alone: an
    answer's word for an error may echo what was sent."""
    base = f"{FRAMEWORK}/api/v1"
    headers: dict[str, str] = {}
    if method != "GET":
        token = fetch(page, "GET", f"{base}/auth/csrf")
        assert token.status == 200, f"GET /auth/csrf: {token.status}"
        headers["X-CSRF-Token"] = token.json()["csrf_token"]
    answer = fetch(page, method, base + path, json=json, headers=headers)
    assert 200 <= answer.status < 300, f"{method} {path}: {answer.status}"
    return answer.json()


# --- a person -----------------------------------------------------------------------------------


@dataclass
class Account:
    """One named account of the run: its id, and what it logs in with now."""

    name: str
    user_id: str
    password: Secret[str]
    changed: bool = False


@dataclass(frozen=True, order=True)
class Cookie:
    """A cookie of a browser's jar as its attributes say, without its value."""

    name: str
    domain: str
    path: str
    http_only: bool
    secure: bool
    same_site: str


class Person:
    """A page in a browser context of its own, for one named account."""

    def __init__(self, context: BrowserContext, account: Account) -> None:
        self.account = account
        self.context = context
        self.page = context.new_page()
        # Set by a way that paused the page's clock (screens.py, `provisioning`): whatever needs
        # the page's timers afterwards starts it again.
        self.clock_stopped = False
        self._console: list[str] = []
        self.page.on("console", lambda message: self._console.append(message.text))

    def open(self, url: str) -> Response:
        response = act(f"opening {url}", lambda: self.page.goto(url, timeout=NAVIGATION_MS))
        assert response is not None, f"{url} gave no response"
        return response

    def log_in(self) -> None:
        """On the framework's origin. The first time with the password the import gave, which is
        then changed (h7/event.py, `Player.join`)."""
        self.open(f"{FRAMEWORK}/")
        account = self.account
        credentials = {"username": account.name, "password": account.password}
        api(self.page, "POST", "/auth/login", json=credentials)
        if not account.changed:
            own = Secret(f"a password of {account.name}")
            change = {"old_password": account.password, "new_password": own}
            api(self.page, "POST", "/auth/password", json=change)
            account.password, account.changed = own, True

    def session(self) -> dict[str, Any]:
        return api(self.page, "GET", "/auth/session")

    def jar(self) -> list[Cookie]:
        return sorted(
            Cookie(
                str(each.get("name")),
                str(each.get("domain")),
                str(each.get("path")),
                bool(each.get("httpOnly")),
                bool(each.get("secure")),
                str(each.get("sameSite")),
            )
            for each in self.context.cookies()
        )

    def cookie(self, name: str) -> Secret[str]:
        held = self.context.cookies()
        [value] = [str(each.get("value")) for each in held if each.get("name") == name]
        return Secret(value)

    def start_the_game(self, game: str) -> None:
        """The run's one challenge started through the public route, active, and routed."""
        [challenge] = api(self.page, "GET", "/challenges")["items"]
        if challenge["state"] != "active":
            api(self.page, "POST", f"/challenges/{challenge['id']}/start")

        def active() -> bool:
            [now] = api(self.page, "GET", "/challenges")["items"]
            assert now["state"] != "provision_failed", now["state"]
            return now["state"] == "active"

        until(f"{self.account.name}'s challenge to be active", active, PROVISIONED_SECONDS)
        # The proxy asks the framework for its routes every five seconds. A page that sets no
        # cookie of its own.
        routed = f"{game}/plant?later=1"
        until(f"{routed} to be routed", lambda: self.open(routed).status == 200, ROUTED_SECONDS)

    def forwarded_for(self, game: str) -> list[str]:
        """The X-Forwarded-For fields the game received, as its `/headers` echoes them."""
        response = self.open(f"{game}/headers")
        assert response.status == 200, f"{game}/headers: {response.status}"
        headers = act(f"reading {game}/headers", response.json)["headers"]
        return [value for name, value in headers if name.lower() == "x-forwarded-for"]

    def framed(self, url: str) -> Frame:
        """A frame of `url` put into the page it is on, once loaded: what it shows, or the
        browser's own error page."""
        name = f"frame-{secrets.token_hex(4)}"
        script = """([name, url]) => new Promise(resolve => {
          const frame = document.createElement("iframe");
          frame.name = name; frame.src = url;
          frame.onload = () => resolve(true);
          setTimeout(() => resolve(false), 10000);
          document.body.appendChild(frame);
        })"""
        loaded = act(f"framing {url}", lambda: self.page.evaluate(script, [name, url]))
        assert loaded is True, f"the frame of {url} did not load"
        frame = self.page.frame(name=name)
        assert frame is not None, f"no frame of {url}"
        return frame

    def refused_to_frame(self, url: str) -> bool:
        """Whether the browser said it would not put `url` in a frame for its `frame-ancestors`.
        A refused frame shows the browser's error page, and so does one that was never reached:
        only the browser's word tells the policy's refusal from a failed connection."""
        said = re.compile(
            f"^Framing '{re.escape(url)}' violates the following Content Security Policy "
            "directive: \"frame-ancestors 'none'\""
        )
        return any(said.match(line) for line in self._console)

    def leave(self) -> None:
        with suppress(PlaywrightError):
            self.context.close()


# --- the stack a browser test plays on (T11-R2) ---------------------------------------------------

GAME = STREAMING_WEB
CALLBACK_GAME = CALLBACK_WEB
LIFECYCLE_GAME = LIFECYCLE_WEB
# A minigame serves at most one challenge of an event (sdk-contract-v1.md §3.2), so an event with
# more callback challenges than one installs the callback image again under further ids.
CALLBACK_GAME_TWO = f"{CALLBACK_WEB}-two"
CALLBACK_GAME_THREE = f"{CALLBACK_WEB}-three"
CALLBACK_GAMES = (CALLBACK_GAME, CALLBACK_GAME_TWO, CALLBACK_GAME_THREE)
# The lifecycle image again, as a flag game that also earns its team a key pair (M4 Task 17).
LOOT_GAME = f"{LIFECYCLE_WEB}-loot"
# H10's game (M4 Task 19): the callback image once more, under the manifest in fixtures/minigames/.
HOSTILE_GAME = "hostile-text"
# The image of each game installed under an id other than its image's name.
IMAGE_OF = {
    **dict.fromkeys((*CALLBACK_GAMES, HOSTILE_GAME), CALLBACK_GAME),
    LOOT_GAME: LIFECYCLE_GAME,
}
GAME_VERSION = "1.0.0"
DOOR = "stream"
# The import's first password is the user name (h7/event.py, `Player.join`). Each name is the
# captain of a team of its own, and logs in without a code.
NAMES = ("anna", "ben", "cora", "dora", "emil")
# Accounts that have never changed their password, for the screens a forced change consumes one
# of: the account is restricted until it changes, and changes once (M4 Task 15). Each use takes a
# name of its own (`screens.account_for`), so no test depends on another's account.
FIRST_CHANGE = (
    "fritz", "greta", "henrik", "ines", "jana", "karl", "lena", "maja",
    "nico", "olga", "pia", "quirin",
)  # fmt: skip
ROSTER = (*NAMES, *FIRST_CHANGE)
FIRST_PASSWORD = "handed-over-by-the-admin"
OWN_PASSWORD = "chosen-by-supervisor"
RESOURCES = {"cpu": "0.5", "memory": "128M", "pids": 64}


def _produces(game: str) -> list[dict[str, str]]:
    """What a fixture game's manifest and the challenge that runs it both declare it produces."""
    if game in CALLBACK_GAMES:
        return []
    flag = [{"name": "flag", "type": "token"}]
    return flag + [{"name": "player_key", "type": "ssh_keypair"}] if game == LOOT_GAME else flag


def game_manifest(reference: str) -> dict[str, Any]:
    """`streaming-web` as a drop-in: the digest-pinned image, a player page on its port, and a
    flag the event wires (services/flag.py: the expected value is the team's produced token)."""
    return {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": GAME,
        "version": GAME_VERSION,
        "name": {"en": "Streaming web"},
        "description": {"en": "The suites' web fixture: it echoes what reached it."},
        "image": reference,
        "solve_mode": "flag",
        "http": {"port": STREAMING_WEB_PORT, "player_facing": True},
        "tcp_ports": [],
        "rewards": {"consumes": [], "produces": [{"name": "flag", "type": "token"}]},
        "resources": RESOURCES,
    }


def event_document() -> str:
    event = {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": "browser-harness",
        "version": "0.1.0",
        "name": {"en": "Browser harness"},
        "story": {"en": "One door, and a page behind it that says what reached it."},
        "scoring": "challenge",
        "unlock_mode": "manual",
        "participation_mode": "teams",
        "theme": "default",
        "challenges": [
            {
                "id": "stream",
                "order": 1,
                "title": {"en": "Stream"},
                "text": {"en": "Open the door."},
                "minigame": {"id": GAME, "version": ">=1.0,<2.0", "host_label": DOOR},
                "points": 100,
                "depends_on": [],
                "rewards": {"produces": [{"name": "flag", "type": "token"}], "consumes": []},
            }
        ],
    }
    return yaml.safe_dump(event, sort_keys=False)


# --- the run a module plays on (M4 Task 16, PLAN-T16-004, 014, 015) ---------------------------


@dataclass(frozen=True)
class Event:
    """An event a module names: its identity, the fixture games it needs, and its document."""

    key: str
    games: tuple[str, ...]
    document: Callable[[], str]


@dataclass(frozen=True)
class Setup:
    """What a module needs of the run: its event, the phase it is left in (`created` is left for the
    test to start), and the roster, each team a tuple of names, the first its captain. A name is
    shown by the one H7 has for it, or by the one `shown` gives, and a team is named for its
    captain, or by its place in `team_names`."""

    event: Event
    phase: Literal["created", "running"] = "running"
    roster: tuple[tuple[str, ...], ...] = tuple((name,) for name in NAMES)
    shown: tuple[tuple[str, str], ...] = ()
    team_names: tuple[str, ...] = ()


def _challenge(
    key: str,
    order: int,
    game: str,
    label: str | None,
    *,
    depends: tuple[str, ...] = (),
    title: dict[str, str] | None = None,
    text: dict[str, str] | None = None,
) -> dict[str, Any]:
    """`label` is None for a game with no web surface, which may set none (§3.4, check 14)."""
    minigame = {"id": game, "version": ">=1.0,<2.0"}
    if label is not None:
        minigame["host_label"] = label
    return {
        "id": key,
        "order": order,
        "title": title or {"en": f"Title of {key}"},
        "text": text or {"en": f"Text of {key}"},
        "minigame": minigame,
        "points": 100,
        "depends_on": list(depends),
        "rewards": {"produces": _produces(game), "consumes": []},
    }


def _document(
    key: str,
    challenges: list[dict[str, Any]],
    *,
    unlock: str = "manual",
    name: dict[str, str] | None = None,
    story: dict[str, str] | None = None,
) -> str:
    event = {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": key,
        "version": "0.1.0",
        "name": name or {"en": f"Event {key}"},
        "story": story or {"en": f"The story of {key}."},
        "scoring": "challenge",
        "unlock_mode": unlock,
        "participation_mode": "teams",
        "theme": "default",
        "challenges": challenges,
    }
    return yaml.safe_dump(event, sort_keys=False, allow_unicode=True)


BASE = Event("base", (GAME,), event_document)
# A row in every state across its teams: a callback game's two challenges (the second behind the
# first), and the lifecycle game's, which a switch can make fail.
STATES = Event(
    "states",
    (CALLBACK_GAME, CALLBACK_GAME_TWO, LIFECYCLE_GAME),
    lambda: _document(
        "states",
        [
            _challenge(
                "cb-one",
                1,
                CALLBACK_GAME,
                "cbone",
                title={"en": "The stable door"},
                text={"en": "Open the stable door."},
            ),
            _challenge(
                "cb-two",
                2,
                CALLBACK_GAME_TWO,
                "cbtwo",
                depends=("cb-one",),
                title={"en": "The cellar"},
                text={"en": "Find the cellar."},
            ),
            _challenge(
                "life",
                3,
                LIFECYCLE_GAME,
                None,
                title={"en": "The dairy"},
                text={"en": "Enter the dairy."},
            ),
        ],
    ),
)
# Guided: two challenges are eligible and one is offered, the lowest order; the third waits on the
# first.
GUIDED = Event(
    "guided",
    CALLBACK_GAMES,
    lambda: _document(
        "guided",
        [
            _challenge("g-one", 1, CALLBACK_GAME, "gone", title={"en": "First"}),
            _challenge("g-two", 2, CALLBACK_GAME_TWO, "gtwo", title={"en": "Second"}),
            _challenge(
                "g-three",
                3,
                CALLBACK_GAME_THREE,
                "gthree",
                depends=("g-one",),
                title={"en": "Third"},
            ),
        ],
        unlock="guided",
    ),
)
# The review's language case (PLAN-012): the event's name in English alone, a story in two languages
# with the way in in the German one alone, the challenge's text in German alone.
LANGUAGE = Event(
    "language",
    (CALLBACK_GAME,),
    lambda: _document(
        "language",
        [
            _challenge(
                "l-one",
                1,
                CALLBACK_GAME,
                "lone",
                title={"en": "The door", "de": "Die Tür"},
                text={"de": "Der Text steht nur auf Deutsch."},
            )
        ],
        name={"en": "Language event"},
        story={
            "en": "An English story without the way in.",
            "de": "Eine deutsche Geschichte. Der Weg hinein: die Tür links.",
        },
    ),
)
BASE_SETUP = Setup(BASE, roster=tuple((name,) for name in ROSTER))
# H10's event (M4 Task 19), read from fixtures/events/: every language-map field carries the
# payloads, and its third challenge stays unsolved.
HOSTILE = Event(
    "hostile-text",
    (HOSTILE_GAME, CALLBACK_GAME_TWO, CALLBACK_GAME_THREE),
    lambda: (REPO / "fixtures" / "events" / "hostile-text" / "event.yaml").read_text(),
)
# A flag game whose solve earns loot, and a second row no test solves, so that the run stays open:
# a callback game's, since a reward's name is produced once in an event.
LOOT = Event(
    "loot",
    (LOOT_GAME, CALLBACK_GAME),
    lambda: _document(
        "loot",
        [
            _challenge("safe", 1, LOOT_GAME, None, title={"en": "The safe"}),
            _challenge("loft", 2, CALLBACK_GAME, "loft", title={"en": "The loft"}),
        ],
    ),
)


class Switcher:
    """The run the browser tests play on, and the one way to change it: a module names the setup it
    needs; when the current run is another, it is finished, through the route, and a new one is
    prepared and started through H7. Accounts live as long as the stack, reused by name, so a login
    and an activation of one module stand for the next (PLAN-T16-014)."""

    def __init__(self, stack: Stack, staff: Staff, accounts: dict[str, Account], run: str) -> None:
        self.stack, self.staff, self.accounts = stack, staff, accounts
        # None once the run is finished, so until the next one is prepared there is none.
        self.run: str | None = run
        self.setup = BASE_SETUP
        self.installed = {GAME}

    def to(self, setup: Setup) -> str:
        if setup != self.setup or self.run is None:
            self.retire()
            self.setup = setup
            self.run = self._prepare(setup)
        return self.run

    def start(self) -> None:
        """The run left in `created`, started: what a test does to it, and what comes before its
        finish."""
        assert self.run is not None and self.setup.phase == "created", self.setup
        self.staff.start(self.run)
        self.setup = Setup(self.setup.event, "running", self.setup.roster)

    def close(self) -> tuple[bool, list[Object]]:
        """The current run finished, as the last act of the stack. Where there is none, a switch
        failed: what it left on the daemon is listed."""
        if self.run is None:
            return True, objects()
        if self.setup.phase == "created":
            self.start()
        run, self.run = self.run, None
        return finish(self.staff, run)

    def retire(self) -> None:
        through, still = self.close()
        assert through and still == [], f"the run was not finished: {still}"

    def _install(self, game: str) -> None:
        if game in self.installed:
            return
        reference = self.stack.images[IMAGE_OF.get(game, game)]
        pulled = pull(self.stack, reference, time.monotonic() + PULLING_SECONDS)
        assert pulled["digest"] == reference.rsplit("@", 1)[1], pulled
        with tempfile.TemporaryDirectory() as manifests:
            drop_in(Path(manifests), reference, game)
            installed = self.staff.install(Path(manifests))
        assert installed["errors"] == [], installed
        assert f"minigame/{game}/{GAME_VERSION}" in installed["installed"], installed
        self.installed.add(game)

    def _prepare(self, setup: Setup) -> str:
        for game in setup.event.games:
            self._install(game)
        run = self.staff.prepare(setup.event.document())
        names = sorted({name for team in setup.roster for name in team})
        people = self.staff.enrol(run, *names, shown={**DISPLAY_NAMES, **dict(setup.shown)})
        for name in names:
            known = self.accounts.setdefault(
                name, Account(name, people[name]["user_id"], Secret(name))
            )
            assert known.user_id == people[name]["user_id"], (
                f"{name} is another account than before"
            )
        called = setup.team_names or tuple(f"Team {team[0]}" for team in setup.roster)
        for team, named in zip(setup.roster, called, strict=True):
            self.staff.team(run, named, *[people[name]["user_id"] for name in team])
        if setup.phase == "running":
            self.staff.start(run)
        return run

    def game_container(self, game: str) -> str:
        """The one container the agent made for `game` in the current run."""
        found = [
            each.id
            for each in objects()
            if (each.kind, each.run, each.game, each.part) == ("container", self.run, game, "main")
        ]
        assert len(found) == 1, found
        return found[0]

    def in_game(self, game: str, path: str) -> dict[str, Any]:
        """One authenticated POST to a fixture game's own test hook, made from inside its container,
        where its management credential is; the status and the body."""
        call = (
            "import json, sys, urllib.request, urllib.error\n"
            "token = open('/run/gameframework/management-token').read().strip()\n"
            "url = 'http://127.0.0.1:8080' + sys.argv[1]\n"
            "request = urllib.request.Request(url, method='POST', data=b'',\n"
            "    headers={'Authorization': 'Bearer ' + token})\n"
            "try:\n"
            "    response = urllib.request.urlopen(request, timeout=60)\n"
            "    status, body = response.status, response.read()\n"
            "except urllib.error.HTTPError as error:\n"
            "    status, body = error.code, error.read()\n"
            "print(json.dumps({'status': status, 'body': json.loads(body or b'null')}))\n"
        )
        out = docker("exec", self.game_container(game), "python", "-c", call, path).stdout
        answer: dict[str, Any] = json.loads(out)
        return answer


@dataclass
class BrowserStack:
    """The started run a browser test plays on, and the browser on the players' network."""

    stack: Stack
    players: Player
    staff: Staff
    accounts: dict[str, Account]
    chromium: Chromium
    game: str  # the game's origin
    switcher: Switcher
    machine: Machine  # where people sit, with its own `ssh` tools


def first_administrator(stack: Stack) -> tuple[str, Secret[str]]:
    """The host command an operator reads the first administrator's password with."""
    said = docker(
        "exec", stack.container("backend"), "python", "-m", "gameframework.cli",
        "initial-admin-credentials",
    ).stdout.split()  # fmt: skip
    username, password = said
    return username, Secret(password)


def operator(stack: Stack, admin: Seated, supervisor: Seated, runs: set[str]) -> Staff:
    """The administrator from the host command, and a gameadmin the administrator makes, each
    logged in at the edge with a session of their own (test_playthrough.py)."""
    until("the edge to know the framework", lambda: admin.serves("/health"), ROUTED_SECONDS)
    username, password = first_administrator(stack)
    admin.api("POST", "/auth/login", json={"username": username, "password": password})
    first = Secret(FIRST_PASSWORD)
    made = {"username": "supervisor", "initial_password": first, "role": "gameadmin"}
    admin.api("POST", "/users", json=made)
    supervisor.api("POST", "/auth/login", json={"username": "supervisor", "password": first})
    change = {"old_password": first, "new_password": Secret(OWN_PASSWORD)}
    supervisor.api("POST", "/auth/password", json=change)
    return Staff(stack, admin, supervisor, runs)


def fixture_manifest(name: str, reference: str) -> dict[str, Any]:
    """A fixture game's manifest as a drop-in: `streaming-web` is the base event's, the callback and
    the lifecycle games are those of the player page's runs (M4 Task 16), and H10's is the one in
    fixtures/minigames/, under the name it carries there (M4 Task 19)."""
    if name == GAME:
        return game_manifest(reference)
    if name == HOSTILE_GAME:
        authored = yaml.safe_load((FIXTURES / HOSTILE_GAME / "minigame.yaml").read_text())
        return {**authored, "image": reference}
    return {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": name,
        "version": GAME_VERSION,
        "name": {"en": name},
        "description": {"en": f"The suites' {name} fixture."},
        "image": reference,
        "solve_mode": "callback" if name in CALLBACK_GAMES else "flag",
        "http": {"port": MANAGEMENT_PORT, "player_facing": name in CALLBACK_GAMES},
        "tcp_ports": [],
        "rewards": {"consumes": [], "produces": _produces(name)},
        "resources": RESOURCES,
    }


def drop_in(manifests: Path, reference: str, name: str = GAME) -> None:
    """The game's manifest in `manifests`, as an operator lays it out. A temporary directory is its
    owner's alone, and `compose cp` of its contents gives the backend's drop-in directory its mode:
    the backend's user reads it as a repository's, whatever the umask made of each part."""
    game = manifests / name
    game.mkdir()
    manifest = game / "minigame.yaml"
    manifest.write_text(yaml.safe_dump(fixture_manifest(name, reference)))
    for directory in (manifests, game):
        os.chmod(directory, 0o755)
    os.chmod(manifest, 0o644)


def prepare(stack: Stack, staff: Staff) -> tuple[str, dict[str, Account]]:
    """The game preloaded and installed, the event imported, its people enrolled, each a team, and
    the run started: the run's id and the accounts."""
    reference = stack.images[STREAMING_WEB]
    pulled = pull(stack, reference, time.monotonic() + PULLING_SECONDS)
    assert pulled["digest"] == reference.rsplit("@", 1)[1], pulled
    with tempfile.TemporaryDirectory() as manifests:
        drop_in(Path(manifests), reference)
        installed = staff.install(Path(manifests))
    assert installed == {"installed": [f"minigame/{GAME}/{GAME_VERSION}"], "errors": []}, installed
    run = staff.prepare(event_document())
    people = staff.enrol(run, *ROSTER)
    accounts: dict[str, Account] = {}
    for name in ROSTER:
        user_id = people[name]["user_id"]
        staff.team(run, f"Team {name}", user_id)
        accounts[name] = Account(name, user_id, Secret(name))
    staff.start(run)
    return run, accounts


def finish(staff: Staff, run: str) -> tuple[bool, list[Object]]:
    """The run finished through the route: whether the finish job went through, and what the agent
    still manages for the run. The route answers before the worker has removed anything."""
    staff.admin.api("POST", f"/runs/{run}/transition", json={"action": "finish"})
    through = staff.finished("finish", run, FINISH_SECONDS)
    return through, [found for found in objects() if found.run == run]


@contextmanager
def browser_stack(tell: Callable[[str], None]) -> Generator[BrowserStack]:
    """The stack, its run started, and a browser on the players' network. A run the finish did not
    clear, or that never came to it, is cleared with H7's clearing, and what that took is told; a
    finish that did not clear fails."""
    left = objects()
    assert left == [], f"the daemon still has another run's instances: {left}"
    runs: set[str] = set()
    project: str | None = None
    cleared = False
    unfinished = ""
    try:
        with production_stack() as stack:
            project = stack.project
            try:
                assert stack.up.returncode == 0, stack.up.stderr[-4000:]
                with player_network(stack) as players, players_machine(stack, players) as machine:
                    admin, supervisor = Seated(machine, "admin"), Seated(machine, "supervisor")
                    try:
                        staff = operator(stack, admin, supervisor, runs)
                        run, accounts = prepare(stack, staff)
                        game = f"https://{DOOR}.{REQUIRED['GF_EVENT_DOMAIN']}"
                        name = f"{stack.project}-browser"
                        switcher = Switcher(stack, staff, accounts, run)
                        with chromium(name, players.network, players.proxy_address) as browser:
                            yield BrowserStack(
                                stack, players, staff, accounts, browser, game, switcher, machine
                            )
                        run = switcher.run
                        through, still = switcher.close()
                        cleared = through and still == []
                        if not cleared:
                            jobs = [] if run is None else staff.jobs("finish", run)
                            unfinished = f"the finish left the run: {jobs}; still there: {still}"
                    finally:
                        admin.leave()
                        supervisor.leave()
            finally:
                if not cleared:
                    tell("\n".join(last_words(stack, runs)))
                    tell("\n".join(clear(stack, runs)))
    finally:
        if not cleared:
            tell("\n".join(sweep(project, runs, Images([]))))
    assert not unfinished, unfinished
