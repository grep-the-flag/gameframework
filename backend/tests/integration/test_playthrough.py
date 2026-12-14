"""H7 (M3-Task-Plan.md Task 19, Steps 4 and 5): the demo event played from the operator's first
login to the last solve, over the real stack with the released games.

It takes the operator's and the players' own path and nothing beside it. Every request goes to the
edge from the players' network, each person with a session of their own, and the first administrator
comes from the host command. The database and the containers are only looked at, and the database
keeps the test from writing.

The tests walk one event in order, each leaving the state the next stands on: run them with `-x`.
They bring up a stack of their own and need a daemon without another one.
"""

import json
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
import yaml

from ..stack.compose_cli import REQUIRED
from .h7.board import solve
from .h7.clearing import clear, images_as_they_were, last_words, sweep
from .h7.event import DISPLAY_NAMES, FINISH_SECONDS, TEARDOWN_SECONDS, Loot, Player, Staff
from .h7.look import (
    Files,
    Object,
    files_of,
    holding,
    named_in,
    objects,
    private_lines,
    reward_in,
    volumes_of,
)
from .h7.person import Connection, Held, Machine, Person, until
from .h7.released import (
    PLATFORMS,
    PULLING_SECONDS,
    Game,
    difference,
    image_at_the_tag,
    manifest_at_the_tag,
    pinned,
    pull,
    with_digest,
)
from .h7.secret import Secret
from .harness import (
    EDGE_ADDRESS,
    REPO,
    Stack,
    docker,
    in_backend,
    player_network,
    production_stack,
    sql,
    ssh_client,
)

pytestmark = pytest.mark.playthrough

DEMO = REPO / "fixtures/events/demo-heist"
GAMES = pinned(DEMO / "minigames")
PLAYERS_MACHINE = REPO / "backend/tests/integration/h7"
FIRST_PASSWORD = "handed-over-by-the-admin"
OWN_PASSWORD = "chosen-by-supervisor"
PUZZLE, BOX = "slide-puzzle", "writable-cron-job"
KEY = "player_ssh_keypair"
DENIED = (403, "forward_auth_denied")

Arrives = Callable[[str], Person]
Tell = Callable[[str], None]


@pytest.fixture(scope="module")
def tell(request: pytest.FixtureRequest) -> Tell:
    """Says something in the output of the run itself, whether it passes or not."""
    capture: Any = request.config.pluginmanager.getplugin("capturemanager")

    def say(text: str) -> None:
        with capture.global_and_fixture_disabled():
            print(f"\n{text}", flush=True)

    return say


@dataclass
class End:
    """Whether the last test has passed. Until then a run that stops has failed, and what is
    cleared up behind it are the runs the test has created, by their ids."""

    reached: bool = False
    runs: set[str] = field(default_factory=set[str])


@pytest.fixture(scope="module")
def end() -> End:
    return End()


@pytest.fixture(scope="module")
def stack(end: End, tell: Tell) -> Iterator[Stack]:
    """The stack alone, without the suites' own minigames. Behind a run that did not come to its
    end it is cleared up, and what that took is told."""
    left = objects()
    assert left == [], f"the daemon still has another run's instances: {left}"
    project: str | None = None
    with images_as_they_were([game.reference for game in GAMES]) as images:
        try:
            with production_stack(fixtures=False) as running:
                project = running.project
                assert running.up.returncode == 0, running.up.stderr[-4000:]
                yield running
                if not end.reached:
                    tell("\n".join(last_words(running, end.runs)))
                    tell("\n".join(clear(running, end.runs)))
        finally:
            if not end.reached:
                tell("\n".join(sweep(project, end.runs, images)))


