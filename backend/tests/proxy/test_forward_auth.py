"""M3-Task-Plan.md Task 8 Step 2: `GET /internal/forward-auth` (api-surface.md §2.3; ADR-0008 rules
1, 4 and 8; ADR-0007, Session model; data-model.md §3.2/§3.15; api-surface.md §2.6, Pause and Event
end).

Daniel's rulings (Task 8 Step 2):

- Every denial is one answer: `403` `application/problem+json`, code `forward_auth_denied`, one
  constant detail sentence that never names the reason, no `Set-Cookie`, no `WWW-Authenticate`.
  The reason goes to the backend log. "Identical" under rule 8 means byte-identical for the same
  request id: status, body and every header but `Date`.
- Two session cookies get that same denial: forward-auth answers 200 or 403 (§2.3), picks neither
  cookie, and expires nothing.
- A paused or finished run denies every team (§2.6).
- Without `X-Gameframework-Proxy-Secret` matching `GF_PROXY_SECRET`, every method answers the
  identical `404 route_not_found` of an unserved path, as the config poll does.

The host the backend trusts is `X-Forwarded-Host`: Traefik's forwardAuth hands the auth server the
request's Host under that name (its documentation's "Forward-Request Headers"), and with
`trustForwardHeader: false` sets it from the request rather than from anything the client sent.
That half is Traefik's, bound in test_traefik_config.py and live in tests/stack/; this file binds
that the backend decides on that header and on no other a client can make Traefik copy through.
Traefik copies the Host as the client spelled it and routes on its canonical form, so the backend
compares that form too: whitespace and a port stripped, lowercased, one trailing dot dropped
(Traefik, request_decorator.go:39 and 50-64, domains.go:56-57, muxer.go:47,
matcher.go:119-124).

The fixture world runs two games. Game B's rows are created before game A's, so an implementation
taking the run's first instance, challenge or team takes the wrong one (the precedence-fixture
standard, M2 Task 19).
"""

import hmac
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

from gameframework.api.middleware import REQUEST_ID_HEADER
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.identity import Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.main import app, create_app
from gameframework.services.secrets import ensure_signing_key

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_minigame_instance,
    make_participation,
    make_team,
    make_team_challenge,
    make_user,
)

PATH = "/internal/forward-auth"
SECRET = "forward-auth-secret-0123456789-abcd"
OTHER_SECRET = "another-forward-auth-secret-98765432"
SECRET_HEADER = "X-Gameframework-Proxy-Secret"
SESSION = "__Secure-gf_session"
HOST_A = "ahab.event.example.com"
HOST_B = "moby.event.example.com"
UNKNOWN_HOST = "nosuch.event.example.com"
LOGGER = "gameframework.api.forward_auth"


@pytest.fixture()
def configured() -> Any:
    holder = [get_settings().model_copy(update={"proxy_secret": SecretStr(SECRET)})]
    app.dependency_overrides[get_settings] = lambda: holder[0]
    try:
        yield holder
    finally:
        app.dependency_overrides.pop(get_settings, None)


@dataclass
class World:
    run: EventRun
    challenge_a: Challenge
    challenge_b: Challenge
    team_a: Team
    team_b: Team
    player_a: User
    player_b: User


@pytest.fixture()
def world(db_session: Session) -> World:
    """One running run of two games. Team A has game A's challenge active and game B's startable;
    team B the other way round. Game B and team B are created first throughout."""
    definition = make_event_definition(db_session)
    run = make_event_run(db_session, definition, status=RunStatus.running)
    challenge_b = make_challenge(db_session, definition, order_num=1, minigame_id="moby")
    challenge_a = make_challenge(db_session, definition, order_num=2, minigame_id="ahab")
    make_minigame_instance(db_session, run, minigame_id="moby", hostname=HOST_B)
    make_minigame_instance(db_session, run, minigame_id="ahab", hostname=HOST_A)
    teams: dict[str, tuple[Team, User]] = {}
    for label in ("b", "a"):
        player = make_user(db_session)
        team = make_team(db_session, run=run, captain=player)
        make_participation(db_session, user=player, run=run, team_id=team.id)
        teams[label] = (team, player)
    (team_a, player_a), (team_b, player_b) = teams["a"], teams["b"]
    make_team_challenge(db_session, team_b, challenge_b, state=TeamChallengeState.active)
    make_team_challenge(db_session, team_b, challenge_a, state=TeamChallengeState.startable)
    make_team_challenge(db_session, team_a, challenge_b, state=TeamChallengeState.startable)
    make_team_challenge(db_session, team_a, challenge_a, state=TeamChallengeState.active)
    return World(run, challenge_a, challenge_b, team_a, team_b, player_a, player_b)


