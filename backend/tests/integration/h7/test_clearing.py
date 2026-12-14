"""Clearing up behind a failed run, in the order that leaves nothing: while the worker runs it can
still deploy, and while the agent runs it can still be at it. Everything that would touch the
daemon is a stand-in here; the play-through's mutations are where it is seen to work."""

import subprocess
from typing import Any

import pytest

from ..harness import Stack
from . import clearing
from .clearing import clear, sweep
from .look import Object

STACK = Stack("p", {}, subprocess.CompletedProcess[str]([], 0, "", ""), "10.0.0.10", "c", {})
BOX = Object("container", "c1", "run", "a-game", "main")
NETWORK = Object("network", "n1", "run", "a-game", "mgmt")


class Daemon:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, unconfirmed: dict[str, str]) -> None:
        self.did: list[Any] = []
        self.held = [NETWORK, BOX]
        self.unconfirmed = unconfirmed
        self.rows = "i1\ni2"
        monkeypatch.setattr(Stack, "container", self.container)
        for name in ("docker", "sql", "remove_instances"):
            monkeypatch.setattr(clearing, name, getattr(self, name))
        monkeypatch.setattr(clearing, "objects", lambda: list(self.held))

    def container(self, service: str) -> str:
        return f"the-{service}"

    def docker(self, *args: str, check: bool = True, timeout: float = 600) -> Any:
        self.did.append(args)
        self.held = [left for left in self.held if left.id != args[-1]]
        return subprocess.CompletedProcess(args, 0, "", "")

    def sql(self, stack: Stack, statement: str, *, read_only: bool = False) -> str:
        assert read_only, "clearing up writes no row"
        if not self.rows:
            raise subprocess.CalledProcessError(1, "psql")
        return self.rows

    def remove_instances(
        self, stack: Stack, instances: list[str], seconds: float = 0
    ) -> dict[str, str]:
        self.did.append(("remove", tuple(instances), seconds))
        return self.unconfirmed


def test_the_worker_is_stopped_before_anything_is_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = Daemon(monkeypatch, {})

    said = clear(STACK)

    assert daemon.did == [("stop", "the-worker"), ("remove", ("i1", "i2"), 150)]
    assert any("i1" in line and "removed" in line for line in said)
    assert any("i2" in line and "removed" in line for line in said)


def test_what_the_agent_did_not_confirm_is_said_to_be_just_that(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Daemon(monkeypatch, {"i2": "503 instance_busy"})

    said = clear(STACK)

    assert [line for line in said if "i1" in line and "not confirmed" in line] == []
    [unsure] = [line for line in said if "i2" in line]
    assert "not confirmed" in unsure and "instance_busy" in unsure


def test_a_database_that_is_gone_stops_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = Daemon(monkeypatch, {})
    daemon.rows = ""

    said = clear(STACK)

    assert daemon.did == [("stop", "the-worker")]
    assert any("database" in line for line in said)


def test_what_is_left_after_the_stack_goes_containers_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A network with a container on it is not removed."""
    daemon = Daemon(monkeypatch, {})

    said = sweep()

    assert daemon.did == [("rm", "--force", "--volumes", "c1"), ("network", "rm", "n1")]
    assert len(said) == 2 and "c1" in said[0] and "n1" in said[1]


def test_something_that_will_not_go_is_a_failure_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Daemon(monkeypatch, {})
    monkeypatch.setattr(clearing, "objects", lambda: [BOX])
    with pytest.raises(AssertionError, match="c1"):
        sweep()


def test_nothing_left_is_nothing_to_say(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = Daemon(monkeypatch, {})
    daemon.held = []
    assert sweep() == []
    assert daemon.did == []
