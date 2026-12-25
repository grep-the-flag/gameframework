"""H8's own controls (M4-Task-Plan.md Task 11 Step 3; M4-Plan-Findings.md PLAN-033 and "Task 11,
ruled at its section review"). Every later browser claim stands on them: a harness whose browser
bypassed the allowlist, ran another build than its client expects, shared one jar between people,
or printed what a walk holds would pass those claims for the wrong reason. A control cannot fail
for its reason before the harness exists, so each is bound by its mutation."""

import ipaddress
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.sync_api import Page, Playwright

from gameframework.services.sessions import BINDING_COOKIE_NAME, SESSION_COOKIE_NAME

from ..integration.h7.person import until
from ..stack.compose_cli import REPO
from . import harness
from .conftest import Arrives
from .harness import (
    FRAMEWORK,
    GAME,
    NAVIGATION_MS,
    PLAYERS,
    BrowserActionFailed,
    BrowserStack,
    Chromium,
    Cookie,
    act,
    build_of,
    chromium,
    drop_in,
    expected_build,
    fetch,
    gateway_of,
    outside_network,
    titled,
)

pytestmark = pytest.mark.browser

FRAMEWORK_HOST = FRAMEWORK.removeprefix("https://")
EVENT_DOMAIN = FRAMEWORK_HOST.partition(".")[2]


@pytest.fixture(scope="module")
def alone() -> Iterator[Chromium]:
    """A browser of the pinned image on no network at all: what it is, and what it prints."""
    with chromium(f"gfh8-{secrets.token_hex(4)}", "none", "127.0.0.1") as browser:
        yield browser


# --- where the browser stands (ADR-0008 rule 7) ---------------------------------------------------


def test_the_browser_stands_on_the_players_network(
    browser_stack: BrowserStack, person: Arrives, driver: Playwright
) -> None:
    """The edge sees the browser container's own address, the one entry a game is told. The
    runner's own address on that network, the bridge's gateway, would be inside the players' range
    too: a browser driven from the runner must fail here. A browser on another network gets the
    allowlist's bare refusal."""
    dora = person("dora")
    dora.log_in()
    dora.start_the_game(browser_stack.game)
    own = browser_stack.chromium.address

    seen = dora.forwarded_for(browser_stack.game)

    assert seen == [own]
    assert ipaddress.ip_address(own) in PLAYERS, own
    assert own != gateway_of(browser_stack.players.network)

    stack = browser_stack.stack
    with (
        outside_network(stack) as (network, proxy),
        chromium(f"{stack.project}-stranger", network, proxy) as stranger,
    ):
        browser = driver.chromium.connect_over_cdp(stranger.endpoint)
        page = browser.new_context().new_page()
        url = f"{FRAMEWORK}/"
        answer = act(f"opening {url}", lambda: page.goto(url, timeout=NAVIGATION_MS))
        assert answer is not None
        refused = (answer.status, act("reading the refusal", answer.text))
        browser.close()
    assert refused == (403, "Forbidden")


# --- the build ------------------------------------------------------------------------------------


def test_client_and_browser_agree_on_the_version(alone: Chromium) -> None:
    """The chrome-headless-shell build the installed client was released with is the one the
    pinned image holds and runs. Which release the image is was read at the registry (Step 2)."""
    assert expected_build() == build_of(alone)


# --- the cookie jar (T11-R1) ----------------------------------------------------------------------