def _token(
    db_session: Session,
    user: User,
    *,
    restricted: bool = False,
    expires_in: timedelta = timedelta(hours=12),
    key: bytes | None = None,
) -> str:
    """A session row and its JWT, minted directly under the real signing key unless `key` is given
    (the shortcut test_csrf.py takes: logging in is not what these tests are about)."""
    session_row = SessionModel(
        user_id=user.id, restricted=restricted, expires_at=datetime.now(UTC) + timedelta(hours=12)
    )
    db_session.add(session_row)
    db_session.commit()
    now = datetime.now(UTC)
    claims = {
        "sub": str(user.id),
        "role": user.role.value,
        "sid": str(session_row.id),
        "iat": int(now.timestamp()),
        "exp": int((now + expires_in).timestamp()),
    }
    signing_key = key if key is not None else ensure_signing_key(get_settings())
    return jwt.encode(claims, signing_key, algorithm="HS256")  # pyright: ignore[reportUnknownMemberType]


# One X-Forwarded-Host value, several (each its own header line), or none.
Hosts = str | list[str] | None


def _ask(
    client: TestClient,
    cookie: str | None,
    host: Hosts,
    *,
    request_id: str = "forward-auth",
    secret: str | None = SECRET,
    method: str = "GET",
    path: str = PATH,
    extra: dict[str, str] | None = None,
) -> Any:
    """A call as Traefik makes it: the proxy secret the headers middleware set, the client's
    Cookie header copied through, and the routed host as X-Forwarded-Host."""
    headers = [(REQUEST_ID_HEADER, request_id)]
    if secret is not None:
        headers.append((SECRET_HEADER, secret))
    if cookie is not None:
        headers.append(("Cookie", cookie))
    for value in [host] if isinstance(host, str) else host or []:
        headers.append(("X-Forwarded-Host", value))
    headers.extend((extra or {}).items())
    return client.request(method, path, headers=headers)


def _session(token: str) -> str:
    return f"{SESSION}={token}"


# --- 200: valid session, active challenge, its own host -----------------------------------------


@pytest.mark.parametrize("which", ["a", "b"])
def test_a_session_whose_team_has_this_hosts_challenge_active_gets_its_identity(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    which: str,
) -> None:
    # Two players, so the identity is bound to the session rather than to a first row.
    player, team, host = (
        (world.player_a, world.team_a, HOST_A)
        if which == "a"
        else (world.player_b, world.team_b, HOST_B)
    )

    response = _ask(raw_client, _session(_token(db_session, player)), host)

    assert response.status_code == 200
    assert response.headers["X-Team-Id"] == str(team.id)
    assert response.headers["X-User-Id"] == str(player.id)


# Spellings Traefik's Host matcher routes to a game's router: it matches the canonical host —
# whitespace and port stripped, lowercased (request_decorator.go:39, 50-64; domains.go:56-57) — and
# accepts one trailing dot (muxer.go:47). forwardAuth copies the Host as the client sent it.
SPELLINGS: dict[str, Callable[[str], str]] = {
    "uppercase": str.upper,
    "port": lambda host: f"{host}:443",
    "trailing-dot": lambda host: f"{host}.",
    "all-three": lambda host: f"{host.upper()}.:8443",
    "whitespace": lambda host: f" {host} ",
}


@pytest.mark.parametrize("spelling", list(SPELLINGS))
def test_every_spelling_traefik_routes_is_authorized_for_the_right_team_only(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    spelling: str,
) -> None:
    spell = SPELLINGS[spelling]
    cookie = _session(_token(db_session, world.player_a))

    own = _ask(raw_client, cookie, spell(HOST_A))
    other = _ask(raw_client, cookie, spell(HOST_B))

    assert own.status_code == 200
    assert own.headers["X-Team-Id"] == str(world.team_a.id)
    assert own.headers["X-User-Id"] == str(world.player_a.id)
    # Rule 4 holds in every spelling: game B's host, spelled the same way, stays refused.
    assert other.status_code == 403


