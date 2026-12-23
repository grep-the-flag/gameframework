"""M4 Task 5: a placeholder outside `story` and `challenges[].text` is refused,
and the theme reference is validated where it is written (sdk-contract-v1.md
§3.1 `theme`, §3.4 check 13; api-surface.md §2.6; Q29).

Three places read a definition's content: the import, the dry-run and a text
edit after publication. All three run the SDK's one pipeline, so each is bound
here by a case of its own. The theme is different: only the import hands it to
the pipeline, and a value already stored outside the grammar is left alone by
every later pass (Q29, point 4) — the legacy tests below bind that, reloading
the row each time, so a pass that "repaired" the value would fail them.

A dry-run or a text edit cannot meet a placeholder in a name or a title through
the import, which now refuses one; the tests that need such a definition write
the legacy row directly, as it would have been stored before the check existed.
"""

import io
import uuid
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from gameframework.db.models.authoring import Challenge, EventDefinition
from gameframework.db.models.identity import Role, User
from gameframework.services.passwords import hash_password

from ..conftest import (
    make_installed_artifact,
    make_minigame_manifest,
    make_user,
)

ADMIN_PASSWORD = "Admin-Passw0rd!"
MINIGAME = "mini-t5"
CHALLENGE = "chal-t5"
DEFINITION_SLUG = "t5-heist"


def _login_as_admin(client: TestClient, db_session: Session) -> User:
    admin = make_user(
        db_session,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return admin


def _stage_minigame(db_session: Session) -> None:
    make_installed_artifact(
        db_session,
        artifact_id=MINIGAME,
        version="1.0.0",
        manifest=make_minigame_manifest(MINIGAME),
        image_digest="sha256:" + "5" * 64,
    )


def _challenge(**overrides: object) -> dict[str, Any]:
    challenge: dict[str, Any] = {
        "id": CHALLENGE,
        "order": 1,
        "title": {"en": "The Vault", "de": "Der Tresor"},
        "text": {"en": "Open it.", "de": "Oeffne ihn."},
        "minigame": {"id": MINIGAME, "version": ">=1.0,<2.0"},
        "points": 10,
    }
    challenge.update(overrides)
    return challenge


def _document(**overrides: object) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": DEFINITION_SLUG,
        "version": "0.1.0",
        "name": {"en": "The Heist", "de": "Der Coup"},
        "story": {"en": "One continuous story.", "de": "Eine Geschichte."},
        "scoring": "challenge",
        "unlock_mode": "manual",
        "challenges": [_challenge()],
    }
    document.update(overrides)
    return document


def _import(client: TestClient, document: dict[str, Any]) -> httpx.Response:
    raw = yaml.safe_dump(document).encode("utf-8")
    return client.post(
        "/api/v1/event-definitions/import",
        files={"file": ("event.yaml", io.BytesIO(raw), "application/x-yaml")},
    )


