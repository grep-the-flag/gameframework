"""What the harness itself promises and no suite shows: how long a call to the agent may take, and
what becomes of an instance the agent is still busy with. Without Docker: the agent's answers are
scripted, and what is looked at is what the harness makes of them."""

import fnmatch
import json
import socket
import subprocess
import sys
from typing import Any

import pytest

from . import harness
from .harness import Stack, remove_instances

BUSY = (503, {"code": "instance_busy"})
GONE = (200, {"state": "removed"})


def stack() -> Stack:
    done = subprocess.CompletedProcess[str]([], 0, "", "")
    return Stack("project", {}, done, "10.0.0.10", "client", {})


# ---------------------------------------------------------------- the time a call may take


@pytest.mark.parametrize(
    ("given", "curl", "margin"),
    [({}, 300, 30), ({"timeout": 615}, 615, 30), ({"timeout": 70, "margin": 5}, 70, 5)],
)
def test_a_call_gets_the_time_it_is_given_and_its_process_a_little_more(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, float], curl: float, margin: float
) -> None:
    """Two limits lie around one call, curl's and the one on the process that runs it. The outer
    one must not end the call first: then nothing would say what the agent answered."""
    ran: list[tuple[tuple[str, ...], float]] = []

    def docker(
        *args: str, check: bool = True, timeout: float = 600
    ) -> subprocess.CompletedProcess[str]:
        ran.append((args, timeout))
        return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True}) + "\n200", "")

    monkeypatch.setattr(harness, "docker", docker)

    assert stack().command("preload_image", {}, **given) == (200, {"ok": True})
    [(args, outer)] = ran
    assert float(args[args.index("--max-time") + 1]) == curl
    assert outer == curl + margin


# ---------------------------------------------------------------- removing instances


class Agent:
    """Answers `remove_instance` as it is told to, the last answer for good."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **answers: list[Any]) -> None:
        self.calls: list[str] = []
        self.times: list[tuple[float, float]] = []
        self.now, self.takes = 1000.0, 0.0  # the clock, and what a call adds to it
        self.turns: list[float] = []  # or what each call adds, one after the other
        self.answers = answers
        monkeypatch.setattr(harness.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(Stack, "command", self.command)
        monkeypatch.setattr(harness.time, "sleep", self.wait)

    def wait(self, seconds: float) -> None:
        """No test waits for an agent that only plays busy; its clock goes on."""
        self.now += seconds

    def command(
        self, name: str, body: dict[str, Any], timeout: float = 300, margin: float = 30
    ) -> Any:
        """A call that takes longer than its process may run is cut there, as the real one is."""
        assert name == "remove_instance"
        instance = body["instance_id"]
        self.calls.append(instance)
        self.times.append((timeout, margin))
        takes = self.turns.pop(0) if self.turns else self.takes
        self.now += min(takes, timeout + margin)
        if takes > timeout + margin:
            raise subprocess.TimeoutExpired("curl", timeout + margin)
        script = self.answers[instance]
        return script.pop(0) if len(script) > 1 else script[0]


def test_every_instance_is_asked_for_once_when_the_agent_removes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, a=[GONE], b=[GONE])

    assert remove_instances(stack(), ["a", "b"], seconds=10) == {}
    assert agent.calls == ["a", "b"]


def test_an_instance_the_agent_is_busy_with_is_asked_for_again_until_it_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, a=[BUSY, BUSY, GONE], b=[GONE])

    assert remove_instances(stack(), ["a", "b"], seconds=10) == {}
    assert agent.calls.count("a") == 3
    assert agent.calls.count("b") == 1  # answered is answered


def test_one_that_stays_busy_is_named_with_the_answer_and_stops_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, a=[BUSY], b=[GONE])

    assert remove_instances(stack(), ["a", "b"]) == {"a": "503 instance_busy"}
    assert agent.calls == ["a", "b"]  # no time given: one question each


def test_an_answer_that_asking_again_cannot_change_is_taken_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, a=[(400, {"code": "invalid_request"})], b=[BUSY, GONE])

    assert remove_instances(stack(), ["a", "b"], seconds=10) == {"a": "400 invalid_request"}
    assert agent.calls == ["a", "b", "b"]  # the other one is still worth asking for


def test_an_agent_that_does_not_answer_is_named_and_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing up after a failure goes on past it: the first failure is what is to be read."""

    def silent(self: Stack, name: str, body: dict[str, Any], **limits: float) -> Any:
        raise subprocess.CalledProcessError(7, "curl")

    monkeypatch.setattr(Stack, "command", silent)

    assert remove_instances(stack(), ["a"]) == {"a": "no answer"}