@pytest.fixture(scope="module")
def machine(stack: Stack) -> Iterator[Machine]:
    """The players' machine, on the players' network."""
    image = name = f"{stack.project}-h7"
    docker("build", "--quiet", "--tag", image, str(PLAYERS_MACHINE))
    try:
        with player_network(stack) as players:
            hosts = {REQUIRED["GF_PLAYER_TCP_HOST"]: EDGE_ADDRESS}
            with ssh_client(name, players.network, image, hosts):
                there = ("docker", "exec", "--interactive", name)
                browser = ("python", "-u", "/machine.py", REQUIRED["GF_EVENT_DOMAIN"], EDGE_ADDRESS)
                yield Machine(there, (*there, *browser), "/home", REQUIRED["GF_FRONTEND_ORIGIN"])
    finally:
        docker("image", "rm", "--force", image, check=False)


@pytest.fixture(scope="module")
def arrives(machine: Machine) -> Iterator[Arrives]:
    """Whoever comes to the event. Everybody stays to the end, in the session they opened."""
    people: dict[str, Person] = {}

    def person(name: str) -> Person:
        if name not in people:
            people[name] = Person(machine, name)
        return people[name]

    yield person
    for somebody in people.values():
        somebody.leave()


def first_administrator(stack: Stack) -> subprocess.CompletedProcess[str]:
    """The host command an operator reads the first administrator's password with."""
    return docker(
        "exec", stack.container("backend"), "python", "-m", "gameframework.cli",
        "initial-admin-credentials", check=False,
    )  # fmt: skip


# ==================================================================== before the event


@pytest.mark.parametrize("game", GAMES, ids=lambda game: game.id)
def test_the_games_are_the_released_ones(game: Game) -> None:
    """Each pinned manifest is the one at its tag with that tag's digest in it, and the digest
    stands for both platforms. A failure says whether somebody did not answer or what differs."""
    released = with_digest(manifest_at_the_tag(game), game.digest)
    assert difference(released, game.manifest) == ""
    digest, platforms = image_at_the_tag(game)
    assert digest == game.digest, f"{game.image}:{game.tag} is not what is pinned here"
    assert platforms >= PLATFORMS


def test_the_images_are_pulled(stack: Stack) -> None:
    last_start = time.monotonic() + PULLING_SECONDS
    for game in GAMES:
        assert pull(stack, game.reference, last_start)["digest"] == game.digest


def test_staff_log_in_at_the_edge_each_with_a_session_of_their_own(
    stack: Stack, arrives: Arrives
) -> None:
    admin, supervisor, stranger = arrives("admin"), arrives("supervisor"), arrives("stranger")
    # The proxy is up before it has its routes: it asks the framework for them every few seconds.
    until("the edge to know the framework", lambda: admin.serves("/health"), seconds=30)
    username, password = first_administrator(stack).stdout.split()
    assert username == "admin"

    admin.api("POST", "/auth/login", json={"username": username, "password": Secret(password)})
    first = admin.api("GET", "/auth/session")
    assert (first["role"], first["must_change_password"]) == ("admin", False)
    read_again = first_administrator(stack).returncode
    assert read_again == 1  # the password is gone with the first login

    made = admin.api(
        "POST", "/users",
        json={"username": "supervisor", "initial_password": FIRST_PASSWORD, "role": "gameadmin"},
    )  # fmt: skip
    login = {"username": "supervisor", "password": FIRST_PASSWORD}
    supervisor.api("POST", "/auth/login", json=login)
    supervisor.refused("GET", "/users", 409, "session_restricted")
    change = {"old_password": FIRST_PASSWORD, "new_password": OWN_PASSWORD}
    supervisor.api("POST", "/auth/password", json=change)

    second = supervisor.api("GET", "/auth/session")
    assert (second["user_id"], second["role"]) == (made["id"], "gameadmin")
    listed = supervisor.api("GET", "/users")["items"]
    assert listed
    after = admin.api("GET", "/auth/session")
    assert after == first  # nobody else's login touched it
    stranger.refused("GET", "/auth/session", 401, "session_required")


