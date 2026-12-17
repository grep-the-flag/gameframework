"""The session binding (ADR-0007, Session model; M3 Task 20, item (a)): beside the session cookie a
login sets `__Host-gf_binding`, a keyed MAC over the session's `sid`. The `__Host-` prefix makes it
host-only, so no page of a game can set it, and the API refuses a session cookie that comes without
the matching one with `401 session_invalid`. It is set, renewed and expired where the session cookie
is. Forward-auth does not read it: a browser sends no host-only cookie of the framework's host to a
game's host.

The name is spelled here independently of the implementation: api-surface.md §2.2 makes cookie names
contract, and the proxy plugin spells it a third time.
"""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.identity import Role, User
from gameframework.db.models.identity import Session as SessionModel
from gameframework.services.passwords import hash_password
from gameframework.services.secrets import ensure_signing_key
from gameframework.services.sessions import issue_session, session_binding

from ..conftest import make_user

SESSION = "__Secure-gf_session"
BINDING = "__Host-gf_binding"
PASSWORD = "Staff-Passw0rd!"
MAX_AGE = str(12 * 60 * 60)


def _admin(db_session: Session) -> User:
    return make_user(
        db_session,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(PASSWORD),
    )


def _session(db_session: Session) -> tuple[str, str]:
    """A live session of a new admin: its token and its binding."""
    token, row = issue_session(db_session, _admin(db_session), get_settings())
    return token, session_binding(row.id, get_settings())


def _set_cookie(response: httpx.Response, name: str) -> dict[str, str]:
    """The attributes of the one `Set-Cookie` of `name`, its value under `""`."""
    found = [h for h in response.headers.get_list("set-cookie") if h.partition("=")[0] == name]
    assert len(found) == 1, response.headers.get_list("set-cookie")
    pair, *attributes = found[0].split(";")
    parsed = {
        key.strip().lower(): value.strip()
        for key, _, value in (part.partition("=") for part in attributes)
    }
    return parsed | {"": pair.partition("=")[2]}


def _assert_binding_cookie(cookie: dict[str, str], *, max_age: str) -> None:
    """The session cookie's lifetime and attributes, and no `Domain` (the prefix forbids one)."""
    assert "domain" not in cookie, cookie
    assert (cookie["path"], cookie["samesite"].lower(), cookie["max-age"]) == ("/", "lax", max_age)
    assert "secure" in cookie and "httponly" in cookie, cookie


def test_a_session_cookie_without_its_host_binding_is_refused(
    raw_client: TestClient, db_session: Session
) -> None:
    token, binding = _session(db_session)

    with_it = raw_client.get(
        "/api/v1/auth/session", headers={"Cookie": f"{SESSION}={token}; {BINDING}={binding}"}
    )
    alone = raw_client.get("/api/v1/auth/session", headers={"Cookie": f"{SESSION}={token}"})

    assert with_it.status_code == 200, with_it.text
    assert alone.status_code == 401
    assert alone.json()["code"] == "session_invalid"


@pytest.mark.parametrize("presented", ["anothers", "garbage", "empty", "quoted", "non-ascii"])
def test_a_binding_that_is_not_the_sessions_own_is_refused(
    raw_client: TestClient, db_session: Session, presented: str
) -> None:
    # "Matching" is the whole of it: a binding the framework made for another session is refused
    # like any other string. The value is taken as sent, so a quoted one is not the binding, and a
    # byte outside ASCII is a refusal and not a server error.
    token, own = _session(db_session)
    _, other = _session(db_session)
    value = {
        "anothers": other,
        "garbage": "0" * len(own),
        "empty": "",
        "quoted": f'"{own}"',
        "non-ascii": "é",
    }[presented]

    response = raw_client.get(
        "/api/v1/auth/session",
        headers={"Cookie": f"{SESSION}={token}; {BINDING}={value}".encode("latin-1")},
    )

    assert response.status_code == 401
    assert response.json()["code"] == "session_invalid"


def test_the_matching_binding_is_found_beside_another_value_of_its_name(
    raw_client: TestClient, db_session: Session
) -> None:
    # A nameless cookie can be spelled to read as a second binding; it takes nothing from the
    # session whose own binding is there.
    token, binding = _session(db_session)

    response = raw_client.get(
        "/api/v1/auth/session",
        headers={"Cookie": f"{BINDING}=planted; {SESSION}={token}; {BINDING}={binding}"},
    )

    assert response.status_code == 200, response.text


