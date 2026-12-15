"""M3 Task 18: what a pause does on the TCP tier, and what becomes of a session that was open when
the router went (M3-Task-18-Plan.md section 6, rows P1 to P7, and R21; ADR-0018, ADR-0008;
data-model.md §3.9).

A run of its own with four teams: two in a game with a web surface, each following a stream of its
own, and two in the SSH game, each with its own account and key. They sit at the players' machine
and come through the edge like anybody.

In order, because a run is paused, resumed and finished once: what a player's shell may read; the
pause; the resume; one team's teardown; the finish, with the worker stopped, because its job takes
the game away and a session that dies with its game says nothing about the router.

**Refused** is not "no connection": the entrypoint stays bound while the run is paused, and the
proxy accepts and answers nobody. So `ssh` has to give up, and the one behind the port has to be
the proxy and not the game.

**What becomes of an open session is measured** (`isolation/severance.py`), printed, and held to
what ADR-0018 records of the measurement: every session went on. A measurement that is void is red
with its reason and is no answer either way; a changed answer is red and asks for the ADR and this
test together."""

import json
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any

import pytest

from ..stack.compose_cli import REQUIRED
from .h7.look import objects
from .h7.person import Connection, Person
from .h7.seat import players_machine
from .h7.secret import Secret
from .harness import (
    FIXTURES,
    Creations,
    Stack,
    docker,
    forget_images,
    in_backend,
    player_network,
    prepare_run,
    pushed,
    sql,
    stored_credentials,
    transition_through_route,
)
from .isolation import compose
from .isolation.ending import ends_run
from .isolation.games import HOSTILE, hostile_pair
from .isolation.severance import (
    Measured,
    as_recorded,
    held,
    is_refused,
    measure,
    sshd_answers,
    taken_up,
    transition_on_word,
)
from .isolation.topology import PROXY, WORKER
from .isolation.world import World, ends_with, no_entrypoints, until
from .test_provisioning_lifecycle import ENQUEUE, LIFECYCLE_CALL
from .test_proxy_hygiene import body, request
from .test_ssh_game import FIXTURE, GAME, SSH_PORT, ssh_manifest

pytestmark = pytest.mark.isolation

WEB, SSH = "h-pair", GAME
# The SSH game holds one team safely and says so in its README: what it cannot do is stand up to a
# hostile player, and revoke one who resists. These two log in, hold a session and do neither.
TEAMS = {"team-a": WEB, "team-b": WEB, "team-c": SSH, "team-d": SSH}
READERS = ["team-a", "team-b"]
RESUME_SECONDS = 30
TEARDOWN_SECONDS = 60
FINISH_SECONDS = 150
TOKEN_FILE = "/run/gameframework/management-token"
# Run in the game by its player: what can be read of the credential, and what the game's own
# lifecycle answers somebody who is inside and does not have it.
A_PLAYERS_LOOK = f"""\
import json, os, urllib.error, urllib.request

def read(path):
    try:
        with open(path, "rb") as file:
            return len(file.read())
    except OSError as error:
        return type(error).__name__

def status(method, path):
    request = urllib.request.Request(
        "http://localhost:8080/internal/" + path, method=method,
        data=b"{{}}" if method == "POST" else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code

print(json.dumps({{
    "file": read("{TOKEN_FILE}"),
    "first": read("/proc/1/environ"),
    "own": read("/proc/self/environ"),
    "environment": dict(os.environ),
    "health": status("GET", "health"),
    "calls": [status("GET", "status"), status("POST", "provision"), status("POST", "teardown")],
}}))
"""


# ==================================================================== the run and its people


