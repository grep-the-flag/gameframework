"""More than one session cookie: every presented session that verifies is revoked, and the API's
`401 session_cookie_ambiguous` expires the name for every cookie the request can have carried
(ADR-0007, Session model; Daniel's ruling on M3 Task 8 Step 3, Finding 1).

Expiring only the server's own cookie would leave a duplicate planted at another `Path` as the
browser's only session — a silent switch into somebody else's account. So the sessions are
revoked server-side, and the expiry covers every `Domain` the request's host could have received
a cookie for (the host and each parent down to two labels) times every `Path` its own path could
have matched (`/` and each prefix at a segment boundary, with and without the trailing slash) —
each of them a second time with `Partitioned`.

Forward-auth revokes the same way and keeps its one `403` denial, without `Set-Cookie`.
"""

import uuid
from typing import Any

import jwt
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gameframework.api.deps import _expiry_for_every_cookie_carried  # pyright: ignore[reportPrivateUsage]
from gameframework.config import get_settings
from gameframework.db.models.identity import Session as SessionModel
from gameframework.services.sessions import SESSION_COOKIE_NAME, issue_session

from ..conftest import make_user

HOST = "app.event.example.com"
URL = f"https://{HOST}/api/v1/auth/session"
CAP = 8
SEGMENTS = 16
BINDING = "__Host-gf_binding"


def _sessions(db_session: Session, count: int) -> list[tuple[str, uuid.UUID]]:
    """`count` live sessions of `count` different users: (token, sid)."""
    issued: list[tuple[str, uuid.UUID]] = []
    for _ in range(count):
        token, row = issue_session(db_session, make_user(db_session), get_settings())
        issued.append((token, row.id))
    return issued


def _cookie(*values: str) -> dict[str, str]:
    return {"Cookie": "; ".join(f"{SESSION_COOKIE_NAME}={value}" for value in values)}


def _live(db_session: Session, sid: uuid.UUID) -> bool:
    db_session.expire_all()
    return db_session.get(SessionModel, sid) is not None


def _expired(response: Any) -> set[tuple[str, str, bool]]:
    """(Domain, Path, `Partitioned`) of every Set-Cookie expiring the session's name; each must
    carry what the `__Secure-` prefix needs and actually expire. Beside them the one expiry of the
    binding, which is host-only and at `/` (api-surface.md §2.2) and so has one place to be."""
    pairs: set[tuple[str, str, bool]] = set()
    bindings = 0
    for header in response.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        attributes = {
            key.strip().lower(): value.strip()
            for key, _, value in (part.partition("=") for part in rest.split(";")[1:])
        }
        assert "secure" in attributes, header
        assert attributes["max-age"] == "0", header
        if name == BINDING:
            assert "domain" not in attributes, header
            assert attributes["path"] == "/", header
            bindings += 1
            continue
        assert name == SESSION_COOKIE_NAME, header
        pairs.add((attributes["domain"], attributes["path"], "partitioned" in attributes))
    assert bindings == 1, response.headers.get_list("set-cookie")
    return pairs


# --- the API ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "domains"),
    [
        ("app.example.com", [".app.example.com", ".example.com"]),
        ("app.event.example.com", [".app.event.example.com", ".event.example.com", ".example.com"]),
    ],
    ids=["three-labels", "four-labels"],
)
def test_the_401_expires_every_domain_and_path_the_request_can_have_carried(
    raw_client: TestClient, db_session: Session, host: str, domains: list[str]
) -> None:
    (a, _), (b, _) = _sessions(db_session, 2)

    response = raw_client.get(f"https://{host}/api/v1/auth/session", headers=_cookie(a, b))

    assert response.status_code == 401
    assert response.json()["code"] == "session_cookie_ambiguous"
    paths = ["/"] + [
        prefix + slash
        for prefix in ("/api", "/api/v1", "/api/v1/auth", "/api/v1/auth/session")
        for slash in ("", "/")
    ]
    # Each a second time with `Partitioned`: a browser keeps a partitioned cookie apart.
    assert _expired(response) == {
        (domain, path, kept_apart)
        for domain in domains
        for path in paths
        for kept_apart in (False, True)
    }


@pytest.mark.parametrize("depth", [SEGMENTS, SEGMENTS + 1])
def test_the_expiry_enumerates_at_most_the_first_sixteen_path_segments(depth: int) -> None:
    # The response's size is not the request's to choose: a deeper path gets the expiry for its
    # first 16 segments and no more. No route takes a free-form path, so the helper is driven
    # with a request of the given depth.
    segments = [f"s{index}" for index in range(depth)]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/" + "/".join(segments),
            "query_string": b"",
            "headers": [(b"host", HOST.encode())],
            "server": (HOST, 443),
        }
    )

    expired: set[tuple[str, str, bool]] = set()
    for _, value in _expiry_for_every_cookie_carried(request):
        attributes = {
            key.strip(): attribute.strip()
            for key, _, attribute in (part.partition("=") for part in value.split(";")[1:])
        }
        expired.add((attributes["Domain"], attributes["Path"], "Partitioned" in attributes))

    paths = ["/"] + [
        prefix + slash
        for prefix in ("/" + "/".join(segments[: n + 1]) for n in range(SEGMENTS))
        for slash in ("", "/")
    ]
    domains = [".app.event.example.com", ".event.example.com", ".example.com"]
    assert expired == {
        (domain, path, kept_apart)
        for domain in domains
        for path in paths
        for kept_apart in (False, True)
    }


