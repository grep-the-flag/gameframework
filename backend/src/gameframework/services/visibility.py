"""The one serialization layer of the player read surface (api-surface.md §2.7 "The player read
surface serves the team's view", §3.2; data-model.md §3.5, §3.12; ADR-0004).

It decides per caller what is serialized at all. A participant reads the challenges their team
holds a row for, through models that have no attribute for anything a participant never reads;
staff read the authored content and no team state. A hidden field is absent from the body, never
null beside a flag the client is trusted to honour: the participant's entry is one of four models,
each carrying exactly the fields its states serve.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import Challenge
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun
from gameframework.db.models.runtime import MinigameInstance, SolveMode
from gameframework.services import challenges as challenge_service
from gameframework.services import definitions

_logger = logging.getLogger(__name__)

_STAFF_ROLES = (Role.admin, Role.gameadmin)

_S = TeamChallengeState

# §2.7's table: the row's state alone decides — not `started_at`, not the run's status.
_TEXT_SERVED = (_S.provisioning, _S.active, _S.provision_failed, _S.solved)

# The opener of a placeholder (sdk-contract-v1.md §3.2): `{{` always opens one, whether it is well
# formed, names an unknown variable or is never closed.
_OPENER = "{{"


class MinigameInstanceMissingError(Exception):
    """An `active` row whose run holds no instance of its minigame. Provisioning creates the
    instance before the row is `active` (data-model.md §3.15), so this is a broken invariant, and
    the request fails rather than serve a solve mode nobody decided."""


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


class RequiredChallengeOut(BaseModel):
    """One prerequisite as the team reads it: its order and its title, and nothing that names it."""

    model_config = ConfigDict(extra="forbid")

    order: int
    title: dict[str, str]


class _ParticipantFields(BaseModel):
    """The fields every participant entry carries. `extra="forbid"` keeps the members of the
    response union apart: a body with `text`, or with `slug`, fits exactly one of them. Each
    variant declares its state as a literal, so the published schema ties a field to its states."""

    model_config = ConfigDict(extra="forbid")

    id: str
    order: int
    title: dict[str, str]
    points: int
    hint_cost: int
    hint_cap: int | None
    offered: bool
    game_title: dict[str, str]
    requires: list[RequiredChallengeOut]


class ParticipantChallengeOut(_ParticipantFields):
    """A challenge the team has not started: there is no `text` to serve or to null."""

    state: Literal[_S.locked, _S.startable]


class ParticipantChallengeTextOut(_ParticipantFields):
    """The common base of the entries that serve `text`; it is not itself published. The route
    substitutes the text of every instance of it."""

    text: dict[str, str]


class ParticipantServedChallengeOut(ParticipantChallengeTextOut):
    state: Literal[_S.provisioning, _S.provision_failed]


class ParticipantActiveChallengeOut(ParticipantChallengeTextOut):
    state: Literal[_S.active]
    accepts_flag: bool


class ParticipantSolvedChallengeOut(ParticipantChallengeTextOut):
    state: Literal[_S.solved]
    solved_at: datetime


ParticipantItem = (
    ParticipantChallengeOut
    | ParticipantServedChallengeOut
    | ParticipantActiveChallengeOut
    | ParticipantSolvedChallengeOut
)
ChallengeItem = StaffChallengeOut | ParticipantItem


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


class _Withheld:
    """What one request withheld, each challenge once with every cause. A prerequisite read by
    several dependents is one line, not one per edge: the log names the challenge to fix."""

    def __init__(self) -> None:
        self._causes: dict[uuid.UUID, list[str]] = {}

    def add(self, challenge: Challenge, cause: str) -> None:
        causes = self._causes.setdefault(challenge.id, [])
        if cause not in causes:
            causes.append(cause)

    def log(self) -> None:
        for challenge_id, causes in self._causes.items():
            _logger.error(
                "player read surface: challenge %s withheld a text it would have served: %s",
                challenge_id,
                "; ".join(causes),
            )


def _carries_an_opener(language_map: dict[str, str]) -> bool:
    return any(_OPENER in value for value in language_map.values())


def _placeholder(challenge: Challenge, template: str) -> dict[str, str]:
    """`template` for the challenge's order, in the languages of the authored title."""
    return {language: template.format(challenge.order_num) for language in challenge.title}


