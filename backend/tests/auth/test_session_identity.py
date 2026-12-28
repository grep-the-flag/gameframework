"""`GET /auth/session` names the caller (api-surface.md §2.2; M4-Task-Plan.md Task 9 Step 2, Q5).

The route carries the caller's own `username`, `display_name` and `preferred_language`, a restricted
session included. It is no row of §2.17, so the generated sensitive-field scan does not read it:
these tests are its own.
"""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from ..conftest import make_user, sign_in_directly


def test_the_session_names_its_own_caller_and_no_other(
    client: TestClient, db_session: Session
) -> None:
    """Two accounts in one test, so that a route answering a fixed or a first-row value fails one of
    them: each reads their own three fields, and the other's appear nowhere in the answer."""
    ada = make_user(
        db_session, username="ada-lovelace", display_name="Ada", preferred_language="en"
    )
    grace = make_user(
        db_session, username="grace-hopper", display_name="Grace", preferred_language="de"
    )

    sign_in_directly(client, db_session, ada)
    ada_read = client.get("/api/v1/auth/session")
    sign_in_directly(client, db_session, grace)
    grace_read = client.get("/api/v1/auth/session")

    assert ada_read.status_code == 200, ada_read.text
    assert grace_read.status_code == 200, grace_read.text
    assert (ada_read.json()["username"], ada_read.json()["display_name"]) == ("ada-lovelace", "Ada")
    assert ada_read.json()["preferred_language"] == "en"
    assert (grace_read.json()["username"], grace_read.json()["display_name"]) == (
        "grace-hopper",
        "Grace",
    )
    assert grace_read.json()["preferred_language"] == "de"
    assert ada_read.json()["user_id"] == str(ada.id)
    assert grace_read.json()["user_id"] == str(grace.id)
    # An id is random hex and can spell "ada": the caller's own is set aside before the search.
    assert "grace" not in ada_read.text.lower().replace(str(ada.id), "")
    assert "ada" not in grace_read.text.lower().replace(str(grace.id), "")


def test_a_restricted_session_reads_the_same_three_fields(
    client: TestClient, db_session: Session
) -> None:
    """A session held while `must_change_password` is true is restricted to three routes, and this
    is one of them: the forced change's own page shows who is changing the password."""
    user = make_user(
        db_session,
        username="forced-change",
        display_name="Forced Change",
        preferred_language="fr",
        must_change_password=True,
    )
    sign_in_directly(client, db_session, user)

    response = client.get("/api/v1/auth/session")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["must_change_password"] is True
    assert body["username"] == "forced-change"
    assert body["display_name"] == "Forced Change"
    assert body["preferred_language"] == "fr"


def test_an_account_with_no_display_name_serves_null(
    client: TestClient, db_session: Session
) -> None:
    """`display_name` is nullable (data-model.md §3.1): the answer says so, and the client renders
    a missing field as a missing rendering, never a default."""
    user = make_user(db_session, username="nameless", display_name=None)
    sign_in_directly(client, db_session, user)

    response = client.get("/api/v1/auth/session")

    assert response.status_code == 200, response.text
    assert response.json()["display_name"] is None
    assert response.json()["username"] == "nameless"