def test_the_browser_stores_and_sends_the_session_and_its_binding(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    """The API answers a session read only where the binding comes with the session (api/deps.py,
    `current_session`): its answer naming the account is the browser sending both. Forward-auth
    reads the session alone, so no game page could show it."""
    anna = person("anna")
    anna.log_in()

    named = anna.session()["user_id"]
    assert named == browser_stack.accounts["anna"].user_id
    held = [each for each in anna.jar() if each.name in (SESSION_COOKIE_NAME, BINDING_COOKIE_NAME)]
    assert held == [
        Cookie(BINDING_COOKIE_NAME, FRAMEWORK_HOST, "/", True, True, "Lax"),
        Cookie(SESSION_COOKIE_NAME, f".{EVENT_DOMAIN}", "/", True, True, "Lax"),
    ]


def test_named_people_do_not_share_a_browser_context(
    browser_stack: BrowserStack, person: Arrives
) -> None:
    ben, cora = person("ben"), person("cora")
    ben.log_in()
    cora.log_in()

    # Each read before its assertion: pytest shows what the calls inside a failed one answered.
    named = ben.session()["user_id"], cora.session()["user_id"]
    assert named == (browser_stack.accounts["ben"].user_id, browser_stack.accounts["cora"].user_id)
    assert ben.cookie(SESSION_COOKIE_NAME) != cora.cookie(SESSION_COOKIE_NAME)


# --- what a failure prints (PLAN-033) -------------------------------------------------------------

# Disposable values, two lines and more, and short ones: a password may be a name. A value is found
# whole and by each of its lines.
VALUE = "a disposable value, first line\nsecond line 7Q2XKD9PW4\nthird line of it, the last one"
OTHER = "another disposable value\nwith a line of its own 4M8VTRB6"
SHORT = "Zq9!"
SHORT_LINES = "%Wy^\nJ#k2"
# Of the form of a framework's word for an error, which H7's `Answer` prints.
LOWER = "quietly_kept_word"
EVERY = [VALUE, OTHER, SHORT, SHORT_LINES, LOWER]
PIECES = [*EVERY, *(line for value in EVERY for line in value.splitlines())]

# Each module's tests fail as a browser test would. The values come from outside: pytest prints
# the lines of a failed test as well. The planted leak runs in a pytest of its own, the positive
# control: a value compared as itself is printed, and found.
PRELUDE = """
import os
from playwright.sync_api import sync_playwright
from tests.browser.harness import api, fetch, type_into, value_of
from tests.integration.h7.secret import Secret

VALUE, OTHER = os.environ["A_VALUE"], os.environ["AN_OTHER"]
SHORT, SHORT_LINES = os.environ["A_SHORT"], os.environ["SHORT_LINES"]
LOWER = os.environ["A_LOWER"]
BROWSER = sync_playwright().start().chromium.connect_over_cdp(os.environ["DEVTOOLS"])

def page_with(content):
    page = BROWSER.new_context().new_page()
    page.set_content(content)
    return page
"""

PLANTED = (
    PRELUDE
    + """
def test_a_planted_leak():
    assert VALUE == OTHER
"""
)

COMPARISONS = (
    PRELUDE
    + """
def test_a_value_typed_and_read_back_that_should_be_another():
    field = page_with("<textarea id=here></textarea>").locator("#here")
    typed, other = Secret(VALUE), Secret(OTHER)
    type_into(field, typed)
    assert value_of(field) == other

def test_values_that_should_differ():
    north, south = Secret(VALUE), Secret(VALUE)
    assert north != south

def test_a_value_where_none_should_be():
    assert [Secret(VALUE)] == []

def test_a_field_that_should_be_empty_and_is_not():
    field = page_with("<textarea id=here></textarea>").locator("#here")
    type_into(field, Secret(VALUE))
    assert value_of(field) == Secret("")
"""
)

ACTIONS = (
    PRELUDE
    + """
def test_typing_into_what_takes_no_text():
    type_into(page_with("<p id=here>here</p>").locator("#here"), Secret(VALUE))

def test_a_request_that_does_not_go_out():
    page = page_with("<p>here</p>")
    fetch(page, "POST", "https://nowhere.invalid/", json={"password": Secret(VALUE)})

def test_typing_a_short_value_into_what_takes_no_text():
    type_into(page_with("<p id=here>here</p>").locator("#here"), Secret(SHORT))

def test_typing_a_value_of_short_lines_into_what_takes_no_text():
    type_into(page_with("<p id=here>here</p>").locator("#here"), Secret(SHORT_LINES))

def test_a_request_whose_page_echoes_one_member():
    page = page_with(
        "<script>window.fetch = (url, sent) =>"
        " { throw new Error('echo ' + JSON.parse(sent.body).password); };</script>"
    )
    fetch(page, "POST", "https://nowhere.invalid/", json={"password": Secret(SHORT), "n": 1})

def test_reading_a_field_two_elements_answer_to():
    page = page_with("<input class=here value='" + SHORT + "'><input class=here value='x'>")
    value_of(page.locator(".here"))

def test_reading_a_field_two_elements_of_many_lines_answer_to():
    page = page_with("<textarea class=here></textarea><textarea class=here></textarea>")
    page.evaluate("v => document.querySelectorAll('.here').forEach(f => f.textContent = v)", VALUE)
    value_of(page.locator(".here"))

def test_a_request_without_a_body_whose_page_throws_what_it_kept():
    page = page_with(
        "<input id=here><script>window.fetch = () =>"
        " { throw new Error('kept ' + document.querySelector('#here').value); };</script>"
    )
    type_into(page.locator("#here"), Secret(SHORT))
    fetch(page, "GET", "https://nowhere.invalid/")

def test_a_refusal_whose_word_echoes_what_was_sent():
    page = page_with(
        "<script>window.fetch = async (url, sent) => url.endsWith('/auth/csrf')"
        " ? new Response(JSON.stringify({csrf_token: 't'}))"
        " : new Response(JSON.stringify({code: JSON.parse(sent.body).password}), {status: 422});"
        "</script>"
    )
    api(page, "POST", "/somewhere", json={"password": Secret(LOWER)})
"""
)


# What each failure must say, which only the operation it was written to fail at says: a probe
# that failed before it got there would pass the search for a value without having been one.
SECRET = r"<secret [0-9a-f]{8}>"
ASSERTED = r"^E +(AssertionError: )?assert "
COMPARED = {
    "test_a_value_typed_and_read_back_that_should_be_another": rf"{ASSERTED}{SECRET} == {SECRET}$",
    "test_values_that_should_differ": rf"{ASSERTED}{SECRET} != {SECRET}$",
    "test_a_value_where_none_should_be": rf"{ASSERTED}\[{SECRET}\] == \[\]$",
    "test_a_field_that_should_be_empty_and_is_not": rf"{ASSERTED}{SECRET} == {SECRET}$",
}
TYPED = r"^E +tests\.browser\.harness\.BrowserActionFailed: typing into <Locator .*'#here'>: Error$"
POSTED = r"^E +tests\.browser\.harness\.BrowserActionFailed: POST https://nowhere\.invalid/: Error$"
READ = r"^E +tests\.browser\.harness\.BrowserActionFailed: reading <Locator .*'\.here'>: Error$"
ACTED = {
    "test_typing_into_what_takes_no_text": TYPED,
    "test_a_request_that_does_not_go_out": POSTED,
    "test_typing_a_short_value_into_what_takes_no_text": TYPED,
    "test_typing_a_value_of_short_lines_into_what_takes_no_text": TYPED,
    "test_a_request_whose_page_echoes_one_member": POSTED,
    "test_reading_a_field_two_elements_answer_to": READ,
    "test_reading_a_field_two_elements_of_many_lines_answer_to": READ,
    "test_a_request_without_a_body_whose_page_throws_what_it_kept": (
        r"^E +tests\.browser\.harness\.BrowserActionFailed: GET https://nowhere\.invalid/: Error$"
    ),
    "test_a_refusal_whose_word_echoes_what_was_sent": r"^E +AssertionError: POST /somewhere: 422$",
}


def report_of(module: str, directory: Path, browser: Chromium) -> tuple[str, str]:
    """What a pytest of its own prints for the module, on stdout and on stderr."""
    directory.mkdir()
    (directory / "test_failures.py").write_text(module)
    (directory / "pytest.ini").write_text("[pytest]\n")
    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(directory / "pytest.ini"),
         "-p", "no:cacheprovider", "-vv", str(directory)],
        cwd=REPO / "backend",
        env={
            **os.environ, "A_VALUE": VALUE, "AN_OTHER": OTHER, "A_SHORT": SHORT,
            "SHORT_LINES": SHORT_LINES, "A_LOWER": LOWER, "DEVTOOLS": browser.endpoint,
        },
        capture_output=True, text=True, timeout=300, check=False,
    )  # fmt: skip
    return ran.stdout, ran.stderr


