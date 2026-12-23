"""M2-Task-Plan.md Task 14 Step 2: `PATCH /runs/{id}` — the run-operational
whitelist (api-surface.md §2.6, §1, §2.17; data-model.md §3.9).

Step 2a, per Daniel's redirect after the gamemaster-hash question: in M2 no
field of this whitelist is an input to `compute_config_hash` (M2-Task-Plan.md
Task 13; `services/preflight.py`) — a preflight validates none of them, the
same principle that lets a post-publication content fix skip a re-preflight.
The tests below bind that as the property it is: with a passed preflight in
place, every whitelist `PATCH` the route accepts leaves the recorded hash
unchanged and `start` still succeeds. `services/preflight.py` itself is not
touched by this task; only mutation-tested and reverted (see the Step 2
report).
"""

import json
import uuid
from importlib.resources import files
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.api.runs import PatchRunRequest
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.main import create_app
from gameframework.services.passwords import hash_password
from gameframework.services.runs import PATCH_WHITELIST_FIELDS, FieldNotWhitelistedError, patch_run

from ..conftest import (
    StartJobs,
    make_event_run,
    make_installed_artifact,
    make_minigame_manifest,
    make_participation,
    make_team,
    make_user,
)


def test_patch_request_fields_match_the_whitelist() -> None:
    """Task 10's finding, mirrored (Working-Agreement.md): two hand-
    written lists for one field set are a divergence on a timer.
    `PatchRunRequest`'s declared fields and `PATCH_WHITELIST_FIELDS` are
    maintained separately — one for FastAPI/pydantic typing, one as the
    constant `patch_run` documents itself against — so this structural
    test is what keeps a field added to one from silently drifting from
    the other, the way `DOCUMENT_FIELD_NAMES` is bound against the SDK
    schema in `tests/definitions/test_authoring.py`.
    """
    assert set(PatchRunRequest.model_fields) == set(PATCH_WHITELIST_FIELDS)


ADMIN_PASSWORD = "Admin-Passw0rd!"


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