# --- 403: every denial, one answer ------------------------------------------------------------

DENIAL_DETAIL = "This request is not authorized."


def _set_state(db_session: Session, world: World, state: TeamChallengeState) -> None:
    row = db_session.get(TeamChallenge, (world.team_a.id, world.challenge_a.id))
    assert row is not None
    row.state = state
    db_session.commit()


def _set_run(db_session: Session, world: World, status: RunStatus) -> None:
    world.run.status = status
    db_session.commit()


def _deny_missing(db: Session, w: World) -> tuple[str | None, Hosts]:
    return None, HOST_A


def _deny_two_cookies_first_authorized(db: Session, w: World) -> tuple[str | None, Hosts]:
    # Player A is authorized for host A: taking the first cookie would allow.
    a, b = _token(db, w.player_a), _token(db, w.player_b)
    return f"{_session(a)}; {_session(b)}", HOST_A


def _deny_two_cookies_last_authorized(db: Session, w: World) -> tuple[str | None, Hosts]:
    # Player B is authorized for host B: taking the last cookie would allow.
    a, b = _token(db, w.player_a), _token(db, w.player_b)
    return f"{_session(a)}; {_session(b)}", HOST_B


def _deny_forged(db: Session, w: World) -> tuple[str | None, Hosts]:
    return _session(_token(db, w.player_a, key=b"k" * 32)), HOST_A


def _deny_expired(db: Session, w: World) -> tuple[str | None, Hosts]:
    return _session(_token(db, w.player_a, expires_in=timedelta(seconds=-60))), HOST_A


def _deny_revoked(db: Session, w: World) -> tuple[str | None, Hosts]:
    token = _token(db, w.player_a)
    sid = jwt.decode(token, options={"verify_signature": False})["sid"]  # pyright: ignore[reportUnknownMemberType]
    row = db.get(SessionModel, uuid.UUID(sid))
    db.delete(row)
    db.commit()
    return _session(token), HOST_A


def _deny_restricted(db: Session, w: World) -> tuple[str | None, Hosts]:
    return _session(_token(db, w.player_a, restricted=True)), HOST_A


def _deny_staff(db: Session, w: World) -> tuple[str | None, Hosts]:
    # Staff hold no participation, so no team (api-surface.md §2.3, "Staff cannot open a minigame").
    admin = make_user(db, role=Role.admin)
    return _session(_token(db, admin)), HOST_A


def _deny_teamless(db: Session, w: World) -> tuple[str | None, Hosts]:
    player = make_user(db)
    make_participation(db, user=player, run=w.run)
    return _session(_token(db, player)), HOST_A


def _deny_paused(db: Session, w: World) -> tuple[str | None, Hosts]:
    _set_run(db, w, RunStatus.paused)
    return _session(_token(db, w.player_a)), HOST_A


def _deny_finished(db: Session, w: World) -> tuple[str | None, Hosts]:
    _set_run(db, w, RunStatus.finished)
    return _session(_token(db, w.player_a)), HOST_A


def _deny_state(state: TeamChallengeState) -> Any:
    def build(db: Session, w: World) -> tuple[str | None, Hosts]:
        _set_state(db, w, state)
        return _session(_token(db, w.player_a)), HOST_A

    return build


def _deny_none_active_other_team_active_on_host(db: Session, w: World) -> tuple[str | None, Hosts]:
    # Team A has nothing active; team B has game B active. "Some team's challenge is active for
    # this host" must not stand in for "this team's".
    _set_state(db, w, TeamChallengeState.startable)
    return _session(_token(db, w.player_a)), HOST_B


def _deny_other_games_host(db: Session, w: World) -> tuple[str | None, Hosts]:
    # Rule 4: team A's challenge is active, and host B is a real instance of this run — the wrong
    # answer is a different row from the right one, not an absent one.
    return _session(_token(db, w.player_a)), HOST_B


def _deny_unknown_host(db: Session, w: World) -> tuple[str | None, Hosts]:
    return _session(_token(db, w.player_a)), UNKNOWN_HOST