def held_in(text: str) -> bool:
    return any(piece in text for piece in PIECES)


def reached(report: str, expected: dict[str, str]) -> dict[str, bool]:
    """Each failure of the report by its test, and whether it says what that test's is to say."""
    failures = report.partition(" short test summary info ")[0]
    pieces = re.split(r"^_{3,} (\w+) _{3,}$", failures, flags=re.M)
    blocks = dict(zip(pieces[1::2], pieces[2::2], strict=True))
    return {
        name: bool(re.search(expected.get(name, "$^"), block, re.M))
        for name, block in blocks.items()
    }


def test_a_failing_comparison_prints_no_protected_value(alone: Chromium, tmp_path: Path) -> None:
    planted, _ = report_of(PLANTED, tmp_path / "planted", alone)
    assert held_in(planted)

    stdout, stderr = report_of(COMPARISONS, tmp_path / "compared", alone)

    assert reached(stdout, COMPARED) == dict.fromkeys(COMPARED, True)
    assert not held_in(stdout)
    assert not held_in(stderr)


def test_a_failing_browser_action_prints_no_protected_value(
    alone: Chromium, tmp_path: Path
) -> None:
    planted, _ = report_of(PLANTED, tmp_path / "planted", alone)
    assert held_in(planted)

    stdout, stderr = report_of(ACTIONS, tmp_path / "acted", alone)

    assert reached(stdout, ACTED) == dict.fromkeys(ACTED, True)
    assert not held_in(stdout)
    assert not held_in(stderr)


