"""Task 13 Step 4: a real callback over H4 — the real stack, the worker as its own container, the
callback ingress, a real agent and a real game (M3-Task-Plan.md Task 13; api-surface.md §2.9; SDK
contract §4.3, §5.3; orchestrator-agent-contract.md §3).

One run of one callback game and two teams is started through the real route; team A starts the
game and is provisioned by the worker, and the tests walk it in order, each leaving the state the
next stands on:

1. **The game was handed a callback it can use, and the key ruling holds live.** Its callback is
   the ingress's plain-HTTP URL and a token; its image holds no CA certificate. The token was
   minted by the **worker**, which reads the signing key from a volume it mounts read-only: the
   mount is read-only, the key file's mode and both processes' uids are what they are, a write
   from the worker is refused by the kernel, and the volume's files are as they were.
2. **The player reaches the game through the proxy** while the challenge is active.
3. **The game solves.** Its first report is sent and its answer is lost: the game never reads it.
   The solve is nevertheless committed — the row is solved, one award is written, the teardown job
   runs — and **access at the proxy is gone**, asked of the proxy straight after. The game's retry,
   made after its team was torn down, is the same `200 {"state": "solved"}`, and the ledger still
   holds one award.

No token, and nothing shaped like one, is in any container's log.

**What is read where.** The run, the jobs and the rows with psql in the database container; the
volume and the mounts with `docker exec` and `docker inspect`; the game with calls made from inside
its own container, with its own credential file. The application is driven in-process in the
backend container, like the lifecycle suite — its port is not published. The player's request goes
over TLS to the proxy from a client on the player network.

**Measurements.** Printed: the time from the lost response to the committed solve, from the
callback to the proxy's refusal, and the whole module's.
"""

import base64
import json
import re
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from ..stack.compose_cli import REQUIRED
from .harness import (
    CALLBACK_WEB,
    Player,
    Stack,
    await_poll,
    callback_web_manifest,
    docker,
    in_backend,
    player_network,
    polls,
    prepare_run,
    remove_every_instance,
    set_run_status,
    sql,
    start_through_route,
)
from .test_provisioning_lifecycle import START_AND_WAIT

pytestmark = pytest.mark.integration

TEAMS = ["team-a", "team-b"]
GAME = "e-callback"
VOLUME = "/var/lib/gameframework"
KEY_FILE = f"{VOLUME}/session-signing.key"
POINTS = 10
POLL_SECONDS = 0.2
SOLVE_TIMEOUT_SECONDS = 30.0
PROVISION_TIMEOUT_SECONDS = 90.0
# Anything shaped like a JWT: three base64url segments, the first an encoded `{"`.
JWT_SHAPE = re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}")

# Run inside a minigame's own container as `python -c <this> <path> <method>`: one call to its
# endpoint with its own management credential, printing the status and the body.
GAME_CALL = (
    "import json, sys, urllib.request, urllib.error\n"
    "token = open('/run/gameframework/management-token').read().strip()\n"
    "request = urllib.request.Request('http://127.0.0.1:8080' + sys.argv[1], method=sys.argv[2],\n"
    "    data=b'' if sys.argv[2] == 'POST' else None,\n"
    "    headers={'Authorization': 'Bearer ' + token})\n"
    "try:\n"
    "    response = urllib.request.urlopen(request, timeout=60)\n"
    "    status, body = response.status, response.read()\n"
    "except urllib.error.HTTPError as error:\n"
    "    status, body = error.code, error.read()\n"
    "print(json.dumps({'status': status, 'body': json.loads(body or b'null')}))\n"
)

# Run inside the backend container as `python - <config>`: the player logs in through the real
# route, and the session cookie is printed — to the harness, never to a log.
LOGIN = """\
import json, sys

from fastapi.testclient import TestClient

from gameframework.main import app

config = json.loads(sys.argv[1])
with TestClient(app, base_url=config["origin"], client=("127.0.0.1", 50000)) as client:
    token = client.get("/api/v1/auth/csrf").json()["csrf_token"]
    login = client.post(
        "/api/v1/auth/login", headers={"X-CSRF-Token": token},
        json={"username": config["username"], "password": config["password"]},
    )
    assert login.status_code == 200, login.text
    cookie = next(c.value for c in client.cookies.jar if c.name == "__Secure-gf_session")
    print(json.dumps({"cookie": cookie}))
"""

