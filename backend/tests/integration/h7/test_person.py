"""What a person does with what they read, and what goes out when they act. The browser here is a
stand-in that answers from a table and tells what it was asked; `test_machine.py` has the real
one, and the play-through both against the real framework."""

import socket
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from ...stack.compose_cli import REPO
from . import person as persons
from .person import Connection, Held, Machine, NoAnswer, Person, captain, connection, until
from .secret import Secret

EVENT = yaml.safe_load((REPO / "fixtures/events/demo-heist/event.yaml").read_text())
LINE = Connection("p-1a2b3c", "tcp.event.test", "20007")

# Answers a token of its own for every `GET /auth/csrf`, a refusal for `/refused`, nothing for
# `/nobody`, and for everything else what it was asked.
BROWSER = """\
import base64, json, sys
tokens = 0
def said(status, body):
    data = base64.b64encode(json.dumps(body).encode()).decode()
    print(json.dumps({"status": status, "headers": [["X-Id", "r"]], "body": data}), flush=True)
for line in sys.stdin:
    asked = json.loads(line)
    path = asked["url"].partition("?")[0]
    if path.endswith("/auth/csrf"):
        tokens += 1
        said(200, {"csrf_token": f"token-{tokens}"})
    elif path.endswith("/refused"):
        said(409, {"status": 409, "code": "team_occupied", "challenge_state": "active"})
    elif path.endswith("/nobody"):
        print(json.dumps({"error": "Connection refused"}), flush=True)
    else:
        said(200, asked | {"body": base64.b64decode(asked.get("body", "")).decode()})
"""


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    browser = (sys.executable, "-u", "-c", BROWSER)
    return Machine(run=(), browser=browser, homes=str(tmp_path), app="https://app.event.test")


@pytest.fixture
def anna(machine: Machine) -> Iterator[Person]:
    person = Person(machine, "anna")
    yield person
    person.leave()


# ---------------------------------------------------------------- reading


@pytest.mark.parametrize("language", ["en", "de"])
def test_the_story_tells_whose_door_it_is(language: str) -> None:
    [entry, _] = EVENT["challenges"]
    assert captain(EVENT["story"][language]) == entry["minigame"]["host_label"]


@pytest.mark.parametrize("language", ["en", "de"])
def test_the_text_tells_where_to_log_in_and_as_whom(language: str) -> None:
    text = EVENT["challenges"][1]["text"][language]
    for placeholder, value in (
        ("{{player.handle}}", LINE.user),
        ("{{minigame.host}}", LINE.host),
        ("{{minigame.port}}", LINE.port),
    ):
        assert placeholder in text
        text = text.replace(placeholder, value)
    assert connection(text) == LINE


def test_a_story_without_the_name_and_a_text_without_the_line_lead_nowhere() -> None:
    with pytest.raises(AssertionError, match="captain"):
        captain("A brig lies at the quay.")
    with pytest.raises(AssertionError, match="ssh"):
        connection("Use what you found.")


# ---------------------------------------------------------------- asking


def test_reading_takes_no_token_and_acting_takes_a_fresh_one_every_time(anna: Person) -> None:
    read = anna.api("GET", "/event")
    first = anna.api("POST", "/teams", json={"name": "North"})
    second = anna.api("POST", "/teams", json={"name": "North"})

    assert read["url"] == "https://app.event.test/api/v1/event"
    assert "X-CSRF-Token" not in read["headers"]
    assert first["headers"]["X-CSRF-Token"] == "token-1"
    assert second["headers"]["X-CSRF-Token"] == "token-2"
    assert first["headers"]["Content-Type"] == "application/json"
    assert first["body"] == '{"name": "North"}'


def test_a_file_goes_up_as_a_form_sends_it(anna: Person) -> None:
    sent = anna.api("POST", "/event-definitions/import", upload=("event.yaml", "name: Übung\n"))

    kind, _, mark = sent["headers"]["Content-Type"].partition("; boundary=")
    assert kind == "multipart/form-data"
    assert sent["body"] == (
        f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="event.yaml"\r\n\r\n'
        f"name: Übung\n\r\n--{mark}--\r\n"
    )


def test_going_to_a_page_and_asking_from_one_look_different_as_from_a_browser(
    anna: Person,
) -> None:
    """The puzzle lets its page be opened from anywhere and takes a move from its own page only."""
    opened = anna.open("https://ahab.event.test/").json()["headers"]
    asked = anna.fetch("GET", "https://ahab.event.test/api/state").json()["headers"]

    assert (opened["Sec-Fetch-Dest"], opened["Sec-Fetch-Site"]) == ("document", "none")
    assert (asked["Sec-Fetch-Dest"], asked["Sec-Fetch-Site"]) == ("empty", "same-origin")


