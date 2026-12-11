"""Task 12 Step 5: the per-team lifecycle over H4 — the real stack, the real routes, the worker as
its own container, a real agent and real containers (M3-Task-Plan.md Task 12; SDK contract §4;
api-surface.md §2.6–§2.8; orchestrator-agent-contract.md §3.4).

One run of two games and three teams is started through the real route, and the tests walk it in
order, each leaving the state the next stands on:

1. a team starts a challenge on `d-life`, a single-container flag game that speaks the whole
   lifecycle, and is provisioned: the time from the route to `active` is measured;
2. a second team's first provision is refused by the game (`422`, permanent), and the failure is
   readable on `GET /minigames` and in the worker's log; the manual retry works;
3. a team is torn down, twice;
4. a team plays `c-pair`, the two-container fixture; its companion is restarted and loses the
   team's marker, the main container answers `404` for the team, and the sweep's re-provision
   brings it back;
5. a game's main container is stopped, and the sweep starts it again.

**What is read where.** The run, the jobs and the rows are read with psql in the database
container; containers with `docker inspect`; what a minigame holds with a call made from inside its
own container, with its own credential file. The application is driven in-process in the backend
container (`TestClient`, the real `app`), like the start tests — its port is not published.

**Measurements.** Printed, and each judged where the plan names a budget (the provision, < 10 s).
"""

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from ..stack.compose_cli import REQUIRED
from .harness import (
    LIFECYCLE_WEB,
    Stack,
    docker,
    in_backend,
    lifecycle_web_manifest,
    pair_flag_manifest,
    prepare_run,
    remove_every_instance,
    set_run_status,
    sql,
    start_through_route,
)

pytestmark = pytest.mark.integration

TEAMS = ["team-a", "team-fail", "team-pair"]
PROVISION_BUDGET_SECONDS = 10.0
# The sweep's interval is 30 s, and a repair is a job after it: a generous bound on the wait.
SWEEP_TIMEOUT_SECONDS = 150.0
POLL_SECONDS = 0.25

# Run inside the backend container as `python - <config>`: one request through the real app as one
# user — the player or the administrator — and what it answered.
CALL = """\
import json, sys

from fastapi.testclient import TestClient

from gameframework.main import app

config = json.loads(sys.argv[1])
with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    def csrf():
        return {"X-CSRF-Token": client.get("/api/v1/auth/csrf").json()["csrf_token"]}

    login = client.post(
        "/api/v1/auth/login", headers=csrf(),
        json={"username": config["username"], "password": config["password"]},
    )
    assert login.status_code == 200, login.text
    headers = csrf() if config["method"] != "GET" else {}
    answer = client.request(config["method"], "/api/v1" + config["path"], headers=headers)
    print(json.dumps({"status": answer.status_code, "body": answer.json()}))
"""

# The player starts a challenge, and the script watches the database for the row to reach one of
# `until` — on one clock, in one process, so that what is measured is the framework's and not
# `docker exec`'s.
START_AND_WAIT = """\
import json, sys, time, uuid

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.play import TeamChallenge
from gameframework.db.session import get_engine
from gameframework.main import app

config = json.loads(sys.argv[1])
team, challenge = uuid.UUID(config["team_id"]), uuid.UUID(config["challenge_id"])
with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    def csrf():
        return {"X-CSRF-Token": client.get("/api/v1/auth/csrf").json()["csrf_token"]}

    login = client.post(
        "/api/v1/auth/login", headers=csrf(),
        json={"username": config["username"], "password": config["password"]},
    )
    assert login.status_code == 200, login.text
    began = time.monotonic()
    answer = client.post(f"/api/v1/challenges/{config['challenge_id']}/start", headers=csrf())
    state = None
    while time.monotonic() - began < config["timeout"]:
        with Session(get_engine()) as db:
            state = db.execute(select(TeamChallenge.state).where(
                TeamChallenge.team_id == team, TeamChallenge.challenge_id == challenge
            )).scalar_one().value
        if state in config["until"]:
            break
        time.sleep(0.05)
    print(json.dumps({
        "status": answer.status_code, "body": answer.json(),
        "seconds": time.monotonic() - began, "state": state,
    }))
"""

