"""`POST /callback/solved` (api-surface.md §2.9; SDK contract §5.2, §5.3): a minigame reports that a
team solved its challenge, by absolute URL, authenticated by the signed token it was handed at
provision — no session, no cookie, no role. CSRF belongs to the session pipeline (`current_session`
and its `require_csrf`), which this route is not part of: there is nothing here to exempt, and the
neighbouring routes keep the protection they have.

The checks run in the order §2.9 lists, and the first that refuses is the one answered:

1. the token and its binding — `401 callback_token_invalid`, one code and no detail for every
   failing check;
2. the solve mode — `409 solve_mode_mismatch`;
3. the attempt — `401 callback_token_invalid` again;
4. already solved — the acknowledgement, `200 {"state": "solved"}`, and nothing is written. Decided
   **before the run's status**: the last solve of a run finishes the run in its own transaction,
   and the retry of its lost response must still be acknowledged;
5. the run — `paused` is `503 run_paused`, any other status but `running` is `409 run_not_running`
   with `run_status`;
6. the challenge — a row not `active` is `409 challenge_not_active`;
7. the solve, answered `200` with the same body.

Checks 4 to 6 are made again by `solve_challenge`, after it holds the run's and the team's locks,
because what was read before them may have changed: a row solved in the meantime is the
acknowledgement, not an error. Nothing about the token is logged or put in an error.
"""

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session as DbSession

from gameframework.api.errors import ProblemError
from gameframework.config import Settings, get_settings
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun
from gameframework.db.session import get_session
from gameframework.services.callback_token import (
    CallbackTokenInvalid,
    SolveModeMismatch,
    verify_callback_token,
)
from gameframework.services.challenges import RunNotRunningError
from gameframework.services.solve import (
    ChallengeNotActiveError,
    RunPausedError,
    require_callback_solvable,
    solve_challenge,
)

router = APIRouter(tags=["callback"])


class CallbackSolvedRequest(BaseModel):
    """SDK contract §5.3: exactly the `callback.token` the minigame was handed, echoed back."""

    token: str


class SolvedOut(BaseModel):
    state: Literal["solved"]


def _admit(run: EventRun, row: TeamChallenge) -> None:
    """Checks 5 and 6 as answers. Called before the locks by the route and after them by the
    solve, with the run and the row as each found them."""
    try:
        require_callback_solvable(run, row)
    except RunPausedError:
        raise ProblemError(503, "run_paused") from None
    except RunNotRunningError:
        raise ProblemError(
            409, "run_not_running", extensions={"run_status": run.status.value}
        ) from None
    except ChallengeNotActiveError:
        raise ProblemError(409, "challenge_not_active") from None


@router.post("/callback/solved")
def callback_solved(
    body: CallbackSolvedRequest,
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> SolvedOut:
    try:
        verified = verify_callback_token(db, body.token, settings)
    except CallbackTokenInvalid:
        raise ProblemError(401, "callback_token_invalid") from None
    except SolveModeMismatch:
        raise ProblemError(409, "solve_mode_mismatch") from None

    if verified.row.state is TeamChallengeState.solved:
        return SolvedOut(state="solved")
    _admit(verified.run, verified.row)
    solve_challenge(db, verified.run, verified.team, verified.challenge, admit=_admit)
    return SolvedOut(state="solved")