@pytest.fixture(scope="module")
def world(stack: Stack, request: pytest.FixtureRequest) -> Iterator[World]:
    assert objects() == [], "somebody else's instances are on this daemon"
    assert stack.up.returncode == 0, stack.up.stderr[-4000:]
    with ExitStack() as release:
        images: dict[str, str] = {}
        for name in (HOSTILE, FIXTURE):
            release.callback(forget_images, stack.project, name)
            images[name] = pushed(stack.project, name, FIXTURES / name)
            release.callback(docker, "image", "rm", images[name], check=False)
            status, answer = stack.command("preload_image", {"image_ref": images[name]})
            assert status == 200, answer
        games = [hostile_pair(images[HOSTILE]), ssh_manifest(images[FIXTURE])]
        release.callback(no_entrypoints, stack)
        player = release.enter_context(player_network(stack))
        prepared = prepare_run(stack, games, list(TEAMS))
        release.push(ends_run(stack, prepared, request.session))
        yield World(stack, player, games, prepared, TEAMS)


@pytest.fixture(scope="module")
def people(world: World) -> Iterator[dict[Person, Connection]]:
    """The two who play the SSH game, each with the key of their team, and where they log in."""
    game, port = world.containers[f"{SSH}/main"], str(world.port[SSH])
    with players_machine(world.stack, world.player) as machine, ExitStack() as release:
        found: dict[Person, Connection] = {}
        for team in (team for team, plays in TEAMS.items() if plays == SSH):
            person = Person(machine, team)
            release.callback(person.leave)
            person.keep_key(
                Secret(compose.run_in(game, "cat", f"/run/ssh-game/svc-{team}.key").stdout)
            )
            found[person] = Connection(f"svc-{team}", REQUIRED["GF_PLAYER_TCP_HOST"], port)
        yield found


@pytest.fixture(scope="module")
def streams(world: World) -> Iterator[dict[str, compose.Staying]]:
    """Both readers at their stream, through the edge, with their own session."""
    with ExitStack() as release:
        yield {
            team: release.enter_context(
                compose.staying(
                    world.stack, world.player.network, "follow",
                    world.player.proxy_address, 443, world.host[WEB], "/stream",
                    dict(request("", token=world.session[team])["headers"])["Cookie"],
                )
            )
            for team in READERS
        }  # fmt: skip


def there(world: World) -> Callable[[], bool]:
    """Whether the SSH game answers, where it is and where the proxy would look for it."""
    game, proxy = world.containers[f"{SSH}/main"], world.containers[PROXY]
    network = compose.network_name(world.instance[SSH], "proxy-main")
    address = compose.attachments(world.stack, {SSH: game})[SSH][network]
    return lambda: sshd_answers(game, proxy, address, SSH_PORT)


def asked_over_http(world: World) -> dict[str, tuple[int, str]]:
    """What the proxy lets each reader have of their game: the status, and who says so."""
    found: dict[str, tuple[int, str]] = {}
    for team in READERS:
        [answer] = world.player.send(
            [request(world.host[WEB], "/act", token=world.session[team])]
        )  # fmt: skip
        said = json.loads(body(answer))
        found[team] = (answer["status"], said.get("code") or said["team"])
    return found


def logins(people: dict[Person, Connection]) -> dict[str, str]:
    return {person.name: person.ssh(to, "id -un").stdout.strip() for person, to in people.items()}


# ==================================================================== R21: before the pause


def test_a_players_shell_does_not_reach_the_management_token(
    world: World, people: dict[Person, Connection]
) -> None:
    game = world.containers[f"{SSH}/main"]
    token = stored_credentials(world.stack, world.run)[world.instance[SSH]]["management"]
    assert token
    assert compose.run_in(game, "cat", TOKEN_FILE).stdout.strip() == token, "control: the file"
    as_root = compose.run_in(game, "python", "-c", LIFECYCLE_CALL, "/internal/status", "GET")
    assert as_root.stdout.strip() == "200", "control: with the token the game answers"
    person, to = next(iter(people.items()))
    shell = person.ssh(to, "/usr/local/bin/python -", A_PLAYERS_LOOK)
    assert shell.returncode == 0, shell.stderr
    seen = json.loads(shell.stdout)
    assert seen["health"] == 200, "control: the player reaches the lifecycle's port"
    assert isinstance(seen["own"], int), "control: an environment can be read where it is one's own"
    assert seen["file"] == seen["first"] == "PermissionError"
    assert [name for name, value in seen["environment"].items() if token in value] == []
    assert seen["calls"] == [401, 401, 401]