def _deny_no_forwarded_host(db: Session, w: World) -> tuple[str | None, Hosts]:
    return _session(_token(db, w.player_a)), None


def _deny_host(host: Hosts) -> Any:
    """Player A, authorized for host A, asking with a host value no Traefik route produces."""

    def build(db: Session, w: World) -> tuple[str | None, Hosts]:
        return _session(_token(db, w.player_a)), host

    return build


# (scenario, the reason the backend logs). The reason vocabulary is the log's alone.
DENIALS = [
    ("no-cookie", _deny_missing, "session_missing"),
    ("two-cookies-first-authorized", _deny_two_cookies_first_authorized, "session_ambiguous"),
    ("two-cookies-last-authorized", _deny_two_cookies_last_authorized, "session_ambiguous"),
    ("forged-signature", _deny_forged, "session_invalid"),
    ("expired", _deny_expired, "session_invalid"),
    ("revoked", _deny_revoked, "session_invalid"),
    ("restricted", _deny_restricted, "session_restricted"),
    ("staff", _deny_staff, "no_team"),
    ("teamless", _deny_teamless, "no_team"),
    ("run-paused", _deny_paused, "run_not_running"),
    ("run-finished", _deny_finished, "run_not_running"),
    *(
        (f"challenge-{state.value}", _deny_state(state), "no_active_challenge")
        for state in TeamChallengeState
        if state is not TeamChallengeState.active
    ),
    ("other-teams-active-host", _deny_none_active_other_team_active_on_host, "no_active_challenge"),
    ("other-games-host", _deny_other_games_host, "host_not_authorized"),
    ("unknown-host", _deny_unknown_host, "host_not_authorized"),
    ("no-forwarded-host", _deny_no_forwarded_host, "host_not_authorized"),
    # Canonicalization drops one trailing dot, as Traefik's Host matcher accepts one; not two.
    ("two-trailing-dots", _deny_host(f"{HOST_A}.."), "host_not_authorized"),
    ("userinfo", _deny_host(f"player@{HOST_A}"), "host_not_authorized"),
    ("empty-forwarded-host", _deny_host(""), "host_not_authorized"),
    # Traefik sets exactly one value; a second one is refused, whichever of the two would allow.
    ("second-host-first-authorized", _deny_host([HOST_A, HOST_B]), "host_not_authorized"),
    ("second-host-last-authorized", _deny_host([HOST_B, HOST_A]), "host_not_authorized"),
    ("host-list-in-one-value", _deny_host(f"{HOST_A}, {HOST_B}"), "host_not_authorized"),
]


def _without_date(response: Any) -> dict[str, str]:
    return {name: value for name, value in response.headers.items() if name.lower() != "date"}


@pytest.mark.parametrize(
    ("build", "reason"), [(b, r) for _, b, r in DENIALS], ids=[i for i, _, _ in DENIALS]
)
def test_every_denial_is_the_one_answer_and_only_the_log_names_the_reason(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    build: Any,
    reason: str,
) -> None:
    # The reference is the catch-all's own case, an unknown host for an authorized player, asked
    # first and with the same request id. Every other denial must be indistinguishable from it.
    reference = _ask(
        raw_client, _session(_token(db_session, world.player_a)), UNKNOWN_HOST, request_id="deny"
    )
    cookie, host = build(db_session, world)
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        denied = _ask(raw_client, cookie, host, request_id="deny")

    assert denied.status_code == 403
    assert denied.headers["content-type"] == "application/problem+json"
    assert denied.json() == {
        "type": "about:blank",
        "title": "Forbidden",
        "status": 403,
        "code": "forward_auth_denied",
        "request_id": "deny",
        "detail": DENIAL_DETAIL,
    }
    assert "set-cookie" not in denied.headers
    assert "www-authenticate" not in denied.headers
    assert "x-team-id" not in denied.headers
    assert "x-user-id" not in denied.headers
    assert denied.content == reference.content
    assert _without_date(denied) == _without_date(reference)
    logged = [(r.name, r.levelno, r.getMessage()) for r in caplog.records if r.name == LOGGER]
    assert logged == [(LOGGER, logging.WARNING, f"forward-auth denied: {reason}")]


