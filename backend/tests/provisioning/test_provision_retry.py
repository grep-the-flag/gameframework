"""M3-Task-Plan.md Task 12 Step 4: `POST /minigames/{id}/teams/{team_id}/provision-retry`
(api-surface.md §2.8, §2.7; data-model.md §3.12).

`{id}` is the instance's id — the row `GET /minigames` lists. The route sets the parked challenge
back to `provisioning` **before** it enqueues: a dead job retried on its own would find
`provision_failed` and do nothing.
"""

import uuid
from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.feedback import AuditLog, AuditScope
from gameframework.db.models.identity import Role
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.play import TeamChallengeState
from gameframework.db.models.runs import RunStatus
from gameframework.services import jobs
from gameframework.services.passwords import hash_password

from ..conftest import make_event_run, make_team
from .conftest import World, login

MakeWorld = Callable[..., World]
State = TeamChallengeState


def _parked_world(make_world: MakeWorld, **kwargs: object) -> World:
    """A team parked `provision_failed` behind a dead job, five attempts spent."""
    world = make_world(row_state=State.provision_failed, **kwargs)
    world.job.state = JobState.dead
    world.job.attempts = jobs.max_attempts(jobs.PROVISION_JOB_TYPE)
    world.row.provision_attempts = 5
    world.db.commit()
    return world


def _retry(
    client: TestClient,
    world: World,
    *,
    instance: uuid.UUID | None = None,
    team: uuid.UUID | None = None,
) -> httpx.Response:
    return client.post(
        f"/api/v1/minigames/{instance or world.instance.id}/teams/{team or world.team.id}"
        "/provision-retry"
    )


def _provision_jobs(db: Session) -> list[Job]:
    return list(db.execute(select(Job).where(Job.job_type == jobs.PROVISION_JOB_TYPE)).scalars())


