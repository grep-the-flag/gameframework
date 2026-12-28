"""`current_session`: the eight-position pipeline M2-Task-Plan.md Task 3
calls load-bearing rather than stylistic — every step assumes the one
before it, so the order is fixed here even though one position is still
a no-op today. An empty position disappears at the next refactor; a
named one can only be filled.

Filled through this step: (1) the one-cookie check, (2) JWT
signature/`exp` and the `__Host-` binding, (3) the live `sid` row, (4) the restricted-session
allowlist, (5) the route's role requirement, (6) `require_csrf`, (8)
sliding renewal. Still a no-op: (7) object-scope resolution (Task 18 and
the routes that need it).
"""

import hmac
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NoReturn

from fastapi import Depends, Request, Response
from sqlalchemy.orm import Session as DbSession

from gameframework.api.errors import ProblemError, forbidden, not_found
from gameframework.api.middleware import SESSION_RENEWAL_STATE_KEY, SessionRenewal
from gameframework.config import Settings, get_settings
from gameframework.db.models.identity import Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.runs import EventRun, Team
from gameframework.db.session import get_session
from gameframework.services.orchestrator import Orchestrator, orchestrator_from_settings
from gameframework.services.runs import lock_account, resolve_current_team
from gameframework.services.sessions import (
    BINDING_COOKIE_NAME,
    CSRF_TOKEN_TTL,
    PRESESSION_COOKIE_NAME,
    RENEWAL_THRESHOLD,
    SESSION_COOKIE_NAME,
    SESSION_TTL,
    AuthContext,
    InvalidCsrfToken,
    InvalidSessionToken,
    cookie_domain,
    decode_token,
    renew_token,
    revoke_presented_sessions,
    session_binding,
    verify_csrf_token,
)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def named_cookie_values(request: Request, name: str) -> list[str]:
    """The value of every cookie named `name` in the request's `Cookie` fields, in order: the one
    parser of the session's cookies. Every field is read, as the proxy plugin and Starlette read
    them; a chunk without `=` is a cookie with the empty name; a value is taken as sent. Public
    because `/internal/forward-auth` refuses two session cookies too, and revokes them alike."""
    values: list[str] = []
    for header in request.headers.getlist("cookie"):
        for part in header.split(";"):
            key, separator, value = part.strip().partition("=")
            if separator and key == name:
                values.append(value)
    return values


def _carries_binding(request: Request, sid: str, settings: Settings) -> bool:
    """Whether the request holds the `__Host-` cookie bound to this session (ADR-0007 "Session
    model"). A game's page cannot set it, so a session cookie planted for the event domain comes
    without it. Another value of the name beside the matching one takes nothing from it."""
    expected = session_binding(sid, settings).encode()
    return any(
        hmac.compare_digest(value.encode(), expected)
        for value in named_cookie_values(request, BINDING_COOKIE_NAME)
    )


def get_orchestrator(settings: Settings = Depends(get_settings)) -> Orchestrator:
    """The orchestrator agent's client. A route that commands the agent takes it from here, so a
    test replaces it with `FakeAgent` through `app.dependency_overrides`, as it replaces the
    session."""
    return orchestrator_from_settings(settings)


EXPIRED_PATH_SEGMENTS = 16


def _expiry_for_every_cookie_carried(request: Request) -> list[tuple[str, str]]:
    """A `Set-Cookie` expiring the session's name for every cookie this request can have carried
    (Daniel's ruling, M3 Task 8 Step 3): every `Domain` that is the request's host or a parent of
    it down to two labels, times `Path` `/` and every prefix of the request's path at a segment
    boundary, with and without the trailing slash — each with the attributes the `__Secure-`
    prefix needs. Nothing in the `Cookie` header says which `Domain` or `Path` a value came from,
    so the server addresses all of them, and each a second time with `Partitioned`: a browser keeps
    a partitioned cookie apart from an unpartitioned one of the same name, `Domain` and `Path`, and
    a page can plant either (ADR-0007). Only the first `EXPIRED_PATH_SEGMENTS` segments are
    enumerated: the response's size is not the request's to choose."""
    labels = (request.url.hostname or "").lower().rstrip(".").split(".")
    domains = [".".join(labels[start:]) for start in range(max(1, len(labels) - 1))]
    paths = ["/"]
    prefix = ""
    segments = [segment for segment in request.url.path.split("/") if segment]
    for segment in segments[:EXPIRED_PATH_SEGMENTS]:
        prefix += f"/{segment}"
        paths += [prefix, f"{prefix}/"]
    scratch = Response()
    for domain in domains:
        for path in paths:
            scratch.delete_cookie(
                SESSION_COOKIE_NAME,
                path=path,
                domain=f".{domain}",
                httponly=True,
                secure=True,
                samesite="lax",
            )
    # Written into the header's text: Starlette refuses `partitioned=True` before Python 3.14.
    return [
        ("set-cookie", each)
        for value in scratch.headers.getlist("set-cookie")
        for each in (value, f"{value}; Partitioned")
    ]


