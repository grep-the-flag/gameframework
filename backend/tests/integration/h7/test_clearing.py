"""Clearing up behind a failed run, in the order that leaves nothing of it and takes nothing else:
while the worker runs it can still deploy, while the agent runs it can still be at it, and what
somebody else has on the same daemon is theirs. Everything that would touch the daemon is a
stand-in here; the play-through's mutations are where it is seen to work."""

import ast
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from gameframework.api import forward_auth
from gameframework.services.rewards import (
    _generate_ssh_keypair,  # pyright: ignore[reportPrivateUsage]
)

from .. import harness
from ..harness import Stack
from . import clearing
from .clearing import Images, clear, images_as_they_were, last_words, sweep
from .look import Object, private_lines
from .secret import Secret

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
        self.timeouts: list[float] = []
        self.logs: dict[str, str] = {}  # by the container asked for
        self.errors: dict[str, str] = {}  # what it wrote to its other stream
        self.takes: dict[str, float] = {}  # seconds each command adds to the clock
        self.now = 1000.0  # the clock the clearing up reads
        monkeypatch.setattr(clearing.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(Stack, "container", lambda _, service, timeout=1800: f"the-{service}")  # pyright: ignore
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
        if args[0] == "logs":
            out, err = self.logs.get(args[-1], ""), self.errors.get(args[-1], "")
            return subprocess.CompletedProcess(args, 0, out, err)
        self.timeouts.append(timeout)
        if args[:2] == ("image", "inspect"):
            return subprocess.CompletedProcess(args, 1, "", "Error response: No such image: x")
        self.did.append(args)
        self.now += self.takes.get(args[0], 0)
        if fault and check:
            raise subprocess.CalledProcessError(fault, args, stderr="permission denied")
        if fault:
            return subprocess.CompletedProcess(args, fault, "", "permission denied")
        self.held = [left for left in self.held if left.id != args[-1]]
        return subprocess.CompletedProcess(args, 0, "", "")

    def sql(
        self, stack: Stack, statement: str, *, read_only: bool = False, timeout: float = 600
    ) -> str:
        assert read_only, "clearing up writes no row"
        self.timeouts.append(timeout)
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
    assert max(daemon.timeouts) <= 30  # nothing before the removals can use their time up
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


def test_what_stopping_the_worker_took_comes_off_the_time_for_the_removals(
    daemon: Daemon,
) -> None:
    daemon.takes = {"stop": 20.0}
    clear(STACK, set())
    assert daemon.did[-1] == ("remove", ("i1", "i2"), 130)


def test_what_the_agent_did_not_confirm_is_said_to_be_just_that(daemon: Daemon) -> None:
    daemon.unconfirmed = {"i2": "503 instance_busy"}
    unconfirmed: dict[str, str] = {}

    said = clear(STACK, set(), unconfirmed)

    assert unconfirmed == {"i2": "503 instance_busy"}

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


def access(request: str, status: int | str = 200, client: str = "172.18.0.5:40712") -> str:
    """A line of the API's access log, as uvicorn writes it."""
    return f'INFO:     {client} - "{request} HTTP/1.1" {status} OK'


def spoke(status: int) -> tuple[str, str]:
    """A line that is shown, and how it is shown: each speaker's own status tells them apart."""
    return access("GET /api/v1/health", status), f"GET /api/v1/health {status}"


def test_the_last_words_are_those_of_the_tests_own_games_and_the_stacks_services(
    daemon: Daemon,
) -> None:
    daemon.held = [BOX, THEIR_BOX, NAMELESS, NETWORK]
    daemon.logs = {"c1": spoke(201)[0], "c2": spoke(202)[0], "c3": spoke(203)[0]}
    daemon.logs |= {"the-worker": spoke(204)[0], "the-backend": spoke(205)[0]}

    said = "\n".join(last_words(STACK, {OURS}))

    for status in (201, 204, 205):  # ours, the worker's, the backend's
        assert spoke(status)[1] in said
    assert spoke(202)[1] not in said and spoke(203)[1] not in said


def test_before_a_run_is_known_only_the_services_have_last_words(daemon: Daemon) -> None:
    daemon.held, daemon.rows = [BOX, THEIR_BOX], None
    daemon.logs = {"c1": spoke(201)[0], "c2": spoke(202)[0]}

    said = last_words(STACK, set())

    assert [line.split("\n")[0] for line in said] == ["--- worker", "--- backend"]


def test_a_run_the_database_names_has_last_words_too(daemon: Daemon) -> None:
    daemon.logs = {"c1": spoke(201)[0]}
    assert spoke(201)[1] in "\n".join(last_words(STACK, set()))


KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEsynthetic\n"
    + "Ab" * 35
    + "\n-----END OPENSSH PRIVATE KEY-----"
)
FLAG = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"