def _imported(client: TestClient, db_session: Session) -> dict[str, Any]:
    """A valid imported draft with one installed minigame and its pins."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    response = _import(client, _document())
    assert response.status_code == 201, response.text
    return response.json()


def _published(client: TestClient, db_session: Session) -> dict[str, Any]:
    draft = _imported(client, db_session)
    response = client.post(f"/api/v1/event-definitions/{draft['id']}/publish")
    assert response.status_code == 200, response.text
    return response.json()


def _definition_count(db_session: Session) -> int:
    return db_session.execute(select(func.count()).select_from(EventDefinition)).scalar_one()


def _challenge_count(db_session: Session) -> int:
    return db_session.execute(select(func.count()).select_from(Challenge)).scalar_one()


def _row(db_session: Session, definition_id: str) -> EventDefinition:
    db_session.expire_all()
    row = db_session.get(EventDefinition, uuid.UUID(definition_id))
    assert row is not None
    return row


def _challenge_row(db_session: Session, definition_id: str) -> Challenge:
    db_session.expire_all()
    return db_session.execute(
        select(Challenge).where(Challenge.event_definition_id == uuid.UUID(definition_id))
    ).scalar_one()


def _errors(response: httpx.Response) -> list[str]:
    body = response.json()
    assert body["code"] == "definition_invalid", response.text
    return body["errors"]


def _refused_with(errors: list[str], path: str) -> bool:
    return any(error.startswith(f"{path}:") for error in errors)


# ---------------------------------------------------------------------------
# the import: a placeholder in the event name or a challenge title
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "de"])
def test_import_refuses_a_placeholder_in_the_event_name_in_any_language(
    client: TestClient, db_session: Session, language: str
) -> None:
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    other = "de" if language == "en" else "en"
    name = {"en": "The Heist", "de": "Der Coup", language: "The {{team.handle}} Heist"}

    response = _import(client, _document(name=name))

    assert response.status_code == 422, response.text
    errors = _errors(response)
    assert _refused_with(errors, f"name/{language}"), errors
    assert not _refused_with(errors, f"name/{other}"), errors
    assert _definition_count(db_session) == 0
    assert _challenge_count(db_session) == 0


@pytest.mark.parametrize("language", ["en", "de"])
def test_import_refuses_a_placeholder_in_a_challenge_title_in_any_language(
    client: TestClient, db_session: Session, language: str
) -> None:
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    other = "de" if language == "en" else "en"
    title = {"en": "The Vault", "de": "Der Tresor", language: "{{minigame.port}} Vault"}

    response = _import(client, _document(challenges=[_challenge(title=title)]))

    assert response.status_code == 422, response.text
    errors = _errors(response)
    assert _refused_with(errors, f"challenges/{CHALLENGE}/title/{language}"), errors
    assert not _refused_with(errors, f"challenges/{CHALLENGE}/title/{other}"), errors
    assert _definition_count(db_session) == 0
    assert _challenge_count(db_session) == 0


@pytest.mark.parametrize("opener", ["{{player.handle}}", "{{unknown}}", "{{ team.handle }}", "{{x"])
@pytest.mark.parametrize("field", ["name", "title"])
def test_import_refuses_every_opener_whether_or_not_it_is_well_formed(
    client: TestClient, db_session: Session, field: str, opener: str
) -> None:
    """`{{` always opens a placeholder and the contract defines no escape
    (§3.2), so a well-formed one, an unknown one, one with whitespace and an
    unterminated one are refused alike in these two fields."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    if field == "name":
        document = _document(name={"en": f"The {opener} Heist"})
        path = "name/en"
    else:
        document = _document(challenges=[_challenge(title={"en": f"A {opener} Vault"})])
        path = f"challenges/{CHALLENGE}/title/en"

    response = _import(client, document)

    assert response.status_code == 422, response.text
    assert _refused_with(_errors(response), path)
    assert _definition_count(db_session) == 0


def test_import_answers_the_sdk_error_for_a_placeholder_utf8_cannot_encode(
    client: TestClient, db_session: Session
) -> None:
    """A YAML escape (`"\\uD800"`) builds an unpaired surrogate. The SDK writes it
    out in its error, so the JSON answer still reaches the caller as the `422`
    and not as a failure to serialize it."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    document = _document(challenges=[_challenge(title={"en": "{{\ud800}}"})])

    response = _import(client, document)

    assert response.status_code == 422, response.text
    errors = _errors(response)
    assert _refused_with(errors, f"challenges/{CHALLENGE}/title/en"), errors
    assert "\\ud800" in errors[0]
    assert _definition_count(db_session) == 0
    assert _challenge_count(db_session) == 0


def test_import_accepts_a_closing_brace_pair_alone_in_a_name_and_a_title(
    client: TestClient, db_session: Session
) -> None:
    """The negative case of the rule: a lone `}}` opens nothing, so the rule
    is on the opener and not on the braces."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    document = _document(
        name={"en": "Closing }} only"},
        challenges=[_challenge(title={"en": "Also }} only"})],
    )

    response = _import(client, document)

    assert response.status_code == 201, response.text