# Enqueues a job, as the code that will (a solve, a cancel) does: through `jobs.enqueue`.
ENQUEUE = """\
import json, sys

from sqlalchemy.orm import Session

from gameframework.db.session import get_engine
from gameframework.services import jobs

job_type, key, payload = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
with Session(get_engine()) as db:
    jobs.enqueue(db, job_type, key, payload)
    db.commit()
"""

# Run inside a minigame's own container as `python -c`: one call to its lifecycle endpoint with its
# own management credential, as the worker makes it. Prints the status.
LIFECYCLE_CALL = (
    "import sys, urllib.request, urllib.error\n"
    "token = open('/run/gameframework/management-token').read().strip()\n"
    "request = urllib.request.Request('http://127.0.0.1:8080' + sys.argv[1], method=sys.argv[2],\n"
    "    headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})\n"
    "try:\n"
    "    print(urllib.request.urlopen(request, timeout=5).status)\n"
    "except urllib.error.HTTPError as error:\n"
    "    print(error.code)\n"
)


class World:
    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        remove_every_instance(stack)
        self.prepared = prepare_run(
            stack, [lifecycle_web_manifest(stack.images), pair_flag_manifest(stack.images)], TEAMS
        )
        self.run = self.prepared["run_id"]
        self.team = {p["team"]: p["team_id"] for p in self.prepared["players"]}
        self.player = {p["team"]: p["username"] for p in self.prepared["players"]}
        answered = start_through_route(stack, self.prepared)
        assert answered["status"] == 202, answered
        self.wait(
            lambda: (
                sql(stack, f"select status from event_run where id = '{self.run}'") == "running"
            ),
            "the run to be running",
            timeout=180,
        )
        self.instance = {
            game: sql(
                stack,
                f"select id from minigame_instance where event_run_id = '{self.run}' "
                f"and minigame_id = '{game}'",
            )
            for game in ("d-life", "c-pair")
        }
        self.challenge = {
            game: sql(
                stack,
                "select c.id from challenge c join event_run r on r.event_definition_id = "
                f"c.event_definition_id where r.id = '{self.run}' and c.minigame_id = '{game}'",
            )
            for game in ("d-life", "c-pair")
        }

    # ---------------------------------------------------------------- driving the application

    def config(self, **more: Any) -> str:
        origin = REQUIRED["GF_FRONTEND_ORIGIN"]
        return json.dumps({"origin": origin, "password": self.prepared["password"], **more})

    def admin(self, method: str, path: str) -> dict[str, Any]:
        config = self.config(username=self.prepared["username"], method=method, path=path)
        answer: dict[str, Any] = json.loads(in_backend(self.stack, CALL, config))
        return answer

    def start(self, team: str, game: str, until: list[str]) -> dict[str, Any]:
        config = self.config(
            username=self.player[team],
            team_id=self.team[team],
            challenge_id=self.challenge[game],
            until=until,
            timeout=90,
        )
        answer: dict[str, Any] = json.loads(in_backend(self.stack, START_AND_WAIT, config))
        return answer

    def enqueue(self, job_type: str, game: str, team: str) -> None:
        payload = {
            "event_run_id": self.run,
            "team_id": self.team[team],
            "challenge_id": self.challenge[game],
        }
        in_backend(self.stack, ENQUEUE, job_type, f"{game}:{self.team[team]}", json.dumps(payload))

    # ---------------------------------------------------------------- reading from outside

    def container(self, game: str, role: str = "main") -> str:
        names = docker(
            "ps", "--all", "--filter", f"label=gf.instance={self.instance[game]}",
            "--filter", f"label=gf.role={role}", "--format", "{{.Names}}",
        ).stdout.split()  # fmt: skip
        assert len(names) == 1, names
        return names[0]

    def minigame(self, game: str, method: str, path: str) -> int:
        """The status a minigame's own lifecycle endpoint answers, asked from inside it."""
        out = docker("exec", self.container(game), "python", "-c", LIFECYCLE_CALL, path, method)
        return int(out.stdout.strip())

    def holds(self, game: str, team: str) -> int:
        return self.minigame(game, "GET", f"/internal/status?team_id={self.team[team]}")

    def row(self, team: str, game: str) -> str:
        return sql(
            self.stack,
            "select state from team_challenge where "
            f"team_id = '{self.team[team]}' and challenge_id = '{self.challenge[game]}'",
        )

    def jobs(self, where: str) -> list[dict[str, Any]]:
        """The jobs of this world's run that match `where`. The stack and its database outlive the
        module, so a job another module's run left behind must not be counted."""
        listed = sql(
            self.stack,
            "select coalesce(json_agg(json_build_object('type', job_type, 'state', state, "
            "'attempts', attempts, 'error', last_error, 'payload', payload) "
            f"order by created_at), '[]') from job "
            f"where payload->>'event_run_id' = '{self.run}' and ({where})",
        )
        found: list[dict[str, Any]] = json.loads(listed)
        return found

    def worker_log(self) -> str:
        done = docker("logs", self.stack.container("worker"), check=False)
        return done.stdout + done.stderr

    def wait(
        self, done: Callable[[], bool], what: str, timeout: float = SWEEP_TIMEOUT_SECONDS
    ) -> float:
        began = time.monotonic()
        while not done():
            assert time.monotonic() - began < timeout, f"timed out waiting for {what}"
            time.sleep(POLL_SECONDS)
        return time.monotonic() - began


