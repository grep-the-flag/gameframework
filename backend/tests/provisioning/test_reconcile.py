"""M3-Task-Plan.md Task 12 Step 4: the reconciliation sweep (ADR-0020; api-surface.md §2.6;
SDK contract §4.4, §4.6; orchestrator-agent-contract.md §3.4).

The sweep compares what the database wants with what the world holds and **enqueues corrective
jobs**; it never mutates from the sweep. Three findings, each with its own cases:

(a) a team the framework holds `active` that its instance no longer holds, or lists as `error` ->
    a corrective provision (the latter not while the team's latest provision job is dead);
(b) a challenge left `provisioning` behind no live provision job -> a corrective provision;
(c) a `created` run with instances whose credentials are stored and no live start job -> the
    removal of each, as a job of its own, unless that removal already ended dead;
(e) a `finished` run with an instance whose credential is still stored -> the run's `finish` job
    (Task 13a), unless the latest one ended dead.

None of them reads the orchestrator agent: (a) asks the minigame's own instance-level status,
and (b), (c) and (e) are the database alone. The sweep is itself a recurring job on the runner.
"""

import logging
import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from gameframework import worker
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import RunStatus
from gameframework.db.models.runtime import InstanceHealth, MinigameInstance
from gameframework.services import finish_job, jobs, reconcile
from gameframework.services.orchestrator import AgentError

from ..conftest import make_team, make_team_challenge
from .conftest import T0, World

MakeWorld = Callable[..., World]
State = TeamChallengeState
SWEEP_AT = T0 + timedelta(minutes=10)


FIRST = datetime(2000, 1, 1, tzinfo=UTC)  # due before anything else the world has enqueued


def _sweep(world: World, *, leave_provision_job: bool = False) -> Job:
    """The sweep, run once, ahead of any other due job. The world's own provision job is set out of
    the way unless the test is about it."""
    if world.job.state is JobState.pending and not leave_provision_job:
        world.job.state = JobState.succeeded
        world.db.commit()
    jobs.enqueue(world.db, jobs.RECONCILE_JOB_TYPE, "sweep", {}, due=FIRST)
    world.db.commit()
    return world.tick(SWEEP_AT)


def _enqueued(world: World, job_type: str) -> list[Job]:
    return list(
        world.db.execute(
            select(Job).where(Job.job_type == job_type, Job.state == JobState.pending)
        ).scalars()
    )


def _all_jobs(world: World, job_type: str) -> list[JobState]:
    """The state of every job of the type, in the order they were written."""
    return list(
        world.db.execute(
            select(Job.state).where(Job.job_type == job_type).order_by(Job.created_at)
        ).scalars()
    )


def _snapshot(world: World) -> dict[str, Any]:
    """Everything the sweep must leave as it found it."""
    world.db.expire_all()
    rows = world.db.execute(select(TeamChallenge)).scalars().all()
    instances = world.db.execute(select(MinigameInstance)).scalars().all()
    return {
        "rows": sorted((str(r.team_id), r.state.value, r.provision_attempts) for r in rows),
        # `health` is left out: recording it is an observation, which the sweep may write
        # (test_crash_recovery.py); everything that corrects is a job.
        "instances": sorted(
            (str(i.id), i.management_token_encrypted, i.container_ref) for i in instances
        ),
        "vault": world.vault_entries(),
        "teams": sorted(world.game.teams),
    }


# ======================================================== (a) a team the instance no longer holds