def test_a_look_changes_nothing_and_finds_what_is_there(stack: Stack, machine: Machine) -> None:
    """Both ways of looking, on something that is known to be there."""
    names = 'select username from "user" order by username'
    assert sql(stack, names, read_only=True).split() == ["admin", "supervisor"]
    with pytest.raises(subprocess.CalledProcessError) as refused:
        sql(stack, "delete from audit_log", read_only=True)
    assert "read-only transaction" in refused.value.stderr

    keeper = Person(machine, "keeper")
    keeper.keep_key(Secret("a line nobody else has\n"))
    keeper.leave()
    files = files_of(machine.run[-1])
    assert holding(files, "a line nobody else has") == ["home/keeper/key"]


def test_the_players_machine_has_ssh_and_knows_where_the_games_are(machine: Machine) -> None:
    """No run has started, so nobody listens; what answers that is the edge, under the name the
    challenge's text will give."""
    early = Person(machine, "early")
    tried = early.ssh(Connection("p-0", REQUIRED["GF_PLAYER_TCP_HOST"], "20000"), "true")
    early.leave()

    assert tried.returncode == 255
    assert "tcp.event.test port 20000: Connection refused" in tried.stderr


# ==================================================================== two teams


@dataclass
class Team:
    """A team as the test knows it, from what the routes answered."""

    id: str
    handle: str
    handles: dict[str, str]  # of its players, by name
    # The pair as A's container holds it. What the players are given is compared with it; what they
    # log in with is what they were given.
    key_seen: Secret[dict[str, str]] = field(init=False, repr=False)
    flag: Secret[str] = field(init=False, repr=False)

    @property
    def record(self) -> str:
        """Where either game keeps what it knows of the team."""
        return f"var/lib/game/teams/{self.id}.json"


class World:
    """One run and what has been seen of it. The tests fill it in as they go."""

    staff: Staff
    run: str
    a: str
    b: str
    deployed: list[Object]
    volumes: list[str]
    box_port: int
    north: Team
    south: Team
    anna: Player
    ben: Player
    cora: Player
    half: dict[str, Any]
    held: dict[str, Held]
    box_before: Files

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.began = time.monotonic()

    def look(self, statement: str) -> str:
        return sql(self.stack, statement, read_only=True)

    def files(self, game: str) -> Files:
        """A copy of the files of the game's container, as they are now."""
        [container] = [o.id for o in self.deployed if (o.kind, o.game) == ("container", game)]
        return files_of(container)

    def announced_to(self, team: Team) -> list[tuple[str, list[str], str | None]]:
        """Each announcement as its type, the names of what its payload holds and the challenge it
        is about: the whole of one that holds nothing else, and no value of one that does."""
        rows = "json_agg(json_build_object('type', event_type, 'payload', payload) order by id)"
        topic = f"team.{team.id}.status"
        listed = f"select coalesce({rows}, '[]') from outbox_event where topic = '{topic}'"
        return [
            (row["type"], sorted(row["payload"]), row["payload"].get("challenge_id"))
            for row in json.loads(self.look(listed))
        ]

    def solver(self, team: Team, challenge: str) -> str:
        return self.look(
            "select coalesce(solved_by_user_id::text, 'nobody') from team_challenge "
            f"where team_id = '{team.id}' and challenge_id = '{challenge}' and state = 'solved'"
        )


@pytest.fixture(scope="module")
def two(stack: Stack) -> World:
    return World(stack)


@pytest.fixture(scope="module")
def staff(stack: Stack, arrives: Arrives, end: End) -> Staff:
    return Staff(stack, arrives("admin"), arrives("supervisor"), end.runs)