def _participant_views(db: Session, user: User, run: EventRun) -> list[ChallengeView]:
    """No row, no entry: without a team, or before `start` wrote the rows, there is nothing."""
    joined = db.execute(
        select(TeamChallenge, Challenge)
        .join(Challenge, TeamChallenge.challenge_id == Challenge.id)
        .join(EventParticipation, EventParticipation.team_id == TeamChallenge.team_id)
        .where(EventParticipation.user_id == user.id, EventParticipation.event_run_id == run.id)
        .order_by(Challenge.order_num)
    ).all()
    rows = {row.challenge_id: row for row, _ in joined}
    challenges = {challenge.id: challenge for _, challenge in joined}
    offered = challenge_service.offered_challenge_ids(
        db,
        run.unlock_mode,
        rows,
        {challenge.id: challenge.order_num for challenge in challenges.values()},
    )
    dependencies = challenge_service.challenge_dependencies(db, rows)
    solve_modes = _solve_modes(db, run, [c for r, c in joined if r.state is _S.active])
    withheld = _Withheld()
    views = [
        ChallengeView(
            challenge,
            _participant_item(
                challenge,
                row,
                offered=challenge.id in offered,
                game_title=_game_title(db, challenge, row, withheld),
                requires=[
                    RequiredChallengeOut(
                        order=challenges[dependency_id].order_num,
                        title=_required_title(
                            challenges[dependency_id], rows[dependency_id], withheld
                        ),
                    )
                    for dependency_id in sorted(
                        dependencies.get(challenge.id, ()), key=lambda i: challenges[i].order_num
                    )
                ],
                solve_mode=solve_modes.get(challenge.minigame_id),
            ),
        )
        for row, challenge in joined
    ]
    withheld.log()
    return views


def _solve_modes(db: Session, run: EventRun, active: list[Challenge]) -> dict[str, SolveMode]:
    """The run's own instance's `solve_mode` for each minigame of an `active` row — the mode the
    flag route refuses on (data-model.md §3.15), never the manifest's."""
    if not active:
        return {}
    return {
        minigame_id: mode
        for minigame_id, mode in db.execute(
            select(MinigameInstance.minigame_id, MinigameInstance.solve_mode).where(
                MinigameInstance.event_run_id == run.id,
                MinigameInstance.minigame_id.in_({challenge.minigame_id for challenge in active}),
            )
        )
    }


def _game_title(
    db: Session, challenge: Challenge, row: TeamChallenge, withheld: _Withheld
) -> dict[str, str]:
    """`Game <order>` until the team has solved the challenge, then the pinned manifest's own name
    map. A pin that has left the store, or a name that carries a placeholder (the SDK checks none
    in a minigame's own name, so one could name another game), leaves the placeholder."""
    placeholder = _placeholder(challenge, "Game {}")
    if row.state is not _S.solved:
        return placeholder
    manifest = definitions.pinned_manifest(db, challenge)
    if manifest is None:
        withheld.add(challenge, "its pinned manifest is not in the store")
        return placeholder
    name: dict[str, str] = manifest["name"]
    if _carries_an_opener(name):
        withheld.add(challenge, "its manifest's name carries a placeholder")
        return placeholder
    return name


def _required_title(
    prerequisite: Challenge, row: TeamChallenge, withheld: _Withheld
) -> dict[str, str]:
    """A prerequisite's title as this team reads it: the placeholder until the team has solved it,
    the authored title after — unless the stored title carries a placeholder, which is not copied
    into another challenge's entry (a title stored before the SDK refused one could name a game)."""
    placeholder = _placeholder(prerequisite, "Challenge {}")
    if row.state is not _S.solved:
        return placeholder
    if _carries_an_opener(prerequisite.title):
        withheld.add(prerequisite, "its title carries a placeholder")
        return placeholder
    return prerequisite.title


def _participant_item(
    challenge: Challenge,
    row: TeamChallenge,
    *,
    offered: bool,
    game_title: dict[str, str],
    requires: list[RequiredChallengeOut],
    solve_mode: SolveMode | None,
) -> ParticipantItem:
    fields: dict[str, Any] = dict(
        id=str(challenge.id),
        order=challenge.order_num,
        title=challenge.title
        if row.state is _S.solved
        else _placeholder(challenge, "Challenge {}"),
        points=challenge.points,
        hint_cost=challenge.hint_cost,
        hint_cap=challenge.hint_cap,
        state=row.state,
        offered=offered,
        game_title=game_title,
        requires=requires,
    )
    if row.state not in _TEXT_SERVED:
        return ParticipantChallengeOut.model_validate(fields)
    fields["text"] = challenge.text
    if row.state is _S.active:
        if solve_mode is None:
            _logger.error(
                "player read surface: challenge %s is active in its run with no instance of "
                "its minigame",
                challenge.id,
            )
            raise MinigameInstanceMissingError(str(challenge.id))
        return ParticipantActiveChallengeOut.model_validate(
            {**fields, "accepts_flag": solve_mode is SolveMode.flag}
        )
    if row.state is _S.solved:
        return ParticipantSolvedChallengeOut.model_validate({**fields, "solved_at": row.solved_at})
    return ParticipantServedChallengeOut.model_validate(fields)
