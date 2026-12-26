"""`GET /dashboard/player` (api-surface.md §2.15, §2.7, §2.17; M4-Task-Plan.md Task 8): the one read
of what the player page shows.

The body is built from the very functions that build `GET /event` and the items of `GET
/challenges`, so the visibility layer and the substitution are the ones those routes use, not a
second copy of them.
"""

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.orm import Session as DbSession
from sqlalchemy.orm import aliased

from gameframework.api.challenges import challenge_items
from gameframework.api.deps import current_session
from gameframework.api.errors import not_found
from gameframework.api.event import EventResponse, event_body
from gameframework.db.models.identity import Role, User
from gameframework.db.models.runs import EventParticipation, EventRun, Team
from gameframework.db.session import get_session
from gameframework.services.runs import resolve_current_run
from gameframework.services.sessions import AuthContext
from gameframework.services.visibility import ParticipantItem, StaffChallengeOut

router = APIRouter(tags=["dashboard"])

_OCCUPYING = ("provisioning", "active", "provision_failed")


class RosterEntryOut(BaseModel):
    """A member of the caller's team, exactly as every member of it reads them (Q2)."""

    user_id: str
    username: str | None
    display_name: str | None
    is_captain: bool
    activated: bool


class DashboardTeamOut(BaseModel):
    id: str
    name: str
    roster: list[RosterEntryOut]


class PlayerDashboardResponse(BaseModel):
    """`user_id` is the caller's own id: the texts differ per reader (`{{player.handle}}`), so a
    page publishes an answer only for the user it shows (api-surface.md §2.15)."""

    user_id: str
    event: EventResponse
    challenges: list[ParticipantItem]
    team: DashboardTeamOut | None
    active_challenge_id: str | None


def _team_and_roster(
    db: DbSession, run: EventRun, user_id: uuid.UUID
) -> tuple[Team, list[RosterEntryOut]] | None:
    """The caller's team in `run` and every member of it, from one statement keyed on the caller's
    own participation there (data-model.md §3.10). A membership change committed between two reads
    would otherwise show the members of a team the caller has just left; with one statement the
    team, its name and its members are one snapshot. No participation, or one without a team: no
    rows.

    An erased member stays, as the participation stays, and their names are never read: the row
    holds the tombstone as a username, and staff can still write a display name onto it
    (data-model.md §3.1)."""
    caller = aliased(EventParticipation)
    member = aliased(EventParticipation)
    rows = db.execute(
        select(
            Team,
            User.id,
            User.username,
            User.display_name,
            User.deleted_at,
            User.must_change_password,
        )
        .select_from(caller)
        .join(Team, Team.id == caller.team_id)
        .join(member, and_(member.team_id == Team.id, member.event_run_id == caller.event_run_id))
        .join(User, User.id == member.user_id)
        .where(caller.user_id == user_id, caller.event_run_id == run.id)
        .order_by(member.created_at, member.id)
        .execution_options(populate_existing=True)
    ).all()
    if not rows:
        return None
    team = rows[0].Team
    return team, [
        RosterEntryOut(
            user_id=str(row.id),
            username=None if row.deleted_at else row.username,
            display_name=None if row.deleted_at else row.display_name,
            is_captain=row.id == team.captain_user_id,
            activated=not row.must_change_password,
        )
        for row in rows
    ]


@router.get("/dashboard/player")
def get_player_dashboard(
    auth: AuthContext = Depends(current_session(Role.player)),
    db: DbSession = Depends(get_session),
) -> PlayerDashboardResponse:
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    found = _team_and_roster(db, run, auth.user.id)
    team = None if found is None else found[0]
    items = [
        item
        for item in challenge_items(db, auth.user, run, team)
        if not isinstance(item, StaffChallengeOut)
    ]
    occupying = [item for item in items if item.state.value in _OCCUPYING]
    return PlayerDashboardResponse(
        user_id=str(auth.user.id),
        event=event_body(db, run, auth.user, team),
        challenges=items,
        team=(
            None
            if found is None
            else DashboardTeamOut(id=str(found[0].id), name=found[0].name, roster=found[1])
        ),
        active_challenge_id=occupying[0].id if occupying else None,
    )