@pytest.mark.parametrize("cookie", [SESSION, f"a=1; {SESSION}"], ids=["alone", "after-another"])
def test_a_bare_session_cookie_name_gets_the_one_denial(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    cookie: str,
) -> None:
    # A chunk without `=` is a cookie with the empty name (M3 Task 20, item (g)): no session
    # cookie arrived, and the answer is the same one as for an unknown host.
    reference = _ask(
        raw_client, _session(_token(db_session, world.player_a)), UNKNOWN_HOST, request_id="deny"
    )
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        denied = _ask(raw_client, cookie, HOST_A, request_id="deny")

    assert denied.status_code == 403
    assert denied.content == reference.content
    assert _without_date(denied) == _without_date(reference)
    logged = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert logged == ["forward-auth denied: session_missing"]


def _as_sent(method: str | None, site: str | None, mode: str | None = None) -> dict[str, str]:
    """What forwardAuth passes on of the client's own request: the method Traefik writes into
    X-Forwarded-Method and the browser's two fetch metadata headers."""
    named = {"X-Forwarded-Method": method, "Sec-Fetch-Site": site, "Sec-Fetch-Mode": mode}
    return {name: value for name, value in named.items() if value is not None}


# M3 Task 20, item (l): a page of one game, left open, makes the browser act in another. Every case
# here is admitted but for what the browser says about where the request comes from.
FORGEABLE = {
    **{
        f"{method}-{site}": _as_sent(method, site, "cors")
        for method in ("POST", "PUT", "PATCH", "DELETE", "PROPFIND", "get")
        for site in ("same-site", "cross-site")
    },
    "no-original-method": _as_sent(None, "same-site"),
    "empty-site": _as_sent("POST", ""),
}
HANDSHAKES = {site: _as_sent("GET", site, "websocket") for site in ("same-site", "cross-site")}


def _assert_the_one_denial(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    caplog: pytest.LogCaptureFixture,
    extra: dict[str, str],
) -> None:
    cookie = _session(_token(db_session, world.player_a))
    # The same request on a host that does not exist: what rule 8 has a refusal be identical to.
    reference = _ask(raw_client, cookie, UNKNOWN_HOST, request_id="deny", extra=extra)
    admitted = _ask(raw_client, cookie, HOST_A, request_id="deny")
    assert admitted.status_code == 200, "control: the request is admitted but for its origin"
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        denied = _ask(raw_client, cookie, HOST_A, request_id="deny", extra=extra)

    assert denied.status_code == 403
    assert denied.content == reference.content
    assert _without_date(denied) == _without_date(reference)
    logged = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert logged == ["forward-auth denied: cross_site_request"]


