"""Two transactions that meet on a lock, and a test that sees whether they did. Who waits for whom
is read from PostgreSQL (`pg_blocking_pids`) and never guessed from the time: a test holds one side
where it is, starts the other, and asks the database whether the second is waiting for the first.

The route tests that use it run on a database of their own, where everything is committed
(`fresh_install_db`), and give every request a session of its own, as in production."""

import time
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from gameframework.db.session import get_session
from gameframework.main import app

# How long one waits for the other, and how long is looked for somebody who waits: shorter, so that
# where nobody does the test goes on, and fails first on what came of it.
WAIT_SECONDS, LOOK_SECONDS = 10.0, 3.0


def on_sessions_of_their_own(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    """From here on every request has a session of its own on the test's database, as in
    production, so that it can wait for the job and for the test."""

    def own_session() -> Iterator[Session]:
        with Session(db.get_bind()) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, own_session)


def eventually(done: Callable[[], bool]) -> bool:
    """Whether it came to that within the time."""
    deadline = time.monotonic() + LOOK_SECONDS
    while not (came := done()) and time.monotonic() < deadline:
        time.sleep(0.01)
    return came


def backend_of(db: Session) -> int:
    return db.execute(select(func.pg_backend_pid())).scalar_one()


def is_waited_for(db: Session, backend: int) -> bool:
    """Whether some session waits for a lock this backend holds, asked on a connection of its own:
    a transaction sees the activity as it was at its first look."""
    waits = text("select count(*) from pg_stat_activity where :held = any(pg_blocking_pids(pid))")
    with Session(db.get_bind()) as asks:
        return asks.execute(waits, {"held": backend}).scalar_one() > 0


def await_waiting(db: Session, backend: int) -> bool:
    """Until somebody does, and whether anybody did. Where nobody ever does it goes on all the
    same: the test looks at what came of it first, and then fails for this."""
    return eventually(lambda: is_waited_for(db, backend))