def test_an_answer_nobody_expected_says_who_asked_what_and_was_told_what(anna: Person) -> None:
    with pytest.raises(AssertionError) as raised:
        anna.api("GET", "/refused")
    for part in ("anna", "GET /refused", "409", "team_occupied"):
        assert part in str(raised.value)


def test_an_edge_that_does_not_know_the_framework_yet_is_said_as_such(machine: Machine) -> None:
    """Right after it came up the proxy has no routes: every address is its own bare `404`, the one
    the token comes from as well."""
    bare = """
import base64, json, sys
for line in sys.stdin:
    body = base64.b64encode(b"404 page not found").decode()
    print(json.dumps({"status": 404, "headers": [], "body": body}), flush=True)
"""
    early = Person(replace(machine, browser=(sys.executable, "-u", "-c", bare)), "early")
    try:
        with pytest.raises(AssertionError, match="GET /auth/csrf: 404 404 page not found"):
            early.api("POST", "/auth/login", json={})
    finally:
        early.leave()


def test_a_refusal_is_the_one_that_was_expected(anna: Person) -> None:
    assert anna.refused("GET", "/refused", 409, "team_occupied")["challenge_state"] == "active"
    with pytest.raises(AssertionError, match="team_occupied"):
        anna.refused("GET", "/refused", 409, "challenge_not_offered")
    with pytest.raises(AssertionError, match="409"):
        anna.refused("GET", "/refused", 403, "team_occupied")
    with pytest.raises(AssertionError, match="200"):
        anna.refused("GET", "/event", 409, "team_occupied")


# ---------------------------------------------------------------- waiting


def test_waiting_ends_with_what_was_waited_for(anna: Person) -> None:
    looks: list[int] = []

    def look() -> Any:
        looks.append(1)
        return "running" if len(looks) == 3 else None

    assert until("the run to be running", look, seconds=10) == "running"


def test_waiting_takes_for_not_yet_what_it_was_told_to_and_nothing_else(anna: Person) -> None:
    looks: list[int] = []

    def look() -> Any:
        looks.append(1)
        return "there" if len(looks) == 2 else anna.api("GET", "/nobody")

    with pytest.raises(NoAnswer, match="Connection refused"):
        until("somebody to answer", look, seconds=10)
    looks.clear()
    assert until("somebody to answer", look, seconds=10, not_yet=(NoAnswer,)) == "there"


class Clock:
    """The time `until` reads, moved by what is done in it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        monkeypatch.setattr(persons.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(persons.time, "sleep", self.pass_)

    def pass_(self, seconds: float) -> None:
        self.now += seconds


def test_an_answer_that_comes_after_the_time_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)

    def slow() -> str:
        clock.now += 45
        return "through"

    with pytest.raises(AssertionError, match="waited 30 s in vain for the job"):
        until("the job", slow, seconds=30)


def test_after_a_pause_that_crossed_the_deadline_nobody_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    asked: list[float] = []

    def not_yet() -> str | None:
        asked.append(clock.now)
        clock.now += 29.8
        return None if len(asked) == 1 else "through"

    with pytest.raises(AssertionError, match="in vain"):
        until("the job", not_yet, seconds=30)
    assert asked == [0.0]


AN_ID = "0b9c1f6e-1111-4222-8333-944444444444"


@pytest.mark.parametrize("end", ["refused", "nobody"])
def test_a_call_that_fails_names_its_route_and_not_its_address(anna: Person, end: str) -> None:
    with pytest.raises((AssertionError, NoAnswer)) as failed:
        anna.api("GET", f"/challenges/{AN_ID}/{end}?key=of-the-query")

    told = str(failed.value)
    assert f"GET /challenges/{{id}}/{end}" in told
    assert not any(part in told for part in (AN_ID, "of-the-query", "event.test"))


def test_a_held_session_is_compared_closed_so_that_a_failed_check_prints_none_of_it(
    tmp_path: Path,
) -> None:
    flag = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
    (tmp_path / "said").write_text(flag + "\n")
    held = Held(["sh", "-c", 'read line; exec cat "$0"', str(tmp_path / "said")])

    with pytest.raises(AssertionError) as failed:
        assert held.says("still here") == Secret("still here")

    assert flag not in str(failed.value)


def test_a_held_session_prints_nothing_of_its_other_stream(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    flag = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
    (tmp_path / "said").write_text(flag + "\n")
    held = Held(["sh", "-c", 'cat "$0" >&2; exec cat', str(tmp_path / "said")])

    heard = held.says("still here")

    assert flag not in capfd.readouterr().err
    assert heard


def test_waiting_in_vain_says_for_what(anna: Person) -> None:
    with pytest.raises(NoAnswer, match="Connection refused"):
        anna.api("GET", "/nobody")
    with pytest.raises(AssertionError, match="the run to be running"):
        until("the run to be running", lambda: None, seconds=0)


# ---------------------------------------------------------------- logging in


def test_a_key_is_kept_where_nobody_else_reads_it(anna: Person, machine: Machine) -> None:
    """`ssh` refuses a key file others may read."""
    anna.keep_key(Secret("line one\nline two\n"))

    [kept] = [path for path in Path(machine.homes).rglob("*") if path.is_file()]
    assert kept.read_text() == "line one\nline two\n"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert "anna" in kept.parts


def test_ssh_goes_where_the_text_said_with_the_persons_own_key_and_nothing_else(
    tmp_path: Path,
) -> None:
    said = Machine(run=("echo",), browser=("true",), homes=str(tmp_path), app="")

    words = Person(said, "ben").ssh(LINE, "id -un").stdout.split(" ")

    assert words[0] == "ssh"
    assert words[words.index("-i") + 1] == f"{tmp_path}/ben/key"
    assert words[words.index("-p") + 1] == LINE.port
    assert words[-3:] == [f"{LINE.user}@{LINE.host}", "id", "-un\n"]
    for option in ("BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none"):
        assert option in words


def test_a_held_session_answers_until_it_ends_and_its_end_is_noticed(tmp_path: Path) -> None:
    # What stands in front of the command swallows it: `cat` runs, as it would at the other end.
    echoing = Machine(("sh", "-c", "exec cat", "sh"), ("true",), str(tmp_path), "")
    held = Person(echoing, "cora").hold(LINE)

    assert held.says("still here") == Secret("still here")
    assert not held.ended(seconds=0.2)
    assert held.ended_at is None
    before = time.monotonic()
    held.end()
    assert held.ended(seconds=5)
    time.sleep(0.2)
    assert held.ended_at is not None and before <= held.ended_at <= time.monotonic() - 0.1


def test_a_session_that_does_not_answer_is_not_taken_for_one_that_does(tmp_path: Path) -> None:
    silent = Machine(("sh", "-c", "exec sleep 30", "sh"), ("true",), str(tmp_path), "")
    held = Person(silent, "cora").hold(LINE)
    try:
        with pytest.raises(AssertionError, match="did not answer"):
            held.says("still here", seconds=0.3)
    finally:
        held.end()


# ---------------------------------------------------------------- knocking


def behind(door: Callable[[socket.socket], None]) -> Connection:
    """A port of this computer with somebody behind it who does this to whoever comes."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        caller, _ = server.accept()
        door(caller)
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return Connection("p-1", "127.0.0.1", str(server.getsockname()[1]))


