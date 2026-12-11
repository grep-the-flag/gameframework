"""M3-Task-Plan.md Task 13 Step 3: the solve transaction (data-model.md §3.12–§3.14, §6;
api-surface.md §2.6, §2.7, §2.9), driven as a service — the one transaction all three routes to a
solve share. The callback route over it is `test_callback_route.py`, and two solves racing for the
run's last row are `test_solve_race.py`.

What a solve writes is read off the rows, one assertion per field. What the *release of rewards*
writes is nothing, and the tests say so by what stays as it was: a produced value exists in the
vault from the provision, `released` is a solved producer row (data-model.md §3.13), and the loot
read is derived from it.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.engine import Engine

from gameframework.db.models.authoring import EventDefinition, RewardType, ScoringMode
from gameframework.db.models.feedback import AuditLog, AuditScope
from gameframework.db.models.infrastructure import Job, OutboxEvent
from gameframework.db.models.play import (
    ScoreEntry,
    ScoreEntrySource,
    ScoreEntryType,
    TeamChallenge,
    TeamChallengeState,
)
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.services import jobs, solve
from gameframework.services.ledger import leaderboard
from gameframework.services.solve import SolveOutcome, solve_challenge

from ..conftest import make_challenge, make_minigame_port, make_team_challenge
from ..provisioning.conftest import World
from .conftest import MakeSolveWorld, add_dependent, add_team

State = TeamChallengeState


def _finish_jobs(world: World) -> list[Job]:
    return list(world.db.execute(select(Job).where(Job.job_type == jobs.FINISH_JOB_TYPE)).scalars())


def _entries(world: World) -> list[ScoreEntry]:
    return list(
        world.db.execute(select(ScoreEntry).where(ScoreEntry.team_id == world.team.id)).scalars()
    )


def _audits(world: World, action: str) -> list[AuditLog]:
    return list(
        world.db.execute(
            select(AuditLog).where(AuditLog.event_run_id == world.run.id, AuditLog.action == action)
        ).scalars()
    )


def _outbox(world: World) -> list[OutboxEvent]:
    return list(
        world.db.execute(
            select(OutboxEvent).where(OutboxEvent.event_type == "challenge.solved")
        ).scalars()
    )


def _teardowns(world: World) -> list[Job]:
    return list(
        world.db.execute(select(Job).where(Job.job_type == jobs.TEARDOWN_JOB_TYPE)).scalars()
    )


def _solve(world: World, **kwargs: Any) -> SolveOutcome:
    return solve_challenge(world.db, world.run, world.team, world.challenge, **kwargs)


# =============================================================== what a solve writes, per field


def test_a_solve_marks_the_row_solved(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    before = datetime.now(UTC)

    outcome = _solve(world)

    world.db.refresh(world.row)
    assert outcome is SolveOutcome.solved
    assert world.row.state is State.solved
    assert world.row.solved_at is not None
    assert before - timedelta(seconds=1) <= world.row.solved_at <= datetime.now(UTC)


def test_a_callback_solve_names_no_solver(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()

    _solve(world)

    world.db.refresh(world.row)
    assert world.row.solved_by_user_id is None


def test_a_solve_with_a_solver_records_the_submitter(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()

    _solve(world, solver=world.users[1])

    world.db.refresh(world.row)
    assert world.row.solved_by_user_id == world.users[1].id


def test_a_solve_leaves_the_attempt_and_its_start_alone(make_solve_world: MakeSolveWorld) -> None:
    """The `jti` is kept through the solve — it is what lets a replay be recognized."""
    world = make_solve_world()
    attempt, started_at = world.row.callback_jti, world.row.started_at
    assert attempt is not None and started_at is not None

    _solve(world)

    world.db.refresh(world.row)
    assert (world.row.callback_jti, world.row.started_at) == (attempt, started_at)


def _the_award(world: World) -> ScoreEntry:
    [entry] = _entries(world)
    return entry


def test_the_award_is_a_challenge_award_entry(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    _solve(world)
    assert _the_award(world).entry_type is ScoreEntryType.challenge_award


def test_the_award_carries_the_challenges_points(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    world.challenge.points = 37  # nothing else in the fixtures is 37
    world.db.commit()
    _solve(world)
    assert _the_award(world).points_delta == 37


def test_the_award_is_the_systems_and_names_no_actor_or_reason(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _solve(world, solver=world.users[0])  # even a solve with a human solver
    award = _the_award(world)
    assert award.source is ScoreEntrySource.system
    assert award.actor_user_id is None
    assert award.reason is None


def test_the_award_belongs_to_the_team_the_challenge_and_the_run(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _solve(world)
    award = _the_award(world)
    assert award.team_id == world.team.id
    assert award.challenge_id == world.challenge.id
    assert award.event_run_id == world.run.id


def test_the_awards_idempotency_key_is_the_one_all_three_routes_share(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _solve(world)
    assert _the_award(world).idempotency_key == f"award:{world.team.id}:{world.challenge.id}"


@pytest.mark.parametrize(
    ("scoring_mode", "points"),
    [(ScoringMode.casual, 10), (ScoringMode.challenge, 0), (ScoringMode.casual, 0)],
    ids=["casual-run", "zero-points", "casual-and-zero"],
)
def test_a_solve_that_would_move_nothing_writes_no_award_and_all_the_rest(
    make_solve_world: MakeSolveWorld, scoring_mode: ScoringMode, points: int
) -> None:
    """The award is written only where it would move something (data-model.md §3.14). Everything
    else a solve writes is written whatever the scoring: the row, the unlock, the audit row, the
    outbox row, the teardown, and the finish."""
    world = make_solve_world(scoring_mode=scoring_mode)
    world.challenge.points = points
    _dependent, dependent_row = add_dependent(world)
    world.db.commit()

    _solve(world)

    assert _entries(world) == []
    world.db.refresh(world.row)
    world.db.refresh(dependent_row)
    assert world.row.state is State.solved
    assert dependent_row.state is State.startable
    assert len(_audits(world, "challenge_solved")) == 1
    assert len(_outbox(world)) == 1
    assert len(_teardowns(world)) == 1


def test_a_scoring_run_awards_a_challenge_of_one_point(make_solve_world: MakeSolveWorld) -> None:
    """The guard's boundary: above zero is awarded, in a scoring run."""
    world = make_solve_world(scoring_mode=ScoringMode.challenge)
    world.challenge.points = 1
    world.db.commit()

    _solve(world)

    assert _the_award(world).points_delta == 1


