"""The solve transaction (M3-Task-Plan.md Task 13; data-model.md §3.12–§3.14, §6; api-surface.md
§2.6, §2.7, §2.9): the one unit of work every route to a solve shares — a minigame's callback
and a submitted flag (`api/challenges.py`), with a gameadmin's force-solve to follow in M5.

**Locks.** Every solve locks the run's row first and the team's row second, always in that order,
and reads the run's status and every other team's rows only afterwards (data-model.md §6). The
second of two racing final solves waits for the first at the run's row and then sees it committed;
without that lock each would see the other's row unsolved and neither would finish the run. The
caller's objects are refreshed by the same statements that take the locks, so nothing a caller read
before them is what the transaction decides on.

**Already solved is decided under the locks, before anything else** — before `admit`, which is the
route's own check of the run and the challenge (the callback route's is
`require_callback_solvable`). A row another transaction solved since the caller read it is a solve
that has happened: the answer is `SolveOutcome.already_solved`, nothing is written, and the caller
acknowledges it. `admit` runs again here, after the locks, because what the caller read before them
may no longer be true: a run paused, a challenge parked.

**What a solve writes**, in this order, all in the one transaction:

- any produced reward value of this team that does not exist yet (the force-solve case; a team that
  provisioned the challenge already holds them, and what it holds is left as it is);
- the row: `solved`, `solved_at`, and `solved_by_user_id` for a submitted flag — null for a
  callback and for a force-solve, where the actor is in the audit log;
- the `challenge_award` entry through `append_entry`, keyed `award:<team>:<challenge>`, the one key
  all three routes share, so a challenge is awarded to a team once however it was solved — and
  only where it would move something: the run scores and the challenge's points are above zero;
- the unlocks: this team's `locked` rows whose every dependency, explicit or reward-derived, is now
  solved become `startable`. Eligibility itself stays derived from the dependency graph and the
  states (`eligible_challenge_ids`); the label is written so that what the reads show is true;
- the audit row and the `challenge.solved` outbox row — the challenge, never the solver: teammates
  learn that it is over, not who finished it;
- the team's `teardown` job, **after** the row has left `active`: the reconciliation sweep
  re-provisions an `active` team its instance no longer holds, so a teardown that ran ahead of the
  state change would be undone by the next sweep;
- the run's `finished`, when this solve leaves every row of every team solved.

**Releasing rewards writes nothing.** A produced value is stored when the producing challenge is
started and "released to consumers after it is solved" (data-model.md §3.13): the release is the
producer's row being `solved`, which the consumer's provision and the team's loot read are derived
from. There is no column to set.

**One commit, at the end, by this function.** It owns the unit of work and the locks, and a caller
that had to remember to commit would hold the run's row for as long as it forgot. `append_entry`,
the audit writer, the outbox and `finish_run` are all told not to commit, which is what makes the
single commit carry everything. On any error the transaction is rolled back before it is raised.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.authoring import Challenge, RewardDefinition, ScoringMode
from gameframework.db.models.feedback import AuditScope
from gameframework.db.models.identity import User
from gameframework.db.models.play import (
    ScoreEntrySource,
    ScoreEntryType,
    TeamChallenge,
    TeamChallengeState,
)
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.services import jobs, outbox
from gameframework.services.audit import write_audit
from gameframework.services.challenges import RunNotRunningError, eligible_challenge_ids
from gameframework.services.ledger import append_entry
from gameframework.services.rewards import generate_reward
from gameframework.services.runs import finish_run


class SolveOutcome(StrEnum):
    solved = "solved"
    already_solved = "already_solved"


class RunPausedError(Exception):
    """The run is `paused`: a callback is `503 run_paused` (api-surface.md §2.9, check 5)."""


class ChallengeNotActiveError(Exception):
    """The row is not `active`: `409 challenge_not_active` (api-surface.md §2.9, check 6)."""


def require_callback_solvable(run: EventRun, row: TeamChallenge) -> None:
    """Checks 5 and 6 of api-surface.md §2.9, in that order. The callback route asks it before the
    locks and `solve_challenge` asks it again after them, with the run and the row as the locks
    found them."""
    if run.status is RunStatus.paused:
        raise RunPausedError
    if run.status is not RunStatus.running:
        raise RunNotRunningError
    if row.state is not TeamChallengeState.active:
        raise ChallengeNotActiveError


def solve_challenge(
    db: Session,
    run: EventRun,
    team: Team,
    challenge: Challenge,
    *,
    solver: User | None = None,
    admit: Callable[[EventRun, TeamChallenge], None] | None = None,
) -> SolveOutcome:
    try:
        return _solve(db, run, team, challenge, solver, admit)
    except BaseException:
        db.rollback()
        raise


def _solve(
    db: Session,
    run: EventRun,
    team: Team,
    challenge: Challenge,
    solver: User | None,
    admit: Callable[[EventRun, TeamChallenge], None] | None,
) -> SolveOutcome:
    # The locks: the run's row, then the team's, and nothing is read before both are held. The
    # statements that take them also refresh the caller's objects, so the ids come from the
    # identity map: an attribute of an object a commit expired would load the row first.
    run_id, team_id = _primary_key(run), _primary_key(team)
    db.execute(
        select(EventRun)
        .where(EventRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    db.execute(
        select(Team)
        .where(Team.id == team_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    row = db.execute(
        select(TeamChallenge)
        .where(TeamChallenge.team_id == team.id, TeamChallenge.challenge_id == challenge.id)
        .execution_options(populate_existing=True)
    ).scalar_one()

    if row.state is TeamChallengeState.solved:
        db.rollback()  # nothing written: end the transaction and let go of the locks
        return SolveOutcome.already_solved
    if admit is not None:
        admit(run, row)

    _generate_missing_rewards(db, run, team, challenge)
    row.state = TeamChallengeState.solved
    row.solved_at = datetime.now(UTC)
    row.solved_by_user_id = solver.id if solver is not None else None
    # Only where it would move something: a casual run, or a challenge authored with `points: 0`,
    # is solved with no ledger entry at all (data-model.md §3.14). The row's `solved` state, not
    # the award, is what makes the solve replay-safe.
    if run.scoring_mode is ScoringMode.challenge and challenge.points > 0:
        append_entry(
            db,
            run=run,
            team=team,
            entry_type=ScoreEntryType.challenge_award,
            points_delta=challenge.points,
            challenge=challenge,
            source=ScoreEntrySource.system,
            idempotency_key=f"award:{team.id}:{challenge.id}",
        )
    _unlock_dependents(db, team)
    write_audit(
        db,
        actor_user_id=solver.id if solver is not None else None,
        scope=AuditScope.participant,
        event_run_id=run.id,
        action="challenge_solved",
        target_type="challenge",
        target_id=challenge.id,
        details={"team_id": str(team.id)},
        commit=False,
    )
    outbox.emit(
        db,
        f"team.{team.id}.status",
        "challenge.solved",
        {"challenge_id": str(challenge.id)},
    )
    # The row has left `active` in the database before the job that takes the team off its
    # instance is written.
    db.flush()
    jobs.enqueue(
        db,
        jobs.TEARDOWN_JOB_TYPE,
        f"{challenge.minigame_id}:{team.id}",
        {
            "event_run_id": str(run.id),
            "team_id": str(team.id),
            "challenge_id": str(challenge.id),
        },
    )
    if _every_row_solved(db, run) and run.status in (RunStatus.running, RunStatus.paused):
        finish_run(db, run, None, commit=False)
    db.commit()
    return SolveOutcome.solved


def _primary_key(instance: EventRun | Team) -> uuid.UUID:
    identity = inspect(instance).identity
    assert identity is not None  # a persistent object, which is what a caller holds
    key = identity[0]
    assert isinstance(key, uuid.UUID)
    return key


def _generate_missing_rewards(db: Session, run: EventRun, team: Team, challenge: Challenge) -> None:
    """`generate_reward` converges on the value the vault already holds."""
    produced = db.execute(
        select(RewardDefinition)
        .where(RewardDefinition.producer_challenge_id == challenge.id)
        .order_by(RewardDefinition.name)
    ).scalars()
    settings = get_settings()
    for reward in produced:
        generate_reward(db, run, team, reward, settings)


def _unlock_dependents(db: Session, team: Team) -> None:
    rows = {
        row.challenge_id: row
        for row in db.execute(
            select(TeamChallenge)
            .where(TeamChallenge.team_id == team.id)
            .execution_options(populate_existing=True)
        ).scalars()
    }
    for challenge_id in eligible_challenge_ids(db, rows):
        if rows[challenge_id].state is TeamChallengeState.locked:
            rows[challenge_id].state = TeamChallengeState.startable


def _every_row_solved(db: Session, run: EventRun) -> bool:
    """Every `team_challenge` row of every team of the run is `solved` (api-surface.md §2.6)."""
    unsolved = db.execute(
        select(TeamChallenge.team_id)
        .join(Team, Team.id == TeamChallenge.team_id)
        .where(Team.event_run_id == run.id, TeamChallenge.state != TeamChallengeState.solved)
        .limit(1)
    ).first()
    return unsolved is None
