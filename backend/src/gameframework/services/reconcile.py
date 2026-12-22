"""The reconciliation sweep (M3-Task-Plan.md Task 12; ADR-0020: "compares desired state (database)
against observed state and enqueues corrective jobs; it never mutates directly from the sweep";
api-surface.md §2.6; SDK contract §4.4, §4.6).

The sweep is a job of its own, `reconcile`, **recurring on the runner**: the worker loop keeps one
scheduled `RECONCILE_INTERVAL_SECONDS` ahead (`ensure_scheduled`), so a sweep that ended — however
it ended — is followed by the next, and a worker that was down starts the schedule again when it
is back.
There is one live sweep at a time, whatever the number of workers: the job's business key is
the runner's idempotency handle.

It makes its findings, and **enqueues**, for each, the job that corrects it. It writes no row of
the domain and calls no command on the agent:

(c) **A `created` run's leftover instances.** The desired state of a `created` run that no live
    `start` job owns is *no instance*. An instance whose management credential is stored may be
    deployed (data-model.md §3.15) — which is what a start job that ran out of attempts, or could
    not reach the agent to clean up, leaves behind — so each is given a `remove_instance` job,
    unless its latest one is dead: that is an operator's decision, and a new job every interval
    would take it away.
(e) **A `finished` run's leftover instances.** The desired state of a finished run is *no instance*
    (api-surface.md §2.6, "The end of a run removes its instances"). One that still holds a stored
    credential gets the run's `finish` job — which `finish_run` enqueued, and which may have ended
    without removing it — unless the run's latest `finish` job is dead.
(b) **A challenge left `provisioning` behind no live provision job.** The runner parks a job whose
    lease expired with its budget spent without running the handler, and a job can end `dead` for
    other reasons; the challenge stays `provisioning`. It is given a fresh `provision` job.
(a) **A team the instance no longer holds, or holds as failed.** The framework holds the challenge
    `active`; the instance — recreated, with its volume but not its accounts, or with a companion
    that came back empty — does not list the team in its instance-level status (SDK contract §4.4:
    the list "the framework's reconciliation sweep compares against its own desired state"), or
    lists it with `state: error` (a game that resumes its own records reports that when a resume
    fails). Either is given a corrective `provision` job marked `repair`, which re-provisions
    without moving the row. A team listed `error` is given none while its latest `provision` job is
    dead: that is an operator's decision, and a new job every interval would take it away. A team
    listed in any state but `error` is held, one whose state is missing or outside the contract's
    three included, and the instance is named once in the log for the entries it lists so. An
    instance that cannot be asked is skipped and named in the log, never acted on: its silence says
    nothing about its teams.

(d) **A crashed game.** There is no restart policy (orchestrator-agent-contract.md §3.4): a
    container that exits stays exited until this sweep sees it, so the reconcile interval is the
    longest a crashed game stays down. For the instances of a `running` or `paused` run the sweep
    asks the agent **once** for the observed state, **records** each instance's health and
    `last_health_at` — an observation, which the sweep may write — and enqueues a `start_instance`
    job for an instance whose main or companion container is not running. An agent that cannot be
    asked leaves the sweep recording and enqueuing nothing of this kind, and it says so. An
    instance whose latest `start_instance` job is dead gets none: a missing container cannot be
    started, and what is done about it is the operator's, through `/jobs`.

Findings (a) to (c) read no runtime state: the first two are the database alone, the third is the
minigame's own answer. An instance the runtime holds nothing of needs a removal and a deploy, which
`start_instance` cannot do; the sweep records it unhealthy and goes no further.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.models.runtime import InstanceHealth, MinigameInstance
from gameframework.services import definitions, jobs, provisioning, start_job
from gameframework.services.jobs import Lease, PermanentJobError
from gameframework.services.orchestrator import (
    AgentError,
    command_bound_seconds,
    management_base_url,
    orchestrator_from_settings,
)
from gameframework.services.orchestrator_models import InstanceRequest, QueryObservedStateRequest
from gameframework.services.start_job import probe_health as probe_health

_logger = logging.getLogger(__name__)

# How far ahead the next sweep is scheduled. The agent contract (§3.4) names the interval as the
# downtime of a game that crashed; nothing else is sized against it yet. A constant, like the other
# fixed intervals of the framework.
RECONCILE_INTERVAL_SECONDS = 30
_RECONCILE_KEY = "sweep"

_PLAYING = (RunStatus.running, RunStatus.paused)
_LIVE = (JobState.pending, JobState.leased)
# SDK contract §4.4: the per-team `state` of the instance-level status.
_LISTED_STATES = ("provisioning", "ready", "error")


class RemovalError(Exception):
    """An instance the agent could not remove; the runner retries the job."""


# ---------------------------------------------------------------------------
# the schedule
# ---------------------------------------------------------------------------


def ensure_scheduled(db: Session, *, now: datetime | None = None) -> Job | None:
    """Keep a sweep scheduled: if none is `pending` or `leased`, enqueue one due one interval from
    `now` and commit. Called by the worker loop on every tick, so it asks before it writes — an
    enqueue that finds the key live would rewrite a row each time. Two workers asking at once
    converge on one row (`jobs.enqueue`). Returns the job it enqueued, or `None`."""
    live = db.execute(
        select(Job.id).where(Job.job_type == jobs.RECONCILE_JOB_TYPE, Job.state.in_(_LIVE)).limit(1)
    ).first()
    if live is not None:
        return None
    moment = now if now is not None else datetime.now(UTC)
    job = jobs.enqueue(
        db,
        jobs.RECONCILE_JOB_TYPE,
        _RECONCILE_KEY,
        {},
        due=moment + timedelta(seconds=RECONCILE_INTERVAL_SECONDS),
    )
    db.commit()
    return job


# ---------------------------------------------------------------------------
# the sweep
# ---------------------------------------------------------------------------


def handle(db: Session, job: Job, lease: Lease) -> None:
    settings = get_settings()
    _remove_what_a_created_run_left(db)
    _finish_what_a_finished_run_left(db)
    _revive_provisions_without_a_job(db)
    _repair_teams_an_instance_lost(db, lease, settings)
    _observe_the_runtime(db, lease, settings)


def _live_keys(db: Session, job_type: str) -> set[str]:
    return set(
        db.execute(
            select(Job.business_key).where(Job.job_type == job_type, Job.state.in_(_LIVE))
        ).scalars()
    )


def _keys_whose_latest_job_is_dead(db: Session, job_type: str) -> set[str]:
    """The business keys whose most recent job of this type died: work the runner gave up on,
    which only an operator can decide about."""
    latest = (
        select(Job.business_key, Job.state)
        .where(Job.job_type == job_type)
        .ext(distinct_on(Job.business_key))
        .order_by(Job.business_key, Job.created_at.desc())
    )
    return {key for key, state in db.execute(latest) if state is JobState.dead}


def _finish_what_a_finished_run_left(db: Session) -> None:
    """(e) A `finished` run's instance that still holds a stored credential may still be deployed
    (data-model.md §3.15), and removing it is the run's `finish` job, which `finish_run` enqueued
    and which may since have ended without doing it. A live job holds the key, so the enqueue
    changes nothing; one that ended `dead` is an operator's decision (`POST /jobs/{id}/retry`) and
    is not enqueued over."""
    given_up = _keys_whose_latest_job_is_dead(db, jobs.FINISH_JOB_TYPE)
    leftovers = db.execute(
        select(EventRun.id)
        .join(MinigameInstance, MinigameInstance.event_run_id == EventRun.id)
        .where(
            EventRun.status == RunStatus.finished,
            MinigameInstance.management_token_encrypted.is_not(None),
        )
        .distinct()
        .order_by(EventRun.id)
    ).scalars()
    for run_id in list(leftovers):
        if str(run_id) in given_up:
            continue
        jobs.enqueue(db, jobs.FINISH_JOB_TYPE, str(run_id), {"run_id": str(run_id)})


def _remove_what_a_created_run_left(db: Session) -> None:
    owned = _live_keys(db, jobs.START_JOB_TYPE)
    given_up = _keys_whose_latest_job_is_dead(db, jobs.REMOVE_INSTANCE_JOB_TYPE)
    leftovers = db.execute(
        select(MinigameInstance)
        .join(EventRun, EventRun.id == MinigameInstance.event_run_id)
        .where(
            EventRun.status == RunStatus.created,
            MinigameInstance.management_token_encrypted.is_not(None),
        )
        .order_by(MinigameInstance.id)
    ).scalars()
    for instance in leftovers:
        if str(instance.event_run_id) in owned or str(instance.id) in given_up:
            continue
        jobs.enqueue(
            db,
            jobs.REMOVE_INSTANCE_JOB_TYPE,
            str(instance.id),
            {"event_run_id": str(instance.event_run_id), "instance_id": str(instance.id)},
        )


def _provision_payload(team: Team, challenge: Challenge) -> dict[str, Any]:
    return {
        "event_run_id": str(team.event_run_id),
        "team_id": str(team.id),
        "challenge_id": str(challenge.id),
    }


def _revive_provisions_without_a_job(db: Session) -> None:
    """Every `provisioning` challenge of a playing run gets its provision job enqueued: where one
    is live the enqueue finds its key held and changes nothing, which is the whole of "behind no
    live job"."""
    stranded = db.execute(
        select(Team, Challenge)
        .join(TeamChallenge, TeamChallenge.team_id == Team.id)
        .join(Challenge, Challenge.id == TeamChallenge.challenge_id)
        .join(EventRun, EventRun.id == Team.event_run_id)
        .where(
            TeamChallenge.state == TeamChallengeState.provisioning, EventRun.status.in_(_PLAYING)
        )
        .order_by(Team.id, Challenge.id)
    ).all()
    for team, challenge in stranded:
        key = f"{challenge.minigame_id}:{team.id}"
        jobs.enqueue(db, jobs.PROVISION_JOB_TYPE, key, _provision_payload(team, challenge))