@pytest.fixture(scope="module")
def world(stack: Stack) -> Iterator[World]:
    for reference in stack.images.values():
        status, answer = stack.command("preload_image", {"image_ref": reference})
        assert status == 200, answer
    built = World(stack)
    yield built
    # The stack as the next module expects to find it: no instance, no running run (a seeded run
    # is refused beside one), and the daemon holding none of the fixtures (test_stack asserts that
    # each arrives through a preload that pulls it).
    remove_every_instance(stack)
    set_run_status(stack, built.run, "finished")
    for reference in stack.images.values():
        docker("image", "rm", reference, check=False)


def test_the_lifecycle_fixture_is_among_the_stacks_images(stack: Stack) -> None:
    assert LIFECYCLE_WEB in stack.images


def test_a_team_is_provisioned_and_the_time_is_within_budget(world: World) -> None:
    answered = world.start("team-a", "d-life", until=["active", "provision_failed"])

    print(f"\nMEASURED challenge start to provisioned: {answered['seconds']:.2f} s")
    assert answered["status"] == 200, answered
    assert answered["state"] == "active", answered
    assert answered["seconds"] < PROVISION_BUDGET_SECONDS
    assert world.holds("d-life", "team-a") == 200  # the game itself holds the team, ready
    [job] = world.jobs(f"job_type = 'provision' and business_key = 'd-life:{world.team['team-a']}'")
    assert job["state"] == "succeeded" and job["attempts"] == 1
    attempts = sql(
        world.stack,
        "select provision_attempts from team_challenge "
        f"where team_id = '{world.team['team-a']}' "
        f"and challenge_id = '{world.challenge['d-life']}'",
    )
    assert attempts == "1"


def test_a_provision_the_game_refuses_is_readable_and_the_manual_retry_works(world: World) -> None:
    refused = world.start("team-fail", "d-life", until=["active", "provision_failed"])

    assert refused["state"] == "provision_failed", refused
    [job] = world.jobs(
        f"job_type = 'provision' and business_key = 'd-life:{world.team['team-fail']}'"
    )
    assert job["state"] == "dead" and "422" in job["error"] and job["attempts"] == 1
    # the operator alert: the worker's log names the team, the challenge and the cause
    alerts = [
        line
        for line in world.worker_log().splitlines()
        if "provision failed, challenge parked" in line
    ]
    assert alerts and world.team["team-fail"] in alerts[-1] and "422" in alerts[-1], alerts
    # and the staff read shows it beside GET /jobs
    listed = world.admin("GET", "/minigames")
    assert listed["status"] == 200, listed
    life = next(i for i in listed["body"]["items"] if i["minigame_id"] == "d-life")
    assert listed["body"]["agent_reachable"] is True
    assert [c["state"] for c in life["containers"]] == ["running"]
    assert [t["team_id"] for t in life["failed_teams"]] == [world.team["team-fail"]]
    assert life["teams"]["provision_failed"] == 1 and life["teams"]["active"] == 1
    assert life["health"] == "healthy"

    retry = f"/minigames/{world.instance['d-life']}/teams/{world.team['team-fail']}/provision-retry"
    retried = world.admin("POST", retry)

    assert retried["status"] == 202, retried
    took = world.wait(lambda: world.row("team-fail", "d-life") == "active", "the retry's provision")
    print(f"\nMEASURED manual retry to provisioned: {took:.2f} s")
    assert world.holds("d-life", "team-fail") == 200
    after = world.admin("GET", "/minigames")["body"]["items"]
    assert next(i for i in after if i["minigame_id"] == "d-life")["failed_teams"] == []
    audited = sql(world.stack, "select count(*) from audit_log where action = 'provision_retried'")
    assert audited == "1"


