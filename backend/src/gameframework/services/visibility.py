"""The one serialization layer of the player read surface (api-surface.md §2.7 "The player read
surface serves the team's view", §3.2; data-model.md §3.5, §3.12; ADR-0004).

It decides per caller what is serialized at all. A participant reads the challenges their team
holds a row for, through models that have no attribute for anything a participant never reads;
staff read the authored content and no team state. A hidden field is absent from the body, never
null beside a flag the client is trusted to honour.
"""

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import Challenge
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun
from gameframework.services import challenges as challenge_service

_STAFF_ROLES = (Role.admin, Role.gameadmin)

# §2.7's table: the row's state alone decides — not `started_at`, not the run's status.
_TEXT_SERVED = (
    TeamChallengeState.provisioning,
    TeamChallengeState.active,
    TeamChallengeState.provision_failed,
    TeamChallengeState.solved,
)


class StaffChallengeOut(BaseModel):
    """What staff have read since M2: the authored content, placeholders unresolved."""

    model_config = ConfigDict(extra="forbid")

    id: str
    slug: str
    order: int
    title: dict[str, str]
    text: dict[str, str]
    points: int
    hint_cost: int
    hint_cap: int | None


class _ParticipantFields(BaseModel):
    """The fields every participant entry carries. `extra="forbid"` keeps the members of the
    response unions apart: a body with `text`, or with `slug`, fits exactly one of them."""

    model_config = ConfigDict(extra="forbid")

    id: str
    order: int
    title: dict[str, str]
    points: int
    hint_cost: int
    hint_cap: int | None
    state: TeamChallengeState
    offered: bool


class ParticipantChallengeOut(_ParticipantFields):
    """A challenge the team has not started: there is no `text` to serve or to null."""


class ParticipantChallengeTextOut(_ParticipantFields):
    text: dict[str, str]


ChallengeItem = StaffChallengeOut | ParticipantChallengeOut | ParticipantChallengeTextOut


@dataclass(frozen=True)
class ChallengeView:
    """What is serialized for one challenge, beside the challenge it came from — the owner of the
    text, which substitution resolves `{{minigame.port}}` against."""

    challenge: Challenge
    item: ChallengeItem


def challenge_views(db: Session, user: User, run: EventRun) -> list[ChallengeView]:
    """Every challenge `user` may read in `run`, by `order`. The run is the caller's to resolve,
    once; a participant's team is the one of their participation **in that run**."""
    if user.role in _STAFF_ROLES:
        return _staff_views(db, run)
    return _participant_views(db, user, run)


def _staff_views(db: Session, run: EventRun) -> list[ChallengeView]:
    challenges = db.execute(
        select(Challenge)
        .where(Challenge.event_definition_id == run.event_definition_id)
        .order_by(Challenge.order_num)
    ).scalars()
    return [
        ChallengeView(
            challenge,
            StaffChallengeOut(
                id=str(challenge.id),
                slug=challenge.slug,
                order=challenge.order_num,
                title=challenge.title,
                text=challenge.text,
                points=challenge.points,
                hint_cost=challenge.hint_cost,
                hint_cap=challenge.hint_cap,
            ),
        )
        for challenge in challenges
    ]


def _participant_views(db: Session, user: User, run: EventRun) -> list[ChallengeView]:
    """No row, no entry: without a team, or before `start` wrote the rows, there is nothing."""
    joined = db.execute(
        select(TeamChallenge, Challenge)
        .join(Challenge, TeamChallenge.challenge_id == Challenge.id)
        .join(EventParticipation, EventParticipation.team_id == TeamChallenge.team_id)
        .where(EventParticipation.user_id == user.id, EventParticipation.event_run_id == run.id)
        .order_by(Challenge.order_num)
    ).all()
    offered = challenge_service.offered_challenge_ids(
        db,
        run.unlock_mode,
        {row.challenge_id: row for row, _ in joined},
        {challenge.id: challenge.order_num for _, challenge in joined},
    )
    return [
        ChallengeView(challenge, _participant_item(challenge, row, challenge.id in offered))
        for row, challenge in joined
    ]


def _participant_item(
    challenge: Challenge, row: TeamChallenge, offered: bool
) -> ParticipantChallengeOut | ParticipantChallengeTextOut:
    title = (
        challenge.title
        if row.state is TeamChallengeState.solved
        else {language: f"Challenge {challenge.order_num}" for language in challenge.title}
    )
    fields = dict(
        id=str(challenge.id),
        order=challenge.order_num,
        title=title,
        points=challenge.points,
        hint_cost=challenge.hint_cost,
        hint_cap=challenge.hint_cap,
        state=row.state,
        offered=offered,
    )
    if row.state in _TEXT_SERVED:
        return ParticipantChallengeTextOut.model_validate({**fields, "text": challenge.text})
    return ParticipantChallengeOut.model_validate(fields)