def test_the_binding_is_bound_to_the_sid_under_a_key_derived_from_the_signing_key(
    tmp_path: Path,
) -> None:
    here = get_settings().model_copy(update={"data_dir": tmp_path / "one"})
    rotated = get_settings().model_copy(update={"data_dir": tmp_path / "two"})
    sid, other = uuid.uuid4(), uuid.uuid4()

    assert session_binding(sid, here) == session_binding(sid, here)
    assert session_binding(sid, here) != session_binding(other, here)
    # A new signing key ends the bindings with the sessions they belong to.
    assert session_binding(sid, here) != session_binding(sid, rotated)


def test_the_binding_is_keyed_by_the_derived_binding_key_and_not_by_the_signing_key(
    tmp_path: Path,
) -> None:
    # The value for a known signing key and sid, computed by hand from RFC 5869 and RFC 2104 with
    # the label "gameframework-binding-v1": HMAC-SHA256 over the sid's text under HKDF-SHA256 of
    # the signing key (no salt, 32 bytes). A MAC under the signing key itself gives
    # 2f9efb9e289b870f24b69593ce7655174b1fb50eabf2b6b9e481ead22e0427d6 instead.
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "session-signing.key").write_bytes(bytes(range(32)))
    settings = get_settings().model_copy(update={"data_dir": data_dir})

    binding = session_binding(uuid.UUID("6f1c2a3b-4d5e-4f60-8a71-92b3c4d5e6f7"), settings)

    assert binding == "df3efbea8eaffe95b5f14692198b1f509f0698c509996adfc11cad36ce5e5979"


def test_the_binding_is_set_renewed_and_expired_where_the_session_cookie_is(
    client: TestClient, db_session: Session
) -> None:
    user = _admin(db_session)

    login = client.post(
        "/api/v1/auth/login", json={"username": user.username, "password": PASSWORD}
    )

    assert login.status_code == 200, login.text
    session, binding = _set_cookie(login, SESSION), _set_cookie(login, BINDING)
    assert session["max-age"] == MAX_AGE
    _assert_binding_cookie(binding, max_age=session["max-age"])
    # The pair the login set is the pair the API takes.
    assert client.get("/api/v1/auth/session").status_code == 200

    # The other route that issues a session: the password change's new `sid` has its own binding.
    changed = client.post(
        "/api/v1/auth/password",
        json={"old_password": PASSWORD, "new_password": "New-Passw0rd!"},
    )

    assert changed.status_code == 200, changed.text
    reissued = _set_cookie(changed, BINDING)
    _assert_binding_cookie(reissued, max_age=MAX_AGE)
    assert reissued[""] != binding[""]
    assert client.get("/api/v1/auth/session").status_code == 200

    logout = client.post("/api/v1/auth/logout")

    assert logout.status_code == 200, logout.text
    assert _set_cookie(logout, SESSION)["max-age"] == "0"
    _assert_binding_cookie(_set_cookie(logout, BINDING), max_age="0")


def test_a_renewed_session_is_renewed_with_its_binding(
    raw_client: TestClient, db_session: Session
) -> None:
    user = _admin(db_session)
    soon = datetime.now(UTC) + timedelta(hours=1)
    row = SessionModel(user_id=user.id, restricted=False, expires_at=soon)
    db_session.add(row)
    db_session.commit()
    claims = {"sid": str(row.id), "exp": int(soon.timestamp())}
    token = jwt.encode(claims, ensure_signing_key(get_settings()), algorithm="HS256")  # pyright: ignore[reportUnknownMemberType]
    binding = session_binding(row.id, get_settings())

    response = raw_client.get(
        "/api/v1/auth/session", headers={"Cookie": f"{SESSION}={token}; {BINDING}={binding}"}
    )

    assert response.status_code == 200, response.text
    assert _set_cookie(response, SESSION)["max-age"] == MAX_AGE
    renewed = _set_cookie(response, BINDING)
    _assert_binding_cookie(renewed, max_age=MAX_AGE)
    # The same `sid`, so the same binding.
    assert renewed[""] == binding
