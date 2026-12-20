"""Which end a run gets, over scripted answers: the ordinary one is enough only when nothing of
the run is left, as the daemon and as the framework's own records say."""

import json
import subprocess
from dataclasses import dataclass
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
        monkeypatch.setattr(Stack, "compose", lambda _, *a, **k: self.compose(*a, **k))  # pyright: ignore
        monkeypatch.setattr(ending, "last_words", self.last_words)
        self.recreate_takes = 0.0
        self.cleared_at = 0.0
        self.timeouts: list[float] = []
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

    def last_words(self, stack: Stack, runs: set[str]) -> list[str]:
        self.did.append("last words")
        return ["--- last words"]

    def sql(self, stack: Stack, statement: str, *, timeout: float = 600) -> str:
        self.timeouts.append(timeout)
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

    def transition_through_route(self, *_: Any, timeout: float = 120) -> dict[str, Any]:
        self.timeouts.append(timeout)
        self.did.append("finish")
        self.status, self.jobs["finish"] = "finished", "pending"
        return {"status": 200}

    def in_backend(self, stack: Stack, script: str, config: str, *, timeout: float = 120) -> str:
        self.timeouts.append(timeout)
        path = json.loads(config)["path"]
        self.did.append(path)
        self.jobs["finish"] = "pending"
        if not self.unconfirmed:
            self.finish_ends_in = "succeeded"
        return json.dumps({"status": 202})

    def compose(self, *args: str, timeout: float = 1800) -> None:
        assert args[0] == "up" and "--force-recreate" in args, "a stopped worker does not start"
        self.timeouts.append(timeout)
        if self.recreate_takes > timeout:
            self.now += timeout
            raise subprocess.TimeoutExpired(args, timeout)
        self.now += self.recreate_takes
        self.did.append(f"{args[-1]} made anew")
        self.worker = True

    def clear(self, stack: Stack, runs: set[str], unconfirmed: dict[str, str]) -> list[str]:
        self.did.append(f"cleared {sorted(runs)}")
        self.cleared_at = self.now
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
    assert world.did == ["last words", f"cleared ['{RUN}']", "start job parked", "worker made anew"]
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


@dataclass
class Session:
    testsfailed: int = 0


@pytest.mark.parametrize(
    ("meanwhile", "raised", "failed"),
    [(0, None, False), (1, None, True), (0, AssertionError, True)],
    ids=["all passed", "a test failed", "the setting up failed"],
)
def test_the_release_of_a_run_knows_whether_something_failed(
    monkeypatch: pytest.MonkeyPatch, meanwhile: int, raised: type[BaseException] | None,
    failed: bool,
) -> None:  # fmt: skip
    ended: list[bool] = []

    def end_run(stack: Stack, prepared: dict[str, Any], failed: bool = False) -> None:
        ended.append(failed)

    monkeypatch.setattr(ending, "end_run", end_run)
    session = Session(testsfailed=3)  # earlier modules may have failed: that is not this run's
    release = ending.ends_run(STACK, PREPARED, session)
    session.testsfailed += meanwhile

    assert not release(raised, None, None)  # it suppresses nothing
    assert ended == [failed]


def test_a_failed_test_has_the_logs_collected_before_anything_is_removed(world: World) -> None:
    end_run(STACK, PREPARED, failed=True)
    assert world.did == ["last words", "finish"]


def test_the_logs_are_collected_once_where_the_end_fails_too(world: World) -> None:
    world.status, world.jobs = "created", {"start": "leased"}
    with pytest.raises(AssertionError):
        end_run(STACK, PREPARED, failed=True)
    assert world.did.count("last words") == 1
    assert world.did.index("last words") == 0


def test_the_whole_of_putting_the_stack_in_order_keeps_within_its_time(world: World) -> None:
    """M3 Task 18, Clearing up: sixty seconds more, the worker made anew included, and not sixty
    for the last look."""
    world.worker, world.finish_ends_in, world.recreate_takes = False, "pending", 50.0
    with pytest.raises(AssertionError, match="finish job is pending"):
        end_run(STACK, PREPARED)
    assert world.now - world.cleared_at <= ending.ORDER_SECONDS + 1
    assert min(world.timeouts[-3:]) <= 10, world.timeouts[-3:]


def test_a_worker_that_takes_longer_than_the_whole_time_is_cut_off_and_named(
    world: World,
) -> None:
    world.worker, world.finish_ends_in, world.recreate_takes = False, "pending", 90.0
    with pytest.raises(AssertionError, match="the stack was not put in order"):
        end_run(STACK, PREPARED)
    assert world.now - world.cleared_at <= ending.ORDER_SECONDS + 1


def test_what_the_agent_never_confirmed_is_named(world: World) -> None:
    world.finish_ends_in, world.unconfirmed = "dead", {"i1": "503 instance_busy"}
    with pytest.raises(AssertionError) as failure:
        end_run(STACK, PREPARED)
    assert "never confirmed: i1" in str(failure.value)
    assert "still there" in str(failure.value) and "c1" in str(failure.value)
    assert "c2" not in str(failure.value)
