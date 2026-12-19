"""`fix/m2-headless-host-label`: the host label a definition stores must survive
the round trip through the document the service rebuilds from its rows.

`services/definitions.py` stores `ref.get("host_label") or ref["id"]` into
`challenge.minigame_host_label` (the defaulted label) and
`existing_challenges_document` emits that column back as an explicit
`host_label`. For a minigame declaring `http.player_facing: false`, SDK
contract §3.4 check 14 refuses an *explicit* label, so a headless game imports
cleanly (the authored document carries none) and is then refused on every
validation of the rebuilt document: dry-run, publish, and the content edit a
published definition still allows.

Every minigame arrives through the drop-in directory (`POST /catalog/refresh`,
the operator's real install path) and every definition through the import
route — no service function is called.

Two post-publication `PATCH` forms are driven, because only one reads the
rebuilt document: a `PATCH` carrying `challenges` validates the incoming
challenges as authored (`_apply_whitelist_document_fields`), while one without
a `challenges` key validates the rows rebuilt into a document. A headless
definition cannot be published today, so both tests go red at the `publish`
call in their own setup, with the same check-14 message.
"""

import io
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.authoring import Challenge, EventDefinition
from gameframework.db.models.identity import Role
from gameframework.db.models.runs import EventRun
from gameframework.db.models.runtime import MinigameInstance
from gameframework.main import app
from gameframework.services.passwords import hash_password

from ..conftest import make_participation, make_team, make_user

ADMIN_PASSWORD = "Admin-Passw0rd!"
_RANGE = ">=1.0,<2.0"


@pytest.fixture
def dropin_dir(tmp_path: Path) -> Iterator[Path]:
    """A drop-in directory wired in through the settings dependency — the
    established pattern (`test_dropin.py`) for driving `POST /catalog/refresh`
    without disturbing the rest of `Settings`."""
    directory = tmp_path / "dropin"
    settings = get_settings().model_copy(update={"dropin_dir": directory})
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield directory
    finally:
        app.dependency_overrides.pop(get_settings, None)


def _login_as_admin(client: TestClient, db_session: Session) -> None:
    admin = make_user(
        db_session,
        role=Role.admin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": admin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200, response.text


def _install_from_dropin(
    client: TestClient, dropin_dir: Path, *, minigame_id: str, player_facing: bool
) -> None:
    """One minigame manifest dropped into the directory and read by the real
    refresh route. `player_facing` is written explicitly either way, so the
    manifest under test says what it means rather than leaning on the SDK
    default."""
    subdir = dropin_dir / minigame_id
    subdir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": minigame_id,
        "version": "1.0.0",
        "name": {"en": minigame_id},
        "description": {"en": f"{minigame_id} fixture"},
        "image": f"ghcr.io/example/{minigame_id}@sha256:{'c' * 64}",
        "http": {"port": 8000, "player_facing": player_facing},
        # `callback` keeps the fixture free of a flag token slot to wire: the
        # defect is independent of how a game is solved.
        "solve_mode": "callback",
        "rewards": {},
        "resources": {"cpu": "0.5", "memory": "512M"},
    }
    (subdir / "minigame.yaml").write_text(yaml.safe_dump(manifest))
    response = client.post("/api/v1/catalog/refresh")
    assert response.status_code == 200, response.text
    assert response.json()["errors"] == [], response.text


def _import(
    client: TestClient,
    *,
    minigame_id: str,
    host_label: str | None = None,
    slug: str = "label-roundtrip",
) -> httpx.Response:
    minigame: dict[str, str] = {"id": minigame_id, "version": _RANGE}
    if host_label is not None:
        minigame["host_label"] = host_label
    document: dict[str, Any] = {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": slug,
        "version": "0.1.0",
        "name": {"en": "Label round trip"},
        "story": {"en": "One continuous story."},
        "scoring": "challenge",
        "unlock_mode": "manual",
        "challenges": [
            {
                "id": "chal-a",
                "order": 1,
                "title": {"en": "A"},
                "text": {"en": "A text"},
                "minigame": minigame,
                "points": 10,
            }
        ],
    }
    return client.post(
        "/api/v1/event-definitions/import",
        files={
            "file": (
                "event.yaml",
                io.BytesIO(yaml.safe_dump(document).encode("utf-8")),
                "application/x-yaml",
            )
        },
    )


def _imported(
    client: TestClient,
    *,
    minigame_id: str,
    host_label: str | None = None,
    slug: str = "label-roundtrip",
) -> dict[str, Any]:
    response = _import(client, minigame_id=minigame_id, host_label=host_label, slug=slug)
    assert response.status_code == 201, response.text
    return response.json()


def _publish(client: TestClient, definition_id: object) -> dict[str, Any]:
    response = client.post(f"/api/v1/event-definitions/{definition_id}/publish")
    assert response.status_code == 200, response.text
    return response.json()


