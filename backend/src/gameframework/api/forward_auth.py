"""`GET /internal/forward-auth` (api-surface.md §2.3, ADR-0008 rules 1, 4 and 8): Traefik's
forwardAuth asks it, before every request a game's router or the catch-all carries, whether this
session may reach this host — and nothing else asks it.

Outside `/api/v1` and under `/internal/`, the prefix no published router routes and the owned
plugin refuses (rule 6), because the answer is an oracle for the hostnames the event withholds.
Behind that prefix, the proxy secret: Traefik's forwardAuth sends no static header, so a headers
middleware sets `X-Gameframework-Proxy-Secret` before it and a second one removes it after
(services/proxy_config.py). Without it, every method is answered exactly as a path no route serves,
like the config poll (api/proxy.py).

Allowed — `200` with `X-Team-Id`/`X-User-Id`, which forwardAuth's `authResponseHeaders` put on the
request in place of any the client sent — only when all of these hold, in this order:

- exactly one session cookie, its signature and `exp` valid, its `sid` row live, not restricted
  (ADR-0007; data-model.md §3.2) — the checks `current_session` makes, without its renewal;
- the caller's current run (api-surface.md §2.6) is `running`: a pause denies every team, and so
  does the run's end (§2.6, Pause and Event end);
- the caller's team in it has a challenge `active` (data-model.md §3.12);
- `X-Forwarded-Host` is the hostname of that challenge's minigame instance in this run (rule 4,
  data-model.md §3.15). It is the header Traefik sets from the request's own Host, with
  `trustForwardHeader: false` overwriting whatever the client sent; no other header a client can
  make Traefik copy through is read. Traefik sets exactly one value, copied as the client spelled
  it, and routes on its canonical form; `canonical_host` compares that form, so forward-auth
  authorizes exactly the host Traefik routed.
- the request is not one another page made the browser send that could change something
  (`_sent_by_another_page`; M3 Task 20, item (l)).

Every other outcome is one answer (Daniel's ruling, Task 8 Step 2): `403`, Problem Details code
`forward_auth_denied`, one constant detail sentence, no `Set-Cookie`, no `WWW-Authenticate`. Rule 8
needs it — the catch-all answers an unknown host with exactly this — and so does the reason: it
goes to the backend log, never into the response. Two session cookies get it as well, without the
expiring cookie the API answers them with (ADR-0007): forward-auth answers 200 or 403 (§2.3).

The reason is logged at WARNING because the API process configures no logging of its own, and
WARNING is the level Python's last-resort handler writes. The denial counter api-surface.md §3.1
places on `GET /dashboard/admin` is M5's and does not exist yet.

Kept out of the published OpenAPI schema with `include_in_schema=False`, like the config poll: it
is Traefik's alone. Its body is still declared as a model (Global Constraints).
"""

import logging
import uuid

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession
from starlette.routing import Route

from gameframework.api.deps import named_cookie_values
from gameframework.api.errors import ProblemError
from gameframework.api.proxy import Unserved, require_proxy_secret
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.identity import User
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, RunStatus
from gameframework.db.models.runtime import MinigameInstance
from gameframework.db.session import get_session
from gameframework.services.runs import resolve_current_run
from gameframework.services.sessions import (
    SESSION_COOKIE_NAME,
    InvalidSessionToken,
    decode_token,
    revoke_presented_sessions,
)

logger = logging.getLogger(__name__)
router = APIRouter()

FORWARD_AUTH_PATH = "/internal/forward-auth"
DENIAL_CODE = "forward_auth_denied"
DENIAL_DETAIL = "This request is not authorized."
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# The page itself, and no page at all: the address bar, a bookmark.
_FROM_ITSELF = frozenset({"same-origin", "none"})


def _sent_by_another_page(request: Request, host: str) -> bool:
    """M3 Task 20, item (l): whether another page made the browser send this to `host`, in a way
    that can change something. The games of one event are one site, so `SameSite` does not stop a
    page of one, left open after its team moved on, from acting in the next. What can change
    something is every method but the three that may not, and a WebSocket handshake, which is a
    `GET`. No page can set the headers read here.

    A handshake is told by the protocol's own `Sec-WebSocket-Version`, which Traefik passes on
    where it takes `Upgrade` off, and judged by `Origin`: Chromium sends no fetch metadata with it
    (measured), and every browser sends the origin. Any other request says where it comes from in
    `Sec-Fetch-Site`. Without the header that would say it — an older browser, a script — nobody
    forges for a page. The method is the one Traefik writes, over whatever the client sent; without
    it the method is taken for one that changes."""
    origin = request.headers.get("origin")
    if "sec-websocket-version" in request.headers and origin is not None:
        # The origin of a page at this host, as a browser writes it: the edge serves a game over
        # TLS alone, and the default port is left out.
        if origin != f"https://{host.strip().lower().removesuffix(':443')}":
            return True
    site = request.headers.get("sec-fetch-site")
    if site is None or site in _FROM_ITSELF:
        return False
    return (
        request.headers.get("x-forwarded-method") not in _SAFE_METHODS
        or request.headers.get("sec-fetch-mode") == "websocket"
    )