def _repair_teams_an_instance_lost(db: Session, lease: Lease, settings: Settings) -> None:
    instances = db.execute(
        select(MinigameInstance)
        .join(EventRun, EventRun.id == MinigameInstance.event_run_id)
        .where(
            EventRun.status.in_(_PLAYING),
            MinigameInstance.management_token_encrypted.is_not(None),
        )
        .order_by(MinigameInstance.id)
    ).scalars()
    for instance in list(instances):
        active = db.execute(
            select(Team, Challenge)
            .join(TeamChallenge, TeamChallenge.team_id == Team.id)
            .join(Challenge, Challenge.id == TeamChallenge.challenge_id)
            .where(
                Team.event_run_id == instance.event_run_id,
                Challenge.minigame_id == instance.minigame_id,
                TeamChallenge.state == TeamChallengeState.active,
            )
            .order_by(Team.id)
        ).all()
        if not active:
            continue
        listing = _teams_listed(db, lease, settings, instance, active[0][1])
        if listing is None:
            continue
        given_up: set[str] = set()
        if listing.failed:
            given_up = _keys_whose_latest_job_is_dead(db, jobs.PROVISION_JOB_TYPE)
        for team, challenge in active:
            key = f"{challenge.minigame_id}:{team.id}"
            lost = str(team.id) not in listing.held
            failed = str(team.id) in listing.failed and key not in given_up
            if lost or failed:
                jobs.enqueue(
                    db,
                    jobs.PROVISION_JOB_TYPE,
                    key,
                    {**_provision_payload(team, challenge), "repair": True},
                )