@pytest.mark.parametrize("case", list(FORGEABLE))
def test_a_cross_site_state_changing_request_gets_the_one_denial(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    _assert_the_one_denial(raw_client, db_session, world, caplog, FORGEABLE[case])


@pytest.mark.parametrize("site", list(HANDSHAKES))
def test_a_cross_site_websocket_handshake_gets_the_one_denial(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    site: str,
) -> None:
    _assert_the_one_denial(raw_client, db_session, world, caplog, HANDSHAKES[site])


def _handshake(origin: str | None, **more: str) -> dict[str, str]:
    """A WebSocket handshake as Chromium sends it: the protocol's own header, the page's origin
    and no fetch metadata at all (measured on the harness's browser, M3 Task 20)."""
    sent = {"X-Forwarded-Method": "GET", "Sec-WebSocket-Version": "13", **more}
    return sent if origin is None else {**sent, "Origin": origin}


# Daniel's ruling while building (M3 Task 20, item (l)): a handshake is refused unless it comes
# from the game's own origin.
FOREIGN_ORIGINS = {
    "the-next-game": f"https://{HOST_B}",
    "the-framework": "https://app.event.example.com",
    "another-site": "https://evil.test",
    "a-host-beginning-with-this-one": f"https://{HOST_A}.evil.test",
    "another-port": f"https://{HOST_A}:8443",
    "without-tls": f"http://{HOST_A}",
    "no-origin-to-name": "null",
    "empty": "",
}


@pytest.mark.parametrize("case", list(FOREIGN_ORIGINS))
def test_a_websocket_handshake_from_another_origin_gets_the_one_denial(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    sent = _handshake(FOREIGN_ORIGINS[case])
    _assert_the_one_denial(raw_client, db_session, world, caplog, sent)


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        (HOST_A, f"https://{HOST_A}"),
        (f"{HOST_A}:443", f"https://{HOST_A}"),
        (HOST_A.upper(), f"https://{HOST_A}"),
        (f"{HOST_A}.", f"https://{HOST_A}."),
        (f"{HOST_A}:8443", f"https://{HOST_A}:8443"),
        (HOST_A, None),
    ],
    ids=["plain", "default-port", "uppercase", "trailing-dot", "the-edge-on-a-port", "a-script"],
)
def test_a_websocket_handshake_of_the_games_own_origin_is_admitted(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    host: str,
    origin: str | None,
) -> None:
    cookie = _session(_token(db_session, world.player_a))

    answer = _ask(raw_client, cookie, host, extra=_handshake(origin))

    assert answer.status_code == 200
    assert answer.headers["X-Team-Id"] == str(world.team_a.id)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_origin_is_judged_on_a_websocket_handshake_alone(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    method: str,
) -> None:
    # Elsewhere the ruled rule stands as it is: Sec-Fetch-Site decides, and without it the
    # request passes.
    cookie = _session(_token(db_session, world.player_a))
    sent = {"X-Forwarded-Method": method, "Origin": f"https://{HOST_B}"}

    answer = _ask(raw_client, cookie, HOST_A, extra=sent)

    assert answer.status_code == 200


LEFT_ALONE = {
    # A safe method from elsewhere: a link, an image, a preflight.
    **{
        f"{method}-cross": _as_sent(method, "same-site", "no-cors")
        for method in ("GET", "HEAD", "OPTIONS")
    },
    # The game's own page, and the address bar.
    "post-same-origin": _as_sent("POST", "same-origin", "cors"),
    "post-none": _as_sent("POST", "none", "navigate"),
    "websocket-same-origin": _as_sent("GET", "same-origin", "websocket"),
    # No header: an older browser or a script, which forges for nobody's page.
    "post-without-the-header": _as_sent("POST", None),
    "websocket-without-the-header": _as_sent("GET", None, "websocket"),
}


@pytest.mark.parametrize("case", list(LEFT_ALONE))
def test_a_request_no_other_page_forges_is_admitted(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    case: str,
) -> None:
    cookie = _session(_token(db_session, world.player_a))

    answer = _ask(raw_client, cookie, HOST_A, extra=LEFT_ALONE[case])

    assert answer.status_code == 200
    assert answer.headers["X-Team-Id"] == str(world.team_a.id)


def test_the_running_run_is_the_negative_case_of_the_pause_gate(
    raw_client: TestClient, db_session: Session, world: World, configured: list[Settings]
) -> None:
    # §2.6: paused and finished deny; the same team, challenge and host while running does not.
    token = _token(db_session, world.player_a)
    assert _ask(raw_client, _session(token), HOST_A).status_code == 200
    _set_run(db_session, world, RunStatus.paused)
    assert _ask(raw_client, _session(token), HOST_A).status_code == 403
    _set_run(db_session, world, RunStatus.running)
    assert _ask(raw_client, _session(token), HOST_A).status_code == 200


# --- the trusted host is X-Forwarded-Host alone -----------------------------------------------

# Headers a client can send that Traefik's forwardAuth copies to the auth server unchanged, each
# a spelling some server reads a host from. `Host` is the auth request's own (Traefik's address).
DECOYS = {
    "Host": "{host}",
    "Forwarded": "host={host}",
    "X-Original-Host": "{host}",
    "X-Forwarded-Server": "{host}",
    "X-Host": "{host}",
}


@pytest.mark.parametrize("decoy", list(DECOYS))
def test_the_host_decided_on_is_the_forwarded_host_and_no_other_header(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    decoy: str,
) -> None:
    cookie = _session(_token(db_session, world.player_a))

    spoofed = _ask(raw_client, cookie, HOST_B, extra={decoy: DECOYS[decoy].format(host=HOST_A)})
    honest = _ask(raw_client, cookie, HOST_A, extra={decoy: DECOYS[decoy].format(host=HOST_B)})

    assert spoofed.status_code == 403
    assert honest.status_code == 200


