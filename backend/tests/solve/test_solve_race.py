"""M3-Task-Plan.md Task 13 Step 3: two solves racing for the run's last rows (data-model.md §6,
"Auto-finish rides the final solve"; api-surface.md §2.6).

Two teams hold one `active` row each, and nothing else in the run is unsolved, so whichever solve
commits second is the final one. They run on two real connections against a cloned, committed
database — the savepoint fixture holds one connection and could say nothing about a lock another
backend holds — and `pg_backend_pid()` proves they are two backends.

**What makes the race real.** A barrier sits between each solve's marking of its own row and its
look at the others, where an implementation without the run's lock would have both solves hold
their row solved and uncommitted, each looking at the other's row as unsolved: neither would
finish the run. With the lock the second solve is not at the barrier at all — it is waiting for
the run's row — so the first one's wait times out and it proceeds; the second then finds the first
committed and finishes the run. The assertion is therefore both halves the plan names: **exactly
one** finishes the run **and the run is finished**.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.authoring import Challenge, ScoringMode
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.infrastructure import Job
from gameframework.db.models.play import ScoreEntry, TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.services import jobs, solve
from gameframework.services.solve import SolveOutcome, solve_challenge

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_team,
    make_team_challenge,
)

BARRIER_SECONDS = 2.0


def _build(db: Session) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    """A running run, one challenge, two teams with the challenge `active`: committed, so every
    other connection sees it."""
    definition = make_event_definition(db)
    run = make_event_run(
        db, definition, status=RunStatus.running, scoring_mode=ScoringMode.challenge
    )
    challenge = make_challenge(db, definition, minigame_id="race-game", points=10)
    teams = [make_team(db, run) for _ in range(2)]
    for team in teams:
        make_team_challenge(
            db,
            team,
            challenge,
            state=TeamChallengeState.active,
            started_at=datetime.now(UTC),
            callback_jti=uuid.uuid4(),
        )
    return run.id, challenge.id, [team.id for team in teams]


def _solver(
    engine: Engine, run_id: uuid.UUID, challenge_id: uuid.UUID, team_id: uuid.UUID
) -> tuple[int, SolveOutcome]:
    with Session(engine) as db:
        # a hang is a failure with a message, not a stuck suite
        db.execute(text("SET lock_timeout = '20s'"))
        pid = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
        run = db.get(EventRun, run_id)
        team = db.get(Team, team_id)
        challenge = db.get(Challenge, challenge_id)
        assert run is not None and team is not None and challenge is not None
        return pid, solve_challenge(db, run, team, challenge)


def test_two_racing_final_solves_finish_the_run_exactly_once_and_the_run_is_finished(
    fresh_install_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = fresh_install_db.get_bind().engine  # type: ignore[union-attr]
    run_id, challenge_id, team_ids = _build(fresh_install_db)
    monkeypatch.setattr(solve, "get_settings", get_settings)
    barrier = threading.Barrier(2, timeout=BARRIER_SECONDS)
    real_look = solve._every_row_solved  # pyright: ignore[reportPrivateUsage]

    def look(db: Session, run: EventRun) -> bool:
        db.flush()  # this solve's own row is solved, in this transaction, before the look
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return real_look(db, run)

    monkeypatch.setattr(solve, "_every_row_solved", look)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_solver, engine, run_id, challenge_id, team) for team in team_ids]
        results = [future.result(timeout=60) for future in futures]

    assert results[0][0] != results[1][0]  # two backends, not one connection twice
    assert [outcome for _pid, outcome in results] == [SolveOutcome.solved, SolveOutcome.solved]
    with Session(engine) as check:
        finishes = check.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.event_run_id == run_id, AuditLog.action == "event_run_finished")
        )
        status = check.scalar(select(EventRun.status).where(EventRun.id == run_id))
        unsolved = check.scalar(
            select(func.count())
            .select_from(TeamChallenge)
            .where(TeamChallenge.state != TeamChallengeState.solved)
        )
        awards = check.scalar(select(func.count()).select_from(ScoreEntry))
        finish_jobs = check.scalar(
            select(func.count()).select_from(Job).where(Job.job_type == jobs.FINISH_JOB_TYPE)
        )
    assert finishes == 1
    assert finish_jobs == 1  # one finish, one job: the second final solve finds the run finished
    assert status is RunStatus.finished
    assert unsolved == 0
    assert awards == 2