def refuse_ambiguous_session(
    request: Request, db: DbSession, settings: Settings, values: list[str]
) -> NoReturn:
    """More than one session cookie means no session (ADR-0007): every presented session that
    verifies is revoked, and the `401` expires every cookie of the name the request can have
    carried — so no value survives as the browser's only session — and the binding with them."""
    revoke_presented_sessions(db, values, settings)
    binding = Response()
    _expire_binding_cookie(binding)
    headers = _expiry_for_every_cookie_carried(request) + [
        ("set-cookie", value) for value in binding.headers.getlist("set-cookie")
    ]
    raise ProblemError(401, "session_cookie_ambiguous", headers=headers)


def set_session_cookie(response: Response, token: str, sid: uuid.UUID, settings: Settings) -> None:
    """The one place a session `Set-Cookie` is ever built — `api/auth.py`
    imports this rather than keeping its own copy, so there is exactly
    one call site to route through `cookie_domain()` correctly, not two
    that have to be kept in step. Beside it the binding of the session's
    `sid`, with the same lifetime and attributes and no `Domain`: the
    `__Host-` prefix makes it the framework host's alone.
    """
    lifetime = int(SESSION_TTL.total_seconds())
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        path="/",
        domain=cookie_domain(settings),
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=lifetime,
    )
    response.set_cookie(
        BINDING_COOKIE_NAME,
        session_binding(sid, settings),
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=lifetime,
    )


def build_session_renewal(token: str, sid: uuid.UUID, settings: Settings) -> SessionRenewal:
    """A sliding renewal's cookies, built by `set_session_cookie` before the renewal commits: where
    building them fails, the renewal is rolled back with the request, not left committed for a
    browser that never hears of it."""
    built = Response()
    set_session_cookie(built, token, sid, settings)
    return SessionRenewal(
        token=token, sid=sid, set_cookie=tuple(built.headers.getlist("set-cookie"))
    )


def record_session_renewal(request: Request, renewal: SessionRenewal) -> None:
    """Records a committed sliding renewal on the request. `SessionRenewalMiddleware` applies it
    to whichever response leaves, and `errors.internal_error_handler` to the `500` of an unhandled
    exception: a response the dependency injects reaches neither a response the route builds
    itself nor any error handler's."""
    setattr(request.state, SESSION_RENEWAL_STATE_KEY, renewal)


def drop_session_renewal(request: Request) -> None:
    """Drops the renewal `current_session` recorded for the caller's own session.

    Every route that ends or replaces the caller's own session calls this, right after the commit
    that does it and before anything else that can fail: `POST /auth/logout`, `POST
    /auth/password`, and an admin's `POST /users/{id}/deactivate` or `DELETE /users/{id}` of their
    own account. Its own cookies stand — the expired pair, the new session's pair, or none — and a
    `500` after that commit carries no renewal either: the session is gone or replaced, and the
    person signs in again. Called before the commit, a commit that fails would leave the renewed
    session alive with its renewal dropped.

    A route of that kind that forgets the call answers with a renewal of a session that no longer
    exists, which the server refuses on the next request. A route acting on another account never
    calls it: the caller's own renewal stands.
    """
    setattr(request.state, SESSION_RENEWAL_STATE_KEY, None)


def _expire_binding_cookie(response: Response) -> None:
    """The binding is host-only and at `/`, so this one `Set-Cookie` addresses every instance of
    it."""
    response.delete_cookie(
        BINDING_COOKIE_NAME, path="/", httponly=True, secure=True, samesite="lax"
    )


def expire_session_cookie(response: Response, settings: Settings) -> None:
    """ADR-0007: the server expires only the pair it set itself — one
    `Set-Cookie` with this cookie's own name/domain/path clears every
    instance of it a compliant browser holds at that path; it cannot
    address a duplicate planted on another `Path`. The one place this is
    built, for the same reason as `set_session_cookie` above: a clearing
    cookie whose `Domain` does not match what the browser stored clears
    nothing, silently. The binding goes with it.
    """
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path="/",
        domain=cookie_domain(settings),
        httponly=True,
        secure=True,
        samesite="lax",
    )
    _expire_binding_cookie(response)