class _Listing(NamedTuple):
    held: set[str]  # every team the instance lists, in whatever state
    failed: set[str]  # those it lists with `state: error`


def _teams_listed(
    db: Session, lease: Lease, settings: Settings, instance: MinigameInstance, challenge: Challenge
) -> _Listing | None:
    """The teams the instance lists in its instance-level status, or `None` — with the reason in the
    log — when it could not be asked or did not answer as the contract says. Only the state `error`
    sets a team apart: a state that is missing or none of the contract's three leaves it held, as
    the sweep always read a listed team, and is named in the log once for the instance."""
    try:
        token = provisioning.management_token(settings, instance)
        manifest = provisioning.pinned_manifest(db, challenge)
        url = management_base_url(instance.id, manifest["http"]["port"]) + "/internal/status"
        with provisioning.open_client() as client:
            jobs.fence(db, lease, provisioning.REQUEST_TIMEOUT_SECONDS)
            response = provisioning.send(client, "GET", url, {"Authorization": f"Bearer {token}"})
    except (provisioning.LifecycleError, provisioning.LifecycleTransientError) as exc:
        _skipped(instance, str(exc))
        return None
    if response.status_code != 200:
        _skipped(instance, f"it answered {response.status_code} to its status")
        return None
    try:
        entries = [(str(team["team_id"]), team.get("state")) for team in response.json()["teams"]]
    except (ValueError, KeyError, TypeError):
        _skipped(instance, "its status is outside the contract")
        return None
    outside = sum(1 for _, state in entries if state not in _LISTED_STATES)
    if outside:
        _logger.warning(
            "reconcile: instance %s of minigame %s lists %d team(s) in a state outside the "
            "contract (SDK contract §4.4); each counts as held",
            instance.id,
            instance.minigame_id,
            outside,
        )
    return _Listing(
        held={team_id for team_id, _ in entries},
        failed={team_id for team_id, state in entries if state == "error"},
    )


def _skipped(instance: MinigameInstance, reason: str) -> None:
    _logger.warning(
        "reconcile skipped instance %s of minigame %s: %s",
        instance.id,
        instance.minigame_id,
        reason,
    )


# ---------------------------------------------------------------------------
# the removal job the sweep enqueues for (c)
# ---------------------------------------------------------------------------


