"""`GET /event` and `GET /privacy-notice` (api-surface.md §2.1, §2.6, §2.7;
M2-Task-Plan.md Task 12, M3-Task-Plan.md Task 17).
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session as DbSession

from gameframework.api.deps import current_session
from gameframework.api.errors import ProblemError, not_found
from gameframework.db.models.authoring import EventDefinition
from gameframework.db.models.identity import Role, User
from gameframework.db.models.runs import EventRun, Team
from gameframework.db.session import get_session
from gameframework.services.runs import resolve_current_run, team_in_run
from gameframework.services.sessions import AuthContext
from gameframework.services.substitution import (
    PlayerSession,
    UnresolvedPlaceholderError,
    substitute_map,
)

router = APIRouter(tags=["event"])


def _get_definition(db: DbSession, definition_id: object) -> EventDefinition:
    definition = db.get(EventDefinition, definition_id)
    # ON DELETE RESTRICT (data-model.md §6): a run's own definition can
    # never be gone while the run row is — not a case this route defends
    # against.
    assert definition is not None
    return definition


class EventRunOut(BaseModel):
    id: str
    definition_revision: int
    status: str
    scheduled_start: str | None
    scheduled_end: str | None
    theme_ref: str | None
    language_default: str
    gamemaster_enabled: bool


class EventDefinitionOut(BaseModel):
    name: dict[str, str]
    story: dict[str, str]


class EventResponse(BaseModel):
    run: EventRunOut
    definition: EventDefinitionOut


def event_body(db: DbSession, run: EventRun, user: User, team: Team | None) -> EventResponse:
    """The body of `GET /event` for `user` in `run`, whose team there is `team`. The story is
    always fully visible to every authorized role. A participant reads it with its placeholders
    resolved for their team, staff read the source (§2.7). `GET /dashboard/player` embeds this very
    body (§2.15)."""
    definition = _get_definition(db, run.event_definition_id)
    story = definition.story
    if user.role is Role.player:
        try:
            story = substitute_map(story, team=team, session=PlayerSession(user, run))
        except UnresolvedPlaceholderError as exc:
            raise ProblemError(500, "placeholder_unresolved") from exc
    return EventResponse(
        run=EventRunOut(
            id=str(run.id),
            definition_revision=run.definition_revision,
            status=run.status.value,
            scheduled_start=run.scheduled_start.isoformat() if run.scheduled_start else None,
            scheduled_end=run.scheduled_end.isoformat() if run.scheduled_end else None,
            theme_ref=run.theme_ref,
            language_default=run.language_default,
            gamemaster_enabled=run.gamemaster_enabled,
        ),
        definition=EventDefinitionOut(name=definition.name, story=story),
    )


@router.get("/event")
def get_event(
    auth: AuthContext = Depends(current_session(Role.admin, Role.gameadmin, Role.player)),
    db: DbSession = Depends(get_session),
) -> EventResponse:
    """api-surface.md §2.6: definition content plus run state; "404 when
    no run exists". The story is always fully visible to every authorized
    role. A participant reads it with its placeholders resolved for their
    team, staff read the source (§2.7).
    """
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    team = team_in_run(db, run, auth.user.id) if auth.user.role is Role.player else None
    return event_body(db, run, auth.user, team)


class PrivacyNoticeResponse(BaseModel):
    privacy_notice_md: str


@router.get("/privacy-notice")
def get_privacy_notice(db: DbSession = Depends(get_session)) -> PrivacyNoticeResponse:
    """api-surface.md §2.1: public, shown at first login — so there is no
    session to resolve a participant's own runs from. Uses the staff
    branch of the §2.6 resolution with `user=None`: the run in
    `running`/`paused` when one exists, otherwise the most recently
    created run that is not `destroyed`, and that run's definition
    supplies the text. No run, or no notice on its definition: `404`. The
    response carries the notice text alone — no slug, no id, no
    definition name — the notice is written to be read before logging in
    and is public by intent; nothing beside it is.
    """
    run = resolve_current_run(db, None)
    if run is None:
        not_found("object_not_found")
    definition = _get_definition(db, run.event_definition_id)
    if not definition.privacy_notice_md:
        not_found("object_not_found")
    return PrivacyNoticeResponse(privacy_notice_md=definition.privacy_notice_md)