# Run inside a container as `python -c <this> <volume>`: every file under the volume with its size
# and modification time, in order — what a write would change.
VOLUME_LISTING = (
    "import json, os, sys\n"
    "found = []\n"
    "for directory, _names, files in os.walk(sys.argv[1]):\n"
    "    for name in files:\n"
    "        stat = os.stat(os.path.join(directory, name))\n"
    "        found.append([os.path.join(directory, name), stat.st_size, stat.st_mtime_ns])\n"
    "print(json.dumps(sorted(found)))\n"
)

# Run inside the worker as `python -c <this> <path>`: whether a file can be created, and why not.
TRY_WRITE = (
    "import sys\n"
    "try:\n"
    "    open(sys.argv[1], 'w').close()\n"
    "    print('written')\n"
    "except OSError as error:\n"
    "    print(error.strerror)\n"
)


class World:
    def __init__(self, stack: Stack, player: Player) -> None:
        self.began = time.monotonic()
        self.stack = stack
        self.player = player
        remove_every_instance(stack)
        self.prepared = prepare_run(stack, [callback_web_manifest(stack.images)], TEAMS)
        self.run = self.prepared["run_id"]
        self.team = {p["team"]: p["team_id"] for p in self.prepared["players"]}
        self.username = {p["team"]: p["username"] for p in self.prepared["players"]}
        # The run scores, so a solve is an award: the definition's default is a casual run.
        sql(self.stack, f"update event_run set scoring_mode = 'challenge' where id = '{self.run}'")
        answered = start_through_route(stack, self.prepared)
        assert answered["status"] == 202, answered
        self.wait(
            lambda: (
                sql(stack, f"select status from event_run where id = '{self.run}'") == "running"
            ),
            "the run to be running",
            timeout=180,
        )
        self.instance = sql(
            stack,
            f"select id from minigame_instance where event_run_id = '{self.run}' "
            f"and minigame_id = '{GAME}'",
        )
        self.hostname = sql(
            stack, f"select hostname from minigame_instance where id = '{self.instance}'"
        )
        self.challenge = sql(
            stack,
            "select c.id from challenge c join event_run r on r.event_definition_id = "
            f"c.event_definition_id where r.id = '{self.run}' and c.minigame_id = '{GAME}'",
        )
        await_poll(stack, polls(stack))  # the proxy has fetched the run's routes
        # The volume before any team has started the game, and so before any token was minted.
        self.volume_before = self.volume("worker")

    # ---------------------------------------------------------------- driving the application

    def config(self, **more: Any) -> str:
        origin = REQUIRED["GF_FRONTEND_ORIGIN"]
        return json.dumps({"origin": origin, "password": self.prepared["password"], **more})

    def start(self, team: str) -> dict[str, Any]:
        config = self.config(
            username=self.username[team],
            team_id=self.team[team],
            challenge_id=self.challenge,
            until=["active", "provision_failed"],
            timeout=PROVISION_TIMEOUT_SECONDS,
        )
        answer: dict[str, Any] = json.loads(in_backend(self.stack, START_AND_WAIT, config))
        return answer

    def session_cookie(self, team: str) -> str:
        config = self.config(username=self.username[team])
        cookie: str = json.loads(in_backend(self.stack, LOGIN, config))["cookie"]
        return cookie

    def through_the_proxy(self, cookie: str) -> tuple[int, bytes]:
        """The game's page, asked as the player does: over TLS, to the game's host, with the
        session's cookie. The status and the body."""
        [answer] = self.player.send(
            [
                {
                    "method": "GET",
                    "host": self.hostname,
                    "path": "/",
                    "headers": [["Cookie", f"__Secure-gf_session={cookie}"]],
                }
            ]
        )
        return answer["status"], base64.b64decode(answer["body"])

    # ---------------------------------------------------------------- reading from outside

    def game_container(self) -> str:
        names = docker(
            "ps", "--all", "--filter", f"label=gf.instance={self.instance}",
            "--filter", "label=gf.role=main", "--format", "{{.Names}}",
        ).stdout.split()  # fmt: skip
        assert len(names) == 1, names
        return names[0]

    def game(self, method: str, path: str) -> dict[str, Any]:
        out = docker(
            "exec", self.game_container(), "python", "-c", GAME_CALL, path, method
        ).stdout  # fmt: skip
        answer: dict[str, Any] = json.loads(out)
        return answer

    def row(self, team: str) -> dict[str, Any]:
        found = sql(
            self.stack,
            "select json_build_object('state', state, 'solved_at', solved_at, 'by', "
            "solved_by_user_id, 'jti', callback_jti) from team_challenge "
            f"where team_id = '{self.team[team]}' and challenge_id = '{self.challenge}'",
        )
        row: dict[str, Any] = json.loads(found)
        return row

    def awards(self, team: str) -> tuple[int, int]:
        found = sql(
            self.stack,
            "select count(*) || ' ' || coalesce(sum(points_delta), 0) from score_entry "
            f"where team_id = '{self.team[team]}'",
        )
        count, points = found.split()
        return int(count), int(points)

    def run_status(self) -> str:
        return sql(self.stack, f"select status from event_run where id = '{self.run}'")

    def teardown_job(self, team: str) -> str:
        return sql(
            self.stack,
            "select coalesce(max(state::text), 'none') from job where job_type = 'teardown' "
            f"and payload->>'team_id' = '{self.team[team]}'",
        )

    def volume(self, service: str) -> list[list[Any]]:
        out = docker(
            "exec", self.stack.container(service), "python", "-c", VOLUME_LISTING, VOLUME
        ).stdout  # fmt: skip
        listing: list[list[Any]] = json.loads(out)
        return listing

    def logs(self) -> dict[str, str]:
        containers = {
            service: self.stack.container(service)
            for service in ("backend", "worker", "callback-ingress", "traefik")
        }
        containers["game"] = self.game_container()
        out: dict[str, str] = {}
        for name, container in containers.items():
            done = docker("logs", container, check=False)
            out[name] = done.stdout + done.stderr
        return out

    def wait(self, done: Callable[[], bool], what: str, timeout: float) -> float:
        began = time.monotonic()
        while not done():
            assert time.monotonic() - began < timeout, f"timed out waiting for {what}"
            time.sleep(POLL_SECONDS)
        return time.monotonic() - began