# --- the proxy secret: the identical 404 of an unserved path, for every method ----------------

_REFUSED_GET = [
    ("GET", None),
    ("GET", ""),
    ("GET", OTHER_SECRET),
    ("GET", SECRET[:-1]),
    ("GET", SECRET + "x"),
    ("GET", SECRET.upper()),
]
# Every method, not a list of them: the six the config poll lists, and three routing alone would
# answer 405 for — which would tell a caller the route exists.
_OTHER_METHODS = ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "PROPFIND", "FOO")
_OTHER = [(m, p) for m in _OTHER_METHODS for p in (None, OTHER_SECRET, SECRET)]


@pytest.mark.parametrize(
    ("method", "presented"),
    _REFUSED_GET + _OTHER,
    ids=[
        "GET-missing",
        "GET-empty",
        "GET-other",
        "GET-prefix",
        "GET-extended",
        "GET-case",
        *(f"{m}-{label}" for m in _OTHER_METHODS for label in ("missing", "wrong", "right")),
    ],
)
def test_a_call_without_the_secret_is_answered_as_an_unserved_path(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    method: str,
    presented: str | None,
) -> None:
    # Everything else about the call would be allowed, so the secret alone refuses it. Against a
    # route that does not exist these pass too — absence is what they imitate; the 200s above
    # bind the route.
    cookie = _session(_token(db_session, world.player_a))

    refused = _ask(
        raw_client, cookie, HOST_A, request_id="fa-refused", secret=presented, method=method
    )
    unserved = _ask(
        raw_client,
        cookie,
        HOST_A,
        request_id="fa-refused",
        secret=presented,
        method=method,
        path="/internal/no-such-route",
    )

    assert refused.status_code == 404
    if method != "HEAD":  # a HEAD response carries no body; its headers are compared below
        assert refused.json()["code"] == "route_not_found"
    assert refused.content == unserved.content
    assert dict(refused.headers) == dict(unserved.headers)


@pytest.mark.parametrize("secret", [SECRET, OTHER_SECRET])
def test_the_secret_is_the_configured_one(
    raw_client: TestClient,
    db_session: Session,
    world: World,
    configured: list[Settings],
    secret: str,
) -> None:
    # Two values: the comparison is bound to GF_PROXY_SECRET, not to a constant that happens to
    # equal it.
    configured[0] = configured[0].model_copy(update={"proxy_secret": SecretStr(secret)})
    cookie = _session(_token(db_session, world.player_a))
    other = OTHER_SECRET if secret == SECRET else SECRET

    assert _ask(raw_client, cookie, HOST_A, secret=secret).status_code == 200
    assert _ask(raw_client, cookie, HOST_A, secret=other).status_code == 404


@pytest.mark.parametrize("presented", [None, OTHER_SECRET], ids=["missing", "wrong"])
def test_a_refused_call_is_logged_without_any_value(
    raw_client: TestClient,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    presented: str | None,
) -> None:
    # Like the config poll: a Traefik whose headers middleware is wrong shows in the backend's log.
    with caplog.at_level(logging.DEBUG):
        _ask(raw_client, None, HOST_A, secret=presented)

    refusals = [r for r in caplog.records if r.getMessage() == "forward-auth call refused"]
    assert [r.levelno for r in refusals] == [logging.WARNING]
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert OTHER_SECRET not in record.getMessage()


@pytest.mark.parametrize("presented", [SECRET, OTHER_SECRET, None], ids=["right", "wrong", "none"])
def test_the_secret_is_compared_in_constant_time(
    raw_client: TestClient,
    configured: list[Settings],
    monkeypatch: pytest.MonkeyPatch,
    presented: str | None,
) -> None:
    # No cookie, so no JWT verification calls compare_digest too: the one call is the secret's.
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    _ask(raw_client, None, HOST_A, secret=presented)

    assert calls == [((presented or "").encode(), SECRET.encode())]


def test_the_route_is_kept_out_of_the_published_schema() -> None:
    # Global Constraints: a proxy-internal route is excluded by include_in_schema=False, reported.
    assert PATH not in create_app().openapi()["paths"]
