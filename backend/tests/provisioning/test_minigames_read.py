"""M3-Task-Plan.md Task 12 Step 4: `GET /minigames` (api-surface.md §2.8; data-model.md §3.15,
§3.16; ADR-0018, ADR-0022).

One row per instance of the current run — the staff read on which a parked `provision_failed` shows
beside `GET /jobs`: both containers and the running state of each, health, hostname, published
ports, the effective `resources` and the teams' provisioning.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from gameframework.api.deps import get_orchestrator
from gameframework.db.models.identity import Role
from gameframework.db.models.infrastructure import InstalledArtifact
from gameframework.db.models.play import TeamChallengeState
from gameframework.db.models.runs import RunStatus
from gameframework.db.models.runtime import InstanceHealth, PortSource
from gameframework.main import app
from gameframework.services.orchestrator import AgentError
from gameframework.services.passwords import hash_password

from ..conftest import make_minigame_port
from .conftest import World, login

MakeWorld = Callable[..., World]
State = TeamChallengeState


@pytest.fixture
def agent_of(client: TestClient) -> Iterator[Callable[[World], None]]:
    """The route asks the world's own agent, the one its instance is deployed on."""

    def use(world: World) -> None:
        app.dependency_overrides[get_orchestrator] = lambda: world.agent

    yield use
    app.dependency_overrides.pop(get_orchestrator, None)


