"""What the harness itself promises and no suite shows: how long a call to the agent may take, and
what becomes of an instance the agent is still busy with. Without Docker: the agent's answers are
scripted, and what is looked at is what the harness makes of them."""

import json
import subprocess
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


@pytest.mark.parametrize(("given", "curl"), [({}, 300), ({"timeout": 615}, 615)])
def test_a_call_gets_the_time_it_is_given_and_its_process_a_little_more(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, float], curl: float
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
    assert outer > curl


# ---------------------------------------------------------------- removing instances


class Agent:
    """Answers `remove_instance` as it is told to, the last answer for good."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **answers: list[Any]) -> None:
        self.calls: list[str] = []
        self.times: list[float] = []
        self.now, self.takes = 1000.0, 0.0  # the clock, and what a call adds to it
        self.answers = answers
        monkeypatch.setattr(harness.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(Stack, "command", self.command)
        monkeypatch.setattr(harness.time, "sleep", self.wait)

    def wait(self, seconds: float) -> None:
        """No test waits for an agent that only plays busy; its clock goes on."""
        self.now += seconds

    def command(self, name: str, body: dict[str, Any], timeout: float = 300) -> Any:
        assert name == "remove_instance"
        instance = body["instance_id"]
        self.calls.append(instance)
        self.times.append(timeout)
        self.now += self.takes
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

    def silent(self: Stack, name: str, body: dict[str, Any], timeout: float = 300) -> Any:
        raise subprocess.CalledProcessError(7, "curl")

    monkeypatch.setattr(Stack, "command", silent)

    assert remove_instances(stack(), ["a"]) == {"a": "no answer"}


def test_all_removals_together_take_no_longer_than_they_were_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first takes nearly all of the time: the second gets what is left of it, and the third is
    not asked for any more and said not to have been."""
    agent = Agent(monkeypatch, a=[GONE], b=[BUSY], c=[GONE])
    agent.takes = 70

    unconfirmed = remove_instances(stack(), ["a", "b", "c"], seconds=100)

    assert agent.calls == ["a", "b"]
    assert agent.times == [75, 30]  # what the worker gives this command, and what was left
    assert unconfirmed == {"b": "503 instance_busy", "c": "not asked for, the time was up"}


def test_an_instance_that_stays_busy_is_asked_for_until_the_time_is_up_and_not_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(monkeypatch, a=[BUSY])
    agent.takes = 9
    assert remove_instances(stack(), ["a"], seconds=30) == {"a": "503 instance_busy"}
    assert len(agent.calls) == 3
