"""The stock definition factories (`conftest.py`'s `make_event_definition` and
`make_challenge`) build documents the canonical pipeline accepts
(sdk-contract-v1.md §2.1: every version range is one comparator pair,
`>=A.B,<C.D`).

Each default is proven on its own: the others are pinned to hand-written
valid values, so a failure names the default under test and nothing else. A
control test with all of them pinned proves the rest of the document is
valid, so a red on any default can only be that default.
Without this the defaults are only ever read as ORM columns, and a
field-touching `PATCH` is the first thing to round-trip them through
`validate_definition`.
"""

from sqlalchemy.orm import Session

from gameframework.config import get_settings
from gameframework.db.models.authoring import EventDefinition
from gameframework.services.artifacts import StoreResolver
from gameframework.services.definitions import (
    build_document,
    existing_challenges_document,
    validate_definition,
)

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_installed_artifact,
    make_minigame_manifest,
)

VALID_RANGE = ">=1.0,<2.0"
VALID_HINT_CAP = 10


def _validation_errors(db: Session, definition: EventDefinition) -> list[str]:
    document = build_document(definition, existing_challenges_document(db, definition))
    errors, _pins = validate_definition(document, StoreResolver(db=db), get_settings())
    return errors


def _installed_minigame(db: Session, minigame_id: str = "demo-minigame") -> None:
    make_installed_artifact(
        db,
        artifact_id=minigame_id,
        version="1.0.0",
        manifest=make_minigame_manifest(minigame_id),
        image_digest="sha256:" + "0" * 64,
    )


def test_control_with_every_default_pinned_the_document_validates(db_session: Session) -> None:
    definition = make_event_definition(db_session, contract_version=VALID_RANGE)
    make_challenge(
        db_session,
        definition=definition,
        minigame_version_range=VALID_RANGE,
        hint_cap=VALID_HINT_CAP,
    )
    _installed_minigame(db_session)

    assert _validation_errors(db_session, definition) == []


def test_make_event_definition_default_contract_is_a_valid_range(db_session: Session) -> None:
    definition = make_event_definition(db_session)
    make_challenge(
        db_session,
        definition=definition,
        minigame_version_range=VALID_RANGE,
        hint_cap=VALID_HINT_CAP,
    )
    _installed_minigame(db_session)

    assert _validation_errors(db_session, definition) == []


def test_make_challenge_default_minigame_range_is_a_valid_range(db_session: Session) -> None:
    definition = make_event_definition(db_session, contract_version=VALID_RANGE)
    make_challenge(db_session, definition=definition, hint_cap=VALID_HINT_CAP)
    _installed_minigame(db_session)

    assert _validation_errors(db_session, definition) == []


def test_make_challenge_default_hint_cap_is_an_integer(db_session: Session) -> None:
    definition = make_event_definition(db_session, contract_version=VALID_RANGE)
    make_challenge(db_session, definition=definition, minigame_version_range=VALID_RANGE)
    _installed_minigame(db_session)

    assert _validation_errors(db_session, definition) == []