def test_a_teardown_removes_the_team_and_a_second_one_is_still_a_200(world: World) -> None:
    # What a solve does first: the row leaves `active`, so that the sweep does not bring it back.
    sql(
        world.stack,
        "update team_challenge set state = 'solved', solved_at = now() "
        f"where team_id = '{world.team['team-a']}' "
        f"and challenge_id = '{world.challenge['d-life']}'",
    )
    assert world.holds("d-life", "team-a") == 200  # it is there first

    world.enqueue("teardown", "d-life", "team-a")
    world.wait(
        lambda: [j["state"] for j in world.jobs("job_type = 'teardown'")] == ["succeeded"],
        "the teardown",
        timeout=30,
    )
    assert world.holds("d-life", "team-a") == 404

    world.enqueue("teardown", "d-life", "team-a")
    world.wait(
        lambda: [j["state"] for j in world.jobs("job_type = 'teardown'")] == ["succeeded"] * 2,
        "the second teardown",
        timeout=30,
    )
    assert world.holds("d-life", "team-a") == 404
    log = docker("logs", world.container("d-life"), check=False)
    teardowns = [
        line
        for line in (log.stdout + log.stderr).splitlines()
        if line.startswith("lifecycle /internal/teardown")
    ]
    assert [line.endswith("status=200") for line in teardowns] == [True, True], teardowns


def test_a_recreated_companion_loses_the_team_and_the_sweep_brings_it_back(world: World) -> None:
    answered = world.start("team-pair", "c-pair", until=["active", "provision_failed"])
    assert answered["state"] == "active", answered
    assert world.holds("c-pair", "team-pair") == 200  # main and companion both hold it

    docker("restart", world.container("c-pair", "companion"))
    lost_at = time.monotonic()
    # the companion came back empty, so the main container answers 404 for the team
    world.wait(lambda: world.holds("c-pair", "team-pair") == 404, "the 404", timeout=30)
    assert world.row("team-pair", "c-pair") == "active"  # the framework does not know yet

    def repaired() -> bool:
        found = world.jobs(
            f"job_type = 'provision' and business_key = 'c-pair:{world.team['team-pair']}'"
        )
        return any(j["state"] == "succeeded" and j["payload"].get("repair") for j in found)

    world.wait(repaired, "the sweep's re-provision")
    restored = time.monotonic() - lost_at
    print(f"\nMEASURED companion recreated to the team back in both: {restored:.1f} s")
    assert world.holds("c-pair", "team-pair") == 200
    assert world.row("team-pair", "c-pair") == "active"  # and the row was never touched


def test_a_crashed_game_is_brought_back_by_the_sweep(world: World) -> None:
    main = world.container("d-life")

    def running() -> bool:
        return docker("inspect", "--format", "{{.State.Running}}", main).stdout.strip() == "true"

    assert running()
    docker("stop", main)
    stopped_at = time.monotonic()
    assert not running()  # it was stopped

    world.wait(running, "the sweep to start it")
    down = time.monotonic() - stopped_at
    started = world.jobs("job_type = 'start_instance'")
    assert started and started[-1]["state"] in ("pending", "leased", "succeeded"), started

    def healthy() -> bool:
        health = sql(
            world.stack,
            f"select health from minigame_instance where id = '{world.instance['d-life']}'",
        )
        return health == "healthy"

    world.wait(healthy, "the sweep to record it healthy")
    recorded = time.monotonic() - stopped_at
    print(
        f"\nMEASURED crash: main container down for {down:.1f} s (sweep interval 30 s); "
        f"recorded healthy again after {recorded:.1f} s"
    )
    assert world.minigame("d-life", "GET", "/internal/health") == 200
    # The restarted process came back without its teams; the sweep re-provisions the one the
    # framework still holds `active`.
    world.wait(lambda: world.holds("d-life", "team-fail") == 200, "the team to be put back")