def test_import_accepts_placeholders_in_the_story_and_in_a_challenge_text(
    client: TestClient, db_session: Session
) -> None:
    """The positive control: the same kind of placeholder that is refused in a
    name or a title stays valid where the contract allows it."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    document = _document(
        story={"en": "Hello {{player.handle}}", "de": "Hallo {{player.handle}}"},
        challenges=[_challenge(text={"en": "Team {{team.handle}}", "de": "Team {{team.handle}}"})],
    )

    response = _import(client, document)

    assert response.status_code == 201, response.text


# ---------------------------------------------------------------------------
# the dry-run and a text edit: legacy rows written before the check existed
# ---------------------------------------------------------------------------


def test_dry_run_names_a_placeholder_in_the_name_and_in_a_title(
    client: TestClient, db_session: Session
) -> None:
    imported = _imported(client, db_session)
    clean = client.post(f"/api/v1/event-definitions/{imported['id']}/dry-run")
    assert clean.status_code == 200, clean.text
    assert clean.json()["errors"] == []

    challenge = _challenge_row(db_session, imported["id"])
    row = _row(db_session, imported["id"])
    row.name = {"en": "The Heist", "de": "Der {{team.handle}} Coup"}
    challenge.title = {"en": "{{minigame.port}} Vault", "de": "Der Tresor"}
    db_session.commit()

    response = client.post(f"/api/v1/event-definitions/{imported['id']}/dry-run")

    assert response.status_code == 200, response.text
    errors = response.json()["errors"]
    assert _refused_with(errors, "name/de"), errors
    assert _refused_with(errors, f"challenges/{CHALLENGE}/title/en"), errors
    assert not _refused_with(errors, "name/en"), errors
    assert not _refused_with(errors, f"challenges/{CHALLENGE}/title/de"), errors


def test_text_edit_refuses_a_placeholder_added_to_the_name(
    client: TestClient, db_session: Session
) -> None:
    published = _published(client, db_session)

    response = client.patch(
        f"/api/v1/event-definitions/{published['id']}",
        json={"name": {"en": "The Heist", "de": "Der {{team.handle}} Coup"}},
        headers={"If-Match": str(published["revision"])},
    )

    assert response.status_code == 422, response.text
    errors = _errors(response)
    assert _refused_with(errors, "name/de"), errors
    unchanged = _row(db_session, published["id"])
    assert unchanged.revision == published["revision"]
    assert unchanged.name == {"en": "The Heist", "de": "Der Coup"}


def test_text_edit_refuses_a_placeholder_added_to_a_title(
    client: TestClient, db_session: Session
) -> None:
    published = _published(client, db_session)

    response = client.patch(
        f"/api/v1/event-definitions/{published['id']}",
        json={"challenges": [_challenge(title={"en": "{{minigame.port}} Vault", "de": "Tresor"})]},
        headers={"If-Match": str(published["revision"])},
    )

    assert response.status_code == 422, response.text
    errors = _errors(response)
    assert _refused_with(errors, f"challenges/{CHALLENGE}/title/en"), errors
    unchanged = _row(db_session, published["id"])
    assert unchanged.revision == published["revision"]
    assert _challenge_row(db_session, published["id"]).title == {
        "en": "The Vault",
        "de": "Der Tresor",
    }


def test_text_edit_that_adds_a_placeholder_to_a_text_is_accepted_beside_the_refusals(
    client: TestClient, db_session: Session
) -> None:
    """The valid control for the two refusals above, on the same fixture, pins
    and revision: only the field differs."""
    published = _published(client, db_session)

    response = client.patch(
        f"/api/v1/event-definitions/{published['id']}",
        json={
            "story": {"en": "Hello {{player.handle}}", "de": "Hallo {{player.handle}}"},
            "challenges": [_challenge(text={"en": "Team {{team.handle}}", "de": "Team"})],
        },
        headers={"If-Match": str(published["revision"])},
    )

    assert response.status_code == 200, response.text
    assert _challenge_row(db_session, published["id"]).text == {
        "en": "Team {{team.handle}}",
        "de": "Team",
    }


def test_text_edit_is_refused_while_a_stored_title_still_carries_a_placeholder(
    client: TestClient, db_session: Session
) -> None:
    """A text edit validates the whole document (api-surface.md §2.6), so a
    legacy title with a placeholder stops an unrelated edit until it is fixed.
    Only the theme is grandfathered (Q29, point 4)."""
    published = _published(client, db_session)
    challenge = _challenge_row(db_session, published["id"])
    challenge.title = {"en": "Legacy {{team.handle}}", "de": "Der Tresor"}
    db_session.commit()

    response = client.patch(
        f"/api/v1/event-definitions/{published['id']}",
        json={"name": {"en": "The Heist", "de": "Der Coup II"}},
        headers={"If-Match": str(published["revision"])},
    )

    assert response.status_code == 422, response.text
    assert _refused_with(_errors(response), f"challenges/{CHALLENGE}/title/en")
    assert _row(db_session, published["id"]).name == {"en": "The Heist", "de": "Der Coup"}


# ---------------------------------------------------------------------------
# the theme at the import
# ---------------------------------------------------------------------------

_INVALID_THEMES: list[object] = [
    "Bad Theme",
    "",
    "default\n",
    "x",
    "-ab",
    "UPPER",
    "a" * 64,
    "midnight\x00blue",
    "thème",
    0,
    False,
    [],
    {},
    {"en": "midnight"},
    None,
]


@pytest.mark.parametrize("theme", _INVALID_THEMES, ids=[repr(theme) for theme in _INVALID_THEMES])
def test_import_refuses_a_theme_outside_the_grammar_and_persists_nothing(
    client: TestClient, db_session: Session, theme: object
) -> None:
    """Every value is refused with the SDK's own `422` and no row is left
    behind. A value the database cannot hold (a mapping, a NUL) must meet the
    SDK first and never the session's flush; the valid import afterwards, on the
    same slug, shows the session is usable and nothing of the first one stayed."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)

    response = _import(client, _document(theme=theme))

    assert response.status_code == 422, response.text
    assert _refused_with(_errors(response), "theme")
    assert _definition_count(db_session) == 0
    assert _challenge_count(db_session) == 0

    recovered = _import(client, _document())
    assert recovered.status_code == 201, recovered.text


