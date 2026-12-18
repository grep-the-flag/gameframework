"""Event runs — creation with the §3.9 config snapshot, the "current run"
resolution of api-surface.md §2.6 (M2-Task-Plan.md Task 12), the `start`
transition (M2-Task-Plan.md Task 13; data-model.md §3.12, §6), and
`pause`/`resume`/`finish` plus the operational `PATCH` (M2-Task-Plan.md
Task 14; data-model.md §3.9, §2.17).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import (
    Challenge,
    ChallengeDependency,
    DefinitionStatus,
    EventDefinition,
)
from gameframework.db.models.feedback import AuditScope
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun, ExportState, RunStatus, Team
from gameframework.db.models.runtime import MinigameInstance, MinigamePort
from gameframework.services import jobs
from gameframework.services.audit import write_audit
from gameframework.services.invariants import lock_run, lock_user
from gameframework.services.preflight import RunNotCreatedError, compute_config_hash

# ADR-0019's maximum retention window: 30 days past the grace deadline,
# fixed rather than a setting — like fetch.py's caps, no installation has
# asked to configure it.
_HARD_DEADLINE_EXTRA_DAYS = 30

# api-surface.md §2.6's run-operational whitelist, `grace_period_days`
# included: the field-level admin-only gate on that one field is the
# route's to enforce (api-surface.md §1 — "some fields on an otherwise-
# reachable route are narrower than the route itself"), not a second
# whitelist here.
PATCH_WHITELIST_FIELDS = (
    "scheduled_end",
    "theme_ref",
    "gamemaster_enabled",
    "gamemaster_provider",
    "gamemaster_endpoint",
    "otp_lifetime_minutes",
    "grace_period_days",
)

_ACTIVE_STATUSES = (RunStatus.running, RunStatus.paused)
_READABLE_STATUSES = (RunStatus.running, RunStatus.paused, RunStatus.finished)

# data-model.md §3.9: the run's own default, mirrored here rather than
# left to the column default so the "starts fresh, never copied" claim is
# visible at the one call site that could otherwise be tempted to read it
# off something else.
_DEFAULT_OTP_LIFETIME_MINUTES = 5


class FieldNotWhitelistedError(Exception):
    """`patch_run`'s own defense (M2 security gate Task 20, finding: Low):
    a key in `fields` that is not in `PATCH_WHITELIST_FIELDS`. Never
    reached through `patch_run_route`, which filters to exactly that set
    before calling here — this is the function's own guard against any
    other caller.
    """


class DefinitionNotPublishedError(Exception):
    """`POST /event-definitions/{id}/runs` (api-surface.md §2.6): a run may
    only be created from a `published` definition — structure is frozen
    there, which is what makes a snapshot of it meaningful."""


class ActiveRunExistsError(Exception):
    """api-surface.md §2.6: "409 while another run is running/paused"
    (data-model.md §3.9's partial unique index). Checked here, before any
    insert, so the refusal is always a clean one — the caller never sees
    an `IntegrityError`, and one code (`run_active`) covers this and Task
    10's archive guard alike: both name a live run standing in the way of
    the caller's action, and the remedy for either is identical — end the
    active run first.
    """


class PreviousRunNotRemovedError(Exception):
    """`start` (api-surface.md §2.6, "The end of a run removes its instances"): an instance of
    another run still holds a stored credential, so the agent may still hold it, and the new run's
    entrypoint set could not be applied. Answered as `previous_run_not_removed`: the ports are free
    at once, the instances are not, and the remedy is to wait for — or retry — the `finish` job."""


class PreflightNotCurrentError(Exception):
    """`start` (api-surface.md §2.6): refused without a "current successful
    preflight — passed, hash still matching". Both halves of that phrase —
    never having passed, and having passed but gone stale — answer the
    same code, `preflight_not_current`: data-model.md §3.9 states them as
    one combined precondition (`preflight_passed_at` non-null **and** a
    matching `preflight_config_hash`), not two, and a client's remedy is
    identical either way — run the preflight again.
    """


class InvalidTransitionError(Exception):
    """`pause`/`resume`/`finish` (api-surface.md §2.6): the run is not in
    the status (or, for `finish`, one of the two statuses) that transition
    requires — pause needs `running`, resume needs `paused`, finish needs
    `running` or `paused`. Answered as `invalid_status_transition`, the
    same code `RunNotCreatedError` answers for the preflight and `start`
    (Task 12/13's "one code where the remedy is one"): a caller's next
    step is always "read the run's current status", never a second name
    for the same fact.
    """


def create_run(db: Session, definition: EventDefinition) -> EventRun:
    """api-surface.md §2.6, data-model.md §3.9: snapshots the run-affecting
    definition config (`unlock_mode`, `scoring_mode`, `participation_mode`,
    `theme_ref`, `gamemaster_enabled`, `language_default`,
    `grace_period_days`) onto the new row. `gamemaster_provider`,
    `gamemaster_endpoint` and `otp_lifetime_minutes` are deliberately
    **not** read from anywhere — `event_definition` carries no matching
    columns at all, because they are the operator's own infrastructure and
    security knobs, never part of a shareable game design (§3.9) — so
    every run starts them at their defaults regardless of what any other
    run, past or present, holds. Not audited: creating a run writes no
    participant data, §2.17's own criterion for the audited roster/team
    rows.
    """
    if definition.status is not DefinitionStatus.published:
        raise DefinitionNotPublishedError()

    active_exists = (
        db.execute(select(EventRun.id).where(EventRun.status.in_(_ACTIVE_STATUSES)).limit(1))
        .scalars()
        .first()
        is not None
    )
    if active_exists:
        raise ActiveRunExistsError()

    run = EventRun(
        event_definition_id=definition.id,
        definition_revision=definition.revision,
        status=RunStatus.created,
        unlock_mode=definition.unlock_mode,
        scoring_mode=definition.scoring_mode,
        participation_mode=definition.participation_mode,
        theme_ref=definition.theme_ref,
        gamemaster_enabled=definition.gamemaster_enabled,
        gamemaster_provider=None,
        gamemaster_endpoint=None,
        language_default=definition.language_default,
        grace_period_days=definition.grace_period_days,
        otp_lifetime_minutes=_DEFAULT_OTP_LIFETIME_MINUTES,
        export_state=ExportState.pending,
    )
    db.add(run)
    db.commit()
    return run


def check_start_preconditions(db: Session, run: EventRun, settings: Settings) -> None:
    """The three things `start` requires before it acts (api-surface.md §2.6): the run is
    `created`, no other run is `running` or `paused`, and its preflight is current — passed, hash
    still matching, `compute_config_hash` re-run fresh and compared against the stored one, never
    trusted stale. The route refuses on them and the `start` job checks them again before its first
    step, so one function answers for both."""
    if run.status is not RunStatus.created:
        raise RunNotCreatedError()

    active_exists = (
        db.execute(select(EventRun.id).where(EventRun.status.in_(_ACTIVE_STATUSES)).limit(1))
        .scalars()
        .first()
        is not None
    )
    if active_exists:
        raise ActiveRunExistsError()

    # A stored credential is the framework's record that an instance may be deployed (data-model.md
    # §3.15), and the agent refuses a changed entrypoint set while it holds any instance (contract
    # §5.6). The run's own instances never count: a start that ran out of attempts leaves them
    # holding credentials, and its retry must not be refused by what it left itself.
    previous_not_removed = (
        db.execute(
            select(MinigameInstance.id)
            .where(
                MinigameInstance.event_run_id != run.id,
                MinigameInstance.management_token_encrypted.is_not(None),
            )
            .limit(1)
        )
        .scalars()
        .first()
        is not None
    )
    if previous_not_removed:
        raise PreviousRunNotRemovedError()

    current_hash = compute_config_hash(db, run, settings)
    if run.preflight_passed_at is None or run.preflight_config_hash != current_hash:
        raise PreflightNotCurrentError()


def start_run(db: Session, run: EventRun, settings: Settings, actor_user_id: UUID) -> None:
    """The `start` job's step 3 (api-surface.md §2.6; data-model.md §3.12, §6): `created`-only,
    refused against a second concurrent run, and gated on a current successful preflight, all
    through `check_start_preconditions`. The admin-only gate is the route's, beside the session.

    data-model.md §6: "the start transition materializes progress: one team_challenge row per team
    and per challenge of the run's definition, written in the same transaction as the status
    change" — `startable` where the challenge carries no dependency row (explicit or
    reward-derived, data-model.md §3.12), `locked` otherwise, and the audit row beside them
    (api-surface.md §2.17 marks `start` audited — "start is admin's, like the preflight that
    gates it" — while the preflight row directly above it in that table is marked `—`: the check
    stays unaudited, only the transition it gates is).

    **It does not commit.** Its only caller is the `start` job, whose step 3 commits with the
    job's own outcome under the runner's lease fence, so a run is never `running` behind a job
    that says otherwise. The caller flushes, so a constraint violation surfaces where it can be
    handled.

    The run's row is locked first and read anew, so the pass it checks is the last preflight's and
    stays so until the commit (data-model.md §6, "The last preflight decides the start").
    """
    run = lock_run(db, run.id)
    check_start_preconditions(db, run, settings)

    teams = db.execute(select(Team).where(Team.event_run_id == run.id)).scalars().all()
    challenges = (
        db.execute(
            select(Challenge).where(Challenge.event_definition_id == run.event_definition_id)
        )
        .scalars()
        .all()
    )
    challenge_ids = [c.id for c in challenges]
    dependent_ids = set(
        db.execute(
            select(ChallengeDependency.challenge_id).where(
                ChallengeDependency.challenge_id.in_(challenge_ids)
            )
        )
        .scalars()
        .all()
    )

    for team in teams:
        for challenge in challenges:
            state = (
                TeamChallengeState.locked
                if challenge.id in dependent_ids
                else TeamChallengeState.startable
            )
            db.add(
                TeamChallenge(
                    team_id=team.id,
                    challenge_id=challenge.id,
                    state=state,
                    provision_attempts=0,
                )
            )

    run.status = RunStatus.running
    _audit_run(db, run, actor_user_id, "event_run_started", commit=False)


def _audit_run(
    db: Session, run: EventRun, actor_user_id: UUID | None, action: str, *, commit: bool = True
) -> None:
    """The `write_audit`/status-change ordering that lands both in one
    transaction: it is called last, after every column mutation, so its
    own `db.commit()` is the one that finalizes them together (the same
    pattern `services/teams.py`'s `create_team` uses) — data-model.md §6.
    A caller that owns the transaction passes `commit=False`.
    """
    write_audit(
        db,
        actor_user_id=actor_user_id,
        scope=AuditScope.participant,
        event_run_id=run.id,
        action=action,
        target_type="event_run",
        target_id=run.id,
        details={},
        commit=commit,
    )


def pause_run(db: Session, run: EventRun, actor_user_id: UUID) -> None:
    """`POST /runs/{id}/transition` `pause` (api-surface.md §2.6): legal
    from `running` only. Sets `paused_at` (data-model.md §3.9)."""
    if run.status is not RunStatus.running:
        raise InvalidTransitionError()
    run.status = RunStatus.paused
    run.paused_at = datetime.now(UTC)
    _audit_run(db, run, actor_user_id, "event_run_paused")


def resume_run(db: Session, run: EventRun, actor_user_id: UUID) -> None:
    """`POST /runs/{id}/transition` `resume` (api-surface.md §2.6): legal
    from `paused` only. Clears `paused_at` — one of the two transitions
    that must (data-model.md §3.9's "null whenever status != paused").

    Also pushes `scheduled_end` back by the paused duration: §3.9 defines
    `paused_at` literally as "the moment scheduled_end is pushed back by",
    so the column's documented purpose is this arithmetic, not the M3
    scheduled job that later *acts* on `scheduled_end` — a value can be
    wrong long before anything reads it on a schedule. `run.paused_at` is
    still the pre-clear value here since it is read before being set to
    `None` below; a run with no `scheduled_end` is left untouched, since
    there is nothing to push.
    """
    if run.status is not RunStatus.paused:
        raise InvalidTransitionError()
    assert run.paused_at is not None  # invariant: status == paused implies paused_at is set
    paused_duration = datetime.now(UTC) - run.paused_at
    if run.scheduled_end is not None:
        run.scheduled_end = run.scheduled_end + paused_duration
    run.status = RunStatus.running
    run.paused_at = None
    _audit_run(db, run, actor_user_id, "event_run_resumed")


def finish_run(
    db: Session, run: EventRun, actor_user_id: UUID | None, *, commit: bool = True
) -> None:
    """`POST /runs/{id}/transition` `finish` (api-surface.md §2.6): legal
    from `running` or `paused` — always available in either, never
    conditioned on how the run got there. Clears `paused_at` (data-model.md
    §3.9's coupling reaches this transition too, not only `resume`) and
    derives `finished_at`/`grace_deadline_at`/`hard_deadline_at` from the
    run's own snapshotted `grace_period_days` and ADR-0019's fixed 30-day
    maximum-retention extension. `datetime.now(UTC)` is read once into
    `now` and every derived column is built from that one value, so the
    three columns cannot observe three different instants.

    **The end of a run frees its ports and enqueues the removal of its instances** (api-surface.md
    §2.6; data-model.md §3.16), in this same transaction and for every way a run gets here — the
    admin's `finish`, the final solve and, in M5, the scheduled end, which all call this function:
    the run's unreleased `minigame_port` rows get `released_at = finished_at`, and one `finish` job,
    keyed by the run, is enqueued for `services/finish_job.py`.

    `actor_user_id` is `None` for the automatic finish of the final solve (data-model.md §6): no
    human finished the run, and the audit row says so by naming no one. That caller owns the
    transaction and passes `commit=False`, so the transition lives or dies with the solve.
    """
    if run.status not in (RunStatus.running, RunStatus.paused):
        raise InvalidTransitionError()
    now = datetime.now(UTC)
    grace_deadline_at = now + timedelta(days=run.grace_period_days)
    run.status = RunStatus.finished
    run.paused_at = None
    run.finished_at = now
    run.grace_deadline_at = grace_deadline_at
    run.hard_deadline_at = grace_deadline_at + timedelta(days=_HARD_DEADLINE_EXTRA_DAYS)
    _release_ports(db, run, now)
    jobs.enqueue(db, jobs.FINISH_JOB_TYPE, str(run.id), {"run_id": str(run.id)})
    _audit_run(db, run, actor_user_id, "event_run_finished", commit=commit)


def _release_ports(db: Session, run: EventRun, released_at: datetime) -> None:
    """data-model.md §3.16: the run's host ports return to the pool in the finishing transaction,
    at the instant the run finished. Only this run's unreleased rows: another run's mapping is not
    this one's to free, and a row released earlier keeps the instant it was released at."""
    db.execute(
        update(MinigamePort)
        .where(
            MinigamePort.released_at.is_(None),
            MinigamePort.minigame_instance_id.in_(
                select(MinigameInstance.id).where(MinigameInstance.event_run_id == run.id)
            ),
        )
        .values(released_at=released_at),
        execution_options={"synchronize_session": "fetch"},
    )


def patch_run(db: Session, run: EventRun, actor_user_id: UUID, fields: dict[str, object]) -> None:
    """`PATCH /runs/{id}` (api-surface.md §2.6): the run-operational
    whitelist. The `grace_period_days` admin-only gate is resolved from
    the live session before this is ever called (api/runs.py) — this
    function assumes a caller who may write every key in `fields`, and
    now refuses one that is not in `PATCH_WHITELIST_FIELDS` itself (M2
    security gate Task 20, finding: Low) rather than trusting the
    caller's own filtering — `patch_run_route` is correctly guarded today
    (`PatchRunRequest`'s `extra="allow"` plus its explicit `model_extra`
    check, bound to this same whitelist by a structural test), but this
    function's own docstring names "the run-operational whitelist" as
    something it enforces, and it is the one place any future run-
    patching logic would land. `services/definitions.py`'s
    `_apply_whitelist_document_fields` refuses an unlisted field
    regardless of caller for the same reason; this brings `patch_run`
    into line with it.

    None of `PATCH_WHITELIST_FIELDS` is an input to `compute_config_hash`
    (`services/preflight.py`, M2-Task-Plan.md Task 13): a preflight
    validates none of them in M2, so writing any of them must never stale
    a passed one — the same principle that lets a post-publication content
    fix skip a re-preflight (data-model.md §3.9).
    """
    for key in fields:
        if key not in PATCH_WHITELIST_FIELDS:
            raise FieldNotWhitelistedError(key)
    for key, value in fields.items():
        setattr(run, key, value)
    _audit_run(db, run, actor_user_id, "event_run_patched")


def lock_account(
    db: Session, user_id: UUID, *, with_run: bool
) -> tuple[User, EventRun | None] | None:
    """The one order of every write to a user's account (§6): the run's row first, where the write
    touches a run (`with_run`: its audit row refers to the participant's current run, §2.6), then
    the user's, `FOR NO KEY UPDATE` (`lock_user`). Both are as they are now, and the run is the
    current run of the account as it is under the lock: where it is not the one locked, a
    participation arrived in between, and the transaction begins again with the run it names.
    Nothing of the write has happened yet. None where there is no such account."""
    while True:
        account = db.execute(
            select(User).where(User.id == user_id).execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if account is None:
            return None
        guess = (
            resolve_current_run(db, account) if with_run and account.role is Role.player else None
        )
        run = lock_run(db, guess.id) if guess is not None else None
        user = lock_user(db, user_id)
        if user is None:
            return None
        current = resolve_current_run(db, user) if with_run and user.role is Role.player else None
        if (current.id if current is not None else None) == (run.id if run is not None else None):
            return user, run
        db.rollback()


def resolve_current_run(db: Session, user: User | None) -> EventRun | None:
    """api-surface.md §2.6's "current run", resolved for both readers —
    and for no reader at all.

    Staff (`admin`/`gameadmin`) and `user=None` share one branch,
    installation-wide and needing no user to scope by: the run in
    `running`/`paused` when one exists, otherwise the most recently
    created run that is not `destroyed`. `user=None` is that branch with
    no session to have taken it from — `GET /privacy-notice` is public
    (api-surface.md §2.1) — not a special case of it.

    Participant (everyone else — `captain` is derived, so a captain's
    stored role is `player` and takes this branch too): the run in
    `running`/`paused` among their own participations, otherwise their
    most recent participation in a *readable* run (`running`, `paused` or
    `finished`), with a `created` run skipped whenever a readable one
    exists. Three strict priority tiers, not one "most recent among a
    merged set": a participant's readable run always outranks a more-
    recently-imported `created` one, which is the whole reason this
    resolution exists — a fresh roster import must not sever a
    participant's access to a run they are still rating.
    """
    if user is None or user.role in (Role.admin, Role.gameadmin):
        active = db.execute(
            select(EventRun).where(EventRun.status.in_(_ACTIVE_STATUSES))
        ).scalar_one_or_none()
        if active is not None:
            return active
        return db.execute(
            select(EventRun)
            .where(EventRun.status != RunStatus.destroyed)
            .order_by(EventRun.created_at.desc(), EventRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()

    rows = db.execute(
        select(EventParticipation, EventRun)
        .join(EventRun, EventParticipation.event_run_id == EventRun.id)
        .where(EventParticipation.user_id == user.id)
        .order_by(EventParticipation.created_at.desc(), EventParticipation.id.desc())
    ).all()

    for _, run in rows:
        if run.status in _ACTIVE_STATUSES:
            return run
    for _, run in rows:
        if run.status in _READABLE_STATUSES:
            return run
    for _, run in rows:
        return run
    return None


def resolve_current_team(db: Session, user: User) -> Team | None:
    """The team `user` belongs to in their current run, or `None` when the
    run (api-surface.md §2.6, `resolve_current_run`) holds no participation
    of theirs, or one without a team.

    The derivation captaincy (`api/deps.py` `resolve_captaincy`) and the
    team `GET /auth/session` serves (§2.2) share, so both answer for the
    run the caller is actually in, never for whichever participation a
    query happens to return first. `start_challenge` keeps its own lookup
    in the run it is handed, because it must tell a missing participation
    (`NoParticipationError`) from a teamless one, which this function
    collapses into `None`. A staff caller holds no participation
    in any run, so `None` is what the lookup yields for them, not a
    special case of it. `event_participation` is unique per
    `(user_id, event_run_id)` (data-model.md §3.10), so at most one row
    can match.
    """
    run = resolve_current_run(db, user)
    return None if run is None else team_in_run(db, run, user.id)


def team_in_run(db: Session, run: EventRun, user_id: UUID) -> Team | None:
    """The team `user_id` belongs to in `run`, or `None` without a participation there, or with
    one that has no team."""
    participation = db.execute(
        select(EventParticipation).where(
            EventParticipation.user_id == user_id,
            EventParticipation.event_run_id == run.id,
        )
    ).scalar_one_or_none()
    if participation is None or participation.team_id is None:
        return None
    return db.get(Team, participation.team_id)