def test_the_audit_row_names_the_solve(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    _solve(world)
    [audit] = _audits(world, "challenge_solved")
    assert audit.scope is AuditScope.participant
    assert audit.event_run_id == world.run.id
    assert (audit.target_type, audit.target_id) == ("challenge", world.challenge.id)
    assert audit.details == {"team_id": str(world.team.id)}


def test_the_audit_row_of_a_callback_solve_names_no_actor(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _solve(world)
    [audit] = _audits(world, "challenge_solved")
    assert audit.actor_user_id is None


def test_the_audit_row_of_a_solve_with_a_solver_names_them(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _solve(world, solver=world.users[1])
    [audit] = _audits(world, "challenge_solved")
    assert audit.actor_user_id == world.users[1].id


# =============================================================== the outbox row


def test_the_outbox_row_is_the_challenge_solved_event_of_the_team(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _solve(world)
    [event_row] = _outbox(world)
    assert event_row.topic == f"team.{world.team.id}.status"
    assert event_row.event_type == "challenge.solved"
    assert event_row.published_at is None


def test_the_outbox_row_carries_the_challenge(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    _solve(world)
    [event_row] = _outbox(world)
    assert event_row.payload["challenge_id"] == str(world.challenge.id)


def test_the_outbox_row_carries_nothing_but_the_challenge(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    _solve(world, solver=world.users[1])
    [event_row] = _outbox(world)
    assert set(event_row.payload) == {"challenge_id"}


def test_the_outbox_row_never_names_the_solver(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    solver = world.users[1]
    _solve(world, solver=solver)
    [event_row] = _outbox(world)
    text = json.dumps([event_row.topic, event_row.event_type, event_row.payload])
    for name in (str(solver.id), solver.username, solver.display_name or "-", solver.id.hex):
        assert name not in text


# =============================================================== rewards: released by being solved


def test_a_produced_value_the_team_never_generated_is_generated_by_the_solve(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world(produces=(("flag", RewardType.token),))
    reward = world.produced["flag"]
    assert not world.has_stored(reward)  # the force-solve case: nothing was ever provisioned

    _solve(world)

    assert world.has_stored(reward)
    assert world.stored(reward)["token"]


def test_a_produced_value_the_team_already_holds_is_left_as_it_is(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world(
        produces=(("flag", RewardType.token), ("key", RewardType.ssh_keypair)),
        row_state=State.provisioning,
    )
    world.provisioned()  # the provision job generated both
    world.row.state = State.active
    world.db.commit()
    truth = {name: world.stored(reward) for name, reward in world.produced.items()}
    entries = world.vault_entries()

    _solve(world)

    assert {name: world.stored(reward) for name, reward in world.produced.items()} == truth
    assert world.vault_entries() == entries


# =============================================================== unlocks


def test_a_dependent_whose_dependencies_are_all_solved_becomes_startable(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    _dependent, dependent_row = add_dependent(world)
    assert dependent_row.state is State.locked

    _solve(world)

    world.db.refresh(dependent_row)
    assert dependent_row.state is State.startable


def test_a_dependent_with_another_dependency_unsolved_stays_locked(
    make_solve_world: MakeSolveWorld,
) -> None:
    """The conditional's negative case: the unlock fires on *every* dependency solved."""
    world = make_solve_world()
    definition = world.db.get(EventDefinition, world.run.event_definition_id)
    assert definition is not None
    unsolved = make_challenge(world.db, definition, order_num=50, minigame_id="unsolved-dep")
    make_team_challenge(world.db, world.team, unsolved, state=State.startable)
    _dependent, dependent_row = add_dependent(world, also_depends_on=unsolved)

    _solve(world)

    world.db.refresh(dependent_row)
    assert dependent_row.state is State.locked


def test_another_teams_dependent_is_not_unlocked(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    other_team, _ = add_team(world)
    _dependent, others_row = add_dependent(world, for_team=other_team)

    _solve(world)

    world.db.refresh(others_row)
    assert others_row.state is State.locked


# =============================================================== the teardown, after the row


def test_a_solve_enqueues_the_teams_teardown(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    assert _teardowns(world) == []

    _solve(world)

    [teardown] = _teardowns(world)
    assert teardown.business_key == f"{world.challenge.minigame_id}:{world.team.id}"
    assert teardown.payload == {
        "event_run_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
    }
    assert teardown.state.value == "pending"


def test_the_row_has_left_active_before_the_teardown_exists(
    make_solve_world: MakeSolveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reconciliation sweep re-provisions an `active` team its instance no longer holds, so a
    teardown that ran ahead of the state change would be undone by the next sweep. What the
    database says about the row at the moment the job is written is what binds the order."""
    world = make_solve_world()
    seen: list[TeamChallengeState] = []
    real_enqueue = jobs.enqueue

    def enqueue(db: Any, job_type: str, *args: Any, **kwargs: Any) -> Job:
        if job_type == jobs.TEARDOWN_JOB_TYPE:
            seen.append(
                db.execute(
                    select(TeamChallenge.state)
                    .where(TeamChallenge.team_id == world.team.id)
                    .execution_options(populate_existing=True)
                ).scalar_one()
            )
        return real_enqueue(db, job_type, *args, **kwargs)

    monkeypatch.setattr(solve.jobs, "enqueue", enqueue)

    _solve(world)

    assert seen == [State.solved]


# =============================================================== one transaction, one commit


def test_everything_a_solve_writes_is_in_the_one_commit_it_makes(
    make_solve_world: MakeSolveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The savepoint isolation of Task 1a lets a commit through whatever it holds, so what binds
    "one transaction" is what each commit carries: the one the solve makes holds the row, the
    award, the audit row, the outbox row, the teardown job and the finished run together, and is
    the only one. `append_entry` that committed would be a second, carrying less."""
    world = make_solve_world()
    port = make_minigame_port(world.db, world.instance, container_port=22, host_port=24022)
    real_commit = world.db.commit
    carried: list[dict[str, int]] = []

    def commit() -> None:
        world.db.flush()
        solved = world.db.scalar(
            select(func.count())
            .select_from(TeamChallenge)
            .where(TeamChallenge.state == State.solved)
        )
        carried.append(
            {
                "solved": solved or 0,
                "awards": world.db.scalar(select(func.count()).select_from(ScoreEntry)) or 0,
                "audits": len(_audits(world, "challenge_solved")),
                "outbox": len(_outbox(world)),
                "teardowns": len(_teardowns(world)),
                "finished": len(_audits(world, "event_run_finished")),
                "released": int(port.released_at is not None),
                "finish_jobs": len(_finish_jobs(world)),
            }
        )
        real_commit()

    monkeypatch.setattr(world.db, "commit", commit)

    _solve(world)

    assert carried == [
        {
            "solved": 1,
            "awards": 1,
            "audits": 1,
            "outbox": 1,
            "teardowns": 1,
            "finished": 1,
            "released": 1,
            "finish_jobs": 1,
        }
    ]


# =============================================================== a replay converges


def test_a_replay_is_acknowledged_and_writes_nothing(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()
    world.challenge.points = 37
    add_team(world)  # keeps the run open: the replay is of a non-final solve
    world.db.commit()
    _solve(world)
    world.db.refresh(world.row)
    solved_at = world.row.solved_at

    outcome = _solve(world)

    assert outcome is SolveOutcome.already_solved
    # compared with the award the solve ought to have written, not with the first call's rows
    [standing] = [s for s in leaderboard(world.db, world.run) if s.team_id == world.team.id]
    assert standing.points == 37
    assert len(_entries(world)) == 1
    assert len(_audits(world, "challenge_solved")) == 1
    assert len(_outbox(world)) == 1
    assert len(_teardowns(world)) == 1
    world.db.refresh(world.row)
    assert world.row.solved_at == solved_at


def test_a_row_another_transaction_solved_since_it_was_read_is_acknowledged_not_solved_twice(
    make_solve_world: MakeSolveWorld,
) -> None:
    """The caller's objects are stale: the database says `solved`. The re-read after the locks is
    what sees it."""
    world = make_solve_world()
    add_team(world)
    assert world.row.state is State.active  # loaded: the caller has read it
    world.db.execute(
        update(TeamChallenge)
        .where(TeamChallenge.team_id == world.team.id)
        .values(state=State.solved, solved_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    assert world.row.state is State.active  # the identity map still says so

    outcome = _solve(world)

    assert outcome is SolveOutcome.already_solved
    assert _entries(world) == []
    assert _outbox(world) == []


def test_the_admit_callback_sees_the_runs_status_as_the_locks_find_it(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    assert world.run.status is RunStatus.running  # loaded: the caller has read it
    world.db.execute(
        update(EventRun)
        .where(EventRun.id == world.run.id)
        .values(status=RunStatus.paused)
        .execution_options(synchronize_session=False)
    )
    assert world.run.status is RunStatus.running  # stale in the identity map
    seen: list[RunStatus] = []

    def admit(run: EventRun, row: TeamChallenge) -> None:
        seen.append(run.status)

    _solve(world, admit=admit)

    assert seen == [RunStatus.paused]


def test_an_admit_that_refuses_leaves_nothing_written(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()

    def admit(run: EventRun, row: TeamChallenge) -> None:
        raise solve.RunPausedError

    with pytest.raises(solve.RunPausedError):
        _solve(world, admit=admit)

    world.db.refresh(world.row)
    assert world.row.state is State.active
    assert _entries(world) == []
    assert _outbox(world) == []
    assert _teardowns(world) == []


def test_admit_is_not_asked_about_a_row_that_is_already_solved(
    make_solve_world: MakeSolveWorld,
) -> None:
    """Check 4 comes before the run's status: a replay is acknowledged even where the admit
    would refuse."""
    world = make_solve_world()
    add_team(world)
    _solve(world)

    def admit(run: EventRun, row: TeamChallenge) -> None:
        raise solve.RunPausedError

    assert _solve(world, admit=admit) is SolveOutcome.already_solved


# =============================================================== the locks


def _statements(engine: Engine) -> list[str]:
    recorded: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        recorded.append(statement)

    return recorded


def _work(statements: list[str]) -> list[str]:
    return [s for s in statements if not s.lstrip().upper().startswith(("SAVEPOINT", "RELEASE"))]


def test_the_runs_row_is_locked_first_and_the_teams_second(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    statements = _statements(world.db.get_bind().engine)  # type: ignore[union-attr]
    world.db.commit()
    statements.clear()

    _solve(world)

    work = _work(statements)
    assert "FROM event_run" in work[0] and "FOR UPDATE" in work[0]
    assert "FROM team " in work[1] and "FOR UPDATE" in work[1]


def test_every_other_teams_row_is_read_only_after_the_locks(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    add_team(world)
    statements = _statements(world.db.get_bind().engine)  # type: ignore[union-attr]
    world.db.commit()
    statements.clear()

    _solve(world)

    work = _work(statements)
    locks = [i for i, s in enumerate(work) if "FOR UPDATE" in s]
    reads = [i for i, s in enumerate(work) if "FROM team_challenge" in s]
    assert len(locks) >= 2 and reads
    assert min(reads) > locks[1]


# =============================================================== the auto-finish


def test_the_final_solve_finishes_the_run(make_solve_world: MakeSolveWorld) -> None:
    world = make_solve_world()  # one team, one challenge: this solve leaves every row solved

    _solve(world)

    world.db.refresh(world.run)
    assert world.run.status is RunStatus.finished
    assert world.run.finished_at is not None
    assert world.run.grace_deadline_at is not None


def test_the_automatic_finish_is_audited_and_names_no_actor(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()

    _solve(world)

    [audit] = _audits(world, "event_run_finished")
    assert audit.actor_user_id is None
    assert audit.target_id == world.run.id


def test_a_solve_while_another_team_has_an_unsolved_row_does_not_finish_the_run(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    add_team(world)

    _solve(world)

    world.db.refresh(world.run)
    assert world.run.status is RunStatus.running
    assert _audits(world, "event_run_finished") == []


@pytest.mark.parametrize("state", [State.locked, State.startable, State.provision_failed])
def test_a_challenge_of_the_same_team_that_is_not_solved_keeps_the_run_open(
    make_solve_world: MakeSolveWorld, state: TeamChallengeState
) -> None:
    """A parked, never-started or cancelled challenge keeps the run open (api-surface.md §2.6)."""
    world = make_solve_world()
    _dependent, dependent_row = add_dependent(world)
    dependent_row.state = state
    world.db.commit()

    _solve(world)

    world.db.refresh(world.run)
    assert world.run.status is RunStatus.running


def test_a_final_solve_after_the_other_teams_solved_finishes_the_run(
    make_solve_world: MakeSolveWorld,
) -> None:
    """The conditional's positive case beside the refusals above: the other team solved
    already, and this is the last row."""
    world = make_solve_world()
    _other, others_row = add_team(world, state=State.solved)
    assert others_row.state is State.solved

    _solve(world)

    world.db.refresh(world.run)
    assert world.run.status is RunStatus.finished


def test_the_final_solve_frees_the_runs_ports_and_enqueues_the_job_that_removes_its_instances(
    make_solve_world: MakeSolveWorld,
) -> None:
    """The third way to `finished` goes through the same transition as the admin's `finish`
    (api-surface.md §2.6, "The end of a run removes its instances")."""
    world = make_solve_world()
    port = make_minigame_port(world.db, world.instance, container_port=22, host_port=24022)

    _solve(world)

    world.db.refresh(world.run)
    world.db.refresh(port)
    assert world.run.status is RunStatus.finished
    assert port.released_at == world.run.finished_at
    [finish] = _finish_jobs(world)
    assert finish.business_key == str(world.run.id)
    assert finish.payload == {"run_id": str(world.run.id)}


def test_a_solve_that_leaves_the_run_open_frees_no_port_and_enqueues_no_finish(
    make_solve_world: MakeSolveWorld,
) -> None:
    world = make_solve_world()
    port = make_minigame_port(world.db, world.instance, container_port=22, host_port=24022)
    add_team(world)  # keeps the run open

    _solve(world)

    world.db.refresh(port)
    assert port.released_at is None
    assert _finish_jobs(world) == []


def test_a_solve_does_not_finish_a_run_that_is_not_playing(
    make_solve_world: MakeSolveWorld,
) -> None:
    """No transition out of `created` or `finished` rides a solve."""
    world = make_solve_world(run_status=RunStatus.finished)

    _solve(world)

    world.db.refresh(world.run)
    assert world.run.status is RunStatus.finished
    assert _audits(world, "event_run_finished") == []


# =============================================================== no value in any log line


def test_a_solve_logs_no_reward_value(
    make_solve_world: MakeSolveWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world = make_solve_world(produces=(("flag", RewardType.token),))
    caplog.set_level(logging.DEBUG)

    _solve(world)

    for label, value in world.secrets().items():
        assert value not in caplog.text, f"{label} reached a log line"