@pytest.fixture(scope="module")
def world(stack: Stack) -> Iterator[World]:
    reference = stack.images[CALLBACK_WEB]
    status, answer = stack.command("preload_image", {"image_ref": reference})
    assert status == 200, answer
    with player_network(stack) as player:
        built = World(stack, player)
        provisioned = built.start("team-a")
        assert provisioned["state"] == "active", provisioned
        yield built
        # The stack as the next module expects to find it: no instance, no running run, and the
        # daemon holding none of the fixtures (test_stack asserts each arrives through a preload).
        remove_every_instance(stack)
        set_run_status(stack, built.run, "finished")
    docker("image", "rm", reference, check=False)


# =============================================================== 1. the callback and the key


def test_the_game_was_handed_the_ingress_url_and_a_token_and_holds_no_trust_store(
    world: World,
) -> None:
    held = world.game("GET", "/internal/test/state")["body"]

    assert held["ca_certificates"] == 0  # no trust store in the image
    callback = held["callbacks"][world.team["team-a"]]
    domain = REQUIRED["GF_EVENT_DOMAIN"]
    assert callback["url"] == f"http://callback.{domain}/api/v1/callback/solved"
    assert callback["token_received"] is True


def test_the_worker_mints_under_a_key_it_reads_from_a_volume_it_cannot_write(
    world: World,
) -> None:
    stack = world.stack
    mounts = {
        service: next(
            m
            for m in stack.inspect(stack.container(service))["Mounts"]
            if m["Destination"] == VOLUME
        )
        for service in ("backend", "worker")
    }
    assert mounts["worker"]["RW"] is False
    assert mounts["backend"]["RW"] is True
    assert mounts["worker"]["Name"] == mounts["backend"]["Name"]  # one volume, two mounts

    api_uid = docker("exec", stack.container("backend"), "id", "-u").stdout.strip()
    worker_uid = docker("exec", stack.container("worker"), "id", "-u").stdout.strip()
    key = docker("exec", stack.container("backend"), "stat", "-c", "%a %u:%g", KEY_FILE)
    mode, owner = key.stdout.split()
    print(f"\nkey file: mode {mode}, owner {owner}; API uid {api_uid}, worker uid {worker_uid}")
    assert mode == "600"
    read = docker(
        "exec", stack.container("worker"), "python", "-c",
        f"print(len(open({KEY_FILE!r}, 'rb').read()))",
    )  # fmt: skip
    assert read.stdout.strip() == "32"  # the worker reads it: the same file, the same bytes
    tried = docker(
        "exec", stack.container("worker"), "python", "-c", TRY_WRITE, f"{VOLUME}/written-by-worker"
    ).stdout.strip()  # fmt: skip
    assert tried == "Read-only file system"