def test_a_team_its_instance_no_longer_holds_gets_a_corrective_provision(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.provisioned()
    assert world.row.state is State.active  # the framework holds it active ...
    world.game.forget(str(world.team.id))  # ... and the instance lost it
    before = _snapshot(world)

    job = _sweep(world)

    assert job.state is JobState.succeeded
    [corrective] = _enqueued(world, jobs.PROVISION_JOB_TYPE)
    assert corrective.business_key == f"{world.challenge.minigame_id}:{world.team.id}"
    assert corrective.payload == {
        "event_run_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
        "repair": True,
    }
    assert _snapshot(world) == before  # it enqueued, and changed nothing else
    assert len(world.calls("provision")) == 1  # and provisioned nothing itself


def test_the_sweep_asks_the_instance_for_its_summary_with_its_token(make_world: MakeWorld) -> None:
    world = make_world()
    world.provisioned()
    asked = len(world.calls("status"))

    _sweep(world)

    [call] = world.calls("status")[asked:]
    assert call.query == {}  # the instance-level summary, no team_id
    assert call.host == f"gf-{world.instance.id.hex}-main:8000"
    assert call.headers["authorization"] == f"Bearer {world.token}"


def test_a_team_its_instance_still_holds_is_left_alone(make_world: MakeWorld) -> None:
    world = make_world()
    world.provisioned()
    assert str(world.team.id) in world.game.teams

    _sweep(world)

    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []


def test_the_corrective_provision_brings_the_team_back_and_keeps_it_active(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.provisioned()
    first = world.body()
    truth = world.stored(world.produced["flag"])
    world.game.forget(str(world.team.id))
    _sweep(world)
    assert str(world.team.id) not in world.game.teams

    repaired = world.tick(SWEEP_AT + timedelta(minutes=1))

    assert repaired.state is JobState.succeeded
    assert str(world.team.id) in world.game.teams
    assert world.row.state is State.active
    assert world.body() == first  # the same payload, the same values
    assert world.stored(world.produced["flag"]) == truth
    assert world.row.provision_attempts == 2


def test_a_team_still_provisioning_is_left_to_its_own_job(make_world: MakeWorld) -> None:
    """Asking the instance about it would race that job's polls."""
    world = make_world()
    world.job.state = JobState.leased  # its job is live
    world.db.commit()

    _sweep(world)

    assert world.calls("status") == []
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []


@pytest.mark.parametrize("failure", [500, 401, "timeout", "refused"])
def test_an_instance_that_cannot_be_asked_is_skipped_and_named_not_acted_on(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture, failure: int | str
) -> None:
    world = make_world()
    world.provisioned()
    world.game.forget(str(world.team.id))
    if isinstance(failure, int):
        world.game.respond("status", failure)
    else:
        world.game.transport_fault("status", failure)  # type: ignore[arg-type]
    caplog.set_level(logging.DEBUG)

    job = _sweep(world)

    assert job.state is JobState.succeeded  # one silent instance does not fail the sweep
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert str(world.instance.id) in warning.getMessage()


@pytest.mark.parametrize(
    "body",
    [None, [], {"teams": 7}, {"state": "ok"}],
    ids=["empty", "array", "teams-not-a-list", "no-teams"],
)
def test_an_instance_summary_outside_the_contract_is_skipped_and_named(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture, body: object
) -> None:
    world = make_world()
    world.provisioned()
    world.game.forget(str(world.team.id))
    world.game.respond("status", 200, body=body)
    caplog.set_level(logging.DEBUG)

    job = _sweep(world)

    assert job.state is JobState.succeeded
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "outside the contract" in warning.getMessage()


@pytest.mark.parametrize("status", [RunStatus.finished, RunStatus.created])
def test_a_run_that_is_not_playing_is_not_asked_about_its_teams(
    make_world: MakeWorld, status: RunStatus
) -> None:
    world = make_world(run_status=status, row_state=State.active)

    _sweep(world)

    assert world.calls("status") == []
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []


def test_a_paused_run_is_reconciled_too(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.paused, row_state=State.active)

    _sweep(world)

    assert len(_enqueued(world, jobs.PROVISION_JOB_TYPE)) == 1


def test_an_instance_with_no_active_team_is_not_asked(make_world: MakeWorld) -> None:
    world = make_world(row_state=State.solved)

    _sweep(world)

    assert world.calls("status") == []


def test_the_same_finding_twice_is_one_job(make_world: MakeWorld) -> None:
    world = make_world(row_state=State.active)

    _sweep(world)
    world.db.execute(delete(Job).where(Job.job_type == jobs.RECONCILE_JOB_TYPE))
    world.db.commit()
    _sweep(world)

    assert len(_enqueued(world, jobs.PROVISION_JOB_TYPE)) == 1


def _repair_payload(world: World) -> dict[str, Any]:
    return {
        "event_run_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
        "repair": True,
    }


def _list(world: World, *entries: dict[str, Any]) -> None:
    """The instance's next summary lists exactly `entries`, whatever it holds."""
    world.game.respond("status", 200, body={"state": "ok", "teams": list(entries)})


def _listed_as(world: World, state: str) -> None:
    _list(world, {"team_id": str(world.team.id), "state": state})


def _failed(make_world: MakeWorld) -> World:
    """The framework holds the team `active`, and its game reports it `error`."""
    world = make_world()
    world.provisioned()
    world.game.fail(str(world.team.id))
    return world


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING]


# ---------------------------------------------- (a) a team the instance lists as `error`


def test_a_team_reported_error_gets_a_repair_provision(make_world: MakeWorld) -> None:
    world = _failed(make_world)
    assert world.row.state is State.active  # the framework holds it playable ...
    before = _snapshot(world)

    job = _sweep(world)

    assert job.state is JobState.succeeded
    [corrective] = _enqueued(world, jobs.PROVISION_JOB_TYPE)  # ... and its game says it failed
    assert corrective.business_key == f"{world.challenge.minigame_id}:{world.team.id}"
    assert corrective.payload == _repair_payload(world)
    assert _snapshot(world) == before  # it enqueued, and changed nothing else
    assert len(world.calls("provision")) == 1  # and provisioned nothing itself


def test_the_repair_provisions_a_team_reported_error_again_and_it_is_ready(
    make_world: MakeWorld,
) -> None:
    """Step 4's case at unit level (H3), named as such: no H4 fixture game can answer `error` for a
    team it holds, so the claim over the real wire is not made here."""
    world = _failed(make_world)
    first = world.body()
    _sweep(world)
    assert world.game.teams[str(world.team.id)].failed  # nothing but a provision clears it

    repaired = world.tick(SWEEP_AT + timedelta(minutes=1))

    assert repaired.state is JobState.succeeded
    assert len(world.calls("provision")) == 2  # the repair ran: it did not return as a no-op
    assert world.body() == first  # the same payload, the same values
    assert not world.game.teams[str(world.team.id)].failed
    assert world.row.state is State.active
    world.db.execute(delete(Job).where(Job.job_type == jobs.RECONCILE_JOB_TYPE))
    world.db.commit()
    _sweep(world)
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []  # the next sweep finds it ready


def test_a_team_reported_ready_gets_none(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.provisioned()
    _listed_as(world, "ready")
    caplog.set_level(logging.DEBUG)

    _sweep(world)

    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []
    assert _warnings(caplog) == []


def test_a_team_reported_provisioning_gets_none(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.provisioned()
    _listed_as(world, "provisioning")
    caplog.set_level(logging.DEBUG)

    _sweep(world)

    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []
    assert _warnings(caplog) == []


def test_no_repair_of_an_error_while_the_latest_provision_is_dead(make_world: MakeWorld) -> None:
    """The runner gave up on the team and only an operator can decide about it (`POST /jobs/{id}
    /retry`): a new job every interval would take that decision away."""
    world = _failed(make_world)
    world.job.state = JobState.dead
    world.db.commit()

    _sweep(world)

    assert len(world.calls("status")) > 1  # the instance was asked, and listed the team `error`
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []


@pytest.mark.parametrize(
    ("older", "newer", "repaired"),
    [
        (JobState.succeeded, JobState.dead, False),
        (JobState.dead, JobState.succeeded, True),
    ],
    ids=["the-latest-is-dead", "an-earlier-one-was-dead"],
)
def test_the_latest_provision_decides_not_one_that_died_earlier(
    make_world: MakeWorld, older: JobState, newer: JobState, repaired: bool
) -> None:
    world = _failed(make_world)
    first = world.job
    first.state = older
    first.created_at = T0
    second = Job(
        job_type=first.job_type,
        business_key=first.business_key,
        payload=dict(first.payload),
        state=newer,
        next_attempt_at=T0,
        created_at=T0 + timedelta(hours=1),  # distinct: the test transaction stamps one `now()`
    )
    world.db.add(second)
    world.db.commit()

    _sweep(world)

    pending = _enqueued(world, jobs.PROVISION_JOB_TYPE)
    if not repaired:
        assert pending == []
        return
    [corrective] = pending
    assert corrective.id not in (first.id, second.id)
    assert corrective.business_key == first.business_key
    assert corrective.payload == _repair_payload(world)


# ---------------------------------------------- (a) a team the instance does not list, as before


@pytest.mark.parametrize("live", [JobState.pending, JobState.leased])
def test_an_absent_teams_live_provision_is_left_as_it_is(
    make_world: MakeWorld, live: JobState
) -> None:
    world = make_world(row_state=State.active)
    world.job.state = live
    world.db.commit()
    payload = dict(world.job.payload)

    _sweep(world, leave_provision_job=True)

    assert len(world.calls("status")) == 1  # the instance was asked, and does not hold the team
    provisions = world.db.execute(
        select(Job).where(Job.job_type == jobs.PROVISION_JOB_TYPE)
    ).scalars()
    assert list(provisions) == [world.job]  # no second one, and the live one untouched
    assert world.job.payload == payload


@pytest.mark.parametrize("ended", [JobState.succeeded, JobState.dead])
def test_an_absent_team_is_repaired_whatever_its_last_provision_ended_as(
    make_world: MakeWorld, ended: JobState
) -> None:
    """Q31: "not while the latest one is dead" holds for the `error` case alone."""
    world = make_world(row_state=State.active)
    world.job.state = ended
    world.db.commit()

    _sweep(world)

    [corrective] = _enqueued(world, jobs.PROVISION_JOB_TYPE)
    assert corrective.id != world.job.id
    assert corrective.business_key == world.job.business_key
    assert corrective.payload == _repair_payload(world)


def test_the_dead_guard_of_an_error_team_does_not_reach_an_absent_team_beside_it(
    make_world: MakeWorld,
) -> None:
    """One summary, two teams whose latest provision is dead: the one listed `error` is held back,
    the one the instance does not list is repaired (Q31: the condition is the `error` case's alone).
    With no `error` in the summary no dead job is looked up at all, so only a summary that has both
    can tell the two apart."""
    world = _failed(make_world)
    world.job.state = JobState.dead
    absent = make_team(world.db, world.run)
    make_team_challenge(world.db, absent, world.challenge, state=State.active)
    key = f"{world.challenge.minigame_id}:{absent.id}"
    payload = {**_repair_payload(world), "team_id": str(absent.id)}
    world.db.add(
        Job(
            job_type=jobs.PROVISION_JOB_TYPE,
            business_key=key,
            payload=payload,
            state=JobState.dead,
            next_attempt_at=T0,
        )
    )
    world.db.commit()

    _sweep(world)

    [corrective] = _enqueued(world, jobs.PROVISION_JOB_TYPE)  # the absent team's, and no other
    assert corrective.business_key == key
    assert corrective.payload == payload


# ---------------------------------------------- (a) a listed state outside the contract

_NO_STATE = object()


@pytest.mark.parametrize(
    "state",
    [_NO_STATE, None, "bogus", "Error", "", 7, ["error"]],
    ids=["missing", "null", "unknown", "case", "empty", "number", "list"],
)
def test_a_team_listed_in_a_state_outside_the_contract_counts_as_held_and_is_logged_once(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture, state: object
) -> None:
    world = make_world()
    world.provisioned()
    entry: dict[str, Any] = {"team_id": str(world.team.id)}
    if state is not _NO_STATE:
        entry["state"] = state
    _list(world, entry)
    caplog.set_level(logging.DEBUG)

    job = _sweep(world)

    assert job.state is JobState.succeeded
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []  # held, as today
    [warning] = _warnings(caplog)
    assert "outside the contract" in warning.getMessage()
    assert str(world.instance.id) in warning.getMessage()
    assert "bogus" not in warning.getMessage()  # what the game wrote is not echoed to the log


def test_entries_outside_the_contract_neither_hide_an_absent_team_nor_repeat_the_warning(
    make_world: MakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_world()
    world.provisioned()
    _list(
        world,
        {"team_id": str(uuid.uuid4()), "state": "bogus"},
        {"team_id": str(uuid.uuid4())},
    )
    caplog.set_level(logging.DEBUG)

    job = _sweep(world)

    assert job.state is JobState.succeeded  # the instance is not skipped over them ...
    [corrective] = _enqueued(world, jobs.PROVISION_JOB_TYPE)  # ... so its absent team is repaired
    assert corrective.payload == _repair_payload(world)
    [warning] = _warnings(caplog)  # one warning for the instance, not one per entry
    assert "outside the contract" in warning.getMessage()


# ======================================================== (b) provisioning behind no live job


def test_a_challenge_left_provisioning_behind_a_dead_job_gets_a_corrective_provision(
    make_world: MakeWorld,
) -> None:
    world = make_world()
    world.job.state = JobState.dead
    world.db.commit()
    assert world.row.state is State.provisioning  # stranded, as the runner leaves it
    before = _snapshot(world)

    _sweep(world)

    [corrective] = _enqueued(world, jobs.PROVISION_JOB_TYPE)
    assert corrective.id != world.job.id
    assert corrective.business_key == world.job.business_key
    assert corrective.payload == {
        "event_run_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
    }
    assert _snapshot(world) == before


def test_a_challenge_left_provisioning_with_no_job_at_all_gets_one(make_world: MakeWorld) -> None:
    world = make_world()
    world.db.execute(delete(Job).where(Job.id == world.job.id))
    world.db.commit()
    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []

    _sweep(world)

    assert len(_enqueued(world, jobs.PROVISION_JOB_TYPE)) == 1


@pytest.mark.parametrize("live", [JobState.pending, JobState.leased])
def test_a_challenge_whose_provision_job_is_live_is_left_to_it(
    make_world: MakeWorld, live: JobState
) -> None:
    world = make_world()
    world.job.state = live
    world.db.commit()

    _sweep(world, leave_provision_job=True)

    provisions = world.db.execute(
        select(Job).where(Job.job_type == jobs.PROVISION_JOB_TYPE)
    ).scalars()
    assert list(provisions) == [world.job]  # no second one


def test_a_run_that_is_not_playing_has_nothing_revived(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.finished)
    world.job.state = JobState.dead
    world.db.commit()

    _sweep(world)

    assert _enqueued(world, jobs.PROVISION_JOB_TYPE) == []


def test_the_revived_provision_runs_to_active(make_world: MakeWorld) -> None:
    world = make_world()
    world.job.state = JobState.dead
    world.db.commit()
    _sweep(world)

    revived = world.tick(SWEEP_AT + timedelta(minutes=1))

    assert revived.state is JobState.succeeded
    assert world.row.state is State.active


# ======================================================== (c) a created run's leftover instances


def test_a_created_run_with_a_deployed_instance_and_no_start_job_gets_its_removal_enqueued(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.created)
    assert world.instance.management_token_encrypted is not None  # "may be deployed"
    before = _snapshot(world)

    _sweep(world)

    [removal] = _enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE)
    assert removal.business_key == str(world.instance.id)
    assert removal.payload == {
        "event_run_id": str(world.run.id),
        "instance_id": str(world.instance.id),
    }
    assert _snapshot(world) == before  # nothing removed by the sweep itself


def test_an_instance_holding_no_credential_has_nothing_to_remove(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.created, instance_deployed=False)

    _sweep(world)

    assert _enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE) == []


@pytest.mark.parametrize("live", [JobState.pending, JobState.leased])
def test_a_live_start_job_owns_its_runs_instances(make_world: MakeWorld, live: JobState) -> None:
    world = make_world(run_status=RunStatus.created)
    start = jobs.enqueue(world.db, jobs.START_JOB_TYPE, str(world.run.id), {})
    start.state = live
    world.db.commit()

    _sweep(world)

    assert _enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE) == []


def test_a_dead_start_job_owns_nothing(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.created)
    start = jobs.enqueue(world.db, jobs.START_JOB_TYPE, str(world.run.id), {})
    start.state = JobState.dead
    world.db.commit()
    assert (
        world.db.execute(select(Job.state).where(Job.job_type == jobs.START_JOB_TYPE)).scalar_one()
        is JobState.dead
    )  # it existed, and ended

    _sweep(world)

    assert len(_enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE)) == 1