# What a run holds, in the shapes the framework makes them: a password a walk chooses, an access
# code (8 characters of the unambiguous alphabet, which may be digits alone), a flag, the session's
# and the pre-session's cookie, and a password that looks like an id.
HELD = {
    "a password": "a password of anna",
    "an access code": "Ab3kZ9qL",
    "an access code of digits": "23456789",
    "a flag": FLAG,
    "a session cookie": "kq0Yv3nD8sLr2xTg5bWcJh7mPzAeUf4iRo1aQt9yXlM",
    "a pre-session cookie": "9f1c2b7a4d8e4f0ab3c5d6e7f8091a2b",
    "a password shaped as an id": "3f2b1c9e-8a7d-4c6b-9e0f-1a2b3c4d5e6f",
}


def planted(value: str) -> list[str]:
    """`value` where a log could carry it: in a line of its own, and in every part of every shape
    of line that is shown."""
    return [
        value,
        f"solved with {value}",
        access(f"GET /api/v1/{value}", 404),
        access(f"GET /api/v1/health?code={value}"),
        access(f"POST /api/v1/challenges/{value}/flag"),
        access("GET /api/v1/health", client=value),
        access(f"{value} /api/v1/health"),
        access("GET /api/v1/health", status=value),
        f"forward-auth denied: {value}",
        f"INFO:gameframework.worker:worker {value} ran a {value} job: state={value} attempts=1",
        f"INFO:gameframework.worker:worker w ran a start job: state=dead attempts={value}",
        f"INFO:gameframework.worker:worker w ran a start job: state={value} attempts=1",
        "Traceback (most recent call last):",
        f'  File "/app/src/gameframework/{value}.py", line 3, in run',
        f'  File "/app/src/gameframework/worker.py", line {value}, in run',
        f'  File "/app/src/gameframework/worker.py", line 3, in {value}',
        f'  File "/{value}/gameframework/worker.py", line 3, in run',
        f"    password = {value!r}",
        f"ValueError: {value}",
        f"{value}: refused",
        f"{value}Error: refused",
        f"builtins.{value}: refused",
        f"sqlalchemy.exc.{value}: refused",
    ]


def test_nothing_the_run_holds_is_in_the_last_words(daemon: Daemon) -> None:
    values = dict(HELD)
    lines = [KEY, f"record {json.dumps({'private_key': KEY})}"]
    for value in [*values.values(), *KEY.splitlines()]:
        lines += planted(value)
    daemon.logs = {"c1": "\n".join(lines)}
    daemon.errors = {"the-backend": "\n".join(lines)}
    daemon.logs["the-worker"] = "\n".join(lines)
    parts = [*values.values(), *(line for line in KEY.splitlines() if "-----" not in line)]
    assert all(part in daemon.logs["c1"] for part in parts)  # there to be found

    said = "\n".join(last_words(STACK, {OURS}))

    survived = [part for part in parts if part in said]
    assert survived == []