def inventory(world: World) -> None:
    """What the start has deployed, each object by its own id, and nothing beside it. What is left
    at the end is told by this list."""
    world.deployed = objects()
    assert {each.run for each in world.deployed} == {world.run}
    assert sorted((each.kind, each.game, each.part) for each in world.deployed) == [
        ("container", PUZZLE, "main"),
        ("container", BOX, "main"),
        ("network", PUZZLE, "callback"),
        ("network", PUZZLE, "mgmt"),
        ("network", PUZZLE, "proxy-main"),
        ("network", BOX, "mgmt"),
        ("network", BOX, "proxy-main"),
    ]
    world.volumes = volumes_of(world.deployed)
    instances = world.look(
        "select minigame_id, management_token_encrypted is not null, container_ref is not null "
        f"from minigame_instance where event_run_id = '{world.run}' order by minigame_id"
    )
    assert instances.split() == [f"{PUZZLE}|t|t", f"{BOX}|t|t"]
    assert world.look(PORTS.format(run=world.run)) == "1|0"


# How many of the run's ports are in use, and how many were given back as the run finished.
PORTS = (
    "select count(*) filter (where p.released_at is null), "
    "count(*) filter (where p.released_at = r.finished_at) from minigame_port p "
    "join minigame_instance i on i.id = p.minigame_instance_id "
    "join event_run r on r.id = i.event_run_id where r.id = '{run}'"
)


def nothing_is_left(world: World, last: Player) -> None:
    """After the last solve: the run over without anybody's word, and nothing of it there."""
    status = last.person.api("GET", "/event")["run"]["status"]
    assert status == "finished"
    finished_by = world.look(
        "select coalesce(actor_user_id::text, 'nobody') from audit_log "
        f"where action = 'event_run_finished' and event_run_id = '{world.run}'"
    )
    assert finished_by == "nobody"

    through = world.staff.finished("finish", world.run, FINISH_SECONDS)
    ids = {each.id for each in objects()}
    assert ids & {each.id for each in world.deployed} == set()
    assert ids == set()
    volumes = docker("volume", "ls", "--quiet").stdout.split()
    assert set(volumes) & set(world.volumes) == set()
    assert through, world.staff.jobs("finish", world.run)
    # One job has done it: nobody had to come after it.
    assert len(world.staff.jobs("finish", world.run)) == 1

    held = world.look(
        "select count(*) from minigame_instance where management_token_encrypted is not null "
        "or peer_token_encrypted is not null or container_ref is not null"
    )
    assert held == "0"
    assert world.look(PORTS.format(run=world.run)) == "0|1"
    assert world.staff.dead_jobs() == []

    # The run's port may stay open at the proxy until the next start, with nobody behind it.
    nobody = ("refused", "closed", "proxy")
    until("the box to be gone", lambda: last.knock() in nobody, seconds=30)
    shut_out(last)


def shut_out(player: Player) -> None:
    """The framework's own denial. The game answers strangers with a 403 as well, without a body, so
    the status alone would not say who refused."""
    answer = player.ask_for_the_board()
    told = (answer.status, answer.json().get("code"))  # a board holds the loot
    assert told == DENIED


def test_the_operator_prepares_and_starts_the_event(
    two: World, staff: Staff, arrives: Arrives, machine: Machine, tell: Tell
) -> None:
    two.staff = staff
    installed = staff.install(DEMO / "minigames")
    assert installed == {
        "installed": [f"minigame/{game.id}/{game.version}" for game in GAMES],
        "errors": [],
    }
    two.run = staff.prepare((DEMO / "event.yaml").read_text())
    people = staff.enrol(two.run, "anna", "ben", "cora")

    def team(name: str, *members: str) -> Team:
        made = staff.team(two.run, name, *(people[member]["user_id"] for member in members))
        return Team(made["id"], made["handle"], {who: people[who]["handle"] for who in members})

    two.north, two.south = team("North", "anna", "ben"), team("South", "cora")
    login = {"username": "anna", "password": "anna"}
    arrives("anna").refused("POST", "/auth/login", 409, "run_not_started", json=login)

    began = time.monotonic()
    staff.start(two.run)
    tell(f"the run was running {time.monotonic() - began:.1f} s after the start was asked for")

    two.anna = Player(arrives("anna"), "de", machine.app)
    two.ben = Player(arrives("ben"), "de", machine.app)
    two.cora = Player(arrives("cora"), "en", machine.app)
    two.anna.join()
    two.cora.join()
    login = {"username": "ben", "password": "ben"}
    two.ben.person.refused("POST", "/auth/login", 409, "activation_required", json=login)
    two.ben.join(staff.code_for(people["ben"]["user_id"]))
    two.a, two.b = (two.anna.challenge(order)["id"] for order in (1, 2))