def test_a_removal_that_ended_dead_is_not_enqueued_again(make_world: MakeWorld) -> None:
    """`dead` is an operator's decision (data-model.md §3.24): a terminal row blocks nothing in the
    business-key index, so without the guard the next sweep would write a new job every interval."""
    world = make_world(run_status=RunStatus.created)
    dead = jobs.enqueue(
        world.db, jobs.REMOVE_INSTANCE_JOB_TYPE, str(world.instance.id), {"instance_id": "x"}
    )
    dead.state = JobState.dead
    world.db.commit()

    _sweep(world)

    assert _enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE) == []
    assert _all_jobs(world, jobs.REMOVE_INSTANCE_JOB_TYPE) == [JobState.dead]


def test_a_removal_that_succeeded_once_does_not_keep_the_instance_from_another(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.created)
    done = jobs.enqueue(
        world.db, jobs.REMOVE_INSTANCE_JOB_TYPE, str(world.instance.id), {"instance_id": "x"}
    )
    done.state = JobState.succeeded
    world.db.commit()

    _sweep(world)

    assert len(_enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE)) == 1


def test_a_run_that_is_playing_keeps_its_instances(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.running)
    assert world.instance.management_token_encrypted is not None

    _sweep(world)

    assert _enqueued(world, jobs.REMOVE_INSTANCE_JOB_TYPE) == []