def test_each_shape_of_line_that_is_admitted_is_shown_rebuilt(daemon: Daemon) -> None:
    daemon.held = []  # no game: the two services alone
    daemon.logs = {
        "the-backend": "\n".join(
            [
                access("POST /api/v1/challenges/0b5c/flag?x=1", 422),
                access("GET /internal/traefik-config"),
                access("GET /internal/forward-auth", 403),
                access("GET /favicon.ico", 404),
                "something said in words of its own",
                "Traceback (most recent call last):",
                '  File "/app/src/gameframework/services/jobs.py", line 12, in run_once',
                '  File "/app/.venv/lib/python3.12/site-packages/x/y.py", line 1, in z',
                "gameframework.services.jobs.PermanentJobError: the manifest is invalid",
            ]
        ),
        "the-worker": "INFO:gameframework.worker:worker w-1 ran a provision job: "
        "state=succeeded attempts=1",
    }
    daemon.errors = {
        "the-backend": "\n".join(
            [
                "forward-auth denied: no_active_challenge",
                "KeyError: 'x'",
                "sqlalchemy.exc.IntegrityError: (psycopg.errors.UniqueViolation) duplicate",
            ]
        )
    }

    said = last_words(STACK, set())

    assert said == [
        "--- worker\nran a provision job: state=succeeded attempts=1",
        "--- backend\n"
        "POST /api/v1/challenges/{challenge_id}/flag 422\n"
        "GET /internal/traefik-config 200\n"
        "GET /internal/forward-auth 403\n"
        "GET <other path> 404\n"
        "Traceback (most recent call last):\n"
        "  gameframework/services/jobs.py line 12\n"
        "gameframework.services.jobs.PermanentJobError\n"
        "forward-auth denied: no_active_challenge\n"
        "KeyError\n"
        "sqlalchemy.exc.IntegrityError\n"
        "(2 other lines withheld)",
    ]


def test_every_reason_forward_auth_denies_with_is_one_that_is_shown() -> None:
    tree = ast.parse(Path(forward_auth.__file__).read_text())
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    returned = {
        node.value.value
        for node in ast.walk(functions["_authorize"])
        if isinstance(node, ast.Return)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }
    assert returned == set(clearing.DENIED_BECAUSE)


def test_logs_that_cannot_be_read_do_not_keep_anybody_from_clearing_up(daemon: Daemon) -> None:
    broken = subprocess.CalledProcessError(1, "docker")
    daemon.fails = {"objects": broken, "logs": broken}
    said = last_words(STACK, {OURS})
    assert [line.split(":")[0] for line in said] == ["--- the games", "--- worker", "--- backend"]


# ---------------------------------------------------------------- once it is down


def test_what_is_left_of_the_tests_runs_goes_containers_first(daemon: Daemon) -> None:
    """A network with a container on it is not removed."""
    said = sweep("p", {OURS}, Images([]))

    assert daemon.did == REMOVED
    assert said[0] == "the stack is down"
    assert len(said) == 3 and "c1" in said[1] and "n1" in said[2]


def test_what_somebody_else_has_on_the_daemon_is_named_and_left(daemon: Daemon) -> None:
    """Their stack came up, or their event began, after the test had looked for others."""
    daemon.held = [THEIR_NETWORK, NETWORK, NAMELESS, THEIR_BOX, BOX]

    said = sweep("p", {OURS}, Images([]))

    assert daemon.did == REMOVED
    assert daemon.held == [THEIR_NETWORK, NAMELESS, THEIR_BOX]
    for theirs in daemon.held:
        [line] = [line for line in said if theirs.id in line]
        assert "left" in line and "not this test's" in line


def test_without_a_run_to_call_its_own_the_test_removes_nothing(daemon: Daemon) -> None:
    """A stack that never came up has made none, whatever is on the daemon."""
    daemon.held = [THEIR_NETWORK, THEIR_BOX]

    said = sweep(None, set(), Images([]))

    assert daemon.did == []
    assert "never came up" in said[0]
    assert len(said) == 3


def test_beside_a_stack_that_is_not_down_nothing_is_removed_and_everything_named(
    daemon: Daemon,
) -> None:
    """Whoever is still there may still be creating (plan, "On the review's last round")."""
    daemon.stack_left = "p-agent-1\np-db-1\n"
    daemon.held = [NETWORK, BOX, THEIR_BOX]

    said = sweep("p", {OURS}, Images([]))

    assert "not down" in said[0] and "p-agent-1" in said[0] and "p-db-1" in said[0]
    assert daemon.did == []
    for found in (NETWORK, BOX, THEIR_BOX):
        [line] = [line for line in said if f" {found.id} " in line]
        assert "removed with docker" not in line


def test_a_daemon_that_does_not_say_is_not_taken_for_a_stack_that_is_down(daemon: Daemon) -> None:
    daemon.fails["ps"] = subprocess.CalledProcessError(1, "docker")
    said = sweep("p", {OURS}, Images([]))
    assert "not known" in said[0]
    assert daemon.did == []


