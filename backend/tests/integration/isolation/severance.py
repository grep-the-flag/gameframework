"""What becomes of a session that was established through a TCP router once the router is gone
(ADR-0018): the protocol of the measurement, and what a session's record says.

**When the router is gone** is established and not assumed: the document the backend renders holds
it no more, the proxy has fetched that document and did not refuse it, and new sessions are
refused. Only then does the time begin for which the sessions are watched. An end before that
counts as well: the proxy may fetch the new document before anybody here has looked at it.

**A session's end** is written down when it happens. The game is asked all along, in its own
container and at the address the proxy uses, because a session that ended with its game would say
nothing about the router."""

import json
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

from ...stack.compose_cli import REQUIRED
from ..h7.person import Connection, Held, Person
from ..h7.secret import Secret
from ..harness import DECODE_ERROR, Stack, await_poll, in_backend, polls, proxy_log
from . import compose

# How long the sessions are watched once the router is gone, and how often anybody is asked
# meanwhile.
WATCHED_SECONDS = 60.0
BEAT_SECONDS = 5.0
STOP_SECONDS = 60.0  # how long the watcher may take to stop
LEAVING_SECONDS = 30.0

WENT_ON, WITH_THE_ROUTER, LATER = "went on", "ended with the router", "ended later"
UNDETERMINED, VOID = "undetermined", "void"
# What ADR-0018 names, and what a red measurement asks for.
AGAIN = "measure again, then change ADR-0018 and this test together"

# The names of the TCP routers in the document the backend renders for the proxy.
DOCUMENT = """\
import json, os, urllib.request

request = urllib.request.Request(
    "http://127.0.0.1:8000/internal/traefik-config",
    headers={"X-Gameframework-Proxy-Secret": os.environ["GF_PROXY_SECRET"]},
)
with urllib.request.urlopen(request, timeout=5) as answer:
    print(json.dumps(sorted(json.load(answer).get("tcp", {}).get("routers", {}))))
"""

# Run as `python -c <this> <config>`: the administrator logs in and has the token for the one
# request that counts, says so, and sends it on the next word.
ASK = """\
import json, sys

from fastapi.testclient import TestClient

from gameframework.main import app

config = json.loads(sys.argv[1])
with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    def token():
        return {"X-CSRF-Token": client.get("/api/v1/auth/csrf").json()["csrf_token"]}

    credentials = {"username": config["username"], "password": config["password"]}
    login = client.post("/api/v1/auth/login", headers=token(), json=credentials)
    assert login.status_code == 200, login.text
    headers, path = token(), f"/api/v1/runs/{config['run_id']}/transition"
    print(json.dumps("ready"), flush=True)
    sys.stdin.readline()
    answer = client.post(path, headers=headers, json={"action": config["action"]})
    print(json.dumps({"status": answer.status_code, "body": answer.json()}), flush=True)
"""


@dataclass(frozen=True)
class Record:
    """What is known of one session. `sent` is when the last line it answered was sent, `last` when
    the answer came; `ended` when its output ended, and `failed` when a line stayed unanswered."""

    who: str
    ready: bool
    sent: float
    last: float
    ended: float | None
    failed: float | None


def why_void(record: Record, asked: float, there: bool) -> str | None:
    """Why this record says nothing about the router, where it does not."""
    if not there:
        return "the game did not answer all along"
    if not record.ready:
        return "it never answered a line before the transition"
    if record.ended is not None and record.ended < asked:
        return "it ended before the transition was asked for"
    return None


def kind_of(record: Record, asked: float, gone: float, over: float, there: bool) -> str:
    """The one class a record falls into: `asked` is when the transition was asked for, `gone` when
    the router surely was, `over` when the time was up, `there` whether the game answered all
    along."""
    if why_void(record, asked, there):
        return VOID
    if record.sent >= over:
        return WENT_ON
    if record.ended is not None:
        return WITH_THE_ROUTER if record.ended <= gone else LATER
    if record.failed is None:
        raise ValueError(f"neither an end nor a last answer: {record}")
    if record.failed <= gone:
        return WITH_THE_ROUTER
    return LATER if record.last >= gone else UNDETERMINED