# ==================================================================== the pause


@dataclass
class Paused:
    measured: Measured
    logged_in: dict[str, str]
    before: dict[str, tuple[int, str]]
    during: dict[str, tuple[int, str]]


@pytest.fixture(scope="module")
def paused(
    world: World, people: dict[Person, Connection], streams: dict[str, compose.Staying]
) -> Paused:
    """The run paused with the streams and the sessions open, watched for its time, and left so."""
    stack, before, logged_in = world.stack, asked_over_http(world), logins(people)
    with held(people) as sessions, transition_on_word(stack, world.prepared, "pause") as asking:
        measured = measure(stack, asking, "pause", sessions, people, there(world))
    return Paused(measured, logged_in, before, asked_over_http(world))


def test_a_paused_run_refuses_a_new_ssh_session_for_every_team(
    paused: Paused, people: dict[Person, Connection]
) -> None:
    """P1. From when the router was gone until the time was up."""
    names = {person.name: to.user for person, to in people.items()}
    assert len(names) == 2 and paused.logged_in == names, "control: each logs in before"
    assert paused.measured.status == 200
    assert paused.measured.seen is not None, "the document still holds the run's TCP routers"
    assert {name for name, _, _ in paused.measured.refusals} == set(names)
    assert [tried for tried in paused.measured.refusals if not is_refused(tried)] == []


def test_a_paused_run_refuses_every_new_http_request(world: World, paused: Paused) -> None:
    """P3, the first half."""
    assert paused.before == {team: (200, world.team[team]) for team in READERS}, "control"
    assert paused.during == dict.fromkeys(READERS, (403, "forward_auth_denied"))


def test_every_open_session_goes_on_after_the_pause(paused: Paused) -> None:
    """P6 (ADR-0018). Four sessions, one talking and one silent for each team."""
    print(paused.measured.told())
    assert len(paused.measured.records) == 4
    as_recorded(paused.measured)


# ==================================================================== the resume


@dataclass
class Resumed:
    at: float
    seconds: dict[str, float]  # until each could log in again
    after: dict[str, tuple[int, str]]
    heard: dict[str, list[tuple[float, Any]]]  # each stream, and when


@pytest.fixture(scope="module")
def resumed(
    world: World, people: dict[Person, Connection], streams: dict[str, compose.Staying],
    paused: Paused,
) -> Resumed:  # fmt: skip
    at = time.monotonic()
    answer = transition_through_route(world.stack, world.prepared, "resume")
    assert answer["status"] == 200, answer
    seconds: dict[str, float] = {}
    while len(seconds) < len(people) and time.monotonic() - at < RESUME_SECONDS:
        for person, to in people.items():
            if person.name not in seconds and person.ssh(to, "id -un").stdout.strip() == to.user:
                seconds[person.name] = time.monotonic() - at
        time.sleep(0.5)
    after = asked_over_http(world)
    heard = {team: list(zip(it.times, it.said, strict=False)) for team, it in streams.items()}
    return Resumed(at, seconds, after, heard)


def test_after_the_resume_a_new_ssh_session_succeeds_again(
    resumed: Resumed, people: dict[Person, Connection]
) -> None:
    """P2, for both teams."""
    print(f"resume: each could log in again after {resumed.seconds} s")
    assert set(resumed.seconds) == {person.name for person in people}


def test_after_the_resume_http_requests_are_answered_again(
    paused: Paused, resumed: Resumed
) -> None:
    """P3, the second half."""
    assert resumed.after == paused.before


def test_a_stream_opened_before_the_pause_goes_on_through_pause_and_resume(
    paused: Paused, resumed: Resumed
) -> None:
    """P4. The events are numbered: none is missing, and they came before, during and after."""
    for team, heard in resumed.heard.items():
        times, said = zip(*heard, strict=True)
        assert said == (200, *range(1, len(said))), (team, said[-5:])
        assert times[1] < paused.measured.asked, "control: it was open before the pause"
        assert any(paused.measured.answered < at < resumed.at for at in times), team
        assert times[-1] > resumed.at + max(resumed.seconds.values()), team