def remove_instance_handle(db: Session, job: Job, lease: Lease) -> None:
    """Remove one instance through the agent and clear what marked it deployed — what the failed
    start's own cleanup does, by the same function. Checked again here, because the sweep that
    enqueued it may be a sweep ago: the instance must still hold its credential, its run still be
    `created`, and no start job live for it."""
    instance = db.get(MinigameInstance, uuid.UUID(job.payload["instance_id"]))
    if instance is None or instance.management_token_encrypted is None:
        return
    run = db.get(EventRun, instance.event_run_id)
    if run is None or run.status is not RunStatus.created:
        return
    if str(run.id) in _live_keys(db, jobs.START_JOB_TYPE):
        return
    orchestrator = orchestrator_from_settings(get_settings())
    problem = start_job.remove_one(db, lease, orchestrator, instance)
    if problem is not None:
        raise RemovalError(problem)


# ---------------------------------------------------------------------------
# (d) the runtime: health recorded, a crashed game started again
# ---------------------------------------------------------------------------


def _observe_the_runtime(db: Session, lease: Lease, settings: Settings) -> None:
    rows = db.execute(
        select(MinigameInstance, EventRun)
        .join(EventRun, EventRun.id == MinigameInstance.event_run_id)
        .where(
            EventRun.status.in_(_PLAYING),
            MinigameInstance.management_token_encrypted.is_not(None),
        )
        .order_by(MinigameInstance.id)
    ).all()
    if not rows:
        return
    orchestrator = orchestrator_from_settings(settings)
    jobs.fence(db, lease, command_bound_seconds("query_observed_state"))
    try:
        state = orchestrator.query_observed_state(
            QueryObservedStateRequest(
                instance_ids=[str(instance.id) for instance, _ in rows], image_refs=[]
            )
        )
    except AgentError as exc:
        _logger.warning(
            "reconcile could not ask the agent for the observed state of %d instances (%s): "
            "no health recorded, no instance started",
            len(rows),
            exc.code or exc.status or exc.detail,
        )
        return
    observed = {i.instance_id: i for i in state.instances}
    given_up = _keys_whose_latest_job_is_dead(db, jobs.START_INSTANCE_JOB_TYPE)
    for instance, run in rows:
        held = observed.get(str(instance.id))
        states = {c.role: c.state for c in held.containers} if held is not None else {}
        roles = ["main", "companion"] if instance.companion_image_ref is not None else ["main"]
        stopped = [role for role in roles if states.get(role) != "running"]
        if held is not None and stopped and str(instance.id) not in given_up:
            jobs.enqueue(
                db,
                jobs.START_INSTANCE_JOB_TYPE,
                str(instance.id),
                {"event_run_id": str(run.id), "instance_id": str(instance.id)},
            )
        healthy = not stopped and _main_answers(db, instance, run)
        instance.health = InstanceHealth.healthy if healthy else InstanceHealth.unhealthy
        instance.last_health_at = datetime.now(UTC)


def _main_answers(db: Session, instance: MinigameInstance, run: EventRun) -> bool:
    """SDK contract §4.6 through the worker's own probe: the main container answers
    `/internal/health` with a `200`. No manifest to read the port from is no answer."""
    challenge = db.execute(
        select(Challenge)
        .where(
            Challenge.event_definition_id == run.event_definition_id,
            Challenge.minigame_id == instance.minigame_id,
        )
        .order_by(Challenge.order_num)
        .limit(1)
    ).scalar_one()
    manifest = definitions.pinned_manifest(db, challenge)
    if manifest is None:
        return False
    base = management_base_url(instance.id, manifest["http"]["port"])
    return probe_health(f"{base}/internal/health")


class StartInstanceError(PermanentJobError):
    """A `start_instance` the agent refuses for good, named. Nothing is removed."""


def start_instance_handle(db: Session, job: Job, lease: Lease) -> None:
    """Start an instance's containers again, main first (agent contract §5.4). Nothing to do for an
    instance that is not deployed or whose run is not playing. A container missing from the
    instance is `instance_conflict`: the agent recreates nothing, and the recovery — removing the
    instance and deploying it again — is an operator's decision, so the job ends `dead` naming it
    and removes nothing."""
    instance = db.get(MinigameInstance, uuid.UUID(job.payload["instance_id"]))
    if instance is None or instance.management_token_encrypted is None:
        return
    run = db.get(EventRun, instance.event_run_id)
    if run is None or run.status not in _PLAYING:
        return
    orchestrator = orchestrator_from_settings(get_settings())
    jobs.fence(db, lease, command_bound_seconds("start_instance"))
    try:
        orchestrator.start_instance(InstanceRequest(instance_id=str(instance.id)))
    except AgentError as exc:
        if exc.transient:
            raise
        if exc.code == "instance_conflict":
            raise StartInstanceError(
                f"instance {instance.id}: a container is missing (instance_conflict); nothing was "
                "removed, and the instance needs a removal and a new deploy"
            ) from exc
        raise StartInstanceError(
            f"instance {instance.id}: the agent refused start_instance ({exc.code or exc.status})"
        ) from exc
