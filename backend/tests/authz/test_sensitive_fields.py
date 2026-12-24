"""M2-Task-Plan.md Task 18 Step 3 (api-surface.md §2.17, the sensitive-
field rule at the foot of the table): "responses never carry another
user's `username`/`display_name`/`email` to non-staff except where a
feature requires it... Every staff route that reads or changes another
person's data appears in the audit log per the ✅ column."

Reuses Step 2's own scenarios (`tests.authz.test_generated.SCENARIOS`)
rather than building a second set of fixtures for the same routes — a
route's response shape does not change between "is this call allowed"
and "does this response leak PII." Local `_login`/`_make_actor` are
small, standalone copies rather than imports from `test_generated.py`:
conftest.py's own module docstring is explicit that test modules do not
import helpers from one another (only from conftest.py), so an unrelated
suite's change cannot silently break this one.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gameframework.db.models.identity import Role, User
from gameframework.services.passwords import hash_password

from ..conftest import make_user
from .matrix import MATRIX, MatrixRow, RouteContext
from .test_generated import SCENARIOS

_FORBIDDEN_KEYS = frozenset({"username", "display_name", "email"})

ACTIVE_ROWS = [row for row in MATRIX if row.skip_milestone is None and row.generatable]
_NON_STAFF_REACHABLE_ROWS = [row for row in ACTIVE_ROWS if Role.player in row.roles]


def _login(client: TestClient, user: User, password: str) -> None:
    response = client.post(
        "/api/v1/auth/login", json={"username": user.username, "password": password}
    )
    assert response.status_code == 200, response.text


def _make_actor(db: Session, role: Role) -> tuple[User, str]:
    username = f"{role.value}-{uuid.uuid4().hex[:8]}"
    password = username if role is Role.player else f"Fixture-{uuid.uuid4().hex[:8]}!"
    user = make_user(
        db,
        username=username,
        role=role,
        must_change_password=False,
        password_hash=hash_password(password),
    )
    return user, password


def _call(client: TestClient, row: MatrixRow, context: RouteContext) -> httpx.Response:
    """Standalone copy of `test_generated.py`'s own helper — small enough
    that duplicating it here is cheaper than importing a private name
    across test modules (conftest.py's own rule: helpers live in one
    place, and that place is conftest.py, not another test file)."""
    path, body = row.route.build(context)
    headers = {"If-Match": str(context.revision)} if context.revision is not None else None
    return client.request(  # type: ignore[arg-type]
        row.route.method, f"/api/v1{path}", json=body, headers=headers
    )


# The one exception to the rule (api-surface.md §2.17, the sensitive-field rule): the team roster of
# `GET /dashboard/player` serves `username` and `display_name` to the team's own members, and no
# other personal field. It is an exact place in an exact route's body: a path of typed components,
# so a key that merely spells `team.roster` cannot stand in for the place.
_ROSTER_ROW = "dashboard_player"
_ROSTER_NAME_KEYS = frozenset({"username", "display_name"})

_Path = tuple[str | int, ...]


def _is_roster_name(row: str | None, path: _Path) -> bool:
    return (
        row == _ROSTER_ROW
        and len(path) == 4
        and path[0] == "team"
        and path[1] == "roster"
        and isinstance(path[2], int)
        and path[3] in _ROSTER_NAME_KEYS
    )


def _walk(value: object, path: _Path, row: str | None) -> list[_Path]:
    found: list[_Path] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            here = (*path, key)
            if key in _FORBIDDEN_KEYS and not _is_roster_name(row, here):
                found.append(here)
            found.extend(_walk(sub, here, row))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_walk(item, (*path, index), row))
    return found


def _printable(path: _Path) -> str:
    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else (f".{part}" if text else part)
    return text


def _find_forbidden_keys(value: object, row: str | None = None) -> list[str]:
    """Recursively walks a JSON-decoded response body for any of
    `_FORBIDDEN_KEYS` at any nesting depth — a structural scan against
    the actual body shape, not a check against today's known route list,
    so a field nested inside a future aggregate response is caught the
    same way a top-level one is. `row` is the matrix row whose body this
    is: the roster exception above applies to that row's body alone."""
    return [_printable(path) for path in _walk(value, (), row)]