@pytest.mark.parametrize("path", ["/api/v1/auth/session", "/api/v1/auth/csrf"])
def test_every_presented_session_that_verifies_is_revoked(
    raw_client: TestClient, db_session: Session, path: str
) -> None:
    # Both resolvers: current_session (/auth/session) and the session-optional one (/auth/csrf).
    (a, sid_a), (b, sid_b) = _sessions(db_session, 2)
    assert _live(db_session, sid_a) and _live(db_session, sid_b)

    response = raw_client.get(f"https://{HOST}{path}", headers=_cookie(a, b))

    assert response.json()["code"] == "session_cookie_ambiguous"
    assert not _live(db_session, sid_a)
    assert not _live(db_session, sid_b)


def test_a_value_that_does_not_verify_is_ignored(
    raw_client: TestClient, db_session: Session
) -> None:
    # A forged token naming a live sid must not revoke it: only a verified value is acted on.
    (a, sid_a), (_, sid_bystander) = _sessions(db_session, 2)
    forged = jwt.encode({"sid": str(sid_bystander)}, b"k" * 32, algorithm="HS256")  # pyright: ignore[reportUnknownMemberType]

    response = raw_client.get(URL, headers=_cookie(a, forged, "not-a-token"))

    assert response.json()["code"] == "session_cookie_ambiguous"
    assert not _live(db_session, sid_a)
    assert _live(db_session, sid_bystander)


@pytest.mark.parametrize(("count", "revoked"), [(CAP, True), (CAP + 1, False)])
def test_beyond_the_cap_the_request_is_refused_without_examining(
    raw_client: TestClient, db_session: Session, count: int, revoked: bool
) -> None:
    issued = _sessions(db_session, count)

    response = raw_client.get(URL, headers=_cookie(*(token for token, _ in issued)))

    assert response.status_code == 401
    assert response.json()["code"] == "session_cookie_ambiguous"
    assert [_live(db_session, sid) for _, sid in issued] == [not revoked] * count


@pytest.mark.parametrize("path", ["/api/v1/auth/session", "/api/v1/auth/csrf"])
def test_a_second_session_cookie_in_a_second_cookie_field_is_a_second_session_cookie(
    raw_client: TestClient, db_session: Session, path: str
) -> None:
    # ADR-0007 speaks of the request, not of one header field: the fields are read together, as
    # the proxy plugin and Starlette read them.
    (a, sid_a), (b, sid_b) = _sessions(db_session, 2)

    response = raw_client.get(
        f"https://{HOST}{path}",
        headers=[
            ("Cookie", f"{SESSION_COOKIE_NAME}={a}"),
            ("Cookie", f"{SESSION_COOKIE_NAME}={b}"),
        ],
    )

    assert response.status_code == 401, response.text
    assert response.json()["code"] == "session_cookie_ambiguous"
    assert not _live(db_session, sid_a)
    assert not _live(db_session, sid_b)


# --- forward-auth ----------------------------------------------------------------------------


@pytest.mark.parametrize(("count", "revoked"), [(2, True), (CAP + 1, False)])
def test_forward_auth_revokes_the_same_way_and_keeps_its_one_denial(
    raw_client: TestClient, db_session: Session, count: int, revoked: bool
) -> None:
    issued = _sessions(db_session, count)
    headers = {
        **_cookie(*(token for token, _ in issued)),
        "X-Gameframework-Proxy-Secret": get_settings().proxy_secret.get_secret_value(),
        "X-Forwarded-Host": "ahab.event.example.com",
    }

    response = raw_client.get("/internal/forward-auth", headers=headers)

    assert response.status_code == 403
    assert response.json()["code"] == "forward_auth_denied"
    assert response.headers.get_list("set-cookie") == []
    assert [_live(db_session, sid) for _, sid in issued] == [not revoked] * count


def test_forward_auth_reads_every_cookie_field(raw_client: TestClient, db_session: Session) -> None:
    (a, sid_a), (b, sid_b) = _sessions(db_session, 2)
    headers = [
        ("Cookie", f"{SESSION_COOKIE_NAME}={a}"),
        ("Cookie", f"{SESSION_COOKIE_NAME}={b}"),
        ("X-Gameframework-Proxy-Secret", get_settings().proxy_secret.get_secret_value()),
        ("X-Forwarded-Host", "ahab.event.example.com"),
    ]

    response = raw_client.get("/internal/forward-auth", headers=headers)

    assert response.status_code == 403
    assert response.json()["code"] == "forward_auth_denied"
    assert not _live(db_session, sid_a)
    assert not _live(db_session, sid_b)
