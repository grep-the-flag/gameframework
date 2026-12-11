"""`GET /minigames` and `POST /minigames/{id}/teams/{team_id}/provision-retry`
(api-surface.md §2.8; M3-Task-Plan.md Task 12). Staff only — the Roles column of §2.8.

`{id}` is the instance's id: the `id` of the row `GET /minigames` lists, a UUID like every other
resource id of the API. The port and resources overrides of the same section take the same id.
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from gameframework.api.deps import current_session, get_orchestrator
from gameframework.api.errors import ProblemError, not_found
from gameframework.api.pagination import paginate
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.feedback import AuditScope
from gameframework.db.models.identity import Role
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.models.runtime import (
    InstanceHealth,
    MinigameInstance,
    MinigamePort,
    PortSource,
    SolveMode,
)
from gameframework.db.session import get_session
from gameframework.services import definitions, jobs
from gameframework.services.audit import write_audit
from gameframework.services.orchestrator import AgentError, Orchestrator
from gameframework.services.orchestrator_models import ObservedInstance, QueryObservedStateRequest
from gameframework.services.runs import resolve_current_run
from gameframework.services.sessions import AuthContext
from gameframework.services.sizing import effective_resources

router = APIRouter(tags=["minigames"])

_STAFF_ROLES = (Role.admin, Role.gameadmin)
_PLAYING = (RunStatus.running, RunStatus.paused)


class ContainerOut(BaseModel):
    role: Literal["main", "companion"]
    # The framework's own record of the container (null until the instance is deployed).
    handle: str | None
    # The runtime's state of it, as the agent reports; null when the agent was not reachable or
    # does not hold the container.
    state: str | None


class PortOut(BaseModel):
    """One mapping. A released row stays listed, with the instant it was released: the record of
    what the players used once the port went back to the pool (data-model.md §3.16)."""

    container_port: int
    host_port: int
    source: PortSource
    released_at: datetime | None


class ResourcesOut(BaseModel):
    cpu: str
    memory: str
    pids: int


class EffectiveResourcesOut(BaseModel):
    main: ResourcesOut
    companion: ResourcesOut | None


class TeamCountsOut(BaseModel):
    provisioning: int
    active: int
    provision_failed: int


class FailedTeamOut(BaseModel):
    team_id: uuid.UUID
    team_handle: str
    challenge_id: uuid.UUID
    provision_attempts: int


class MinigameOut(BaseModel):
    id: uuid.UUID
    minigame_id: str
    hostname: str | None
    solve_mode: SolveMode
    health: InstanceHealth
    last_health_at: datetime | None
    containers: list[ContainerOut]
    ports: list[PortOut]
    # Null when the artifact the run pinned has left the local store: nothing to size it from.
    resources: EffectiveResourcesOut | None
    teams: TeamCountsOut
    failed_teams: list[FailedTeamOut]


class MinigameListResponse(BaseModel):
    run_id: uuid.UUID | None
    agent_reachable: bool
    items: list[MinigameOut]
    next_cursor: str | None


class ProvisionRetryOut(BaseModel):
    job_id: uuid.UUID
    challenge_id: uuid.UUID
    challenge_state: TeamChallengeState


def _observed(
    orchestrator: Orchestrator, instances: list[MinigameInstance]
) -> dict[str, ObservedInstance] | None:
    """What the runtime holds of these instances, by id, or `None` when the agent cannot be asked.
    One query for the page."""
    if not instances:
        return {}
    try:
        state = orchestrator.query_observed_state(
            QueryObservedStateRequest(instance_ids=[str(i.id) for i in instances], image_refs=[])
        )
    except AgentError:
        return None
    return {i.instance_id: i for i in state.instances}


def _first_challenge(db: DbSession, run: EventRun, instance: MinigameInstance) -> Challenge:
    return db.execute(
        select(Challenge)
        .where(
            Challenge.event_definition_id == run.event_definition_id,
            Challenge.minigame_id == instance.minigame_id,
        )
        .order_by(Challenge.order_num)
        .limit(1)
    ).scalar_one()


def _row(
    db: DbSession,
    run: EventRun,
    instance: MinigameInstance,
    observed: dict[str, ObservedInstance] | None,
) -> MinigameOut:
    manifest = definitions.pinned_manifest(db, _first_challenge(db, run, instance))
    resources = None
    if manifest is not None:
        main, companion = effective_resources(instance, manifest)
        resources = EffectiveResourcesOut(
            main=ResourcesOut(**main.model_dump()),
            companion=ResourcesOut(**companion.model_dump()) if companion is not None else None,
        )
    held = observed.get(str(instance.id)) if observed is not None else None
    states = {c.role: c.state for c in held.containers} if held is not None else {}
    containers = [
        ContainerOut(role="main", handle=instance.container_ref, state=states.get("main"))
    ]
    if instance.companion_image_ref is not None:
        containers.append(
            ContainerOut(
                role="companion",
                handle=instance.companion_container_ref,
                state=states.get("companion"),
            )
        )
    ports = db.execute(
        select(MinigamePort)
        .where(MinigamePort.minigame_instance_id == instance.id)
        .order_by(MinigamePort.container_port)
    ).scalars()
    teams = db.execute(
        select(Team, TeamChallenge)
        .join(TeamChallenge, TeamChallenge.team_id == Team.id)
        .join(Challenge, Challenge.id == TeamChallenge.challenge_id)
        .where(Team.event_run_id == run.id, Challenge.minigame_id == instance.minigame_id)
        .order_by(Team.handle)
    ).all()
    states_of_teams = [row.state for _, row in teams]
    return MinigameOut(
        id=instance.id,
        minigame_id=instance.minigame_id,
        hostname=instance.hostname,
        solve_mode=instance.solve_mode,
        health=instance.health,
        last_health_at=instance.last_health_at,
        containers=containers,
        ports=[
            PortOut(
                container_port=p.container_port,
                host_port=p.host_port,
                source=p.source,
                released_at=p.released_at,
            )
            for p in ports
        ],
        resources=resources,
        teams=TeamCountsOut(
            provisioning=states_of_teams.count(TeamChallengeState.provisioning),
            active=states_of_teams.count(TeamChallengeState.active),
            provision_failed=states_of_teams.count(TeamChallengeState.provision_failed),
        ),
        failed_teams=[
            FailedTeamOut(
                team_id=team.id,
                team_handle=team.handle,
                challenge_id=row.challenge_id,
                provision_attempts=row.provision_attempts,
            )
            for team, row in teams
            if row.state is TeamChallengeState.provision_failed
        ],
    )


@router.get("/minigames")
def list_minigames(
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    auth: AuthContext = Depends(current_session(*_STAFF_ROLES)),
    db: DbSession = Depends(get_session),
    orchestrator: Orchestrator = Depends(get_orchestrator),
) -> MinigameListResponse:
    """api-surface.md §2.8: one row per instance of the current run (§2.6), the one staff read of
    where each game lives, how it is running and who is stuck on it. The containers' running state
    is the agent's, asked once for the page; an agent that cannot answer leaves those states null
    and the rest of the row — all of it the framework's own record — served."""
    run = resolve_current_run(db, auth.user)
    if run is None:
        return MinigameListResponse(run_id=None, agent_reachable=True, items=[], next_cursor=None)
    page = paginate(
        db,
        select(MinigameInstance).where(MinigameInstance.event_run_id == run.id),
        cursor=cursor,
        limit=limit,
    )
    observed = _observed(orchestrator, page.items)
    return MinigameListResponse(
        run_id=run.id,
        agent_reachable=observed is not None,
        items=[_row(db, run, instance, observed) for instance in page.items],
        next_cursor=page.next_cursor,
    )