# ==================================================================== one team's teardown


def test_a_stream_ends_with_its_teams_teardown_and_the_other_teams_goes_on(
    world: World, streams: dict[str, compose.Staying], resumed: Resumed
) -> None:
    """P5. The game ends it; the proxy is not told of a team's teardown."""
    ends, stays = (streams[team] for team in READERS)
    team = world.team[READERS[0]]
    challenge = sql(
        world.stack,
        "update team_challenge set state = 'solved', solved_at = now() "
        f"where team_id = '{team}' and state = 'active' returning challenge_id",
    ).splitlines()[0]
    payload = {"event_run_id": world.run, "team_id": team, "challenge_id": challenge}
    job = f"select state from job where job_type = 'teardown' and payload->>'team_id' = '{team}'"

    def torn_down() -> None:
        in_backend(world.stack, ENQUEUE, "teardown", f"{WEB}:{team}", json.dumps(payload))
        until(lambda: "succeeded" in sql(world.stack, job), "the teardown", TEARDOWN_SECONDS)

    ends_with(ends, torn_down, TEARDOWN_SECONDS)
    so_far = len(stays.said)
    until(lambda: len(stays.said) > so_far + 8, "control: the other team's stream to go on", 10)
    assert "ended" not in stays.said


# ==================================================================== the finish


@dataclass
class Finished:
    measured: Measured
    sessions: dict[str, float | None]  # from when the worker had taken the job up
    container: dict[str, float]
    succeeded: float

    def told(self) -> str:
        sessions = {
            who: None if at is None else round(at, 1) for who, at in self.sessions.items()
        }  # fmt: skip
        container = {action: round(at, 1) for action, at in self.container.items()}
        return (
            f"{self.measured.told()}\n  after the worker had taken up the finish job: sessions "
            f"ended {sessions} s, the container {container} s, the job was done "
            f"{self.succeeded:.1f} s"
        )


@pytest.fixture(scope="module")
def finished(
    world: World, people: dict[Person, Connection], resumed: Resumed
) -> Iterator[Finished]:  # fmt: skip
    stack, worker = world.stack, world.containers[WORKER]
    job = f"select state from job where job_type = 'finish' and business_key = '{world.run}'"
    with ExitStack() as release:
        release.callback(compose.start, worker, check=False)
        compose.stop(worker)
        asking = release.enter_context(transition_on_word(stack, world.prepared, "finish"))
        sessions = release.enter_context(held(people))
        measured = measure(stack, asking, "finish", sessions, people, there(world))
        assert sql(stack, job) == "pending", "the job was done while the worker was stopped"
        began, events = time.monotonic(), Creations()
        release.callback(events.stop)
        compose.start(worker)
        until(lambda: taken_up(sql(stack, job)), "the worker to take the job up", 60)
        taken = time.monotonic()
        until(lambda: sql(stack, job) == "succeeded", "the finish job", FINISH_SECONDS)
        succeeded = time.monotonic() - taken
        until(
            lambda: None not in [session.ended_at() for session in sessions],
            "the sessions to end with their game",
            30,
        )
        game = world.containers[f"{SSH}/main"]
        yield Finished(
            measured,
            {s.who: None if (at := s.ended_at()) is None else at - taken for s in sessions},
            {
                action: began + at - taken
                for at, kind, action, name in events.events
                if (kind, name) == ("container", game)
            },
            succeeded,
        )


def test_every_open_session_goes_on_after_the_finish(finished: Finished) -> None:
    """P7 (ADR-0018), and what ended the sessions that were left: the job that takes the game
    away."""
    print(finished.told())
    assert finished.measured.status == 200
    assert finished.measured.seen is not None, "the document still holds the run's TCP routers"
    assert [tried for tried in finished.measured.refusals if not is_refused(tried)] == []
    assert len(finished.measured.records) == 4
    as_recorded(finished.measured)
    assert set(finished.container) >= {"die", "destroy"}
