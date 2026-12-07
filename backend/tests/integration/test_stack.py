"""The production stack, running (M3-Task-Plan.md Task 5 Step 4; H4).

compose.yaml alone is brought up (harness.py), and every assertion reads the running stack: the
daemon's view of its containers, what answers on its networks, what the database holds. Four
claims:

- the component ledger of ADR-0021 — seven always-on services, each healthy, beside the one-shot
  migration, which has completed;
- an instance's management network holds no listening service but the instance's own management
  port — the observable form of "the API is never on a management network" (ADR-0021), and the
  only thing that catches a worker run inside the API container;
- a frontend release rebuilds and recreates the frontend alone (ADR-0021, "The frontend is its own
  container");
- the Step 2 items `docker compose config` cannot see: the image's migrations run to head, the
  API and the worker start only after them, and the data directory is appuser's and a volume.

The fixture images reach the daemon through the agent's `preload_image`, by digest, and the
two-container fixture is deployed through the agent, as the worker will.
"""

import json
import re
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from ..stack.compose_cli import LEDGER, ONE_SHOT, REPO
from .harness import (
    MANAGEMENT_PORT,
    PYTHON_IMAGE,
    Stack,
    docker,
    pair_web_body,
    production_stack,
    scan,
)

pytestmark = pytest.mark.integration

BACKEND = REPO / "backend"
# The services compose.yaml gives a healthcheck; the rest are asked for their own health below.
HEALTHCHECKED = {"db", "callback-ingress", "traefik"}
# Fixed by the image (backend/Dockerfile), which the data volume is mounted on.
DATA_DIR = "/var/lib/gameframework"
# Every container a frontend release must leave alone (ADR-0021: "every frontend fix becomes a
# backend deployment" is the alternative it rejects).
UNTOUCHED = ["backend", "worker", "agent"]

Identity = tuple[str, str, int]


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    with production_stack() as running:
        yield running


@pytest.fixture(scope="module")
def preloaded(stack: Stack) -> dict[str, tuple[int, dict[str, Any]]]:
    return {
        role: stack.command("preload_image", {"image_ref": reference})
        for role, reference in stack.images.items()
    }


@pytest.fixture(scope="module")
def instance(
    stack: Stack, preloaded: dict[str, tuple[int, dict[str, Any]]]
) -> Iterator[dict[str, Any]]:
    body = pair_web_body(stack.images)
    status, deployed = stack.command("deploy_instance", body)
    assert status == 200, (deployed, preloaded)
    try:
        yield deployed
    finally:
        stack.command("remove_instance", {"instance_id": body["instance_id"]})


def timestamp(container: dict[str, Any], key: str) -> datetime:
    # Docker's timestamps carry nanoseconds; datetime holds microseconds.
    value: str = container["State"][key]
    seconds, _, fraction = value.rstrip("Z").partition(".")
    return datetime.fromisoformat(f"{seconds}.{(fraction + '000000')[:6]}+00:00")


# --- the component ledger -------------------------------------------------------------------


def test_the_stack_is_the_ledger_each_running_and_the_migration_completed(stack: Stack) -> None:
    observed = {
        name: (row["State"], row["Health"], row["ExitCode"])
        for name, row in stack.services().items()
    }
    expected = {
        **{name: ("running", "healthy" if name in HEALTHCHECKED else "", 0) for name in LEDGER},
        **{name: ("exited", "", 0) for name in ONE_SHOT},
    }
    assert observed == expected, stack.up.stderr


def test_the_api_answers_its_health_route(stack: Stack) -> None:
    assert stack.get("http://backend:8000/api/v1/health") == (200, '{"status":"ok"}')


def test_the_agent_answers_its_health_route(stack: Stack) -> None:
    assert stack.get(f"http://{stack.agent_address}:8000/v1/health") == (200, '{"status":"ok"}')


def test_the_frontend_serves_the_build(stack: Stack) -> None:
    status, page = stack.get("http://frontend:8080/")
    assert status == 200
    assert '<div id="root">' in page


def test_the_worker_runs_its_loop_without_a_restart(stack: Stack) -> None:
    worker = stack.inspect(stack.container("worker"))
    logs = docker("logs", worker["Name"].lstrip("/")).stderr
    assert (worker["State"]["Status"], worker["RestartCount"]) == ("running", 0)
    # `python -m` runs the module as __main__, which is the logger's name.
    started = re.compile(r"INFO:__main__:worker \S+ started")
    assert any(started.fullmatch(line) for line in logs.splitlines()), logs


# --- the fixtures, through the agent --------------------------------------------------------


@pytest.mark.parametrize("role", ["main", "companion"])
def test_each_fixture_arrives_through_the_agents_preload_by_digest(
    stack: Stack, preloaded: dict[str, tuple[int, dict[str, Any]]], role: str
) -> None:
    # Contract §5.7: pulled, because the harness left the daemon holding nothing of it.
    reference = stack.images[role]
    status, body = preloaded[role]
    assert status == 200, body
    assert {key: value for key, value in body.items() if key != "size_bytes"} == {
        "image_ref": reference,
        "digest": reference.partition("@")[2],
        "pulled": True,
    }
    digests = json.loads(
        docker("image", "inspect", "--format", "{{json .RepoDigests}}", reference).stdout
    )
    assert reference in digests


# --- the management network -----------------------------------------------------------------