def test_no_removal_begins_after_the_time_and_one_that_has_begun_gets_all_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """150 s in which to begin, and the worker's time for each: over within 225 s."""
    agent = Agent(monkeypatch, a=[GONE], b=[GONE], c=[GONE], d=[GONE])
    agent.takes, began = 74, agent.now

    unconfirmed = remove_instances(stack(), ["a", "b", "c", "d"], seconds=150)

    assert agent.calls == ["a", "b", "c"]
    assert agent.times == [(70, 5)] * 3  # what the worker gives this command, however late
    assert agent.now - began <= 225
    assert unconfirmed == {"d": "not asked for, the time was up"}


def test_one_that_never_answers_costs_the_time_of_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = Agent(monkeypatch, a=[GONE], b=[GONE], c=[GONE])
    agent.takes, began = 1000, agent.now

    unconfirmed = remove_instances(stack(), ["a", "b", "c"], seconds=150)

    assert agent.calls == ["a", "b"] and agent.now - began <= 225
    assert unconfirmed == {
        "a": "no answer",
        "b": "no answer",
        "c": "not asked for, the time was up",
    }


def test_an_instance_that_stays_busy_is_asked_for_until_the_time_is_up_and_not_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, a=[BUSY])
    agent.takes = 9
    assert remove_instances(stack(), ["a"], seconds=30) == {"a": "503 instance_busy"}
    assert len(agent.calls) == 3


def test_a_last_removal_that_is_not_answered_is_not_followed_by_a_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one that began just before 150 s ends at 224.8: a pause behind it would pass 225."""
    agent = Agent(monkeypatch, a=[GONE], b=[GONE], c=[GONE])
    agent.turns, began = [74.9, 74.9, 1000.0], agent.now

    unconfirmed = remove_instances(stack(), ["a", "b", "c"], seconds=150)

    assert agent.now - began <= 225
    assert unconfirmed == {"c": "no answer"}


# ---------------------------------------------------------------- the fixtures' images


def test_a_push_that_fails_leaves_nothing_of_this_stacks_images_and_all_of_anothers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second fixture's push is cut off: what the first left and what the second had built go,
    without anybody having written them down."""
    mine, other = f"{harness.REGISTRY}/p", f"{harness.REGISTRY}/another/pair-web-main"
    held = {(other, "fixture", "<none>"), (other, "<none>", "sha256:" + "a" * 64)}
    before = set(held)

    def docker(
        *args: str, check: bool = True, timeout: float = 600
    ) -> subprocess.CompletedProcess[str]:
        out = ""
        if args[0] == "build":
            held.add((args[3].removesuffix(":fixture"), "fixture", "<none>"))
        elif args[0] == "push" and "companion" in args[2]:
            raise subprocess.CalledProcessError(1, args)
        elif args[:2] == ("image", "ls"):
            wanted = args[4].removeprefix("reference=")
            found = [image for image in held if fnmatch.fnmatch(image[0], wanted)]
            out = "\n".join(" ".join(image) for image in found)
        elif args[:2] == ("image", "rm"):
            held.difference_update(
                {(r, t, d) for r, t, d in held if args[2] in (f"{r}:{t}", f"{r}@{d}")}
            )
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(harness, "docker", docker)
    monkeypatch.setattr(harness, "wait_for_registry", lambda: None)
    monkeypatch.setattr(harness, "registry_digest", lambda name, tag: "sha256:" + "b" * 64)  # pyright: ignore
    with pytest.raises(subprocess.CalledProcessError):
        harness._fixture_images("p", "p-registry")  # pyright: ignore[reportPrivateUsage]
    held.add((f"{mine}/pair-web-main", "<none>", "sha256:" + "b" * 64))  # and one was preloaded
    assert held > before

    harness.forget_images("p")

    assert held == before


# ---------------------------------------------------------------- the port scan