def set_presession_cookie(response: Response, value: str) -> None:
    """The `__Host-` pre-session cookie `POST /auth/login` requires before
    a `sid` exists (ADR-0007 "Session model" — CSRF): the `__Host-` prefix
    makes it host-only — no `Domain` attribute, `Path=/`, `Secure` — so no
    subdomain can set or read it. `GET /auth/csrf` is the one place this
    is built, mirroring `set_session_cookie` above.
    """
    response.set_cookie(
        PRESESSION_COOKIE_NAME,
        value,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=int(CSRF_TOKEN_TTL.total_seconds()),
    )


_RESTRICTED_ALLOWLIST = frozenset(
    {
        ("GET", "/api/v1/auth/session"),
        ("GET", "/api/v1/auth/csrf"),
        ("POST", "/api/v1/auth/password"),
    }
)


def check_restricted_allowlist(auth: AuthContext, request: Request) -> None:
    """A restricted session (`session.restricted`) may reach exactly
    `GET /auth/session`, `GET /auth/csrf` and `POST /auth/password`
    (ADR-0007 "Onboarding") — anything else is `409 session_restricted`,
    not `403`: the caller's role may reach the route and the session is
    valid, what collides is the session's own state (api-surface.md's
    cookie/codes table). Public rather than `current_session`-private:
    `GET /auth/csrf`'s own session-optional resolver below applies it
    too, so a restricted session's reach through that route is governed
    by the same list as its reach through any other.
    """
    if not auth.session.restricted:
        return
    if (request.method, request.url.path) not in _RESTRICTED_ALLOWLIST:
        raise ProblemError(409, "session_restricted")


def resolve_optional_session(
    request: Request, db: DbSession, settings: Settings
) -> AuthContext | None:
    """`GET /auth/csrf` is the one route outside `current_session` that
    still reads the session cookie (ADR-0007 "Session model" — "public,
    and reads the session anyway"). The duplicate-cookie rule applies
    exactly as it does at `current_session` position (1) — the attack it
    exists for reaches this route as much as any other. The signature,
    `exp`, binding and `sid`-row checks are **tolerant** instead of
    refusing: a cookie failing any of them is treated as no session at
    all, so the caller falls back to a pre-session token rather than
    being refused —
    refusing here would deadlock the one route a login needs, since a
    browser whose session was ended elsewhere could never obtain a token
    again. Returns `None` for "no session", never raises for that case;
    it still raises for the ambiguous-cookie case, exactly as
    `current_session` does.
    """
    values = named_cookie_values(request, SESSION_COOKIE_NAME)
    if len(values) > 1:
        refuse_ambiguous_session(request, db, settings, values)
    if not values:
        return None

    try:
        claims = decode_token(values[0], settings)
    except InvalidSessionToken:
        return None
    if not _carries_binding(request, str(claims["sid"]), settings):
        return None

    session_row = db.get(SessionModel, uuid.UUID(str(claims["sid"])))
    if session_row is None:
        return None
    user = db.get(User, session_row.user_id)
    if user is None:
        return None

    return AuthContext(user=user, session=session_row)


def _require_csrf(auth: AuthContext, request: Request, settings: Settings) -> None:
    """A keyed MAC bound to the session's `sid`, under `csrf_key()`
    (ADR-0007 "Session model" — CSRF). Missing or invalid alike answer
    `403 csrf_token_invalid` (api-surface.md §1).
    """
    token = request.headers.get("X-CSRF-Token")
    if token is None:
        raise ProblemError(403, "csrf_token_invalid")
    try:
        verify_csrf_token(token, str(auth.session.id), settings)
    except InvalidCsrfToken as exc:
        raise ProblemError(403, "csrf_token_invalid") from exc


def resolve_captaincy(db: DbSession, user: User) -> Team | None:
    """The team `user` captains in their current run, or `None` if they
    captain none there. `captain` is derived from `team.captain_user_id`
    (data-model.md §3.1/§3.11), never a stored role, so every route that
    needs to tell a captain from an ordinary player — the login activation
    gate, the `POST /auth/otp` and `PATCH /teams/{id}` own-team scope
    checks, and the player branch of `POST /auth/password` — resolves it
    the same way, through the live participation, rather than trusting a
    claim.

    "Current run" is `resolve_current_run`'s (api-surface.md §2.6) and
    nothing else's: the caller captains a team only if their participation
    in *that* run has a team whose captain is them (§2.17). A team they
    captained in a run they have since left behind — a `finished` one,
    next to the `running` run they now play in — makes them a captain of
    nothing, exactly as for any player.
    """
    team = resolve_current_team(db, user)
    if team is not None and team.captain_user_id == user.id:
        return team
    return None