# --- the harness's own ways of failing -----------------------------------------------------------


def test_the_drop_in_is_readable_whatever_the_umask(tmp_path: Path) -> None:
    """The backend's user reads what `compose cp` copies with the modes it finds here."""
    manifests = tmp_path / "manifests"
    manifests.mkdir(mode=0o700)
    kept = os.umask(0o077)
    try:
        drop_in(manifests, "localhost:5001/x/streaming-web@sha256:" + "0" * 64)
    finally:
        os.umask(kept)

    found = [manifests, *manifests.rglob("*")]
    modes = {str(each.relative_to(manifests)): stat.S_IMODE(each.stat().st_mode) for each in found}
    assert modes == {".": 0o755, GAME: 0o755, f"{GAME}/minigame.yaml": 0o644}


def test_the_base_setup_holds_every_account_the_stack_enrols() -> None:
    """The base run a switch prepares again is the one the stack started with: a module that plays
    on it finds its accounts whichever module ran before (PLAN-T16-004)."""
    enrolled = tuple((name,) for name in harness.ROSTER)
    assert harness.BASE_SETUP.roster == enrolled


@pytest.fixture
def page(alone: Chromium, driver: Playwright) -> Iterator[Page]:
    """A page of the browser on no network, every name of which resolves to its own loopback."""
    browser = driver.chromium.connect_over_cdp(alone.endpoint)
    yield browser.new_context().new_page()
    browser.close()


def test_a_title_a_script_sets_late_is_waited_for(page: Page) -> None:
    """React sets the scaffold's title in an effect, which may run after the load."""
    page.set_content("<script>setTimeout(() => { document.title = 'late'; }, 1000);</script>")

    assert titled(page, "late")
    assert not titled(page, "never", seconds=1)


# Listens on the browser container's loopback, where every name resolves: on one port it takes the
# connection and says nothing, on the other it sends a head and part of a body.
STALLING = r"""
import socket, threading
held = []
def serve(port, said):
    server = socket.create_server(("127.0.0.1", port))
    while True:
        connection, _ = server.accept()
        held.append(connection)
        connection.sendall(said)
head = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 100\r\n"
        b"Access-Control-Allow-Origin: *\r\n\r\npart of it")
threading.Thread(target=serve, args=(8081, b""), daemon=True).start()
serve(8082, head)
"""


@pytest.fixture(scope="module")
def stalling(alone: Chromium) -> Chromium:
    harness.docker("exec", "--detach", alone.container, "python3", "-c", STALLING)
    listening = "import socket; [socket.create_connection(('127.0.0.1', p)) for p in (8081, 8082)]"

    def up() -> bool:
        tried = harness.docker("exec", alone.container, "python3", "-c", listening, check=False)
        return tried.returncode == 0

    until("the stalling server, on both ports", up, 30)
    return alone


# A request given two seconds ends with its deadline: not before it, as a refused connection or a
# script that broke would, and not long after it.
DEADLINE = 2


def ends_with_its_deadline(asked: Callable[[], object]) -> float:
    """How long `asked` took to fail as a browser action."""
    began = time.monotonic()
    with pytest.raises(BrowserActionFailed):
        asked()
    return time.monotonic() - began


@pytest.mark.parametrize("port", [8081, 8082], ids=["no-answer", "half-a-body"])
def test_a_request_that_never_ends_fails_in_its_time(
    stalling: Chromium, page: Page, port: int
) -> None:
    url = f"http://stalling.invalid:{port}/"

    took = ends_with_its_deadline(lambda: fetch(page, "GET", url, seconds=DEADLINE))

    assert DEADLINE <= took < DEADLINE + 8