def _remove(world: World) -> Job:
    jobs.enqueue(
        world.db,
        jobs.REMOVE_INSTANCE_JOB_TYPE,
        str(world.instance.id),
        {"event_run_id": str(world.run.id), "instance_id": str(world.instance.id)},
        due=FIRST,
    )
    world.db.commit()
    if world.job.state is JobState.pending:
        world.job.state = JobState.succeeded
        world.db.commit()
    return world.tick(SWEEP_AT)


def test_the_removal_job_removes_the_instance_and_clears_what_marks_it_deployed(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.created)
    world.deploy()
    world.instance.container_ref = "gf-handle"
    world.instance.health = InstanceHealth.healthy
    world.db.commit()
    assert world.held() == [str(world.instance.id)]  # it existed first

    job = _remove(world)

    assert job.state is JobState.succeeded
    assert world.held() == []
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is None
    assert world.instance.container_ref is None
    assert world.instance.health is InstanceHealth.unknown


def test_a_removal_for_an_instance_already_cleared_is_a_success_that_asks_nothing(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.created, instance_deployed=False)

    job = _remove(world)

    assert job.state is JobState.succeeded
    assert world.agent.calls == []


def test_a_removal_does_nothing_once_the_run_has_left_created(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.running)
    world.deploy()

    job = _remove(world)

    assert job.state is JobState.succeeded
    assert world.held() == [str(world.instance.id)]  # what stands in a running run is not ours
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is not None


