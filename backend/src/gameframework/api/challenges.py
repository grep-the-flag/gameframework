"""`GET /challenges`, `GET /challenges/{id}`, `POST /challenges/{id}/start`
(api-surface.md §2.7, §2.17, §3.2; M2-Task-Plan.md Task 15) and `POST /challenges/{id}/flag`
(api-surface.md §2.7; M3-Task-Plan.md Task 14).
"""

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, RootModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from gameframework.api.callback import SolvedOut, admit
from gameframework.api.deps import current_session
from gameframework.api.errors import (
    ProblemError,
    forbidden,
    idempotency_key,
    not_found,
    too_many_requests,
)
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.identity import Role, User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, Team
from gameframework.db.models.runtime import MinigameInstance, SolveMode
from gameframework.db.session import get_session
from gameframework.services.challenges import (
    ChallengeNotOfferedError,
    NoParticipationError,
    RunNotRunningError,
    TeamOccupiedError,
    start_challenge,
)
from gameframework.services.flag import (
    FlagRateLimitedError,
    count_submission,
    expected_flag,
    flag_matches,
)
from gameframework.services.runs import resolve_current_run, team_in_run
from gameframework.services.sessions import AuthContext
from gameframework.services.solve import solve_challenge
from gameframework.services.substitution import (
    PlayerSession,
    UnresolvedPlaceholderError,
    substitute_map,
)
from gameframework.services.visibility import (
    ChallengeItem,
    ChallengeView,
    ParticipantChallengeTextOut,
    challenge_views,
)

router = APIRouter(tags=["challenges"])

_ALL_ROLES = (Role.admin, Role.gameadmin, Role.player)


class ChallengeListResponse(BaseModel):
    items: list[ChallengeItem]


class ChallengeDetailResponse(RootModel[ChallengeItem]):
    """The one entry itself, under a name: the published contract takes no bare union."""


class StartChallengeResponse(BaseModel):
    challenge_id: str
    team_id: str
    state: str


class FlagRequest(BaseModel):
    """The flag as typed: at most 256 characters, the longest anything legitimate is."""

    flag: str = Field(max_length=256)


def _get_challenge_for_run(
    db: DbSession, challenge_id: uuid.UUID, definition_id: uuid.UUID
) -> Challenge:
    challenge = db.get(Challenge, challenge_id)
    if challenge is None or challenge.event_definition_id != definition_id:
        not_found("object_not_found")
    return challenge


def _rendered(view: ChallengeView, team: Team | None, session: PlayerSession) -> ChallengeItem:
    """The view's entry, the text a participant was found entitled to rendered for their team
    (api-surface.md §2.7). Staff read the source, and a withheld text is never looked at."""
    if not isinstance(view.item, ParticipantChallengeTextOut):
        return view.item
    try:
        text = substitute_map(view.item.text, team=team, session=session, challenge=view.challenge)
    except UnresolvedPlaceholderError as exc:
        raise ProblemError(500, "placeholder_unresolved") from exc
    return view.item.model_copy(update={"text": text})


def challenge_items(
    db: DbSession, user: User, run: EventRun, team: Team | None
) -> list[ChallengeItem]:
    """The items of `GET /challenges` for `user` in `run`, whose team there is `team`: what the
    visibility layer decided to serve, the texts rendered for the team. `GET /dashboard/player`
    embeds these very items (§2.15)."""
    session = PlayerSession(user, run)
    return [_rendered(view, team, session) for view in challenge_views(db, user, run)]


@router.get("/challenges")
def list_challenges(
    auth: AuthContext = Depends(current_session(*_ALL_ROLES)),
    db: DbSession = Depends(get_session),
) -> ChallengeListResponse:
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    team = team_in_run(db, run, auth.user.id)
    return ChallengeListResponse(items=challenge_items(db, auth.user, run, team))


@router.get("/challenges/{challenge_id}")
def get_challenge(
    challenge_id: uuid.UUID,
    auth: AuthContext = Depends(current_session(*_ALL_ROLES)),
    db: DbSession = Depends(get_session),
) -> ChallengeDetailResponse:
    """The list's entry for one challenge, from the same snapshot; a challenge the caller has no
    entry for is `404`, whatever the reason (api-surface.md §2.7)."""
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    for view in challenge_views(db, auth.user, run):
        if view.challenge.id == challenge_id:
            team = team_in_run(db, run, auth.user.id)
            return ChallengeDetailResponse(_rendered(view, team, PlayerSession(auth.user, run)))
    not_found("object_not_found")