# Stands in front of the scanner's program: a few ports instead of all, and the first `swallowed`
# tries at one of them get no answer, as when a packet is lost. Every try at it is told.
LOSSY = """\
import asyncio, sys

PORT, SWALLOWED = int(sys.argv.pop()), int(sys.argv.pop())
_open, _tries = asyncio.open_connection, 0


async def open_connection(host, port):
    global _tries
    if port == PORT:
        _tries += 1
        print("try", file=sys.stderr, flush=True)
        if _tries <= SWALLOWED:
            await asyncio.sleep(60)
    return await _open(host, port)


asyncio.open_connection = open_connection
"""


@pytest.mark.parametrize(
    ("swallowed", "found", "tries"),
    [(0, True, 1), (1, True, 2), (9, False, 2)],
    ids=["answers at once", "first try lost", "never answers"],
)
def test_a_port_that_does_not_answer_is_asked_once_more(
    swallowed: int, found: bool, tries: int
) -> None:
    """One lost packet is not a shut port: it would hide one that must not be open."""
    with socket.create_server(("127.0.0.1", 0)) as listening:
        port = listening.getsockname()[1]
        program = harness.SCAN.replace("range(1, 65536)", f"range({port - 1}, {port + 1})")
        done = subprocess.run(
            [sys.executable, "-c", LOSSY + program, '["127.0.0.1"]', str(swallowed), str(port)],
            capture_output=True, text=True, check=True, timeout=60,
        )  # fmt: skip
    assert json.loads(done.stdout) == ([["127.0.0.1", port]] if found else [])
    assert done.stderr.split() == ["try"] * tries


# ---------------------------------------------------------------- a statement psql refuses

PSQL_REFUSAL = (
    'ERROR:  relation "no_such_table" does not exist\nLINE 1: select * from no_such_table'
)


def runs(returncode: int, stdout: str = "", stderr: str = "") -> Any:
    """`subprocess.run` as `docker` calls it, answering as the process would: with `check`, a
    non-zero status raises, carrying what the process printed."""

    def run(command: list[str], *, check: bool, **_: Any) -> subprocess.CompletedProcess[str]:
        done = subprocess.CompletedProcess(command, returncode, stdout, stderr)
        if check and returncode:
            raise subprocess.CalledProcessError(returncode, command, stdout, stderr)
        return done

    return run


def test_a_statement_psql_refuses_raises_with_what_psql_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`CalledProcessError` keeps the process's stderr in an attribute its message leaves out, so a
    failed statement read "returned non-zero exit status 1" and nothing of why. The error raised
    is still one: the callers that catch `CalledProcessError` and read `.stderr` keep working."""
    monkeypatch.setattr(harness.subprocess, "run", runs(1, stderr=PSQL_REFUSAL))

    with pytest.raises(subprocess.CalledProcessError) as raised:
        harness.sql(stack(), "select * from no_such_table")

    assert isinstance(raised.value, harness.PsqlError)
    assert raised.value.returncode == 1
    assert raised.value.stderr == PSQL_REFUSAL
    assert PSQL_REFUSAL in str(raised.value)


def test_a_statement_psql_accepts_returns_its_rows_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harness.subprocess, "run", runs(0, stdout="42\n"))

    assert harness.sql(stack(), "select 42") == "42"


def test_the_read_only_option_and_the_timeout_are_still_passed_to_psql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[list[str], float]] = []

    def run(command: list[str], *, timeout: float, **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append((command, timeout))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(harness.subprocess, "run", run)

    harness.sql(stack(), "select 1", read_only=True, timeout=7)

    [(command, timeout)] = seen
    assert timeout == 7
    assert "PGOPTIONS=-c default_transaction_read_only=on" in command


def test_a_psql_that_outlasts_its_timeout_raises_the_timeout_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 7)

    monkeypatch.setattr(harness.subprocess, "run", run)

    with pytest.raises(subprocess.TimeoutExpired):
        harness.sql(stack(), "select pg_sleep(60)", timeout=7)


def test_another_docker_command_that_fails_stays_a_plain_error_without_stderr_in_its_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the psql path says what the command printed: another command's stderr can carry what
    was passed to it, and the repository's CI logs are public."""
    monkeypatch.setattr(harness.subprocess, "run", runs(1, stderr="secret-looking output"))

    with pytest.raises(subprocess.CalledProcessError) as raised:
        harness.docker("exec", "somewhere", "true")

    assert type(raised.value) is subprocess.CalledProcessError
    assert "secret-looking output" not in str(raised.value)