def test_the_worker_wrote_nothing_to_the_volume(world: World) -> None:
    """The volume as the worker sees it, now — after the provision and its mint — is the volume
    it saw before the team started the game; the API's own listing agrees with the worker's."""
    after = world.volume("worker")

    assert after == world.volume_before
    assert after == world.volume("backend")


# =============================================================== 2. access while active


def test_the_player_reaches_the_game_through_the_proxy_while_the_challenge_is_active(
    world: World,
) -> None:
    status, body = world.through_the_proxy(world.session_cookie("team-a"))

    assert status == 200
    assert body == b"callback-web"


# =============================================================== 3. the solve


def test_a_lost_response_is_a_solve_that_happened_and_access_is_gone_at_the_same_moment(
    world: World,
) -> None:
    cookie = world.session_cookie("team-a")
    team = world.team["team-a"]
    before = world.row("team-a")
    assert before["state"] == "active"
    assert world.awards("team-a") == (0, 0)

    sent = world.game("POST", f"/internal/test/fire?team_id={team}&mode=drop")
    assert sent == {"status": 200, "body": {"sent": True}}
    solved_in = world.wait(
        lambda: world.row("team-a")["state"] == "solved", "the solve", SOLVE_TIMEOUT_SECONDS
    )
    began = time.monotonic()
    status, _ = world.through_the_proxy(cookie)
    denied_in = time.monotonic() - began

    print(
        f"\nlost response -> solved: {solved_in:.2f} s; solved -> the proxy's refusal answered "
        f"in {denied_in:.2f} s (teardown job: {world.teardown_job('team-a')})"
    )
    assert status == 403
    row = world.row("team-a")
    assert row["by"] is None  # a callback names no person
    assert row["jti"] == before["jti"]
    assert world.awards("team-a") == (1, POINTS)
    assert world.run_status() == "running"  # team B's row keeps the run open
    world.wait(
        lambda: world.teardown_job("team-a") == "succeeded", "the teardown", SOLVE_TIMEOUT_SECONDS
    )
    # the framework took the team off the instance: it holds nothing for it any more
    assert world.game("GET", f"/internal/status?team_id={team}")["status"] == 404


def test_the_retry_after_the_lost_response_converges_on_the_same_200_and_one_award(
    world: World,
) -> None:
    team = world.team["team-a"]
    solved = world.row("team-a")

    # the hook answers what the framework answered: `{"status", "body"}`, one level in
    first = world.game("POST", f"/internal/test/fire?team_id={team}&mode=read")["body"]
    second = world.game("POST", f"/internal/test/fire?team_id={team}&mode=read")["body"]

    # the team is already torn down: the report is a replay, and the answer is the same
    assert first == {"status": 200, "body": {"state": "solved"}}
    assert second == first
    assert world.awards("team-a") == (1, POINTS)  # against the award, not against the last call
    assert world.row("team-a") == solved
    assert world.run_status() == "running"


def test_the_solve_left_the_anonymous_outbox_row_and_no_token_in_any_log(world: World) -> None:
    payloads = sql(
        world.stack,
        "select coalesce(json_agg(payload), '[]') from outbox_event "
        f"where event_type = 'challenge.solved' and topic = 'team.{world.team['team-a']}.status'",
    )
    assert json.loads(payloads) == [{"challenge_id": world.challenge}]

    for name, text in world.logs().items():
        assert JWT_SHAPE.search(text) is None, f"something token-shaped is in the {name} log"
    print(f"\nmodule: {time.monotonic() - world.began:.1f} s from the run's preparation")