def test_a_removal_does_nothing_while_a_start_job_is_live(make_world: MakeWorld) -> None:
    world = make_world(run_status=RunStatus.created)
    world.deploy()
    jobs.enqueue(world.db, jobs.START_JOB_TYPE, str(world.run.id), {})
    world.db.commit()

    job = _remove(world)

    assert job.state is JobState.succeeded
    assert world.held() == [str(world.instance.id)]


def test_a_removal_the_agent_cannot_make_is_retried_and_keeps_the_credential(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.created)
    world.deploy()
    world.agent.fail_next(
        "remove_instance", AgentError(503, "runtime_unavailable", None, transient=True)
    )

    job = _remove(world)

    assert job.state is JobState.pending
    assert "runtime_unavailable" in (job.last_error or "")
    world.db.refresh(world.instance)
    assert world.instance.management_token_encrypted is not None  # still marked: may be deployed
    assert job.next_attempt_at is not None
    job = world.tick(job.next_attempt_at)
    assert job.state is JobState.succeeded
    assert world.held() == []


# ======================================================== (e) a finished run's leftover instances


def test_a_finished_run_with_an_instance_still_holding_a_credential_gets_its_finish_enqueued(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.finished)
    world.deploy()
    world.agent.calls.clear()
    before = _snapshot(world)

    _sweep(world)

    [finish] = _enqueued(world, jobs.FINISH_JOB_TYPE)
    assert finish.business_key == str(world.run.id)
    assert finish.payload == {"run_id": str(world.run.id)}
    assert _snapshot(world) == before  # the sweep removes nothing itself
    assert world.agent.calls == []  # and asks the agent nothing for this finding