def require_role(auth: AuthContext, *roles: Role) -> None:
    """A field- or action-level role gate, distinct from `current_session`'s
    route-level one at position (5): some fields on an otherwise-reachable
    route are narrower than the route itself. `user.role` writes are
    admin-only even on `PATCH /users/{id}`, which a gameadmin may otherwise
    call (api-surface.md §2.17 role administration (1) — "for a gameadmin
    the field is simply not writable"), so the route checks this per field
    rather than only at `current_session`'s route-wide check.
    """
    if auth.user.role not in roles:
        forbidden("role_denied")


def resolve_staff_write_target(
    db: DbSession, auth: AuthContext, user_id: uuid.UUID, *, with_run: bool = False
) -> tuple[User, EventRun | None]:
    """The gameadmin-target rule (api-surface.md §2.17 role administration
    (2)): a gameadmin's user *writes* — `PATCH`, deactivate — reach
    participant accounts only. A target holding `admin` or `gameadmin`
    resolves `404`, the same non-disclosure the object-scope split uses
    everywhere else: a `403` on that object would confirm it exists, which
    is exactly what a gameadmin who can already list every staff member's
    role must not get confirmed about one specific account. A no-op for an
    admin caller, whose object scope is `any` (§2.17).

    The target is read under the account's lock (`lock_account`), so a promotion that
    commits first is the role this reads and refuses, and the lock is held until the write commits.
    `with_run` where the write's audit row refers to the target's run: that run, locked, comes back
    with it.
    """
    locked = lock_account(db, user_id, with_run=with_run)
    if locked is None:
        not_found("object_not_found")
    target, run = locked
    if auth.user.role is Role.gameadmin and target.role is not Role.player:
        not_found("object_not_found")
    return target, run


def _resolve_object_scope(auth: AuthContext, request: Request) -> None:
    """No-op. Task 18 and the routes that need it fill this in: `self`/
    `own team` resolved from the live participation (api-surface.md
    §2.17), never trusted from a path id."""


def current_session(*roles: Role) -> Callable[..., AuthContext]:
    """A dependency factory: `Depends(current_session(Role.admin, ...))`.
    `roles` is position (5), the route's role requirement — always named
    explicitly by the route, never defaulted to "any role".
    """
    if not roles:
        raise ValueError("current_session requires at least one allowed role")

    def _dependency(
        request: Request,
        db: DbSession = Depends(get_session),
        settings: Settings = Depends(get_settings),
    ) -> AuthContext:
        # (1) exactly one cookie of the session's name.
        values = named_cookie_values(request, SESSION_COOKIE_NAME)
        if len(values) > 1:
            refuse_ambiguous_session(request, db, settings, values)
        if not values:
            raise ProblemError(401, "session_required")

        # (2) JWT signature and exp under ensure_signing_key's bytes, and the binding of its sid.
        try:
            claims = decode_token(values[0], settings)
        except InvalidSessionToken as exc:
            raise ProblemError(401, "session_invalid") from exc
        if not _carries_binding(request, str(claims["sid"]), settings):
            raise ProblemError(401, "session_invalid")

        # (3) the live sid row, reads included.
        session_row = db.get(SessionModel, uuid.UUID(str(claims["sid"])))
        if session_row is None:
            raise ProblemError(401, "session_invalid")
        user = db.get(User, session_row.user_id)
        if user is None:
            raise ProblemError(401, "session_invalid")

        auth = AuthContext(user=user, session=session_row)

        # (4) restricted-session allowlist.
        check_restricted_allowlist(auth, request)

        # (5) the route's role requirement.
        if user.role not in roles:
            forbidden("role_denied")

        # (6) require_csrf on mutating routes.
        if request.method in _MUTATING_METHODS:
            _require_csrf(auth, request, settings)

        # (7) the route's object-scope resolution — no-op, Task 18.
        _resolve_object_scope(auth, request)

        # (8) sliding renewal, only once every check above has passed: its cookies built, then
        # committed here, before the route runs, and recorded on the request for whichever response
        # the request ends in.
        now = datetime.now(UTC)
        if session_row.expires_at - now < RENEWAL_THRESHOLD:
            new_token = renew_token(user, session_row, settings)
            renewal = build_session_renewal(new_token, session_row.id, settings)
            db.commit()
            record_session_renewal(request, renewal)

        return auth

    return _dependency
