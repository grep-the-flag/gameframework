"""Challenge reads and the `start` state machine's M2 half
(M2-Task-Plan.md Task 15; api-surface.md §2.7, §2.17; data-model.md §3.12,
§3.24, §6).

The three refusal codes below — `run_not_running`, `team_occupied`,
`challenge_not_offered` — and their extension members are normative in
api-surface.md §2.7 ("`start` refuses in three named ways, and the three
are ordered"), not invented here; the checks below run in that same order,
outermost first, so the first one to refuse is the one answered.
"""

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import Challenge, ChallengeDependency, UnlockMode
from gameframework.db.models.identity import User
from gameframework.db.models.infrastructure import Job, JobState
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun, RunStatus, Team

# data-model.md §6: at most one team_challenge row per team in these three
# states occupies the team — `provisioning`/`active` behind the partial
# unique index of §3.12, `provision_failed` behind nothing but this check.
_OCCUPYING_STATES = (
    TeamChallengeState.provisioning,
    TeamChallengeState.active,
    TeamChallengeState.provision_failed,
)
# A repeat start of the exact row already occupying the team is a replay,
# not a conflict — this is the idempotent case the job's business key is
# meant to cover (api-surface.md §1). `provision_failed` is excluded
# deliberately: retrying a failed provision is §2.8's manual-retry route,
# not this one.
_REPLAY_STATES = (TeamChallengeState.provisioning, TeamChallengeState.active)
# A row not in one of these two states is not a start candidate at all —
# already solved, or already occupying (caught above first).
_CANDIDATE_STATES = (TeamChallengeState.locked, TeamChallengeState.startable)


class NoParticipationError(Exception):
    """The caller holds no `event_participation` in `run` at all — staff
    never do (data-model.md §6), and the route's role gate is what is
    meant to keep them from reaching here. Raised instead of letting
    `.scalar_one()` crash with an unhandled `NoResultFound`, so a future
    regression that widens `POST /challenges/{id}/start`'s role check
    degrades to a clean `403 role_denied` rather than an unhandled `500` —
    the same shape `deps._ensure_own_team_or_staff` and `api/security.py`'s
    OTP handler already give a `Role.player` caller who holds no captaincy
    (M2-Task-Plan.md Task 18)."""


class RunNotRunningError(Exception):
    """api-surface.md §2.7 refusal 1: the lifecycle gate — legal only
    while the run is `running`. `created`, `paused` and `finished` all
    reach here (a participant's current-run resolution can fall back to a
    `created` run when they hold no readable one, api-surface.md §2.6);
    the caller reads the extension member off its own `run`, so nothing
    is carried on this exception.
    """


class TeamOccupiedError(Exception):
    """api-surface.md §2.7 refusal 2: "server enforces max 1 active", with
    `provision_failed` occupying the team the same way. The
    `provisioning`/`active` half is also backed by data-model.md §3.12's
    partial unique index; `provision_failed` has nothing behind it but
    this check. Carries the occupying row's `challenge_id` and `state` —
    the extension members §2.7 names (`challenge_id`, `challenge_state`).
    """

    def __init__(self, challenge_id: uuid.UUID, state: TeamChallengeState) -> None:
        super().__init__()
        self.challenge_id = challenge_id
        self.state = state


class ChallengeNotOfferedError(Exception):
    """api-surface.md §2.7 refusal 3: the requested challenge is not
    currently offered to this team — already solved, a dependency
    (explicit or reward-derived) is not yet solved, or — guided mode only
    — eligible but not the eligible challenge with the lowest `order`.
    One code, no discriminator: `GET /challenges` is the authoritative,
    visibility-filtered list of what this team may start, and its
    `offered` comes from the same `offered_challenge_ids`.
    """