def test_a_finished_run_whose_instances_hold_no_credential_has_nothing_left(
    make_world: MakeWorld,
) -> None:
    world = make_world(run_status=RunStatus.finished, instance_deployed=False)

    _sweep(world)

    assert _enqueued(world, jobs.FINISH_JOB_TYPE) == []


@pytest.mark.parametrize("live", [JobState.pending, JobState.leased])
def test_a_live_finish_job_owns_the_runs_instances(make_world: MakeWorld, live: JobState) -> None:
    world = make_world(run_status=RunStatus.finished)
    finish = jobs.enqueue(world.db, jobs.FINISH_JOB_TYPE, str(world.run.id), {})
    finish.state = live
    world.db.commit()

    _sweep(world)

    assert _all_jobs(world, jobs.FINISH_JOB_TYPE) == [live]  # nothing written beside it


def test_a_finish_job_that_ended_dead_is_not_enqueued_again(make_world: MakeWorld) -> None:
    """`dead` is an operator's decision (data-model.md §3.24; `POST /jobs/{id}/retry`): a sweep
    that wrote a new job every interval would take it away."""
    world = make_world(run_status=RunStatus.finished)
    finish = jobs.enqueue(world.db, jobs.FINISH_JOB_TYPE, str(world.run.id), {})
    finish.state = JobState.dead
    world.db.commit()

    _sweep(world)

    assert _all_jobs(world, jobs.FINISH_JOB_TYPE) == [JobState.dead]