def test_scanner_detects_pii_in_a_known_leaking_body() -> None:
    """Proof the scanner is not toothless (Working-Agreement: "an
    implementation ignoring the condition entirely passes") before it is
    trusted against real responses below — nested, not only top-level."""
    leaking = {"id": "x", "username": "alice", "nested": {"display_name": "Alice A"}}

    found = _find_forbidden_keys(leaking)

    assert set(found) == {"username", "nested.display_name"}


@pytest.mark.parametrize(
    "row", _NON_STAFF_REACHABLE_ROWS, ids=[row.name for row in _NON_STAFF_REACHABLE_ROWS]
)
def test_no_pii_served_to_non_staff(
    row: MatrixRow, client: TestClient, db_session: Session
) -> None:
    scenario = SCENARIOS[row.name](db_session)
    actor, password = scenario.allowed[Role.player]
    _login(client, actor, password)

    response = _call(client, row, scenario.context)

    assert response.status_code < 300, response.text
    leaked = _find_forbidden_keys(response.json(), row.name)
    assert leaked == [], f"{row.name} response carries PII key(s): {leaked}"


def _roster_body(**more: object) -> dict[str, object]:
    entry = {"user_id": "u", "username": "anna", "display_name": "Anna A", "is_captain": True}
    return {"team": {"id": "t", "name": "n", "roster": [dict(entry), dict(entry)]}, **more}


def test_the_roster_names_pass_in_the_dashboards_roster_and_nowhere_else() -> None:
    assert _find_forbidden_keys(_roster_body(), _ROSTER_ROW) == []

    elsewhere = _roster_body(
        event={"username": "x"},
        challenges=[{"display_name": "y"}],
        team_name={"username": "z"},
    )
    elsewhere["team"]["username"] = "w"  # type: ignore[index]
    elsewhere["team"]["roster"][0]["extra"] = {"username": "v"}  # type: ignore[index]

    assert set(_find_forbidden_keys(elsewhere, _ROSTER_ROW)) == {
        "event.username",
        "challenges[0].display_name",
        "team_name.username",
        "team.username",
        "team.roster[0].extra.username",
    }


def test_the_same_roster_under_another_row_is_refused() -> None:
    leaked = _find_forbidden_keys(_roster_body(), "challenges_list")

    assert leaked == [
        f"team.roster[{index}].{key}" for index in (0, 1) for key in ("username", "display_name")
    ]
    assert _find_forbidden_keys(_roster_body()) == leaked


def test_a_key_that_spells_the_roster_path_is_not_the_place() -> None:
    """Both of these print as `team.roster[0].username`, and neither is the roster."""
    impostor = {"team.roster": [{"username": "a"}], "team": {"roster[0]": {"username": "b"}}}

    assert _find_forbidden_keys(impostor, _ROSTER_ROW) == ["team.roster[0].username"] * 2


def test_email_is_refused_in_the_roster_too() -> None:
    body = _roster_body()
    body["team"]["roster"][1]["email"] = "anna@example.test"  # type: ignore[index]

    assert _find_forbidden_keys(body, _ROSTER_ROW) == ["team.roster[1].email"]


def test_export_is_the_named_exception_and_does_carry_pii(
    client: TestClient, db_session: Session
) -> None:
    """The one deliberate, audited opening (api-surface.md §2.4/§2.17):
    admin-only, and it *does* serve `username`/`display_name`/`email` —
    proven directly so the negative claim above is read against a real
    positive case, not an accidental absence of one."""
    target, _pw = _make_actor(db_session, Role.player)
    admin, admin_pw = _make_actor(db_session, Role.admin)
    _login(client, admin, admin_pw)

    response = client.get(f"/api/v1/users/{target.id}/export")

    assert response.status_code == 200, response.text
    leaked = set(_find_forbidden_keys(response.json()))
    assert {"username", "display_name", "email"} <= leaked


def test_users_erase_is_the_second_named_exception_but_its_own_response_carries_no_pii(
    client: TestClient, db_session: Session
) -> None:
    """`DELETE /users/{id}` follows the export as the other named admin-
    only opening (api-surface.md §2.17) — but the opening is the *access*
    the role gate grants, not this route's own payload, which is `{}`."""
    target, _pw = _make_actor(db_session, Role.player)
    admin, admin_pw = _make_actor(db_session, Role.admin)
    _login(client, admin, admin_pw)

    response = client.delete(f"/api/v1/users/{target.id}")

    assert response.status_code == 200, response.text
    assert _find_forbidden_keys(response.json()) == []
