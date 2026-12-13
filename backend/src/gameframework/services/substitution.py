"""Authored text rendered for the participant who reads it (api-surface.md §2.7 "Authored text is
rendered per team"; SDK contract §3.2; data-model.md §3.16).

Only text the caller may read comes here, and only a participant's: staff read the source. A
placeholder with no value raises `UnresolvedPlaceholderError` — never rendered literally, never
blanked — and the error log line written here is the only place that names it: a named placeholder
carries a minigame id, which is never serialized to a participant.

The grammar is the SDK's own parser, the one referential check 13 accepted the text with at import.
"""

import logging
from dataclasses import dataclass

from gameframework_sdk.validation import (
    _parse_reference,  # pyright: ignore[reportPrivateUsage]
    _placeholders,  # pyright: ignore[reportPrivateUsage]
)
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession
from sqlalchemy.orm import object_session

from gameframework.config import get_settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.identity import User
from gameframework.db.models.runs import EventParticipation, EventRun, Team
from gameframework.db.models.runtime import MinigameInstance, MinigamePort

_logger = logging.getLogger(__name__)


class UnresolvedPlaceholderError(Exception):
    """A placeholder with no value for this reader; the log line has named it."""


@dataclass(frozen=True)
class PlayerSession:
    """The live session a text is rendered for: its user, and the run the route resolved for it.
    The run is carried rather than resolved again, so that every value comes from the run whose
    text is being served."""

    user: User
    run: EventRun


def substitute(
    text: str,
    *,
    team: Team | None,
    session: PlayerSession,
    challenge: Challenge | None = None,
) -> str:
    """`text` with its placeholders resolved for the reader. `challenge` is the text's owner, which
    the short form `{{minigame.port}}` resolves against; the event's story has none. A substituted
    value is not read again."""
    pieces: list[str] = []
    end = 0
    for raw, body in _placeholders(text):
        start = text.index(raw, end)
        value = None if body is None else _value(body, team, session, challenge)
        if value is None:
            _logger.error(
                "unresolved placeholder %r (run %s, team %s, challenge %s, minigame %s)",
                raw,
                session.run.id,
                None if team is None else team.id,
                None if challenge is None else challenge.id,
                None if challenge is None else challenge.minigame_id,
            )
            raise UnresolvedPlaceholderError(raw)
        pieces += [text[end:start], value]
        end = start + len(raw)
    return "".join([*pieces, text[end:]])


def substitute_map(
    language_map: dict[str, str],
    *,
    team: Team | None,
    session: PlayerSession,
    challenge: Challenge | None = None,
) -> dict[str, str]:
    """`substitute` over every language of an authored text."""
    return {
        language: substitute(text, team=team, session=session, challenge=challenge)
        for language, text in language_map.items()
    }


def _value(
    body: str, team: Team | None, session: PlayerSession, challenge: Challenge | None
) -> str | None:
    """What `{{body}}` stands for, or `None` when it stands for nothing."""
    try:
        reference = _parse_reference(body)
    except ValueError:  # a port suffix with more digits than `int` converts
        return None
    if reference is None:
        return None
    if body == "team.handle":
        return None if team is None else team.handle
    db = object_session(session.run)
    assert db is not None  # the route loaded the run in its own session
    if body == "player.handle":
        return db.execute(
            select(EventParticipation.handle).where(
                EventParticipation.user_id == session.user.id,
                EventParticipation.event_run_id == session.run.id,
            )
        ).scalar_one_or_none()

    named, attribute, container_port = reference
    if named is None:
        if challenge is None:  # the short form in the story
            return None
        minigame_id = challenge.minigame_id
    elif _referenced_by_event(db, session.run, named):
        minigame_id = named
    else:
        return None
    ports = _published_ports(db, session.run, minigame_id)
    if not ports:
        return None
    if attribute == "host":
        return get_settings().player_tcp_host
    if container_port is None:
        if len(ports) != 1:
            return None
        [host_port] = ports.values()
    else:
        host_port = ports.get(container_port)
    return None if host_port is None else str(host_port)


def _referenced_by_event(db: DbSession, run: EventRun, minigame_id: str) -> bool:
    return (
        db.execute(
            select(Challenge.id)
            .where(
                Challenge.event_definition_id == run.event_definition_id,
                Challenge.minigame_id == minigame_id,
            )
            .limit(1)
        ).first()
        is not None
    )


def _published_ports(db: DbSession, run: EventRun, minigame_id: str) -> dict[int, int]:
    """Container port -> host port of the run's instance of `minigame_id`. A released row still
    answers: a finished run's text says what its players were told (data-model.md §3.16)."""
    rows = db.execute(
        select(MinigamePort.container_port, MinigamePort.host_port)
        .join(MinigameInstance, MinigamePort.minigame_instance_id == MinigameInstance.id)
        .where(
            MinigameInstance.event_run_id == run.id,
            MinigameInstance.minigame_id == minigame_id,
        )
    )
    return {row.container_port: row.host_port for row in rows}