def test_a_finish_job_that_succeeded_does_not_keep_the_run_from_another(
    make_world: MakeWorld,
) -> None:
    """An instance that holds a credential again — redeployed, say — is work the first job did
    not do."""
    world = make_world(run_status=RunStatus.finished)
    finish = jobs.enqueue(world.db, jobs.FINISH_JOB_TYPE, str(world.run.id), {})
    finish.state = JobState.succeeded
    world.db.commit()

    _sweep(world)

    assert len(_enqueued(world, jobs.FINISH_JOB_TYPE)) == 1


@pytest.mark.parametrize("status", [RunStatus.created, RunStatus.running, RunStatus.paused])
def test_only_a_finished_run_gets_a_finish_job(make_world: MakeWorld, status: RunStatus) -> None:
    world = make_world(run_status=status)

    _sweep(world)

    assert _all_jobs(world, jobs.FINISH_JOB_TYPE) == []


# ======================================================== the sweep is a recurring job


def test_the_next_sweep_is_scheduled_one_interval_ahead(make_world: MakeWorld) -> None:
    world = make_world()

    scheduled = reconcile.ensure_scheduled(world.db, now=T0)

    assert scheduled is not None
    assert scheduled.job_type == jobs.RECONCILE_JOB_TYPE
    assert scheduled.state is JobState.pending
    assert scheduled.next_attempt_at == T0 + timedelta(seconds=reconcile.RECONCILE_INTERVAL_SECONDS)