def _text_patch(
    client: TestClient,
    published: dict[str, Any],
    *,
    minigame_id: str,
    host_label: str | None = None,
) -> httpx.Response:
    """A published definition's content `PATCH`: only `text` differs from what
    the definition already holds, and the `minigame` reference is resent as
    authored."""
    minigame: dict[str, str] = {"id": minigame_id, "version": _RANGE}
    if host_label is not None:
        minigame["host_label"] = host_label
    return client.patch(
        f"/api/v1/event-definitions/{published['id']}",
        json={
            "challenges": [
                {
                    "id": "chal-a",
                    "order": 1,
                    "title": {"en": "A"},
                    "text": {"en": "A corrected text"},
                    "minigame": minigame,
                    "points": 10,
                }
            ]
        },
        headers={"If-Match": str(published["revision"])},
    )


def _teamed_run(client: TestClient, db_session: Session, published: dict[str, Any]) -> uuid.UUID:
    """A run of the published definition with one fully-teamed participation —
    the minimal roster a preflight passes on."""
    response = client.post(f"/api/v1/event-definitions/{published['id']}/runs")
    assert response.status_code == 201, response.text
    run_id = uuid.UUID(str(response.json()["id"]))
    run = db_session.get(EventRun, run_id)
    assert run is not None
    make_participation(db_session, run=run, team_id=make_team(db_session, run=run).id)
    return run_id


def _stored_label(db_session: Session, definition_id: object) -> str:
    return db_session.execute(
        select(Challenge.minigame_host_label).where(
            Challenge.event_definition_id == uuid.UUID(str(definition_id))
        )
    ).scalar_one()


# ---------------------------------------------------------------------------
# a headless game, no host_label authored
# ---------------------------------------------------------------------------


def test_headless_game_imported_with_no_label_stores_its_id_and_publishes(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)

    imported = _imported(client, minigame_id="headless-ssh")
    published = _publish(client, imported["id"])

    assert published["status"] == "published"
    # What is stored does not change with the fix (the column is NOT NULL and
    # unique per definition): the defaulted label is the minigame id.
    assert _stored_label(db_session, imported["id"]) == "headless-ssh"