@router.post("/minigames/{instance_id}/teams/{team_id}/provision-retry", status_code=202)
def provision_retry(
    instance_id: uuid.UUID,
    team_id: uuid.UUID,
    auth: AuthContext = Depends(current_session(*_STAFF_ROLES)),
    db: DbSession = Depends(get_session),
) -> ProvisionRetryOut:
    """api-surface.md §2.8: the manual retry after the automatic ones ran out. The parked challenge
    goes back to `provisioning` and a fresh `provision` job is enqueued, in one transaction — the
    row first, because a job that finds `provision_failed` does nothing. What the row recorded
    stays: when the team began the challenge, and how many calls were made so far.

    Audited (api-surface.md §2.17), in `participant` scope — it acts on one team's challenge in this
    run — and in the same transaction, so the state, the job and the record stand or fall together.

    Refused `409 run_not_running` outside `running`/`paused` (the instance is gone with the run),
    and `409 provision_not_failed` for a challenge of this minigame that is in any other state — a
    retry of something that is not parked would run a second provision beside the first."""
    instance = db.get(MinigameInstance, instance_id)
    team = db.get(Team, team_id)
    if instance is None or team is None or team.event_run_id != instance.event_run_id:
        not_found("object_not_found")
    run = db.get(EventRun, instance.event_run_id)
    assert run is not None  # the instance's foreign key
    if run.status not in _PLAYING:
        raise ProblemError(409, "run_not_running", extensions={"run_status": run.status.value})
    found = db.execute(
        select(TeamChallenge, Challenge)
        .join(Challenge, Challenge.id == TeamChallenge.challenge_id)
        .where(
            TeamChallenge.team_id == team.id,
            Challenge.event_definition_id == run.event_definition_id,
            Challenge.minigame_id == instance.minigame_id,
        )
        .order_by(
            (TeamChallenge.state == TeamChallengeState.provision_failed).desc(),
            Challenge.order_num,
        )
        .limit(1)
    ).first()
    if found is None:
        not_found("object_not_found")
    row, challenge = found
    if row.state is not TeamChallengeState.provision_failed:
        raise ProblemError(409, "provision_not_failed")
    row.state = TeamChallengeState.provisioning
    job = jobs.enqueue(
        db,
        jobs.PROVISION_JOB_TYPE,
        f"{challenge.minigame_id}:{team.id}",
        {
            "event_run_id": str(run.id),
            "team_id": str(team.id),
            "challenge_id": str(challenge.id),
        },
    )
    write_audit(
        db,
        actor_user_id=auth.user.id,
        scope=AuditScope.participant,
        event_run_id=run.id,
        action="provision_retried",
        target_type="team",
        target_id=team.id,
        details={
            "team_id": str(team.id),
            "challenge_id": str(challenge.id),
            "instance_id": str(instance.id),
        },
        commit=False,
    )
    db.commit()
    return ProvisionRetryOut(
        job_id=job.id, challenge_id=challenge.id, challenge_state=TeamChallengeState.provisioning
    )
