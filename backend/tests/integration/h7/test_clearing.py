"""Clearing up behind a failed run, in the order that leaves nothing of it and takes nothing else:
while the worker runs it can still deploy, while the agent runs it can still be at it, and what
somebody else has on the same daemon is theirs. Everything that would touch the daemon is a
stand-in here; the play-through's mutations are where it is seen to work."""

import subprocess
from typing import Any

import pytest

from ..harness import Stack
from . import clearing
from .clearing import clear, images_as_they_were, last_words, sweep
from .look import Object

STACK = Stack("p", {}, subprocess.CompletedProcess[str]([], 0, "", ""), "10.0.0.10", "c", {})
OURS, THEIRS = "our-run", "their-run"
BOX = Object("container", "c1", OURS, "a-game", "main")
NETWORK = Object("network", "n1", OURS, "a-game", "mgmt")
THEIR_BOX = Object("container", "c2", THEIRS, "a-game", "main")
THEIR_NETWORK = Object("network", "n2", THEIRS, "a-game", "mgmt")
NAMELESS = Object("container", "c3", "", "", "")
REMOVED = [("rm", "--force", "--volumes", "c1"), ("network", "rm", "n1")]


class Daemon:
    """What is asked of the daemon, the database and the agent, and what they say."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.did: list[Any] = []
        self.held = [NETWORK, BOX]
        self.unconfirmed: dict[str, str] = {}
        self.rows: dict[str, str] | None = {"minigame_instance": "i1\ni2", "event_run": OURS}
        self.stack_left = ""
        self.fails: dict[str, Exception | int] = {}  # by the first word of the command
        monkeypatch.setattr(Stack, "container", lambda _, service: f"the-{service}")  # pyright: ignore
        for name in ("docker", "sql", "remove_instances", "objects"):
            monkeypatch.setattr(clearing, name, getattr(self, name))

    def objects(self) -> list[Object]:
        if isinstance(fault := self.fails.get("objects"), Exception):
            raise fault
        return list(self.held)

    def docker(self, *args: str, check: bool = True, timeout: float = 600) -> Any:
        fault = self.fails.get(args[0], 0)
        if isinstance(fault, Exception):
            raise fault
        if args[0] == "ps":
            assert "label=com.docker.compose.project=p" in args
            return subprocess.CompletedProcess(args, 0, self.stack_left, "")
        self.did.append(args)
        if fault and check:
            raise subprocess.CalledProcessError(fault, args, stderr="permission denied")
        if fault:
            return subprocess.CompletedProcess(args, fault, "", "permission denied")
        self.held = [left for left in self.held if left.id != args[-1]]
        return subprocess.CompletedProcess(args, 0, "", "")

    def sql(self, stack: Stack, statement: str, *, read_only: bool = False) -> str:
        assert read_only, "clearing up writes no row"
        if self.rows is None:
            raise subprocess.CalledProcessError(1, "psql")
        [table] = [table for table in self.rows if table in statement]
        return self.rows[table]

    def remove_instances(
        self, stack: Stack, instances: list[str], seconds: float | None = None
    ) -> dict[str, str]:
        self.did.append(("remove", tuple(instances), seconds))
        return self.unconfirmed


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Daemon:
    return Daemon(monkeypatch)


# ---------------------------------------------------------------- while the stack is there


def test_the_worker_is_stopped_before_anything_is_removed(daemon: Daemon) -> None:
    said = clear(STACK, set())

    assert daemon.did == [("stop", "the-worker"), ("remove", ("i1", "i2"), 150)]
    assert said[0] == "the worker was stopped"
    assert any("i1" in line and "removed" in line for line in said)
    assert any("i2" in line and "removed" in line for line in said)


@pytest.mark.parametrize(
    "fault",
    [1, subprocess.TimeoutExpired("docker", 600)],
    ids=["refused", "never came back"],
)
def test_a_worker_that_was_not_stopped_is_not_said_to_be(daemon: Daemon, fault: Any) -> None:
    daemon.fails["stop"] = fault

    said = clear(STACK, set())

    assert "the worker was stopped" not in said
    assert "not stopped" in said[0]
    assert daemon.did[-1] == ("remove", ("i1", "i2"), 150)  # the rest is done all the same


def test_what_the_agent_did_not_confirm_is_said_to_be_just_that(daemon: Daemon) -> None:
    daemon.unconfirmed = {"i2": "503 instance_busy"}

    said = clear(STACK, set())

    assert [line for line in said if "i1" in line and "not confirmed" in line] == []
    [unsure] = [line for line in said if "i2" in line]
    assert "not confirmed" in unsure and "instance_busy" in unsure


def test_the_runs_the_stacks_database_names_are_the_tests_own(daemon: Daemon) -> None:
    runs = {"one-a-route-answered"}
    clear(STACK, runs)
    assert runs == {"one-a-route-answered", OURS}


def test_a_database_that_is_gone_stops_nothing_and_takes_no_run_away(daemon: Daemon) -> None:
    daemon.rows = None
    runs = {OURS}

    said = clear(STACK, runs)

    assert daemon.did == [("stop", "the-worker")]
    assert any("database" in line for line in said)
    assert runs == {OURS}


def test_logs_that_cannot_be_read_do_not_keep_anybody_from_clearing_up(daemon: Daemon) -> None:
    broken = subprocess.CalledProcessError(1, "docker")
    daemon.fails = {"objects": broken, "logs": broken}
    said = last_words(STACK)
    assert [line.split(":")[0] for line in said] == ["--- the games", "--- worker", "--- backend"]


# ---------------------------------------------------------------- once it is down


def test_what_is_left_of_the_tests_runs_goes_containers_first(daemon: Daemon) -> None:
    """A network with a container on it is not removed."""
    said = sweep("p", {OURS})

    assert daemon.did == REMOVED
    assert said[0] == "the stack is down"
    assert len(said) == 3 and "c1" in said[1] and "n1" in said[2]


def test_what_somebody_else_has_on_the_daemon_is_named_and_left(daemon: Daemon) -> None:
    """Their stack came up, or their event began, after the test had looked for others."""
    daemon.held = [THEIR_NETWORK, NETWORK, NAMELESS, THEIR_BOX, BOX]

    said = sweep("p", {OURS})

    assert daemon.did == REMOVED
    assert daemon.held == [THEIR_NETWORK, NAMELESS, THEIR_BOX]
    for theirs in daemon.held:
        [line] = [line for line in said if theirs.id in line]
        assert "left" in line and "not this test's" in line


def test_without_a_run_to_call_its_own_the_test_removes_nothing(daemon: Daemon) -> None:
    """A stack that never came up has made none, whatever is on the daemon."""
    daemon.held = [THEIR_NETWORK, THEIR_BOX]

    said = sweep(None, set())

    assert daemon.did == []
    assert "never came up" in said[0]
    assert len(said) == 3


def test_a_stack_that_is_not_down_is_not_said_to_be(daemon: Daemon) -> None:
    daemon.stack_left = "p-agent-1\np-db-1\n"
    said = sweep("p", {OURS})
    assert "not down" in said[0] and "p-agent-1" in said[0] and "p-db-1" in said[0]
    assert daemon.did == REMOVED


def test_a_daemon_that_does_not_say_is_not_taken_for_a_stack_that_is_down(daemon: Daemon) -> None:
    daemon.fails["ps"] = subprocess.CalledProcessError(1, "docker")
    assert "not known" in sweep("p", {OURS})[0]


def test_something_of_ours_that_will_not_go_is_a_failure_of_its_own(daemon: Daemon) -> None:
    daemon.fails["rm"] = 1
    with pytest.raises(AssertionError, match="c1"):
        sweep("p", {OURS})


def test_nothing_left_is_nothing_to_say(daemon: Daemon) -> None:
    daemon.held = []
    assert sweep("p", {OURS}) == ["the stack is down"]
    assert daemon.did == []


# ---------------------------------------------------------------- the images


def test_images_the_test_brought_go_again_even_if_clearing_up_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did: list[tuple[str, ...]] = []

    def docker(*args: str, check: bool = True, timeout: float = 600) -> Any:
        did.append(args)
        return subprocess.CompletedProcess(args, 0 if args[-1] == "here-before" else 1, "", "")

    monkeypatch.setattr(clearing, "docker", docker)
    with pytest.raises(RuntimeError), images_as_they_were(["here-before", "pulled"]):
        did.clear()
        raise RuntimeError("the last look failed")
    assert did == [("image", "rm", "pulled")]