@pytest.fixture(scope="module")
def management_scan(
    stack: Stack, instance: dict[str, Any]
) -> Iterator[tuple[list[tuple[str, int]], dict[str, Any]]]:
    name = next(network["name"] for network in instance["networks"] if network["kind"] == "mgmt")
    probe = f"{stack.project}-probe"
    docker(
        "run", "--detach", "--name", probe, "--network", name,
        "--entrypoint", "sleep", PYTHON_IMAGE, "3600",
    )  # fmt: skip
    try:
        network = json.loads(docker("network", "inspect", name).stdout)[0]
        members = {
            entry["Name"]: entry["IPv4Address"].partition("/")[0]
            for entry in network["Containers"].values()
        }
        gateways = [entry["Gateway"] for entry in network["IPAM"]["Config"] if "Gateway" in entry]
        # Every address the network holds but the probe's own, and the host's end of it:
        # everything a game on this network can open a connection to.
        others = {address for member, address in members.items() if member != probe}
        found = scan(probe, sorted(others | set(gateways)))
        yield found, {"members": members, "gateways": gateways}
    finally:
        docker("rm", "--force", probe, check=False)


def test_nothing_on_the_management_network_listens_but_the_instances_management_port(
    instance: dict[str, Any], management_scan: tuple[list[tuple[str, int]], dict[str, Any]]
) -> None:
    # ADR-0021: the worker connects outward to the game, and nothing on that network listens for
    # the game. An API attached here answers on its own port, and this finds it.
    found, network = management_scan
    members = set(network["members"].values())
    main = next(c["handle"] for c in instance["containers"] if c["role"] == "main")
    on_members = [(host, port) for host, port in found if host in members]
    assert on_members == [(network["members"][main], MANAGEMENT_PORT)], network


def test_the_host_answers_nothing_on_the_management_network(
    management_scan: tuple[list[tuple[str, int]], dict[str, Any]],
) -> None:
    # The network's gateway is the host's end of the bridge. `internal` removes the route out,
    # not the host's own listeners on that address.
    found, network = management_scan
    assert [(host, port) for host, port in found if host in network["gateways"]] == [], network


# --- the Step 2 items, live -----------------------------------------------------------------


def test_the_images_migrations_ran_to_the_repositorys_head(stack: Stack) -> None:
    # The migrate service runs `alembic upgrade head` from the production image: the repository's
    # head in the database is the image carrying alembic.ini and the migrations, and running them.
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    heads = list(ScriptDirectory.from_config(config).get_heads())
    # Not checked: no migration run leaves no alembic_version table, and that is the assertion's
    # to report, not an error before it.
    read = docker(
        "exec", stack.container("db"), "psql", "--username", "gameframework",
        "--dbname", "gameframework", "--tuples-only", "--no-align",
        "--command", "SELECT version_num FROM alembic_version", check=False,
    )  # fmt: skip
    assert heads
    assert read.stdout.split() == heads, read.stderr


@pytest.mark.parametrize("name", ["backend", "worker"])
def test_the_api_and_the_worker_start_only_after_the_migrations_completed(
    stack: Stack, name: str
) -> None:
    # A restart would move StartedAt past the migration even if the first start had not waited:
    # hence no restart.
    migrate = stack.inspect(stack.container("migrate"))
    container = stack.inspect(stack.container(name))
    assert container["RestartCount"] == 0
    assert timestamp(container, "StartedAt") > timestamp(migrate, "FinishedAt")


def test_the_data_directory_belongs_to_the_user_the_api_runs_as(stack: Stack) -> None:
    # Read from the image, over the stack's volume, so that an API that cannot start — which is
    # what a directory it cannot write does to it — is not an error before the assertion.
    backend = stack.inspect(stack.container("backend"))
    owner = docker(
        "run", "--rm", "--volume", f"{stack.project}_appdata:{DATA_DIR}", "--entrypoint", "stat",
        backend["Image"], "-c", "%U:%G", DATA_DIR,
    ).stdout.strip()  # fmt: skip
    assert (owner, backend["Config"]["User"]) == ("appuser:appuser", "appuser")


def test_the_data_directory_is_the_stacks_volume(stack: Stack) -> None:
    mounts = stack.inspect(stack.container("backend"))["Mounts"]
    assert [(m["Type"], m["Name"]) for m in mounts if m["Destination"] == DATA_DIR] == [
        ("volume", f"{stack.project}_appdata")
    ]


def test_the_image_declares_the_data_directory_a_volume(stack: Stack) -> None:
    image = stack.inspect(stack.container("backend"))["Image"]
    volumes = json.loads(
        docker("image", "inspect", "--format", "{{json .Config.Volumes}}", image).stdout
    )
    assert volumes == {DATA_DIR: {}}


# --- a frontend release ---------------------------------------------------------------------


def identity(stack: Stack, service: str) -> Identity:
    container = stack.inspect(stack.container(service))
    return container["Id"], container["State"]["StartedAt"], container["RestartCount"]


@pytest.fixture(scope="module")
def release(stack: Stack) -> dict[str, tuple[Identity, Identity]]:
    """A frontend release — last in this module, after the other tests have read the stack: the
    frontend image rebuilt from scratch, so that it is a new image, and then the whole stack
    brought up, which is where Compose decides what a changed image takes with it. (`up frontend`
    alone would bind nothing: it never reaches a service outside the frontend's own dependencies.)
    Each service's container id, start time and restart count, before and after."""
    services = [*UNTOUCHED, "frontend"]
    before = {name: identity(stack, name) for name in services}
    stack.compose("build", "--no-cache", "frontend")
    stack.compose("up", "--detach", "--wait", "--wait-timeout", "300")
    return {name: (before[name], identity(stack, name)) for name in services}


def test_a_frontend_release_recreates_the_frontend(
    release: dict[str, tuple[Identity, Identity]],
) -> None:
    before, after = release["frontend"]
    assert after[0] != before[0]


@pytest.mark.parametrize("name", UNTOUCHED)
def test_a_frontend_release_leaves_the_backend_side_running_as_it_was(
    release: dict[str, tuple[Identity, Identity]], name: str
) -> None:
    before, after = release[name]
    assert after == before