def _login_as_gameadmin(client: TestClient, db_session: Session) -> User:
    gameadmin = make_user(
        db_session,
        role=Role.gameadmin,
        must_change_password=False,
        password_hash=hash_password(ADMIN_PASSWORD),
    )
    response = client.post(
        "/api/v1/auth/login", json={"username": gameadmin.username, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    return gameadmin


def _patch(client: TestClient, run_id: str, body: dict[str, Any]) -> httpx.Response:
    return client.patch(f"/api/v1/runs/{run_id}", json=body)


def _audit_rows(db_session: Session, run_id: uuid.UUID, action: str) -> list[AuditLog]:
    return list(
        db_session.execute(
            select(AuditLog).where(AuditLog.target_id == run_id, AuditLog.action == action)
        )
        .scalars()
        .all()
    )


# ---------------------------------------------------------------------------
# the whitelist: accepted fields, grace_period_days admin-only, refusal of
# anything else
# ---------------------------------------------------------------------------


def test_gameadmin_patches_the_operational_whitelist(
    client: TestClient, db_session: Session
) -> None:
    gameadmin = _login_as_gameadmin(client, db_session)
    run = make_event_run(db_session)

    response = _patch(
        client,
        str(run.id),
        {
            "scheduled_end": "2026-09-01T12:00:00Z",
            "theme_ref": "midnight",
            "gamemaster_enabled": True,
            "gamemaster_provider": "openai/gpt-4o",
            "gamemaster_endpoint": "https://example.test",
            "otp_lifetime_minutes": 42,
        },
    )

    assert response.status_code == 200, response.text
    db_run = db_session.get(EventRun, run.id)
    assert db_run is not None
    assert db_run.theme_ref == "midnight"
    assert db_run.gamemaster_enabled is True
    assert db_run.gamemaster_provider == "openai/gpt-4o"
    assert db_run.gamemaster_endpoint == "https://example.test"
    assert db_run.otp_lifetime_minutes == 42
    assert db_run.scheduled_end is not None
    assert db_run.scheduled_end.isoformat().startswith("2026-09-01T12:00:00")

    rows = _audit_rows(db_session, run.id, "event_run_patched")
    assert len(rows) == 1
    assert rows[0].actor_user_id == gameadmin.id


def test_gameadmin_naming_grace_period_days_is_403(client: TestClient, db_session: Session) -> None:
    _login_as_gameadmin(client, db_session)
    run = make_event_run(db_session, grace_period_days=7)

    response = _patch(client, str(run.id), {"grace_period_days": 30})

    assert response.status_code == 403
    assert response.json()["code"] == "role_denied"
    db_run = db_session.get(EventRun, run.id)
    assert db_run is not None
    assert db_run.grace_period_days == 7


def test_admin_sets_grace_period_days(client: TestClient, db_session: Session) -> None:
    admin = _login_as_admin(client, db_session)
    run = make_event_run(db_session, grace_period_days=7)

    response = _patch(client, str(run.id), {"grace_period_days": 30})

    assert response.status_code == 200, response.text
    db_run = db_session.get(EventRun, run.id)
    assert db_run is not None
    assert db_run.grace_period_days == 30

    rows = _audit_rows(db_session, run.id, "event_run_patched")
    assert len(rows) == 1
    assert rows[0].actor_user_id == admin.id


def test_field_outside_whitelist_is_refused(client: TestClient, db_session: Session) -> None:
    _login_as_admin(client, db_session)
    run = make_event_run(db_session)

    response = _patch(client, str(run.id), {"status": "paused"})

    assert response.status_code == 422
    assert response.json()["code"] == "field_not_writable"


# ---------------------------------------------------------------------------
# the cross-mechanism case: the operational whitelist is not an input to
# the preflight config hash, so patching it never stales a passed preflight
# ---------------------------------------------------------------------------


def _install_minigame(db_session: Session, *, minigame_id: str, digest_char: str = "a") -> None:
    digest = "sha256:" + digest_char * 64
    make_installed_artifact(
        db_session,
        artifact_id=minigame_id,
        version="1.0.0",
        manifest=make_minigame_manifest(minigame_id, image=f"ghcr.io/org/{minigame_id}@{digest}"),
        image_digest=digest,
    )


def _publish_one_challenge(client: TestClient) -> dict[str, object]:
    draft = client.post("/api/v1/event-definitions")
    assert draft.status_code == 201, draft.text
    draft_body = draft.json()
    patched = client.patch(
        f"/api/v1/event-definitions/{draft_body['id']}",
        json={
            "challenges": [
                {
                    "id": "chal-a",
                    "order": 1,
                    "title": {"en": "A"},
                    "text": {"en": "A text"},
                    "minigame": {"id": "mini-a", "version": ">=1.0,<2.0"},
                    "points": 10,
                }
            ]
        },
        headers={"If-Match": "1"},
    )
    assert patched.status_code == 200, patched.text
    published = client.post(f"/api/v1/event-definitions/{patched.json()['id']}/publish")
    assert published.status_code == 200, published.text
    return published.json()


def _setup_preflighted_run(client: TestClient, db_session: Session) -> tuple[EventRun, str]:
    """A published one-challenge definition, a run of it, one fully-teamed
    team, and a passed preflight — the same shape `test_start.py` builds,
    minimal here since only the recorded hash and `start`'s outcome matter.
    """
    _install_minigame(db_session, minigame_id="mini-a")
    published = _publish_one_challenge(client)
    run_response = client.post(f"/api/v1/event-definitions/{published['id']}/runs")
    assert run_response.status_code == 201, run_response.text
    run_id = run_response.json()["id"]
    run_row = db_session.get(EventRun, uuid.UUID(run_id))
    assert run_row is not None

    team = make_team(db_session, run=run_row)
    make_participation(db_session, run=run_row, team_id=team.id)

    preflight = client.post(f"/api/v1/runs/{run_id}/preflight")
    assert preflight.status_code == 200, preflight.text
    assert preflight.json()["passed"] is True, preflight.json()["errors"]
    db_session.refresh(run_row)
    return run_row, run_id


_GAMEADMIN_WHITELIST_PATCHES: list[tuple[str, object]] = [
    ("scheduled_end", "2026-09-01T12:00:00Z"),
    ("theme_ref", "midnight"),
    ("gamemaster_enabled", True),
    ("gamemaster_provider", "openai/gpt-4o"),
    ("gamemaster_endpoint", "https://example.test"),
    ("otp_lifetime_minutes", 42),
]


def test_patch_of_gameadmin_whitelist_field_leaves_hash_unchanged_and_start_still_works(
    client: TestClient,
    db_session: Session,
    start_jobs: StartJobs,
) -> None:
    _login_as_admin(client, db_session)
    run_row, run_id = _setup_preflighted_run(client, db_session)
    hash_before = run_row.preflight_config_hash
    assert hash_before is not None

    for field, value in _GAMEADMIN_WHITELIST_PATCHES:
        response = _patch(client, run_id, {field: value})
        assert response.status_code == 200, response.text

    db_session.refresh(run_row)
    assert run_row.preflight_config_hash == hash_before

    response = start_jobs.start(client, run_id)
    assert response.status_code == 202, response.text


def test_patch_of_grace_period_days_leaves_hash_unchanged_and_start_still_works(
    client: TestClient,
    db_session: Session,
    start_jobs: StartJobs,
) -> None:
    _login_as_admin(client, db_session)
    run_row, run_id = _setup_preflighted_run(client, db_session)
    hash_before = run_row.preflight_config_hash
    assert hash_before is not None

    response = _patch(client, run_id, {"grace_period_days": 3})
    assert response.status_code == 200, response.text

    db_session.refresh(run_row)
    assert run_row.preflight_config_hash == hash_before

    response = start_jobs.start(client, run_id)
    assert response.status_code == 202, response.text


def test_patch_run_service_itself_refuses_a_field_outside_the_whitelist(
    db_session: Session,
) -> None:
    """M2 security gate Task 20, finding: Low. `patch_run()` used to trust
    whatever `fields` dict it was handed — `for key, value in
    fields.items(): setattr(run, key, value)`, no internal membership
    check — with the whitelist enforced entirely by the one caller,
    `patch_run_route`, via `PatchRunRequest`'s `extra="allow"` plus the
    route's explicit `model_extra` check. Not reachable over HTTP today
    (that route is correctly guarded), but the function's own docstring
    names "the run-operational whitelist" as if it enforced it, and it is
    the one place any future run-patching logic would naturally land.
    Calling it directly here, bypassing the route the way a second caller
    naturally would, must now refuse a field the whitelist never named —
    `status`, which would otherwise bypass every state-machine guard
    `start_run`/`pause_run`/`resume_run`/`finish_run` enforce.
    """
    assert "status" not in PATCH_WHITELIST_FIELDS
    run = make_event_run(db_session, status=RunStatus.created)
    actor = make_user(db_session)

    with pytest.raises(FieldNotWhitelistedError, match="status"):
        patch_run(db_session, run, actor.id, {"status": RunStatus.destroyed})

    db_session.refresh(run)
    assert run.status == RunStatus.created, (
        "patch_run() must refuse the whole call before writing anything, not partially apply it"
    )


def test_patch_run_service_still_accepts_every_whitelisted_field(db_session: Session) -> None:
    """The positive case bound alongside the refusal above: the new
    internal check must not narrow what a correctly-filtered caller (the
    route) could already do.
    """
    run = make_event_run(db_session, status=RunStatus.running)
    actor = make_user(db_session)

    patch_run(db_session, run, actor.id, {"theme_ref": "midnight-heist"})

    db_session.refresh(run)
    assert run.theme_ref == "midnight-heist"


# ---------------------------------------------------------------------------
# M4 Task 5 (Q29): `theme_ref` is validated where it is written, with the
# framework's ordinary validation answer and no code of its own
# ---------------------------------------------------------------------------

_WELL_FORMED_THEMES = ["default", "midnight-heist", "ab", "ab-", "a" * 63, "1ab", "9-9"]
_MALFORMED_THEMES = [
    "Bad Theme",
    "",
    "default\n",
    "default\r\n",
    " default",
    "default ",
    "midnight\x00blue",
    "x",
    "-ab",
    "UPPER",
    "a" * 64,
    "thème",
    "under_score",
    "٠٠",  # Arabic-Indic digits: `\d` would admit them, the grammar's `[0-9]` does not
    "ａｂ",  # fullwidth letters
]
_NOT_A_STRING = [123, 1.5, True, ["default"], {"en": "default"}]


def _stored_theme(db_session: Session, run_id: uuid.UUID) -> str | None:
    db_session.expire_all()
    run = db_session.get(EventRun, run_id)
    assert run is not None
    return run.theme_ref


@pytest.mark.parametrize("theme", _WELL_FORMED_THEMES)
def test_patch_writes_a_well_formed_theme_ref_and_reads_it_back(
    client: TestClient, db_session: Session, theme: str
) -> None:
    _login_as_admin(client, db_session)
    run = make_event_run(db_session)

    response = _patch(client, str(run.id), {"theme_ref": theme})

    assert response.status_code == 200, response.text
    assert response.json()["theme_ref"] == theme
    assert _stored_theme(db_session, run.id) == theme


@pytest.mark.parametrize("theme", _MALFORMED_THEMES)
def test_patch_refuses_a_theme_ref_outside_the_grammar_and_writes_nothing(
    client: TestClient, db_session: Session, theme: str
) -> None:
    _login_as_admin(client, db_session)
    run = make_event_run(db_session, theme_ref="midnight")

    response = _patch(client, str(run.id), {"theme_ref": theme})

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "request_invalid"
    assert [entry["field"] for entry in body["fields"]] == ["body.theme_ref"]
    assert _stored_theme(db_session, run.id) == "midnight"
    assert _audit_rows(db_session, run.id, "event_run_patched") == []


def test_patch_refuses_the_spelling_theme_as_field_not_writable(
    client: TestClient, db_session: Session
) -> None:
    _login_as_admin(client, db_session)
    run = make_event_run(db_session, theme_ref="midnight")

    response = _patch(client, str(run.id), {"theme": "default"})

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "field_not_writable"
    assert "theme" in response.text
    assert _stored_theme(db_session, run.id) == "midnight"


def test_patch_with_a_null_theme_ref_leaves_the_stored_theme_and_still_audits(
    client: TestClient, db_session: Session
) -> None:
    """Null is accepted and writes no theme (PLAN-007): the stored value is
    unchanged, and the audit row the operational `PATCH` always writes stands."""
    _login_as_admin(client, db_session)
    run = make_event_run(db_session, theme_ref="midnight")

    response = _patch(client, str(run.id), {"theme_ref": None})

    assert response.status_code == 200, response.text
    assert response.json()["theme_ref"] == "midnight"
    assert _stored_theme(db_session, run.id) == "midnight"
    assert len(_audit_rows(db_session, run.id, "event_run_patched")) == 1


def test_an_unrelated_patch_leaves_a_stored_theme_outside_the_grammar_alone(
    client: TestClient, db_session: Session
) -> None:
    """A value stored before the grammar existed is not validated again: the
    response model reads it and a `PATCH` that does not name it keeps it."""
    _login_as_admin(client, db_session)
    run = make_event_run(db_session, theme_ref="Old Theme")

    response = _patch(client, str(run.id), {"otp_lifetime_minutes": 42})

    assert response.status_code == 200, response.text
    assert response.json()["theme_ref"] == "Old Theme"
    assert _stored_theme(db_session, run.id) == "Old Theme"


@pytest.mark.parametrize("theme", _NOT_A_STRING, ids=[repr(theme) for theme in _NOT_A_STRING])
def test_patch_refuses_a_theme_ref_that_is_not_a_string_and_writes_nothing(
    client: TestClient, db_session: Session, theme: object
) -> None:
    """No coercion turns a number, a boolean, a list or a mapping into a theme."""
    _login_as_admin(client, db_session)
    run = make_event_run(db_session, theme_ref="midnight")

    response = _patch(client, str(run.id), {"theme_ref": theme})

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "request_invalid"
    assert [entry["field"] for entry in response.json()["fields"]] == ["body.theme_ref"]
    assert _stored_theme(db_session, run.id) == "midnight"
    assert _audit_rows(db_session, run.id, "event_run_patched") == []


# The generated schema is the API contract (ADR-0004, api-surface.md §1), so a
# client that validates a body against it must judge a theme as the route does.
# Python's `re` and ECMAScript read `\z` differently from pydantic's engine, so
# the schema publishes the SDK's own pattern, strict at the end of the text.


def _published_theme_ref_schema() -> dict[str, Any]:
    schema = create_app().openapi()["components"]["schemas"]["PatchRunRequest"]
    return schema["properties"]["theme_ref"]


def _sdk_theme_pattern() -> str:
    document = files("gameframework_sdk").joinpath("schemas/event.schema.json").read_text("utf-8")
    return json.loads(document)["properties"]["theme"]["pattern"]


def test_the_published_theme_ref_schema_carries_the_sdks_grammar_and_stays_nullable() -> None:
    branches = _published_theme_ref_schema()["anyOf"]

    assert {"type": "null"} in branches
    strings = [branch for branch in branches if branch.get("type") == "string"]
    assert [branch["pattern"] for branch in strings] == [_sdk_theme_pattern()]


@pytest.mark.parametrize(
    "theme",
    [*_WELL_FORMED_THEMES, *_MALFORMED_THEMES, *_NOT_A_STRING, None],
    ids=lambda theme: repr(theme),
)
def test_a_client_validating_against_the_published_schema_judges_a_theme_as_the_route_does(
    theme: Any,
) -> None:
    validator = Draft202012Validator(_published_theme_ref_schema())

    assert validator.is_valid(theme) == (theme is None or theme in _WELL_FORMED_THEMES)