# A page of its own may stand in for `fetch`, and for the answer it gives: neither is to keep the
# request from ending.
NEVER = {
    "fetch": "<script>window.fetch = () => new Promise(() => {});</script>",
    "body": (
        "<script>window.fetch = async () =>"
        " ({status: 200, text: () => new Promise(() => {})});</script>"
    ),
}


@pytest.mark.parametrize("never", sorted(NEVER))
def test_a_request_a_page_never_settles_fails_in_its_time(page: Page, never: str) -> None:
    page.set_content(NEVER[never])

    took = ends_with_its_deadline(
        lambda: fetch(page, "GET", "http://nowhere.invalid/", seconds=DEADLINE)
    )

    assert DEADLINE <= took < DEADLINE + 8


def test_a_name_taken_already_is_left_to_its_owner() -> None:
    """A `docker run` refused because the name is somebody else's removes nothing of theirs."""
    name = f"gfh8-{secrets.token_hex(4)}"
    harness.docker("create", "--name", name, "--entrypoint", "true", harness.BROWSER_IMAGE)
    try:
        with pytest.raises(subprocess.CalledProcessError), chromium(name, "none", "127.0.0.1"):
            pass
        kept = harness.docker("container", "inspect", name, check=False).returncode == 0
    finally:
        harness.docker("rm", "--force", name, check=False)
    assert kept


def unreachable(*args: str, check: bool = True, **_: Any) -> subprocess.CompletedProcess[str]:
    """`docker` as it answers when the daemon cannot be reached."""
    said = "Cannot connect to the Docker daemon. Is the docker daemon running?\n"
    if check:
        raise subprocess.CalledProcessError(1, ["docker", *args], "", said)
    return subprocess.CompletedProcess(["docker", *args], 1, "", said)


def test_a_removal_the_daemon_cannot_confirm_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon that cannot be asked has not said that the browser is gone."""
    name = f"gfh8-{secrets.token_hex(4)}"
    real = harness.docker
    try:
        with pytest.raises((AssertionError, subprocess.CalledProcessError)):
            with chromium(name, "none", "127.0.0.1"):
                monkeypatch.setattr(harness, "docker", unreachable)
    finally:
        monkeypatch.undo()
        real("rm", "--force", name, check=False)


def test_a_browser_that_did_not_start_is_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """`docker run` may fail after it has created the container."""
    name = f"gfh8-{secrets.token_hex(4)}"
    real = harness.docker

    def created_then_failed(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = real(*args, **kwargs)
        if args[0] == "run":
            raise subprocess.CalledProcessError(125, ["docker", *args])
        return done

    monkeypatch.setattr(harness, "docker", created_then_failed)
    with pytest.raises(subprocess.CalledProcessError), chromium(name, "none", "127.0.0.1"):
        pass
    monkeypatch.undo()

    left = real("container", "inspect", name, check=False).returncode == 0
    real("rm", "--force", name, check=False)
    assert not left


def test_a_switch_that_failed_finishes_no_run_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A switch finishes the current run before it prepares the next. Where the preparation fails
    there is no current run, and the close that follows must not finish the retired one again: its
    `409 invalid_status_transition` would hide what failed."""
    finished: list[str] = []

    def finishing(staff: object, run: str) -> tuple[bool, list[Any]]:
        finished.append(run)
        return True, []

    def refused(setup: harness.Setup) -> str:
        raise AssertionError("the import was refused")

    def nothing_left() -> list[Any]:
        return []

    monkeypatch.setattr(harness, "finish", finishing)
    monkeypatch.setattr(harness, "objects", nothing_left)
    switcher = harness.Switcher(cast(Any, None), cast(Any, None), {}, "the-base-run")
    monkeypatch.setattr(switcher, "_prepare", refused)

    with pytest.raises(AssertionError, match="the import was refused"):
        switcher.to(harness.Setup(harness.STATES))

    assert switcher.close() == (True, [])
    assert finished == ["the-base-run"]


def test_a_browser_left_behind_fails_its_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    name = f"gfh8-{secrets.token_hex(4)}"
    real = harness.docker

    def removing_nothing(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "rm" in args[:2]:
            return subprocess.CompletedProcess(["docker", *args], 0, "", "")
        return real(*args, **kwargs)

    try:
        with pytest.raises(AssertionError, match="still there"):
            with chromium(name, "none", "127.0.0.1"):
                monkeypatch.setattr(harness, "docker", removing_nothing)
    finally:
        monkeypatch.undo()
        real("rm", "--force", name, check=False)