def challenge_dependencies(
    db: Session, challenge_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """The prerequisites of each of `challenge_ids`, the one place the edges are read
    (data-model.md §3.6): explicit and reward-derived edges alike, in one table and not told
    apart. Eligibility and the player read surface's `requires` both read them here, so the two
    cannot disagree on what a challenge depends on. A challenge with none has no key."""
    dependencies = (
        db.execute(
            select(ChallengeDependency).where(
                ChallengeDependency.challenge_id.in_(list(challenge_ids))
            )
        )
        .scalars()
        .all()
    )
    deps_by_challenge: dict[uuid.UUID, list[uuid.UUID]] = {}
    for dep in dependencies:
        deps_by_challenge.setdefault(dep.challenge_id, []).append(dep.depends_on_id)
    return deps_by_challenge


def eligible_challenge_ids(
    db: Session, row_by_challenge_id: dict[uuid.UUID, TeamChallenge]
) -> set[uuid.UUID]:
    """data-model.md §6: "guided-mode 'lowest eligible order' selection
    reads dependencies and states in one snapshot" — every team_challenge
    state was already read once by the caller, into `row_by_challenge_id`,
    and this function reads it no further; only the (static, never
    team-scoped) dependency edges are read here. A challenge's own
    `state` label (`locked` vs `startable`) does not decide eligibility:
    it is recomputed from the dependency graph and the current states
    every call, and the solve moves the label on from that answer.
    """
    deps_by_challenge = challenge_dependencies(db, row_by_challenge_id)

    eligible: set[uuid.UUID] = set()
    for challenge_id, row in row_by_challenge_id.items():
        if row.state not in _CANDIDATE_STATES:
            continue
        deps = deps_by_challenge.get(challenge_id, ())
        if all(row_by_challenge_id[dep_id].state == TeamChallengeState.solved for dep_id in deps):
            eligible.add(challenge_id)
    return eligible


def offered_challenge_ids(
    db: Session,
    unlock_mode: UnlockMode,
    row_by_challenge_id: dict[uuid.UUID, TeamChallenge],
    order_by_challenge_id: dict[uuid.UUID, int],
) -> set[uuid.UUID]:
    """api-surface.md §2.7 `offered`: `start`'s third check, and the one place it is decided —
    `start_challenge` and the player read surface both ask here, so the list and the refusal cannot
    disagree. `manual` offers every eligible challenge, `guided` the eligible one with the lowest
    `order`. It says nothing about the run's status or the team's occupancy. Both maps are the
    team's whole snapshot."""
    eligible = eligible_challenge_ids(db, row_by_challenge_id)
    if unlock_mode is UnlockMode.guided and eligible:
        return {min(eligible, key=order_by_challenge_id.__getitem__)}
    return eligible


def start_challenge(db: Session, run: EventRun, user: User, challenge: Challenge) -> TeamChallenge:
    """`POST /challenges/{id}/start` (api-surface.md §2.7, §2.17): captain
    or player, own team from the session. `run` is the caller's own
    current run, resolved by the caller; `challenge` is the target of the
    path id, already scoped to that run's definition by the caller.
    `user`'s own team is resolved here, not by the caller — only once the
    lifecycle gate below has passed, since a participant's current-run
    resolution can land on a `created` run whose roster is still being
    built, where a participation's `team_id` may still be null.

    Writes `provisioning` and the `provision` job row in the same
    transaction (data-model.md §3.24); the worker's `services.provisioning`
    handler consumes the row and moves the challenge on to `active` or
    `provision_failed`. The occupancy and offer checks read the team's rows
    under the team's row lock, so a teammate's start that races this one
    is answered `team_occupied` or the replay, never written over.
    """
    if run.status is not RunStatus.running:
        raise RunNotRunningError()

    participation = db.execute(
        select(EventParticipation).where(
            EventParticipation.user_id == user.id,
            EventParticipation.event_run_id == run.id,
        )
    ).scalar_one_or_none()
    if participation is None:
        # Staff hold no participation in any run (data-model.md §6); the
        # route's role gate is the intended defense, this is the backstop
        # for it (M2-Task-Plan.md Task 18 — see NoParticipationError).
        raise NoParticipationError()
    # data-model.md §6: team composition is frozen from `start`, and no
    # participation reaches a started run without a team — so a
    # participant whose current run is `running` (guaranteed by the check
    # above) is already teamed.
    assert participation.team_id is not None
    # The team's row `FOR UPDATE` before anything of its progress is read, as the solve takes it
    # (data-model.md §6), and the run's row never after it. Two starts of one team meet here: the
    # second waits until the first has committed, and then reads what the first left — so it
    # answers from the ordinary checks below, and no start writes on a read another start made
    # stale (M4 Task 2; api-surface.md §2.7). Nothing of the team was loaded before this point in
    # the request, so the selects below read the rows as they are once the lock is held.
    team = db.execute(
        select(Team).where(Team.id == participation.team_id).with_for_update()
    ).scalar_one()
    # The run's status as it is now, read again without a lock: a pause or a finish that committed
    # while this start waited for the team is the first refusal, before occupancy and the replay.
    # Refreshed on the caller's own object, so the refusal's `run_status` is this value too.
    db.refresh(run, attribute_names=["status"])
    if run.status is not RunStatus.running:
        raise RunNotRunningError()

    joined = db.execute(
        select(TeamChallenge, Challenge)
        .join(Challenge, TeamChallenge.challenge_id == Challenge.id)
        .where(TeamChallenge.team_id == team.id)
    ).all()
    row_by_challenge_id = {tc.challenge_id: tc for tc, _ in joined}
    order_by_challenge_id = {c.id: c.order_num for _, c in joined}

    row = row_by_challenge_id.get(challenge.id)
    # data-model.md §6: every team existing when `start` ran holds one
    # team_challenge row per challenge of the run's definition, and
    # neither a new team nor a new challenge joins afterward (roster and
    # structure freeze) — a challenge the caller already scoped to this
    # run's definition always has a row here.
    assert row is not None

    occupying = next(
        (tc for tc, _ in joined if tc.state in _OCCUPYING_STATES),
        None,
    )
    if occupying is not None:
        if occupying.challenge_id == challenge.id and occupying.state in _REPLAY_STATES:
            return occupying
        raise TeamOccupiedError(occupying.challenge_id, occupying.state)

    offered = offered_challenge_ids(db, run.unlock_mode, row_by_challenge_id, order_by_challenge_id)
    if challenge.id not in offered:
        raise ChallengeNotOfferedError()

    row.state = TeamChallengeState.provisioning
    row.started_at = datetime.now(UTC)
    # The attempt's identity, for every challenge whatever its solve mode (data-model.md §3.12):
    # what a callback token's `jti` is, and what a cancelled attempt's token stops matching.
    row.callback_jti = uuid.uuid4()
    db.add(
        Job(
            job_type="provision",
            business_key=f"{challenge.minigame_id}:{team.id}",
            payload={
                "event_run_id": str(run.id),
                "team_id": str(team.id),
                "challenge_id": str(challenge.id),
            },
            state=JobState.pending,
            next_attempt_at=datetime.now(UTC),
        )
    )
    db.commit()
    return row
