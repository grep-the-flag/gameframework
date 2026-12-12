"""The flag route's own steps (api-surface.md §2.7, "The flag route's checks are ordered";
data-model.md §3.12; SDK contract §5.1, §6): the count of step 5 and the compare of step 6. The
solve of step 7 is `services.solve.solve_challenge`, which the route calls and this module does
not.

**The count** is a fixed window of 60 s that opens with the first submission, kept in the two
`team_challenge` columns of the team's own row for the challenge — so the key is the `(team,
challenge)` pair by construction, and neither another team nor the same team's other challenge can
reach it. It runs in a transaction of its own and **commits before anything else happens**, under
the row's lock, so that concurrent submissions cannot slip past the count and the route never holds
the row while the solve takes the run's lock first. Every submission that reaches it counts, the
eleventh and the ones after it included, right or wrong. The submitted value is not an input.

**The compare** is `hmac.compare_digest` over UTF-8 bytes, after surrounding whitespace is stripped
and nothing else is changed: case and inner characters are the flag's. The expected value is the
team's own produced `token`, read from the vault, never from anything the minigame says.

Nothing here logs, and nothing here puts a submitted value in an error.
"""

import hmac
import json
import math
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import Challenge, RewardDefinition, RewardType
from gameframework.db.models.play import TeamChallenge
from gameframework.db.models.runs import Team
from gameframework.services.vault import read_vault_value

WINDOW = timedelta(seconds=60)
ATTEMPTS_PER_WINDOW = 10


class FlagRateLimitedError(Exception):
    """The submission is past the window's tenth: `429`, `Retry-After` the seconds left."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(retry_after)
        self.retry_after = retry_after


class FlagUnavailableError(Exception):
    """The team holds no `token` for an `active` flag challenge. Nothing can match, and saying
    `flag_incorrect` would tell the player they are wrong when the framework is: it is a fault, and
    it is answered as one (`500 internal_error`)."""


def count_submission(db: Session, team: Team, challenge: Challenge) -> None:
    """Counts one submission on the team's row for the challenge and commits it, before the caller
    does anything else. Raises `FlagRateLimitedError` once the window holds more than ten."""
    team_id, challenge_id = team.id, challenge.id
    row = db.execute(
        select(TeamChallenge)
        .where(TeamChallenge.team_id == team_id, TeamChallenge.challenge_id == challenge_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    now = datetime.now(UTC)  # read once the lock is held: a waiter's clock is the later one
    started = row.flag_window_started_at
    if started is None or now - started >= WINDOW:
        started, row.flag_window_started_at, row.flag_window_attempts = now, now, 1
    else:
        row.flag_window_attempts += 1
    attempts = row.flag_window_attempts
    retry_after = max(1, math.ceil((started + WINDOW - now).total_seconds()))
    db.commit()  # the count is what survives a refusal; it is released before the solve's locks
    if attempts > ATTEMPTS_PER_WINDOW:
        raise FlagRateLimitedError(retry_after)


def expected_flag(db: Session, team: Team, challenge: Challenge, settings: Settings) -> str:
    """The team's own `token` for the challenge, decrypted. `FlagUnavailableError` when the team
    holds none."""
    reward = db.execute(
        select(RewardDefinition).where(
            RewardDefinition.producer_challenge_id == challenge.id,
            RewardDefinition.type == RewardType.token,
        )
    ).scalar_one_or_none()
    stored = (
        None
        if reward is None
        else read_vault_value(db, team=team, reward_definition=reward, settings=settings)
    )
    if stored is None:
        raise FlagUnavailableError
    token: str = json.loads(stored)["token"]
    return token


def flag_matches(submitted: str, expected: str) -> bool:
    """Surrounding whitespace stripped and nothing else, then a constant-time compare of the two
    as UTF-8 bytes — bytes, because `compare_digest` refuses a `str` that is not ASCII."""
    return hmac.compare_digest(submitted.strip().encode("utf-8"), expected.encode("utf-8"))