def test_the_theme_stays_off_the_pending_row_until_validation_has_passed(
    client: TestClient, db_session: Session
) -> None:
    """PLAN-001's order. A well-formed theme next to a placeholder in a title:
    the schema passes, so the pipeline resolves the challenge's minigame, and
    that query autoflushes the pending row. The row must not carry the theme
    yet, whatever the refusal that follows; the final state alone, after a
    rollback, would not show it."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    on_flush: list[str | None] = []

    def record(session: Session, flush_context: object, instances: object) -> None:
        on_flush.extend(
            row.theme_ref
            for row in (*session.new, *session.dirty)
            if isinstance(row, EventDefinition)
        )

    document = _document(
        theme="midnight-heist",
        challenges=[_challenge(title={"en": "The {{ Vault", "de": "Der Tresor"})],
    )
    event.listen(Session, "before_flush", record)
    try:
        response = _import(client, document)
    finally:
        event.remove(Session, "before_flush", record)

    assert response.status_code == 422, response.text
    assert _refused_with(_errors(response), f"challenges/{CHALLENGE}/title/en")
    assert on_flush, "no flush saw the pending row, so the order was not observed"
    assert on_flush == [None] * len(on_flush)
    assert _definition_count(db_session) == 0


@pytest.mark.parametrize(
    ("authored", "stored"),
    [
        (None, None),
        ("default", "default"),
        ("midnight-heist", "midnight-heist"),
        ("ab", "ab"),
        ("ab-", "ab-"),
        ("a" * 63, "a" * 63),
    ],
    ids=["omitted", "default", "custom", "two-characters", "trailing-hyphen", "sixty-three"],
)
def test_import_accepts_a_well_formed_theme_and_stores_it_after_validation(
    client: TestClient, db_session: Session, authored: str | None, stored: str | None
) -> None:
    """The import's response does not carry `theme_ref`, so the stored value is
    read back from the row: a theme that validates but is never assigned would
    pass a status assertion alone."""
    _login_as_admin(client, db_session)
    _stage_minigame(db_session)
    document = _document() if authored is None else _document(theme=authored)

    response = _import(client, document)

    assert response.status_code == 201, response.text
    assert _row(db_session, response.json()["id"]).theme_ref == stored


# ---------------------------------------------------------------------------
# a theme already stored outside the grammar is left alone (Q29, point 4)
# ---------------------------------------------------------------------------


def test_a_stored_theme_outside_the_grammar_survives_every_later_pass(
    client: TestClient, db_session: Session
) -> None:
    imported = _imported(client, db_session)
    definition_id = imported["id"]
    row = _row(db_session, definition_id)
    row.theme_ref = "Old Theme"
    db_session.commit()

    dry_run = client.post(f"/api/v1/event-definitions/{definition_id}/dry-run")
    assert dry_run.status_code == 200, dry_run.text
    assert dry_run.json()["errors"] == []
    assert _row(db_session, definition_id).theme_ref == "Old Theme"

    draft_edit = client.patch(
        f"/api/v1/event-definitions/{definition_id}",
        json={"name": {"en": "The Heist", "de": "Der Coup II"}},
        headers={"If-Match": str(_row(db_session, definition_id).revision)},
    )
    assert draft_edit.status_code == 200, draft_edit.text
    assert _row(db_session, definition_id).theme_ref == "Old Theme"

    published = client.post(f"/api/v1/event-definitions/{definition_id}/publish")
    assert published.status_code == 200, published.text
    assert _row(db_session, definition_id).theme_ref == "Old Theme"

    text_edit = client.patch(
        f"/api/v1/event-definitions/{definition_id}",
        json={"story": {"en": "A revised story.", "de": "Eine neue Geschichte."}},
        headers={"If-Match": str(published.json()["revision"])},
    )
    assert text_edit.status_code == 200, text_edit.text
    assert _row(db_session, definition_id).theme_ref == "Old Theme"


def test_a_theme_in_a_definition_patch_body_writes_nothing(
    client: TestClient, db_session: Session
) -> None:
    """`theme` is an import-time field only: the definition PATCH has no field
    for it, so a body that names one cannot reach the pipeline or the row."""
    imported = _imported(client, db_session)
    definition_id = imported["id"]

    response = client.patch(
        f"/api/v1/event-definitions/{definition_id}",
        json={"theme": "Bad Theme", "name": {"en": "The Heist", "de": "Der Coup II"}},
        headers={"If-Match": str(_row(db_session, definition_id).revision)},
    )

    assert response.status_code == 200, response.text
    assert _row(db_session, definition_id).theme_ref is None