class OnWord:
    """Somebody who gets everything ready first and does the one thing on a word."""

    def __init__(self, command: list[str]) -> None:
        self._command = command

    def __enter__(self) -> "OnWord":
        self._process = subprocess.Popen(
            self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )  # fmt: skip
        self._read()
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:  # fmt: skip
        self._process.kill()
        self._process.communicate()

    def _read(self) -> Any:
        assert self._process.stdout is not None and self._process.stderr is not None
        line = self._process.stdout.readline()
        assert line, self._process.stderr.read()[-3000:]
        return json.loads(line)

    def go(self) -> tuple[float, Any, float]:
        """When it was told to, what came of it, and when that was known."""
        assert self._process.stdin is not None
        asked = time.monotonic()
        self._process.stdin.write("now\n")
        self._process.stdin.flush()
        answer = self._read()
        return asked, answer, time.monotonic()


class Session:
    """A session held open through the edge, and everything that is known of it."""

    def __init__(self, person: Person, to: Connection, silent: bool) -> None:
        self.who = f"{person.name}, {'silent' if silent else 'talking'}"
        self.silent = silent
        self._held: Held = person.hold(to)
        self._lines = 0
        self._ready = False
        self._sent = self._last = time.monotonic()
        self._failed: float | None = None
        self.speak()
        self._ready = self._failed is None

    def speak(self) -> None:
        """One line, and its echo. After one without an answer there is nothing more to say."""
        if self._failed is not None:
            return
        self._lines += 1
        line, sent = f"line {self._lines}", time.monotonic()
        try:
            assert self._held.says(line) == Secret(line)
        except (AssertionError, OSError):
            self._failed = time.monotonic()
        else:
            self._sent, self._last = sent, time.monotonic()

    def record(self) -> Record:
        return Record(
            self.who, self._ready, self._sent, self._last, self._held.ended_at, self._failed
        )

    def ended_at(self) -> float | None:
        return self._held.ended_at

    def close(self) -> None:
        self._held.end()


@contextmanager
def held(people: dict[Person, Connection]) -> Generator[list[Session]]:
    """Two sessions of each of them, one that talks and one that says nothing until it is asked."""
    sessions: list[Session] = []
    try:
        for person, to in people.items():
            sessions += [Session(person, to, silent) for silent in (False, True)]
        yield sessions
    finally:
        for session in sessions:
            session.close()


class Watch:
    """Asks the talking sessions and the game, every few seconds, until it is stopped."""

    def __init__(self, sessions: list[Session], there: Callable[[], bool]) -> None:
        self._sessions = [session for session in sessions if not session.silent]
        self._there = there
        self._stop = threading.Event()
        self.answers: list[bool] = []
        self._broke: Exception | None = None
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()

    def _beat(self) -> None:
        try:
            while not self._stop.is_set():
                for session in self._sessions:
                    session.speak()
                self._ask()
                self._stop.wait(BEAT_SECONDS)
        except Exception as error:
            self._broke = error  # said by `stop`: nobody else would hear of it

    def _ask(self) -> None:
        try:
            self.answers.append(self._there())
        except (AssertionError, subprocess.SubprocessError):
            self.answers.append(False)  # whoever was to ask it could not

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=STOP_SECONDS)
        assert not self._thread.is_alive(), "the watcher of the measurement did not stop"
        if self._broke:
            raise AssertionError("the watcher of the measurement failed") from self._broke
        self._ask()


@dataclass
class Measured:
    """One transition. Times are this process's; `told` counts them from the request."""

    transition: str
    asked: float
    answered: float
    status: int
    seen: float | None = None  # when the document was first seen without the router
    gone: float | None = None  # when the router surely was
    over: float | None = None
    there: list[bool] = field(default_factory=list[bool])
    refusals: list[tuple[str, int, str]] = field(default_factory=list[tuple[str, int, str]])
    records: list[Record] = field(default_factory=list[Record])

    def game_was_there(self) -> bool:
        return bool(self.there) and all(self.there)

    def kinds(self) -> list[str]:
        """One class for each record, in the records' order."""
        if self.gone is None or self.over is None:
            return [VOID for _ in self.records]
        there = self.game_was_there()
        return [kind_of(record, self.asked, self.gone, self.over, there) for record in self.records]

    def voided(self) -> list[str]:
        """Why this is no measurement, where it is none."""
        if not self.records:
            return ["no session was measured"]
        if self.seen is None:
            return ["the document still held the run's TCP routers"]
        if self.gone is None:
            return ["new sessions were not refused by the proxy"]
        there = self.game_was_there()
        return [
            f"{record.who}: {reason}"
            for record in self.records
            if (reason := why_void(record, self.asked, there))
        ]

    def after(self, moment: float | None, since: float | None = None) -> str:
        begin = self.asked if since is None else since
        return "-" if moment is None else f"{moment - begin:.1f}"

    def told(self) -> str:
        lines = [
            f"{self.transition}: answered {self.status} after {self.after(self.answered)} s, "
            f"document first seen without the router after {self.after(self.seen)} s, gone (t1) "
            f"after {self.after(self.gone)} s, watched until {self.after(self.over)} s",
            f"  the game answered {sum(self.there)} of {len(self.there)} times; new sessions "
            f"refused {sum(1 for _, code, _ in self.refusals if code == 255)} of "
            f"{len(self.refusals)} times, the port spoke as "
            f"{sorted({knock for _, _, knock in self.refusals})}",
        ]
        for record, kind in zip(self.records, self.kinds(), strict=True):
            since = "-" if self.gone is None else self.after(record.last, self.gone)
            lines.append(
                f"  {record.who:20} {kind:22} last answer after t0 "
                f"{self.after(record.last)} s, after t1 {since} s; ended after t0 "
                f"{self.after(record.ended)} s, unanswered after t0 {self.after(record.failed)} s"
            )
        return "\n".join(lines)