def test_one_instance_per_game_is_deployed(two: World) -> None:
    inventory(two)


def where_the_games_live(world: World) -> None:
    """What the operator is shown of the two (api-surface.md §2.8): the host name the players find
    the one at, the port they find the other at, and both healthy. The containers it names are the
    ones that are there."""
    shown = world.staff.games()
    assert (shown["run_id"], shown["agent_reachable"]) == (world.run, True)
    puzzle, box = sorted(shown["items"], key=lambda game: game["minigame_id"])
    for game, name in ((puzzle, PUZZLE), (box, BOX)):
        assert (game["minigame_id"], game["health"], game["failed_teams"]) == (name, "healthy", [])
        [container] = game["containers"]
        assert (container["role"], container["state"]) == ("main", "running")
        there = docker("inspect", "--format", "{{.Id}}", container["handle"]).stdout.strip()
        deployed = [o.id for o in world.deployed if (o.kind, o.game) == ("container", name)]
        assert deployed == [there]

    assert (puzzle["hostname"], puzzle["ports"]) == (f"ahab.{REQUIRED['GF_EVENT_DOMAIN']}", [])
    [port] = box["ports"]
    assert (box["hostname"], port["container_port"], port["released_at"]) == (None, 22, None)
    world.box_port = port["host_port"]  # every player's text will say the same


def test_the_operator_sees_where_the_games_live(two: World) -> None:
    where_the_games_live(two)


def test_b_is_refused_before_a_is_solved(two: World) -> None:
    second = two.anna.challenge(2)
    assert (second["state"], second["offered"]) == ("locked", False)
    two.anna.person.refused("POST", f"/challenges/{two.b}/start", 409, "challenge_not_offered")


def test_the_key_exists_once_a_is_started_and_nobody_can_read_it(two: World) -> None:
    two.anna.start(1, two.staff)
    two.cora.start(1, two.staff)
    for player in (two.anna, two.ben, two.cora):
        player.go_to_the_cabin()
        solved = player.board()["solved"]  # a solved board holds the loot: not to be printed
        assert solved is False
        assert player.loot() == []

    puzzle, box = two.files(PUZZLE), two.files(BOX)
    for team in (two.north, two.south):
        team.key_seen = reward_in(puzzle, team.record, KEY)
        halves = sorted(team.key_seen.value)
        assert halves == ["private_key", "public_key"]
        for line in private_lines(team.key_seen.part("private_key")):
            assert holding(puzzle, line) == [team.record]
            assert holding(box, line) == []
        assert holding(box, team.key_seen.part("public_key")) == []
    assert two.north.key_seen != two.south.key_seen
    # The box has a private key of its own: what is looked for is the team's, not any.
    assert "etc/ssh/ssh_host_ed25519_key" in holding(box, "BEGIN OPENSSH PRIVATE KEY")


