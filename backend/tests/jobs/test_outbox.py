"""M3 Task 2 Step 3 — the transactional outbox's write side (ADR-0020,
data-model.md §3.25).

The binding claim is that `emit` writes in the **caller's** transaction: the
notification and the domain change it announces commit together or not at all.
That is a statement about two connections, not about one — inside the savepoint
fixture's single connection an `emit` that committed on its own would look
exactly like a correct one (the caller's own session sees both). So the
transaction-boundary tests use `fresh_install_db` and an independent observer
session, the same reason the `SKIP LOCKED` test does.
"""

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact, OutboxEvent
from gameframework.services.outbox import emit


def _domain_change_and_emit(db: Session) -> OutboxEvent:
    """A domain change and the consequence it announces, uncommitted."""
    db.add(
        InstalledArtifact(
            type=ArtifactType.minigame,
            artifact_id="domain-change",
            version="1.0.0",
            manifest={},
            verified=False,
        )
    )
    return emit(db, "run.r1.status", "run.status.v1", {"status": "running"})


def _seen_by_another_connection(engine: Engine) -> tuple[int, int]:
    """(domain rows, outbox rows) as a separate connection sees them — only
    what has been committed."""
    with Session(engine) as observer:
        artifacts = observer.execute(
            select(func.count())
            .select_from(InstalledArtifact)
            .where(InstalledArtifact.artifact_id == "domain-change")
        ).scalar_one()
        events = observer.execute(select(func.count()).select_from(OutboxEvent)).scalar_one()
    return artifacts, events


def test_emit_writes_an_unpublished_row_with_a_sequence_id(db_session: Session) -> None:
    event = emit(db_session, "team.t1.chat", "chat.message.v1", {"message_id": "m1", "n": [1, 2]})

    assert isinstance(event.id, int)
    assert event.id > 0
    assert event.topic == "team.t1.chat"
    assert event.event_type == "chat.message.v1"
    assert event.payload == {"message_id": "m1", "n": [1, 2]}
    assert event.published_at is None
    assert event.created_at is not None
    assert db_session.get(OutboxEvent, event.id) is event


def test_sequence_ids_increase_in_emission_order(db_session: Session) -> None:
    first = emit(db_session, "run.r1.status", "run.status.v1", {})
    second = emit(db_session, "run.r1.status", "run.status.v1", {})

    assert second.id > first.id


def test_a_rolled_back_domain_change_leaves_no_outbox_row(fresh_install_db: Session) -> None:
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)

    with Session(engine) as caller:
        _domain_change_and_emit(caller)
        # Nothing is visible elsewhere before the caller decides — `emit`
        # neither committed nor wrote through a connection of its own.
        assert _seen_by_another_connection(engine) == (0, 0)

        caller.rollback()

    assert _seen_by_another_connection(engine) == (0, 0)


def test_a_committed_domain_change_leaves_exactly_one_outbox_row(
    fresh_install_db: Session,
) -> None:
    engine = fresh_install_db.get_bind()
    assert isinstance(engine, Engine)

    with Session(engine) as caller:
        _domain_change_and_emit(caller)
        assert _seen_by_another_connection(engine) == (0, 0)

        caller.commit()

    assert _seen_by_another_connection(engine) == (1, 1)