@router.post("/challenges/{challenge_id}/start")
def start_challenge_route(
    challenge_id: uuid.UUID,
    auth: AuthContext = Depends(current_session(Role.player)),
    db: DbSession = Depends(get_session),
    idempotency_key_header: str | None = Depends(idempotency_key),
) -> StartChallengeResponse:
    """api-surface.md §2.7, §2.17: captain or player, own team from the
    session (never a path id), run `running`. `own team` is resolved
    inside `services.challenges.start_challenge` from the caller's live
    participation in their own current run — `resolve_current_run`
    derives the run here, exactly as `GET /event` does; nothing here
    re-derives it.

    `idempotency_key_header` is validated (format/length, api-surface.md
    §1) and otherwise unused: replay safety comes from the `provision`
    job's own business key (`services/challenges.py`), never from the
    header's value — the route is idempotent whether or not a client
    sends one at all.
    """
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    challenge = _get_challenge_for_run(db, challenge_id, run.event_definition_id)

    try:
        row = start_challenge(db, run, auth.user, challenge)
    except NoParticipationError:
        # Backstop for the role gate above (`Role.player` only): a caller
        # reaching this point with no participation at all is not a role
        # this route may serve, whatever `current_session` let through
        # (M2-Task-Plan.md Task 18).
        forbidden("role_denied")
    except RunNotRunningError as exc:
        raise ProblemError(
            409, "run_not_running", extensions={"run_status": run.status.value}
        ) from exc
    except TeamOccupiedError as exc:
        raise ProblemError(
            409,
            "team_occupied",
            extensions={
                "challenge_id": str(exc.challenge_id),
                "challenge_state": exc.state.value,
            },
        ) from exc
    except ChallengeNotOfferedError as exc:
        raise ProblemError(409, "challenge_not_offered") from exc

    return StartChallengeResponse(
        challenge_id=str(row.challenge_id),
        team_id=str(row.team_id),
        state=row.state.value,
    )


def _own_team(db: DbSession, run: EventRun, user_id: uuid.UUID) -> Team:
    """The session user's team in the run, or `404` — the caller may call the route, and this is
    not theirs to know about (api-surface.md §1)."""
    team = team_in_run(db, run, user_id)
    if team is None:
        not_found("object_not_found")
    return team


@router.post("/challenges/{challenge_id}/flag")
def submit_flag(
    challenge_id: uuid.UUID,
    body: FlagRequest,
    auth: AuthContext = Depends(current_session(Role.player)),
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> SolvedOut:
    """api-surface.md §2.7: the seven ordered checks, the first that refuses is the one answered.

    1. the solve mode, 2. already solved, 3. the run, 4. the challenge's state — all read, nothing
    written; 5. the count, committed in a transaction of its own; 6. the compare; 7. the solve,
    which is `solve_challenge` with the session user as the solver and the same `admit` the callback
    route uses, asked again after the locks. The submitted value is compared and dropped: it is not
    logged, not stored and not echoed.
    """
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    challenge = _get_challenge_for_run(db, challenge_id, run.event_definition_id)
    team = _own_team(db, run, auth.user.id)
    row = db.get(TeamChallenge, (team.id, challenge.id))
    instance = db.execute(
        select(MinigameInstance).where(
            MinigameInstance.event_run_id == run.id,
            MinigameInstance.minigame_id == challenge.minigame_id,
        )
    ).scalar_one_or_none()
    if row is None or instance is None:
        not_found("object_not_found")

    if instance.solve_mode is SolveMode.callback:
        raise ProblemError(409, "solve_mode_mismatch")
    if row.state is TeamChallengeState.solved:
        return SolvedOut(state="solved")
    admit(run, row)
    try:
        count_submission(db, team, challenge)
    except FlagRateLimitedError as exc:
        too_many_requests(exc.retry_after)
    if not flag_matches(body.flag, expected_flag(db, team, challenge, settings)):
        raise ProblemError(422, "flag_incorrect")
    solve_challenge(db, run, team, challenge, solver=auth.user, admit=admit)
    return SolvedOut(state="solved")