def test_a_retry_sets_the_row_back_to_provisioning_and_enqueues_a_fresh_job(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = _parked_world(make_world)
    started_at, attempt = world.row.started_at, world.row.callback_jti
    assert attempt is not None
    login(client, world.db, Role.admin)
    assert world.row.state is State.provision_failed  # it was parked first
    assert [j.state for j in _provision_jobs(world.db)] == [JobState.dead]

    response = _retry(client, world)

    assert response.status_code == 202, response.text
    world.db.refresh(world.row)
    assert world.row.state is State.provisioning
    # what it keeps: when the team began, and how many attempts were made so far
    assert world.row.started_at == started_at
    assert world.row.callback_jti == attempt  # one attempt, one token, across a retry
    assert world.row.provision_attempts == 5
    old, fresh = sorted(_provision_jobs(world.db), key=lambda j: j.state is JobState.pending)
    assert old.id == world.job.id and old.state is JobState.dead  # the record of the failure stays
    assert fresh.state is JobState.pending
    assert fresh.attempts == 0
    assert fresh.business_key == f"{world.challenge.minigame_id}:{world.team.id}"
    assert fresh.payload == {
        "event_run_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
    }
    assert response.json() == {
        "job_id": str(fresh.id),
        "challenge_id": str(world.challenge.id),
        "challenge_state": "provisioning",
    }


def test_the_fresh_job_provisions_the_team(client: TestClient, make_world: MakeWorld) -> None:
    world = _parked_world(make_world)
    login(client, world.db, Role.admin)
    _retry(client, world)

    job = world.tick(world.job.next_attempt_at + timedelta(days=1))

    assert job.state is JobState.succeeded
    assert job.id != world.job.id
    assert world.row.state is State.active
    assert str(world.team.id) in world.game.teams


@pytest.mark.parametrize("role", [Role.admin, Role.gameadmin])
def test_admin_and_gameadmin_may_retry(
    client: TestClient, make_world: MakeWorld, role: Role
) -> None:
    world = _parked_world(make_world)
    login(client, world.db, role)

    assert _retry(client, world).status_code == 202


def test_a_player_may_not(client: TestClient, make_world: MakeWorld) -> None:
    world = _parked_world(make_world)
    player = world.users[0]
    player.password_hash = hash_password(player.username)
    world.db.commit()
    login_response = client.post(
        "/api/v1/auth/login", json={"username": player.username, "password": player.username}
    )
    assert login_response.status_code == 200

    response = _retry(client, world)

    assert response.status_code == 403
    assert response.json()["code"] == "role_denied"
    world.db.refresh(world.row)
    assert world.row.state is State.provision_failed


def test_no_session_is_a_401(client: TestClient, make_world: MakeWorld) -> None:
    world = _parked_world(make_world)

    assert _retry(client, world).status_code == 401


@pytest.mark.parametrize(
    "state",
    [State.provisioning, State.active, State.solved, State.startable, State.locked],
)
def test_a_row_that_is_not_provision_failed_is_refused_and_left_alone(
    client: TestClient, make_world: MakeWorld, state: TeamChallengeState
) -> None:
    world = make_world(row_state=state)
    world.job.state = JobState.succeeded
    world.db.commit()
    login(client, world.db, Role.admin)

    response = _retry(client, world)

    assert response.status_code == 409
    assert response.json()["code"] == "provision_not_failed"
    world.db.refresh(world.row)
    assert world.row.state is state
    assert [j.id for j in _provision_jobs(world.db)] == [world.job.id]  # none added


def test_a_second_retry_finds_the_row_already_provisioning(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = _parked_world(make_world)
    login(client, world.db, Role.admin)
    assert _retry(client, world).status_code == 202

    again = _retry(client, world)

    assert again.status_code == 409
    assert len(_provision_jobs(world.db)) == 2  # the dead one and one fresh, not three


def test_a_run_that_is_not_running_or_paused_is_refused_and_left_alone(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = _parked_world(make_world, run_status=RunStatus.finished)
    login(client, world.db, Role.admin)

    response = _retry(client, world)

    assert response.status_code == 409
    assert response.json()["code"] == "run_not_running"
    assert response.json()["run_status"] == "finished"
    world.db.refresh(world.row)
    assert world.row.state is State.provision_failed
    assert len(_provision_jobs(world.db)) == 1


def test_a_paused_run_may_be_retried(client: TestClient, make_world: MakeWorld) -> None:
    world = _parked_world(make_world, run_status=RunStatus.paused)
    login(client, world.db, Role.gameadmin)

    assert _retry(client, world).status_code == 202


@pytest.mark.parametrize("which", ["instance", "team", "team-of-another-run"])
def test_an_instance_or_team_that_is_not_there_is_a_404(
    client: TestClient, make_world: MakeWorld, which: str
) -> None:
    world = _parked_world(make_world)
    login(client, world.db, Role.admin)
    stranger = make_team(world.db, make_event_run(world.db)).id

    response = _retry(
        client,
        world,
        instance=uuid.uuid4() if which == "instance" else None,
        team=uuid.uuid4() if which == "team" else stranger if which != "instance" else None,
    )

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"
    world.db.refresh(world.row)
    assert world.row.state is State.provision_failed


def test_a_team_with_no_challenge_on_this_minigame_is_a_404(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = _parked_world(make_world)
    login(client, world.db, Role.admin)
    stranger = make_team(world.db, world.run)  # of the same run, on no challenge at all

    response = _retry(client, world, team=stranger.id)

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"


def test_a_retry_is_audited_with_the_ids_it_acted_on(
    client: TestClient, make_world: MakeWorld
) -> None:
    world = _parked_world(make_world)
    admin = login(client, world.db, Role.gameadmin)
    assert _audits(world.db) == []  # none before

    assert _retry(client, world).status_code == 202

    [entry] = _audits(world.db)
    assert entry.scope is AuditScope.participant
    assert entry.event_run_id == world.run.id
    assert entry.actor_user_id == admin.id
    assert entry.target_type == "team"
    assert entry.target_id == world.team.id
    assert entry.details == {
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
        "instance_id": str(world.instance.id),
    }


def test_a_refused_retry_writes_no_audit_row(client: TestClient, make_world: MakeWorld) -> None:
    world = make_world(row_state=State.active)
    login(client, world.db, Role.admin)

    assert _retry(client, world).status_code == 409

    assert _audits(world.db) == []


def _audits(db: Session) -> list[AuditLog]:
    return list(
        db.execute(select(AuditLog).where(AuditLog.action == "provision_retried")).scalars()
    )
