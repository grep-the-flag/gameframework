"""Which end a run gets, over scripted answers: the ordinary one is enough only when nothing of
the run is left, as the daemon and as the framework's own records say."""

import json
import subprocess
from typing import Any

import pytest

from ..h7.look import Object
from ..harness import Stack
from . import ending
from .ending import end_run

RUN, OTHER = "our-run", "their-run"
STACK = Stack("p", {}, subprocess.CompletedProcess[str]([], 0, "", ""), "10.0.0.10", "c", {})
PREPARED = {"run_id": RUN, "username": "admin", "password": "pw"}
BOX = Object("container", "c1", RUN, "a-game", "main")
THEIRS = Object("container", "c2", OTHER, "a-game", "main")


class World:
    """A stack with one run. What is done to it has the effect the real one has."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.status, self.worker = "running", True
        self.jobs: dict[str, str] = {"start": "succeeded"}
        self.finish_ends_in = "succeeded"
        self.holding = ["i1"]
        self.daemon = [BOX, THEIRS]
        self.unconfirmed: dict[str, str] = {}
        self.did: list[str] = []
        self.now = 1000.0
        for name in ("sql", "objects", "transition_through_route", "in_backend", "clear"):
            monkeypatch.setattr(ending, name, getattr(self, name))
        monkeypatch.setattr(Stack, "compose", lambda _, *args: self.compose(*args))  # pyright: ignore
        monkeypatch.setattr(ending, "last_words", lambda *_: ["--- last words"])  # pyright: ignore
        monkeypatch.setattr(ending.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(ending.time, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        """Time passes, and whoever is at work gets something done."""
        self.now += seconds
        if self.worker and self.jobs.get("finish") == "pending":
            self.jobs["finish"] = self.finish_ends_in
            if self.finish_ends_in == "succeeded":
                self.holding, self.daemon = [], [THEIRS]
        if self.worker and self.status == "created" and self.jobs["start"] == "dead":
            self.holding = [] if BOX not in self.daemon else self.holding  # the sweep

    def sql(self, stack: Stack, statement: str) -> str:
        if statement.startswith("update job"):
            self.did.append("start job parked")
            self.jobs["start"] = "dead"
            return ""
        if "from event_run" in statement:
            return self.status
        if "from minigame_instance" in statement:
            return "\n".join(self.holding)
        [kind] = [kind for kind in ("start", "finish") if f"'{kind}'" in statement]
        return f"{kind}-id" if statement.startswith("select id") else self.jobs.get(kind, "")

    def objects(self) -> list[Object]:
        return self.daemon

    def transition_through_route(self, *_: Any) -> dict[str, Any]:
        self.did.append("finish")
        self.status, self.jobs["finish"] = "finished", "pending"
        return {"status": 200}

    def in_backend(self, stack: Stack, script: str, config: str) -> str:
        path = json.loads(config)["path"]
        self.did.append(path)
        self.jobs["finish"] = "pending"
        if not self.unconfirmed:
            self.finish_ends_in = "succeeded"
        return json.dumps({"status": 202})

    def compose(self, *args: str) -> None:
        assert args[0] == "up" and "--force-recreate" in args, "a stopped worker does not start"
        self.did.append(f"{args[-1]} made anew")
        self.worker = True

    def clear(self, stack: Stack, runs: set[str], unconfirmed: dict[str, str]) -> list[str]:
        self.did.append(f"cleared {sorted(runs)}")
        self.worker = False
        unconfirmed.update(self.unconfirmed)
        if not self.unconfirmed:
            self.daemon = [THEIRS]
        return ["cleared"]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_a_run_that_finishes_and_leaves_nothing_needs_no_clearing_up(world: World) -> None:
    end_run(STACK, PREPARED)
    assert world.did == ["finish"]
    assert world.daemon == [THEIRS]  # another run's is not this one's to mind


def test_a_start_that_failed_and_took_everything_away_is_over(world: World) -> None:
    world.status, world.jobs = "created", {"start": "dead"}
    world.holding, world.daemon = [], []
    end_run(STACK, PREPARED)
    assert world.did == []


def test_a_start_that_is_over_while_an_instance_may_still_come_up_is_cleared_up(
    world: World,
) -> None:
    """The job is dead, no container is to be seen, and a credential is stored: the deploy the agent
    was asked for may yet happen."""
    world.status, world.jobs, world.daemon = "created", {"start": "dead"}, []
    with pytest.raises(AssertionError, match="may still be deployed.*i1"):
        end_run(STACK, PREPARED)
    assert world.did == [f"cleared ['{RUN}']", "start job parked", "worker made anew"]
    assert world.holding == []


def test_a_start_still_at_work_is_parked_before_the_worker_comes_back(world: World) -> None:
    world.status, world.jobs = "created", {"start": "leased"}
    with pytest.raises(AssertionError, match="start job is leased"):
        end_run(STACK, PREPARED)
    assert world.did.index("start job parked") < world.did.index("worker made anew")


def test_a_finish_job_nobody_is_there_for_is_not_waited_for_longer_than_its_time(
    world: World,
) -> None:
    world.worker = False
    with pytest.raises(AssertionError, match="finish job is pending"):
        end_run(STACK, PREPARED)
    assert world.now - 1000 <= ending.FINISH_SECONDS + ending.ORDER_SECONDS + 2
    assert world.holding == []  # it is done once the worker is back


def test_a_dead_finish_job_is_sent_again_the_operators_way(world: World) -> None:
    """The sweep leaves a dead job alone, so nothing else would clear the credentials, and the next
    run's start would be refused."""
    world.finish_ends_in = "dead"
    with pytest.raises(AssertionError, match="finish job is dead"):
        end_run(STACK, PREPARED)
    assert "/jobs/finish-id/retry" in world.did
    assert world.holding == []


def test_what_the_agent_never_confirmed_is_named(world: World) -> None:
    world.finish_ends_in, world.unconfirmed = "dead", {"i1": "503 instance_busy"}
    with pytest.raises(AssertionError) as failure:
        end_run(STACK, PREPARED)
    assert "never confirmed: i1" in str(failure.value)
    assert "still there" in str(failure.value) and "c1" in str(failure.value)
    assert "c2" not in str(failure.value)
