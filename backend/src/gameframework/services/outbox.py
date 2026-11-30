"""The write side of the transactional outbox (ADR-0020, data-model.md §3.25).

Any externally visible consequence of a domain transaction is an
`outbox_event` row written **in that same transaction**, so the notification
and the change it announces commit together or not at all. This module only
writes: the relay that delivers committed rows to WebSocket consumers (ADR-0006,
ordering by the row's sequence id) is M5's.
"""

from typing import Any

from sqlalchemy.orm import Session

from gameframework.db.models.infrastructure import OutboxEvent


def emit(db: Session, topic: str, event_type: str, payload: dict[str, Any]) -> OutboxEvent:
    """Add an `outbox_event` row to the caller's session and flush it, so the
    row has its sequence id. Never commits and never opens a connection of its
    own: the caller's commit publishes the row, the caller's rollback removes it.

    `payload` is the notification body. Anything personal is referenced by id,
    not embedded — the outbox is not an encrypted store (data-model.md §3.25).
    """
    event = OutboxEvent(topic=topic, event_type=event_type, payload=payload)
    db.add(event)
    db.flush()
    return event