def taken_up(state: str) -> bool:
    """Whether the worker has just taken the finish job up. One first seen past that was taken up at
    a moment nobody noted, and the removal cannot be timed from it."""
    if state == "pending":
        return False
    assert state == "leased", f"the finish job was first seen {state}: the removal cannot be timed"
    return True


def as_recorded(found: Measured) -> None:
    """ADR-0018 has it: every session that was open went on. A void measurement says nothing,
    neither for that nor against it."""
    voided = found.voided()
    assert not voided, f"void, and no answer either way: {voided}\n{found.told()}"
    pairs = zip(found.records, found.kinds(), strict=True)
    other = [f"{record.who}: {kind}" for record, kind in pairs if kind != WENT_ON]
    assert not other, f"not every session went on: {other}; {AGAIN}\n{found.told()}"


def routers(stack: Stack) -> list[str]:
    found: list[str] = json.loads(in_backend(stack, DOCUMENT))
    return found


def transition_on_word(stack: Stack, prepared: dict[str, Any], action: str) -> OnWord:
    """The administrator, logged in, about to send this transition."""
    config = json.dumps({"origin": REQUIRED["GF_FRONTEND_ORIGIN"], "action": action, **prepared})
    backend = stack.container("backend")
    return OnWord(compose.command_in(backend, "python", "-c", ASK, config))


def refused(person: Person, to: Connection) -> tuple[str, int, str]:
    """A new login tried: how `ssh` ended, and who is behind the port."""
    return person.name, person.ssh(to, "id -un").returncode, person.knock(to)


def is_refused(outcome: tuple[str, int, str]) -> bool:
    """`ssh` gives up, and it is the proxy that answers the port and not the game's `sshd`."""
    return outcome[1:] == (255, "proxy")


def sshd_answers(game: str, proxy: str, address: str, port: int) -> bool:
    """Whether `sshd` speaks, in its own container and to the proxy at the address it has there."""
    here = compose.inside(game, "connect", [["127.0.0.1", port]])
    there = compose.beside(proxy, "connect", [[address, port]])
    return all(
        outcome == "said" and text.startswith("SSH-2.0") for outcome, text in [*here, *there]
    )


def measure(
    stack: Stack, asking: OnWord, transition: str, sessions: list[Session],
    people: dict[Person, Connection], there: Callable[[], bool],
) -> Measured:  # fmt: skip
    """One transition, with these sessions open across it. `asking` is ready to send it."""
    watch = Watch(sessions, there)
    try:
        asked, answer, answered = asking.go()
        found = Measured(transition, asked, answered, answer["status"])
        if _until(lambda: not routers(stack), LEAVING_SECONDS):
            found.seen = time.monotonic()
            await_poll(stack, polls(stack))
            assert DECODE_ERROR not in proxy_log(stack), "the proxy refused the document"
            first = [refused(person, to) for person, to in people.items()]
            found.refusals += first
            if all(is_refused(outcome) for outcome in first):
                found.gone = time.monotonic()
                found.over = found.gone + WATCHED_SECONDS
                while (left := found.over - time.monotonic()) > 0:
                    found.refusals += [refused(person, to) for person, to in people.items()]
                    time.sleep(min(BEAT_SECONDS, max(left, 0)))
    finally:
        watch.stop()
    while found.over is not None and time.monotonic() < found.over:
        time.sleep(0.05)
    for session in sessions:
        session.speak()
    found.there = watch.answers
    found.records = [session.record() for session in sessions]
    return found


def _until(done: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True