def canonical_host(value: str) -> str:
    """The host Traefik routes on, from the Host it copies into X-Forwarded-Host: surrounding
    whitespace and a port stripped, lowercased (request_decorator.go:39 and 50-64,
    domains.go:56-57), and one trailing dot dropped, which its Host matcher accepts (muxer.go:47,
    matcher.go:119-124).
    A value with more than one colon is left as it is, as Traefik leaves one it cannot split: no
    instance hostname contains a colon."""
    host = value.strip()
    name, colon, _port = host.rpartition(":")
    if colon and ":" not in name:
        host = name
    host = host.lower()
    return host.removesuffix(".")


class ForwardAuthGranted(BaseModel):
    """The `200`'s body, empty: Traefik reads the two identity headers and nothing else."""


def _authorize(request: Request, db: DbSession, settings: Settings) -> tuple[uuid.UUID, User] | str:
    """The caller's team and user when the request may reach its host; otherwise the reason it may
    not, for the log."""
    values = named_cookie_values(request, SESSION_COOKIE_NAME)
    if not values:
        return "session_missing"
    if len(values) > 1:
        # Revoked as the API revokes them (ADR-0007), but the denial stays the one 403 without
        # Set-Cookie: the expiry is the API's, on the player's next call.
        revoke_presented_sessions(db, values, settings)
        return "session_ambiguous"
    try:
        claims = decode_token(values[0], settings)
    except InvalidSessionToken:
        return "session_invalid"
    session_row = db.get(SessionModel, uuid.UUID(str(claims["sid"])))
    user = db.get(User, session_row.user_id) if session_row is not None else None
    if session_row is None or user is None:
        return "session_invalid"
    if session_row.restricted:
        return "session_restricted"

    run = resolve_current_run(db, user)
    if run is None or run.status is not RunStatus.running:
        return "run_not_running"
    # Staff hold no participation; a participant may hold one without a team yet.
    team_id = db.execute(
        select(EventParticipation.team_id).where(
            EventParticipation.user_id == user.id, EventParticipation.event_run_id == run.id
        )
    ).scalar_one_or_none()
    if team_id is None:
        return "no_team"
    # At most one: data-model.md §6's partial unique index over provisioning/active per team.
    minigame_id = db.execute(
        select(Challenge.minigame_id)
        .join(TeamChallenge, TeamChallenge.challenge_id == Challenge.id)
        .where(TeamChallenge.team_id == team_id, TeamChallenge.state == TeamChallengeState.active)
    ).scalar_one_or_none()
    if minigame_id is None:
        return "no_active_challenge"
    # Traefik sets one value; a second is nothing Traefik sent, whichever of the two would allow.
    forwarded = request.headers.getlist("x-forwarded-host")
    if len(forwarded) != 1:
        return "host_not_authorized"
    instance = db.execute(
        select(MinigameInstance.id).where(
            MinigameInstance.event_run_id == run.id,
            MinigameInstance.hostname == canonical_host(forwarded[0]),
            MinigameInstance.minigame_id == minigame_id,
        )
    ).first()
    if instance is None:
        return "host_not_authorized"
    # Last, so that only a request otherwise admitted is judged by where it comes from, and every
    # check above keeps its own effect and its own logged reason.
    if _sent_by_another_page(request, forwarded[0]):
        return "cross_site_request"
    return team_id, user


@router.get(FORWARD_AUTH_PATH, include_in_schema=False)
def forward_auth(
    request: Request,
    response: Response,
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> ForwardAuthGranted:
    require_proxy_secret(request, settings, "forward-auth call refused")
    decision = _authorize(request, db, settings)
    if isinstance(decision, str):
        logger.warning("forward-auth denied: %s", decision)
        raise ProblemError(403, DENIAL_CODE, detail=DENIAL_DETAIL)
    team_id, user = decision
    response.headers["X-Team-Id"] = str(team_id)
    response.headers["X-User-Id"] = str(user.id)
    return ForwardAuthGranted()


router.routes.append(Route(FORWARD_AUTH_PATH, endpoint=Unserved(), include_in_schema=False))
