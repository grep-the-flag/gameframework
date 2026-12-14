"""H7 (M3-Task-Plan.md Task 19, Steps 4 and 5): the demo event played from the operator's first
login to the last solve, over the real stack with the released games.

It takes the operator's and the players' own path and nothing beside it. Every request goes to the
edge from the players' network, each person with a session of their own, and the first administrator
comes from the host command. The database and the containers are only looked at, and the database
keeps the test from writing.

The tests walk one event in order, each leaving the state the next stands on: run them with `-x`.
They bring up a stack of their own and need a daemon without another one.
"""

import subprocess
from collections.abc import Callable, Iterator

import pytest

from ..stack.compose_cli import REQUIRED
from .h7.look import files_of, holding, objects
from .h7.person import Connection, Machine, Person, until
from .harness import (
    EDGE_ADDRESS,
    REPO,
    Stack,
    docker,
    player_network,
    production_stack,
    sql,
    ssh_client,
)

pytestmark = pytest.mark.playthrough

PLAYERS_MACHINE = REPO / "backend/tests/integration/h7"
FIRST_PASSWORD = "handed-over-by-the-admin"
OWN_PASSWORD = "chosen-by-supervisor"

Arrives = Callable[[str], Person]


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    """The stack alone, without the suites' own minigames."""
    left = objects()
    assert left == [], "the daemon still has another run's instances: remove them first"
    with production_stack(fixtures=False) as running:
        assert running.up.returncode == 0, running.up.stderr[-4000:]
        yield running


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


def test_staff_log_in_at_the_edge_each_with_a_session_of_their_own(
    stack: Stack, arrives: Arrives
) -> None:
    admin, supervisor, stranger = arrives("admin"), arrives("supervisor"), arrives("stranger")
    # The proxy is up before it has its routes: it asks the framework for them every few seconds.
    until("the edge to know the framework", lambda: admin.serves("/health"), seconds=30)
    username, password = first_administrator(stack).stdout.split()
    assert username == "admin"

    admin.api("POST", "/auth/login", json={"username": username, "password": password})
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
    assert supervisor.api("GET", "/users")["items"]
    assert admin.api("GET", "/auth/session") == first  # nobody else's login touched it
    stranger.refused("GET", "/auth/session", 401, "session_required")


def test_a_look_changes_nothing_and_finds_what_is_there(stack: Stack, machine: Machine) -> None:
    """Both ways of looking, on something that is known to be there."""
    names = 'select username from "user" order by username'
    assert sql(stack, names, read_only=True).split() == ["admin", "supervisor"]
    with pytest.raises(subprocess.CalledProcessError) as refused:
        sql(stack, "delete from audit_log", read_only=True)
    assert "read-only transaction" in refused.value.stderr

    keeper = Person(machine, "keeper")
    keeper.keep_key("a line nobody else has\n")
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