def test_the_player_who_wins_a_gets_the_key_and_every_member_reads_it(two: World) -> None:
    # South is in the middle of its own game, and stays there.
    board = two.cora.board()
    moves = solve(board["tiles"])
    two.half = two.cora.move(board["moves"], moves[: len(moves) // 2])
    solved = two.half["solved"]
    assert solved is False

    won = two.ben.finish_the_puzzle()

    assert won == [Loot(KEY, "ssh_keypair", two.north.key_seen)]  # the key as it was at the start
    two.ben.take_the_key()
    two.ben.sees_solved(1)
    for player in (two.anna, two.ben):
        assert player.loot() == [Loot(KEY, "ssh_keypair", two.north.key_seen, two.a)]
    assert two.cora.loot() == []

    assert two.announced_to(two.north) == [("challenge.solved", ["challenge_id"], two.a)]
    assert two.solver(two.north, two.a) == "nobody"  # the game reported it, and knows no person


def test_north_is_out_of_a_and_south_plays_on(two: World) -> None:
    shut_out(two.anna)
    shut_out(two.ben)
    two.anna.person.refused("POST", f"/challenges/{two.a}/start", 409, "challenge_not_offered")

    through = two.staff.finished("teardown", f"{PUZZLE}:{two.north.id}", TEARDOWN_SECONDS)
    puzzle = two.files(PUZZLE)
    assert two.north.record not in puzzle
    assert two.south.record in puzzle
    assert through, two.staff.jobs("teardown", f"{PUZZLE}:{two.north.id}")

    board = two.cora.board()
    now = [board[member] for member in ("tiles", "moves", "solved")]
    left = [two.half[member] for member in ("tiles", "moves", "solved")]
    assert now == left


def test_a_solved_a_alone_hands_nothing_to_b(two: World) -> None:
    """B can be started and is not: the moment in which the key is the team's and not yet B's."""
    second = two.anna.challenge(2)
    assert (second["state"], second["offered"]) == ("startable", True)
    assert two.staff.jobs("provision", f"{BOX}:{two.north.id}") == []
    box = two.files(BOX)
    assert two.north.record not in box
    assert holding(box, two.north.key_seen.part("public_key")) == []


def test_b_gets_the_public_key_alone_and_only_once_it_is_started(two: World) -> None:
    two.anna.start(2, two.staff)  # the game refuses a provision that carries the private half

    box = two.files(BOX)
    assert two.north.record in holding(box, two.north.key_seen.part("public_key"))
    for line in private_lines(two.north.key_seen.part("private_key")):
        assert holding(box, line) == []
    # South has started A and not solved it.
    assert two.south.record not in box
    assert holding(box, two.south.key_seen.part("public_key")) == []


def test_everyone_logs_in_as_themselves_with_the_line_from_their_text(two: World) -> None:
    two.anna.take_the_key()  # the one the framework has shown her

    two.cora.finish_the_puzzle()
    two.cora.sees_solved(1)
    assert two.cora.loot() == [Loot(KEY, "ssh_keypair", two.south.key_seen, two.a)]
    two.cora.take_the_key()
    two.cora.start(2, two.staff)

    # anna and ben hold the same key: whose line it was shows in the name alone.
    for player, team in ((two.anna, two.north), (two.ben, two.north), (two.cora, two.south)):
        own = team.handles[player.person.name]
        told = player.read_where_to_log_in(2)
        assert (told.user, told.port) == (own, str(two.box_port))
        assert player.log_in() == own
    assert len({*two.north.handles.values(), *two.south.handles.values()}) == 3
    assert two.cora.knock().startswith("SSH-2.0-")  # what will not be there after the run


def test_another_teams_flag_is_refused(two: World, tell: Tell) -> None:
    two.held = {
        "anna": two.anna.person.hold(two.anna.at),
        "cora": two.cora.person.hold(two.cora.at),
    }
    for name, session in two.held.items():
        assert session.says(f"{name} is in") == f"{name} is in"

    began = time.monotonic()
    two.anna.change_the_script()
    two.cora.change_the_script()
    two.north.flag, two.south.flag = two.anna.wait_for_the_flag(), two.cora.wait_for_the_flag()
    tell(f"two teams: both flags {time.monotonic() - began:.1f} s after the scripts were changed")
    assert two.north.flag != two.south.flag

    path = f"/challenges/{two.b}/flag"
    two.cora.person.refused("POST", path, 422, "flag_incorrect", json={"flag": two.north.flag})
    state = two.cora.challenge(2)["state"]
    assert state == "active"
    scored = f"team_id = '{two.south.id}' and challenge_id = '{two.b}'"
    assert two.look(f"select count(*) from score_entry where {scored}") == "0"


def credentials(box: Files, team: Team) -> dict[str, list[str]]:
    """Everything in the box that lets the team in or runs for it, each kind on its own."""
    service = f"svc-{team.handle}"
    names = {*team.handles.values(), service}
    accounts = {line.split(":")[0] for line in box["etc/passwd"].decode().splitlines()}
    return {
        "record": [path for path in [team.record] if path in box],
        "keys": [path for path in box if path.removeprefix("etc/ssh/game-keys/") in names],
        "accounts": sorted(names & accounts),
        "job": [path for path in [f"var/lib/game-jobs/{service}"] if path in box],
    }


def test_a_flag_solves_b_and_the_announcement_names_nobody(two: World) -> None:
    for name, session in two.held.items():
        assert session.says(f"{name} is still in") == f"{name} is still in"
    two.box_before = two.files(BOX)

    two.anna.submit(2, two.north.flag)

    assert two.announced_to(two.north) == [
        ("challenge.solved", ["challenge_id"], two.a),
        ("challenge.solved", ["challenge_id"], two.b),
    ]
    who = two.anna.person.api("GET", "/auth/session")["user_id"]
    assert two.solver(two.north, two.b) == who  # the framework knows, and tells ben nothing
    listed = two.staff.supervisor.api("GET", "/users?limit=200")["items"]
    [anna] = [user for user in listed if user["id"] == who]
    # Looked for is what the framework holds of anna, so that finding nothing says something.
    assert anna["display_name"] == DISPLAY_NAMES["anna"]
    names = {
        "id": who,
        "user name": anna["username"],
        "handle": two.north.handles["anna"],
        "display name": anna["display_name"],
    }
    for path in ("/challenges", f"/challenges/{two.b}", "/event"):
        read = two.ben.person.api("GET", path)
        named = named_in(read, names)
        assert named == [], path
    state = two.ben.challenge(2)["state"]
    assert state == "solved"


def test_north_is_out_of_b_and_souths_open_session_goes_on(two: World) -> None:
    through = two.staff.finished("teardown", f"{BOX}:{two.north.id}", TEARDOWN_SECONDS)
    before, after = two.box_before, two.files(BOX)

    for team, players in ((two.north, 2), (two.south, 1)):
        counted = {kind: len(found) for kind, found in credentials(before, team).items()}
        assert counted == {"record": 1, "keys": players, "accounts": players + 1, "job": 1}
    assert credentials(after, two.north) == {"record": [], "keys": [], "accounts": [], "job": []}
    assert credentials(after, two.south) == credentials(before, two.south)
    assert through, two.staff.jobs("teardown", f"{BOX}:{two.north.id}")

    assert two.held["anna"].ended(seconds=15)
    for player in (two.anna, two.ben):
        assert player.try_to_log_in() == player.refusal

    assert two.held["cora"].says("cora plays on") == "cora plays on"
    assert two.cora.log_in() == two.south.handles["cora"]
    status = two.cora.person.api("GET", "/event")["run"]["status"]
    assert status == "running"


def test_the_last_solve_ends_the_run_and_nothing_is_left(two: World, tell: Tell) -> None:
    two.cora.submit(2, two.south.flag)
    began = time.monotonic()
    nothing_is_left(two, two.cora)
    tell(f"two teams: nothing left {time.monotonic() - began:.1f} s after the last flag")
    tell(f"two teams: {time.monotonic() - two.began:.0f} s from the preparation to the end")


# ==================================================================== two people, each alone


class Solo(World):
    """The same event for people who play alone, after the teams have gone."""

    dora: Player
    emil: Player
    teams: dict[str, str]  # the id of each one's team, by name
    last_flag: Secret[str]


@pytest.fixture(scope="module")
def solo(stack: Stack) -> Solo:
    return Solo(stack)


# The standings as the framework has them. `GET /leaderboard` is M5's, so the service that will
# answer it is asked, inside the API's container, in a transaction that cannot write.
STANDINGS = """\
import json, sys, uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from gameframework.db.models.runs import EventRun
from gameframework.db.session import get_engine
from gameframework.services.ledger import leaderboard

with Session(get_engine()) as db:
    db.execute(text("set transaction read only"))
    run = db.get(EventRun, uuid.UUID(sys.argv[1]))
    print(json.dumps([[str(each.team_id), each.points] for each in leaderboard(db, run)]))
"""


def test_a_solo_import_makes_a_team_of_everyone(
    solo: Solo, staff: Staff, arrives: Arrives, machine: Machine
) -> None:
    solo.staff = staff
    event = yaml.safe_load((DEMO / "event.yaml").read_text())
    alone = yaml.safe_dump({**event, "participation_mode": "solo"}, allow_unicode=True)
    solo.run = staff.prepare(alone)
    people = staff.enrol(solo.run, "dora", "emil")

    listed = staff.supervisor.api("GET", "/teams?limit=200")["items"]
    made = {
        team["id"]: team["captain_user_id"] for team in listed if team["event_run_id"] == solo.run
    }
    ids = {person["user_id"]: name for name, person in people.items()}
    assert sorted(made.values()) == sorted(ids)  # one each, and nobody has asked for a team
    solo.teams = {ids[captain]: team for team, captain in made.items()}

    staff.start(solo.run)
    inventory(solo)
    where_the_games_live(solo)
    solo.dora = Player(arrives("dora"), "de", machine.app)
    solo.emil = Player(arrives("emil"), "en", machine.app)
    for player in (solo.dora, solo.emil):
        player.join()  # without a code: everybody is the captain of their own team
        session = player.person.api("GET", "/auth/session")
        assert session["is_captain"] is True
        assert session["team_id"] == solo.teams[player.person.name]


def test_two_people_play_alone_and_the_standings_are_per_person(solo: Solo, tell: Tell) -> None:
    both = (solo.dora, solo.emil)
    for player in both:
        player.start(1, solo.staff)
    for player in both:
        player.go_to_the_cabin()
        player.finish_the_puzzle()
        player.take_the_key()
        player.sees_solved(1)
        player.start(2, solo.staff)
        assert player.read_where_to_log_in(2).port == str(solo.box_port)
        player.log_in()
        assert player.knock().startswith("SSH-2.0-")

    began = time.monotonic()
    for player in both:
        player.change_the_script()
    flags = [player.wait_for_the_flag() for player in both]
    tell(f"two alone: both flags {time.monotonic() - began:.1f} s after the scripts were changed")

    solo.dora.submit(2, flags[0])
    solo.last_flag = flags[1]
    # One has finished and one has not: two equal numbers would fit a wrong grouping as well.
    standings = json.loads(in_backend(solo.stack, STANDINGS, solo.run))
    assert sorted(standings) == sorted([[solo.teams["dora"], 300], [solo.teams["emil"], 100]])


def test_the_solo_run_ends_by_its_last_solve_and_nothing_is_left(
    solo: Solo, tell: Tell, end: End
) -> None:
    solo.emil.submit(2, solo.last_flag)
    nothing_is_left(solo, solo.emil)

    # A solve is its team's, and here the team is the person: every member of the team that solved,
    # which is one row for each solve and the one who played. Who submitted a flag is known beside
    # it; the puzzle reports its solve itself and names nobody, in this mode as in the other.
    solves = solo.look(
        "select member.username, c.order_num, coalesce(solver.username, 'nobody') "
        "from team_challenge tc join challenge c on c.id = tc.challenge_id "
        "join event_participation p on p.team_id = tc.team_id "
        'join "user" member on member.id = p.user_id '
        'left join "user" solver on solver.id = tc.solved_by_user_id '
        f"where p.event_run_id = '{solo.run}' and tc.state = 'solved' order by 1, 2"
    )
    assert solves.split() == ["dora|1|nobody", "dora|2|dora", "emil|1|nobody", "emil|2|emil"]
    tell(f"two alone: {time.monotonic() - solo.began:.0f} s from the preparation to the end")
    end.reached = True