def greets(caller: socket.socket) -> None:
    """As a server does: says who it is, and hears out the one who came."""
    caller.sendall(b"SSH-2.0-OpenSSH_10.2\r\n")
    caller.recv(255)
    caller.close()


def answers_words(status: bytes) -> Callable[[socket.socket], None]:
    """As the proxy does on a port it has no route for: it takes whoever speaks for a browser."""

    def door(caller: socket.socket) -> None:
        caller.recv(255)
        caller.sendall(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\n\r\n" + status)
        caller.close()

    return door


def resets(caller: socket.socket) -> None:
    caller.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    caller.close()


def test_knocking_tells_a_game_from_a_door_with_nobody_behind_it(knocker: Person) -> None:
    """The proxy's door stays after a run and closes on everybody, as nothing is behind it."""
    assert knocker.knock(behind(greets)) == "SSH-2.0-OpenSSH_10.2"
    assert knocker.knock(behind(socket.socket.close)) == "closed"
    assert knocker.knock(behind(resets)) == "closed"
    free = socket.create_server(("127.0.0.1", 0))
    nobody = Connection("p-1", "127.0.0.1", str(free.getsockname()[1]))
    free.close()
    assert knocker.knock(nobody) == "refused"


def test_the_proxys_own_answer_is_nobody_behind_the_door_and_no_other_is(knocker: Person) -> None:
    """Once the route is gone it says nothing until it is spoken to."""
    assert knocker.knock(behind(answers_words(b"400 Bad Request")), seconds=2) == "proxy"
    other = knocker.knock(behind(answers_words(b"200 OK")), seconds=2)
    assert other.startswith("HTTP/1.1 200")


def test_not_getting_to_the_door_is_not_finding_nobody_there(knocker: Person) -> None:
    with pytest.raises(AssertionError, match="status 1, TimeoutError$"):
        knocker.knock(behind(lambda caller: time.sleep(5)), seconds=0.3)
    with pytest.raises(AssertionError) as failed:
        knocker.knock(Connection("p-1", "no.such.host.invalid", "22"))
    # The status and the error's class, and not its words.
    said = "emil could not knock at no.such.host.invalid: status 1, socket.gaierror"
    assert str(failed.value).split("\n")[0] == said


@pytest.fixture
def knocker(tmp_path: Path) -> Person:
    return Person(Machine((), ("true",), str(tmp_path), ""), "emil")