def test_the_interval_is_read_from_the_constant(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world()
    monkeypatch.setattr(reconcile, "RECONCILE_INTERVAL_SECONDS", 7)

    scheduled = reconcile.ensure_scheduled(world.db, now=T0)

    assert scheduled is not None
    assert scheduled.next_attempt_at == T0 + timedelta(seconds=7)


@pytest.mark.parametrize("live", [JobState.pending, JobState.leased])
def test_a_live_sweep_is_not_scheduled_again(make_world: MakeWorld, live: JobState) -> None:
    world = make_world()
    existing = jobs.enqueue(world.db, jobs.RECONCILE_JOB_TYPE, "sweep", {})
    existing.state = live
    world.db.commit()

    assert reconcile.ensure_scheduled(world.db, now=T0) is None

    sweeps = world.db.execute(select(Job).where(Job.job_type == jobs.RECONCILE_JOB_TYPE))
    assert list(sweeps.scalars()) == [existing]


@pytest.mark.parametrize("finished", [JobState.succeeded, JobState.dead])
def test_a_sweep_that_has_ended_is_followed_by_the_next(
    make_world: MakeWorld, finished: JobState
) -> None:
    world = make_world()
    ended = jobs.enqueue(world.db, jobs.RECONCILE_JOB_TYPE, "sweep", {})
    ended.state = finished
    world.db.commit()

    scheduled = reconcile.ensure_scheduled(world.db, now=T0)

    assert scheduled is not None and scheduled.id != ended.id


class _OneCheck(threading.Event):
    """The loop's condition is checked once, and it never waits."""

    def __init__(self) -> None:
        super().__init__()
        self.checks = 0

    def is_set(self) -> bool:
        self.checks += 1
        return self.checks > 1

    def wait(self, timeout: float | None = None) -> bool:
        return False


def test_the_worker_loop_keeps_a_sweep_scheduled(make_world: MakeWorld) -> None:
    world = make_world()
    assert _enqueued(world, jobs.RECONCILE_JOB_TYPE) == []

    worker.run(
        _OneCheck(), worker_id="w", handlers={}, session_factory=lambda: nullcontext(world.db)
    )

    assert len(_enqueued(world, jobs.RECONCILE_JOB_TYPE)) == 1


def test_the_production_worker_runs_the_sweep_and_the_jobs_it_enqueues() -> None:
    handlers = worker.production_handlers()

    assert handlers[jobs.FINISH_JOB_TYPE] is finish_job.handle
    assert handlers[jobs.RECONCILE_JOB_TYPE] is reconcile.handle
    assert handlers[jobs.REMOVE_INSTANCE_JOB_TYPE] is reconcile.remove_instance_handle
    assert handlers[jobs.TEARDOWN_JOB_TYPE] is not None
    assert handlers[jobs.PROVISION_JOB_TYPE] is not None