def test_an_explicit_label_against_a_headless_game_is_refused_at_import_and_writes_nothing(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """SDK contract §3.4 check 14, the `player_facing` clause, through the
    core's import route: an explicit `host_label` names a route a headless
    game does not have, so the import answers `422 definition_invalid` naming
    the challenge, the minigame and the label, and stores nothing. The control
    is the same definition, same slug, without the label: it imports, which
    also shows the refusal left no row holding the slug."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)

    refused = _import(client, minigame_id="headless-ssh", host_label="cabin")

    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["code"] == "definition_invalid"
    assert len(body["errors"]) == 1, body["errors"]
    assert "chal-a" in body["errors"][0]
    assert "headless-ssh" in body["errors"][0]
    assert "'cabin'" in body["errors"][0]
    assert db_session.execute(select(EventDefinition)).scalars().all() == []
    assert db_session.execute(select(Challenge)).scalars().all() == []

    imported = _imported(client, minigame_id="headless-ssh")

    assert _stored_label(db_session, imported["id"]) == "headless-ssh"
    assert len(db_session.execute(select(EventDefinition)).scalars().all()) == 1


def test_headless_game_dry_run_reports_no_errors(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)
    imported = _imported(client, minigame_id="headless-ssh")

    response = client.post(f"/api/v1/event-definitions/{imported['id']}/dry-run")

    assert response.status_code == 200, response.text
    assert response.json()["errors"] == []


def test_headless_game_text_only_patch_after_publication_is_accepted(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)
    imported = _imported(client, minigame_id="headless-ssh")
    published = _publish(client, imported["id"])

    response = _text_patch(client, published, minigame_id="headless-ssh")

    assert response.status_code == 200, response.text
    assert response.json()["challenges"][0]["text"] == {"en": "A corrected text"}
    assert _stored_label(db_session, imported["id"]) == "headless-ssh"


def test_headless_game_patch_without_challenges_after_publication_is_accepted(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """The `PATCH` form that validates the document rebuilt from the rows: no
    `challenges` key, so `current_challenges` is what check 14 reads."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)
    imported = _imported(client, minigame_id="headless-ssh")
    published = _publish(client, imported["id"])

    response = client.patch(
        f"/api/v1/event-definitions/{published['id']}",
        json={"name": {"en": "Renamed"}},
        headers={"If-Match": str(published["revision"])},
    )

    assert response.status_code == 200, response.text
    assert response.json()["name"] == {"en": "Renamed"}


def test_headless_game_patch_without_challenges_on_a_draft_is_accepted(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """The draft branch overlays the rows rebuilt into a document on whatever
    the `PATCH` sets, so a draft edit that sets no `challenges` is validated
    against the rebuilt document too."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)
    imported = _imported(client, minigame_id="headless-ssh")

    response = client.patch(
        f"/api/v1/event-definitions/{imported['id']}",
        json={"name": {"en": "Renamed"}},
        headers={"If-Match": str(imported["revision"])},
    )

    assert response.status_code == 200, response.text
    assert response.json()["name"] == {"en": "Renamed"}


def test_headless_game_preflight_passes_and_its_instance_has_no_hostname(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """data-model.md §3.15: hostname is null for a game with no web surface."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="headless-ssh", player_facing=False)
    imported = _imported(client, minigame_id="headless-ssh")
    published = _publish(client, imported["id"])
    run_id = _teamed_run(client, db_session, published)

    response = client.post(f"/api/v1/runs/{run_id}/preflight")

    assert response.status_code == 200, response.text
    assert response.json()["passed"] is True, response.json()["errors"]
    instance = db_session.execute(
        select(MinigameInstance).where(
            MinigameInstance.event_run_id == run_id,
            MinigameInstance.minigame_id == "headless-ssh",
        )
    ).scalar_one()
    assert instance.hostname is None


# ---------------------------------------------------------------------------
# the neighbours: a game with a web surface must not change
# ---------------------------------------------------------------------------


def test_player_facing_game_keeps_an_authored_label_that_differs_from_its_id(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """The negative: a fix that dropped `host_label` from the rebuilt document
    unconditionally would still turn the headless tests green. An authored
    label that is not the id is the one a rebuilt document must keep — here
    through every leg of the same round trip, with the stored column and the
    content edit (which compares the resent reference against the stored one)
    as the witnesses."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="web-game", player_facing=True)

    imported = _imported(client, minigame_id="web-game", host_label="portal")
    assert _stored_label(db_session, imported["id"]) == "portal"

    dry_run = client.post(f"/api/v1/event-definitions/{imported['id']}/dry-run")
    assert dry_run.status_code == 200, dry_run.text
    assert dry_run.json()["errors"] == []

    published = _publish(client, imported["id"])
    response = _text_patch(client, published, minigame_id="web-game", host_label="portal")

    assert response.status_code == 200, response.text
    assert response.json()["challenges"][0]["text"] == {"en": "A corrected text"}
    assert response.json()["challenges"][0]["minigame"]["host_label"] == "portal"
    assert _stored_label(db_session, imported["id"]) == "portal"


def test_player_facing_game_with_no_label_still_resolves_to_its_id_at_the_preflight(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="web-game", player_facing=True)
    imported = _imported(client, minigame_id="web-game")
    published = _publish(client, imported["id"])
    run_id = _teamed_run(client, db_session, published)

    response = client.post(f"/api/v1/runs/{run_id}/preflight")

    assert response.status_code == 200, response.text
    assert response.json()["passed"] is True, response.json()["errors"]
    instance = db_session.execute(
        select(MinigameInstance).where(
            MinigameInstance.event_run_id == run_id, MinigameInstance.minigame_id == "web-game"
        )
    ).scalar_one()
    assert instance.hostname == f"web-game.{get_settings().event_domain}"


def test_a_default_label_is_absent_from_the_api_document_and_an_authored_one_is_present(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """The responses serve the event.yaml-shaped document, where `host_label`
    is optional and defaults to the minigame id: absent when it is the default,
    present when it is not."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="web-game", player_facing=True)
    imported = _imported(client, minigame_id="web-game")

    fetched = client.get(f"/api/v1/event-definitions/{imported['id']}")

    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["challenges"][0]["minigame"] == {"id": "web-game", "version": _RANGE}
    assert _stored_label(db_session, imported["id"]) == "web-game"

    authored = _imported(client, minigame_id="web-game", host_label="portal", slug="with-label")
    fetched = client.get(f"/api/v1/event-definitions/{authored['id']}")
    assert fetched.json()["challenges"][0]["minigame"] == {
        "id": "web-game",
        "version": _RANGE,
        "host_label": "portal",
    }


def test_an_explicit_label_equal_to_the_id_is_the_same_structure_as_an_omitted_one(
    client: TestClient, db_session: Session, dropin_dir: Path
) -> None:
    """The whitelist compares *effective* labels (absent means the id) on both
    sides, so neither direction of the spelling difference is a structural
    change. Both directions, in one test, over two definitions."""
    _login_as_admin(client, db_session)
    _install_from_dropin(client, dropin_dir, minigame_id="web-game", player_facing=True)

    # stored from an explicit label == id; the edit omits it
    explicit = _imported(client, minigame_id="web-game", host_label="web-game")
    published = _publish(client, explicit["id"])
    omitted_edit = _text_patch(client, published, minigame_id="web-game")
    assert omitted_edit.status_code == 200, omitted_edit.text
    assert _stored_label(db_session, explicit["id"]) == "web-game"

    # stored from an omitted label; the edit spells it out
    omitted = _imported(client, minigame_id="web-game", slug="omitted")
    published = _publish(client, omitted["id"])
    explicit_edit = _text_patch(client, published, minigame_id="web-game", host_label="web-game")
    assert explicit_edit.status_code == 200, explicit_edit.text
    assert _stored_label(db_session, omitted["id"]) == "web-game"