def test_a_daemon_that_lists_nothing_is_said_so_and_nothing_is_removed(daemon: Daemon) -> None:
    daemon.fails["objects"] = subprocess.CalledProcessError(1, "docker")
    said = sweep("p", {OURS}, Images([]))
    assert "not known" in said[-1]
    assert daemon.did == []


def test_something_of_ours_that_will_not_go_is_a_failure_of_its_own(daemon: Daemon) -> None:
    daemon.fails["rm"] = 1
    with pytest.raises(AssertionError, match="c1"):
        sweep("p", {OURS}, Images([]))


def test_nothing_left_is_nothing_to_say(daemon: Daemon) -> None:
    daemon.held = []
    assert sweep("p", {OURS}, Images([])) == ["the stack is down"]
    assert daemon.did == []


# ---------------------------------------------------------------- the images


def test_images_the_test_brought_go_again_even_if_clearing_up_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did: list[tuple[str, ...]] = []

    def docker(*args: str, check: bool = True, timeout: float = 600) -> Any:
        did.append(args)
        if args[-1] == "here-before":
            return subprocess.CompletedProcess(args, 0, "[{}]", "")
        return subprocess.CompletedProcess(args, 1, "[]", "Error response: No such image: x")

    monkeypatch.setattr(clearing, "docker", docker)
    with pytest.raises(RuntimeError), images_as_they_were(["here-before", "pulled"]):
        did.clear()
        raise RuntimeError("the last look failed")
    assert did == [("image", "rm", "pulled")]


@pytest.mark.parametrize(
    "answer",
    [
        subprocess.CompletedProcess(("x",), 1, "", "Cannot connect to the Docker daemon"),
        subprocess.TimeoutExpired("docker", 600),
    ],
    ids=["no daemon", "no answer"],
)
def test_an_image_whose_presence_is_not_known_stays(
    monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    did: list[tuple[str, ...]] = []

    def docker(*args: str, check: bool = True, timeout: float = 600) -> Any:
        did.append(args)
        if args[:2] == ("image", "inspect"):
            if isinstance(answer, Exception):
                raise answer
            return answer
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(clearing, "docker", docker)
    with images_as_they_were(["perhaps-here"]):
        pass
    assert [args for args in did if args[:2] == ("image", "rm")] == []


# ---------------------------------------------------------------- the last round's review


def test_beside_a_stack_that_is_not_down_no_image_is_removed_either(daemon: Daemon) -> None:
    daemon.stack_left = "p-agent-1\n"

    with images_as_they_were(["pulled"]) as images:
        said = sweep("p", {OURS}, images)

    assert daemon.did == []
    assert any("pulled" in line and "left" in line for line in said)


def test_nothing_is_said_to_be_removed_that_the_test_did_not_remove(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody else took it between the two looks, while removing was not allowed."""
    daemon.stack_left = "p-agent-1\n"
    looks = iter([[BOX], []])
    monkeypatch.setattr(clearing, "objects", lambda: next(looks))

    said = sweep("p", {OURS}, Images([]))

    assert [line for line in said if "removed" in line] == []


def test_the_lookup_of_the_worker_is_given_no_more_than_the_other_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = Stack.container
    Daemon(monkeypatch)
    monkeypatch.setattr(Stack, "container", real)
    asked: list[float] = []

    def compose(*args: str, timeout: float, **kwargs: Any) -> Any:
        asked.append(timeout)
        raise subprocess.TimeoutExpired("compose", timeout)

    monkeypatch.setattr(harness, "compose", compose)

    said = clear(STACK, set())

    assert asked and max(asked) <= 30
    assert "not stopped" in said[0]


def test_no_line_of_a_key_as_the_framework_makes_it_survives_in_a_log(daemon: Daemon) -> None:
    lines = private_lines(Secret(_generate_ssh_keypair()["private_key"]))
    daemon.logs = {"c1": "".join(f"said {line.value} and more\n" for line in lines)}

    said = "\n".join(last_words(STACK, {OURS}))

    survived = [number for number, line in enumerate(lines) if line.value in said]
    assert survived == []
