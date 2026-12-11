"""The callback token: minted at provision, verified when a game reports a solve
(M3-Task-Plan.md Task 13; api-surface.md §2.9; SDK contract §4.3, §5.3; data-model.md §3.12).

**The token** is an HS256 JWT under `callback_key`, carrying exactly six claims in this order and
no others — no `iat`, no `nbf`: `event_id` (the run's id), `team_id`, `challenge_id`, `minigame_id`
(the manifest's id, `challenge.minigame_id`), `jti` (the team's current attempt,
`team_challenge.callback_jti`) and `exp`, thirty days after `team_challenge.started_at`. Nothing in
it depends on when it is minted, so every provision of one attempt carries the identical string.
`exp` is a backstop and not a control: what authorizes a report is the state the framework checks
on receipt.

**The verifier** runs checks 1 to 3 of §2.9's ordered list and stops at the first that refuses. It
returns the rows the solve works on, and writes nothing. Checks 4 to 7 — already solved, the run,
the challenge's state, the solve itself — are the route's, with the `401` and `409` renderings of
the two exceptions below.

1. **The token.** A signature under the callback key, the algorithm pinned to HS256 and never
   read out of the token, an unexpired `exp`, all six claims, and a binding that holds in the
   database: the run exists, the team belongs to it, the challenge belongs to its definition, the
   challenge's minigame is the one the token names, and the team's row and the minigame's instance
   exist. Anything else is `CallbackTokenInvalid`.
2. **The solve mode.** The instance declares `flag`: `SolveModeMismatch`, whatever the attempt.
3. **The attempt.** The token's `jti` is not the row's `callback_jti`, a null included:
   `CallbackTokenInvalid`.

`CallbackTokenInvalid` carries no message and is raised `from None`: one code for every failing
check, because which check failed is information for a forger and none for a correct game. No
value of the token is logged, and nothing here logs.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.play import TeamChallenge
from gameframework.db.models.runs import EventRun, Team
from gameframework.db.models.runtime import MinigameInstance, SolveMode
from gameframework.services.secrets import callback_key, ensure_signing_key

_ALGORITHM = "HS256"
TOKEN_LIFETIME = timedelta(days=30)
# The claims, in the order they are written.
_CLAIMS = ("event_id", "team_id", "challenge_id", "minigame_id", "jti", "exp")


class CallbackTokenInvalid(Exception):
    """`401 callback_token_invalid` (api-surface.md §2.9, checks 1 and 3). Raised with no message,
    from none: nothing says which check failed."""


class SolveModeMismatch(Exception):
    """`409 solve_mode_mismatch` (api-surface.md §2.9, check 2): the challenge's minigame declares
    `solve_mode: flag`, and a flag game is handed no callback."""


@dataclass
class VerifiedCallback:
    """What a verified token names, as the rows the solve works on."""

    run: EventRun
    team: Team
    challenge: Challenge
    row: TeamChallenge
    instance: MinigameInstance


def mint_callback_token(
    key: bytes,
    *,
    run_id: uuid.UUID,
    team_id: uuid.UUID,
    challenge_id: uuid.UUID,
    minigame_id: str,
    jti: uuid.UUID,
    started_at: datetime,
) -> str:
    """`key` is `callback_key(...)`. The claims are the ruling's six, and `exp` is
    `int(started_at.timestamp())` plus thirty days."""
    claims: dict[str, Any] = {
        "event_id": str(run_id),
        "team_id": str(team_id),
        "challenge_id": str(challenge_id),
        "minigame_id": minigame_id,
        "jti": str(jti),
        "exp": int(started_at.timestamp()) + int(TOKEN_LIFETIME.total_seconds()),
    }
    return jwt.encode(claims, key, algorithm=_ALGORITHM)  # pyright: ignore[reportUnknownMemberType]


def _uuid(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise CallbackTokenInvalid
    try:
        return uuid.UUID(value)
    except ValueError:
        raise CallbackTokenInvalid from None


def _decode(token: str, settings: Settings) -> dict[str, Any]:
    key = callback_key(ensure_signing_key(settings))
    try:
        claims: dict[str, Any] = jwt.decode(  # pyright: ignore[reportUnknownMemberType]
            token, key, algorithms=[_ALGORITHM], options={"require": list(_CLAIMS)}
        )
    except jwt.InvalidTokenError:
        raise CallbackTokenInvalid from None
    return claims


def verify_callback_token(db: Session, token: str, settings: Settings) -> VerifiedCallback:
    claims = _decode(token, settings)
    run_id, team_id, challenge_id, jti = (
        _uuid(claims[name]) for name in ("event_id", "team_id", "challenge_id", "jti")
    )
    minigame_id = claims["minigame_id"]

    # Check 1, the binding: what the token names must exist, together, now.
    run = db.get(EventRun, run_id)
    team = db.get(Team, team_id)
    challenge = db.get(Challenge, challenge_id)
    if run is None or team is None or challenge is None:
        raise CallbackTokenInvalid
    if (
        team.event_run_id != run.id
        or challenge.event_definition_id != run.event_definition_id
        or challenge.minigame_id != minigame_id
    ):
        raise CallbackTokenInvalid
    row = db.get(TeamChallenge, (team.id, challenge.id))
    instance = db.execute(
        select(MinigameInstance).where(
            MinigameInstance.event_run_id == run.id,
            MinigameInstance.minigame_id == challenge.minigame_id,
        )
    ).scalar_one_or_none()
    if row is None or instance is None:
        raise CallbackTokenInvalid

    # Check 2, before the attempt: a flag challenge answers the mismatch whatever its row holds.
    if instance.solve_mode is SolveMode.flag:
        raise SolveModeMismatch

    # Check 3: the token of an attempt that is no longer the team's current one.
    if row.callback_jti is None or row.callback_jti != jti:
        raise CallbackTokenInvalid

    return VerifiedCallback(run=run, team=team, challenge=challenge, row=row, instance=instance)