def _read(client: TestClient, query: str = "") -> dict[str, Any]:
    response = client.get(f"/api/v1/minigames{query}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_one_row_per_instance_with_what_the_operator_needs(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world(http_port=8123)
    seen = datetime(2030, 1, 1, 12, tzinfo=UTC)
    world.instance.hostname = "ahab.event.example.com"
    world.instance.health = InstanceHealth.healthy
    world.instance.last_health_at = seen
    world.instance.container_ref = f"gf-{world.instance.id.hex}-main"
    make_minigame_port(world.db, world.instance, container_port=22, host_port=24022)
    make_minigame_port(
        world.db,
        world.instance,
        container_port=2222,
        host_port=24023,
        source=PortSource.override,
        override_reason="taken",
    )
    world.db.commit()
    world.deploy()
    agent_of(world)
    login(client, world.db, Role.admin)

    body = _read(client)

    assert body["run_id"] == str(world.run.id)
    assert body["agent_reachable"] is True
    assert body["next_cursor"] is None
    [row] = body["items"]
    assert row["id"] == str(world.instance.id)
    assert row["minigame_id"] == world.instance.minigame_id
    assert row["hostname"] == "ahab.event.example.com"
    assert row["solve_mode"] == "flag"
    assert row["health"] == "healthy"
    assert datetime.fromisoformat(row["last_health_at"]) == seen
    assert row["containers"] == [
        {"role": "main", "handle": f"gf-{world.instance.id.hex}-main", "state": "running"}
    ]
    assert row["ports"] == [
        {"container_port": 22, "host_port": 24022, "source": "allocated", "released_at": None},
        {"container_port": 2222, "host_port": 24023, "source": "override", "released_at": None},
    ]
    assert row["resources"] == {
        "main": {"cpu": "0.5", "memory": "512M", "pids": 256},
        "companion": None,
    }


def test_a_released_port_is_still_listed_with_the_instant_it_was_released(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    """data-model.md §3.16: the row survives the release as the record of the mapping the players
    used, and `GET /minigames` keeps listing it, with its `released_at`."""
    world = make_world(run_status=RunStatus.finished)
    released = datetime(2030, 1, 1, 12, tzinfo=UTC)
    make_minigame_port(
        world.db, world.instance, container_port=22, host_port=24022, released_at=released
    )
    make_minigame_port(world.db, world.instance, container_port=2222, host_port=24023)
    agent_of(world)
    login(client, world.db, Role.admin)

    [row] = _read(client)["items"]

    [released_row, live_row] = row["ports"]
    assert released_row["host_port"] == 24022
    assert datetime.fromisoformat(released_row["released_at"]) == released
    assert (live_row["host_port"], live_row["released_at"]) == (24023, None)


def test_a_two_container_instance_names_both_and_the_state_of_each(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world(companion=True)
    world.deploy()
    world.agent.script_container_state(str(world.instance.id), "companion", "exited")
    agent_of(world)
    login(client, world.db, Role.gameadmin)

    [row] = _read(client)["items"]

    assert [(c["role"], c["state"]) for c in row["containers"]] == [
        ("main", "running"),
        ("companion", "exited"),
    ]
    assert row["resources"]["companion"] == {"cpu": "0.25", "memory": "128M", "pids": 256}


def test_the_effective_resources_are_the_override_where_there_is_one(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world(companion=True)
    world.instance.resources_override = {
        "cpu": "2",
        "memory": "2G",
        "pids": 512,
        "companion": {"cpu": "1", "memory": "1G"},
    }
    world.db.commit()
    world.deploy()
    agent_of(world)
    login(client, world.db, Role.admin)

    [row] = _read(client)["items"]

    assert row["resources"] == {
        "main": {"cpu": "2", "memory": "2G", "pids": 512},
        "companion": {"cpu": "1", "memory": "1G", "pids": 256},
    }


def test_a_parked_team_shows_on_the_instance_it_failed_on(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world(row_state=State.provision_failed)
    world.row.provision_attempts = 5
    world.db.commit()
    world.deploy()
    agent_of(world)
    login(client, world.db, Role.admin)

    [row] = _read(client)["items"]

    assert row["teams"] == {"provisioning": 0, "active": 0, "provision_failed": 1}
    assert row["failed_teams"] == [
        {
            "team_id": str(world.team.id),
            "team_handle": world.team.handle,
            "challenge_id": str(world.challenge.id),
            "provision_attempts": 5,
        }
    ]


def test_the_counts_are_per_state(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world(row_state=State.active)
    world.deploy()
    agent_of(world)
    login(client, world.db, Role.admin)

    [row] = _read(client)["items"]

    assert row["teams"] == {"provisioning": 0, "active": 1, "provision_failed": 0}
    assert row["failed_teams"] == []


def test_an_agent_that_cannot_be_asked_leaves_the_states_unknown_and_the_rest_served(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world()
    world.deploy()
    world.agent.fail_next(
        "query_observed_state", AgentError(503, "runtime_unavailable", None, transient=True)
    )
    agent_of(world)
    login(client, world.db, Role.admin)

    body = _read(client)

    assert body["agent_reachable"] is False
    [row] = body["items"]
    assert [c["state"] for c in row["containers"]] == [None]
    assert row["minigame_id"] == world.instance.minigame_id


def test_an_instance_the_runtime_does_not_hold_has_no_container_state(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world()  # never deployed in the agent
    agent_of(world)
    login(client, world.db, Role.admin)

    body = _read(client)

    assert body["agent_reachable"] is True
    assert [c["state"] for c in body["items"][0]["containers"]] == [None]


def test_an_artifact_that_has_left_the_store_leaves_the_resources_null_and_the_rest_served(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world()
    world.db.execute(delete(InstalledArtifact))
    world.db.commit()
    agent_of(world)
    login(client, world.db, Role.admin)

    [row] = _read(client)["items"]

    assert row["resources"] is None
    assert row["minigame_id"] == world.instance.minigame_id


def test_a_run_with_no_instance_lists_nothing_and_asks_the_agent_nothing(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    world = make_world()
    world.db.delete(world.instance)
    world.db.commit()
    agent_of(world)
    login(client, world.db, Role.admin)

    body = _read(client)

    assert (body["run_id"], body["items"], body["agent_reachable"]) == (
        str(world.run.id),
        [],
        True,
    )
    assert world.agent.calls == []


def test_a_run_before_its_start_is_listed_too(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    """The operator reads the limits and ports before the run starts (§2.8)."""
    world = make_world(run_status=RunStatus.created)
    agent_of(world)
    login(client, world.db, Role.admin)

    body = _read(client)

    assert body["run_id"] == str(world.run.id)
    assert len(body["items"]) == 1


def test_only_the_current_runs_instances_are_listed(
    client: TestClient, make_world: MakeWorld, agent_of: Callable[[World], None]
) -> None:
    created = make_world(run_status=RunStatus.created)
    running = make_world(run_status=RunStatus.running)
    agent_of(running)
    login(client, running.db, Role.admin)

    body = _read(client)

    assert body["run_id"] == str(running.run.id)
    assert [row["id"] for row in body["items"]] == [str(running.instance.id)]
    assert str(created.instance.id) not in [row["id"] for row in body["items"]]


def test_with_no_current_run_there_is_nothing_to_list(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = make_world(run_status=RunStatus.destroyed)
    login(client, world.db, Role.admin)

    body = _read(client)

    assert body == {"run_id": None, "agent_reachable": True, "items": [], "next_cursor": None}


@pytest.mark.parametrize("role", [Role.admin, Role.gameadmin])
def test_staff_may_read(client: TestClient, make_world: MakeWorld, role: Role) -> None:
    world = make_world()
    login(client, world.db, role)

    assert client.get("/api/v1/minigames").status_code == 200


def test_a_player_may_not_and_a_stranger_is_unauthenticated(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = make_world()
    assert client.get("/api/v1/minigames").status_code == 401
    player = world.users[0]
    player.password_hash = hash_password(player.username)
    world.db.commit()
    client.post(
        "/api/v1/auth/login", json={"username": player.username, "password": player.username}
    )

    response = client.get("/api/v1/minigames")

    assert response.status_code == 403
    assert response.json()["code"] == "role_denied"


def test_the_page_size_is_bounded(client: TestClient, make_world: MakeWorld) -> None:
    world = make_world()
    login(client, world.db, Role.admin)

    assert client.get("/api/v1/minigames?limit=0").status_code == 422
    assert len(_read(client, "?limit=1")["items"]) == 1
