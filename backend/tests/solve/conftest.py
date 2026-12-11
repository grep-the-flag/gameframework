"""The world a callback is verified and solved in: the provisioning world's rows, its pinned
minigame and its signing key, without the minigame container (M3-Task-Plan.md Task 13).

`make_solve_world` is that world with its challenge `active`, `solve_mode: callback` and a run that
scores (`scoring_mode: challenge`; a test of a casual run says so), and with
the solve's settings (the vault key a missing produced value is generated under) the world's own.
`add_team` and `add_dependent` grow it by exactly one other team or one dependent challenge.
"""

import time
import uuid
from collections.abc import Callable
from typing import Any

import jwt
import pytest
from sqlalchemy import func, select

from gameframework.db.models.authoring import Challenge, EventDefinition, ScoringMode
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import Team
from gameframework.services import solve
from gameframework.services.secrets import callback_key, ensure_signing_key

from ..conftest import (
    make_challenge,
    make_challenge_dependency,
    make_team,
    make_team_challenge,
)
from ..provisioning.conftest import World
from ..provisioning.conftest import make_world as make_world

MakeSolveWorld = Callable[..., World]


@pytest.fixture
def make_solve_world(
    make_world: Callable[..., World], monkeypatch: pytest.MonkeyPatch
) -> MakeSolveWorld:
    def build(*, scoring_mode: ScoringMode = ScoringMode.challenge, **kwargs: Any) -> World:
        kwargs.setdefault("solve_mode", "callback")
        kwargs.setdefault("row_state", TeamChallengeState.active)
        kwargs.setdefault("produces", ())
        world = make_world(**kwargs)
        # The run scores unless a test says it is casual (data-model.md §3.14).
        world.run.scoring_mode = scoring_mode
        world.db.commit()
        monkeypatch.setattr(solve, "get_settings", lambda: world.settings)
        return world

    return build


def add_team(
    world: World, *, state: TeamChallengeState = TeamChallengeState.active
) -> tuple[Team, TeamChallenge]:
    """Another team of the run, with its own row for the world's challenge."""
    team = make_team(world.db, world.run)
    row = make_team_challenge(
        world.db,
        team,
        world.challenge,
        state=state,
        started_at=world.row.started_at,
        callback_jti=uuid.uuid4(),
    )
    return team, row


def add_dependent(
    world: World,
    *,
    also_depends_on: Challenge | None = None,
    for_team: Team | None = None,
) -> tuple[Challenge, TeamChallenge]:
    """A challenge of the same definition that depends on the world's, `locked` for a team — and
    on `also_depends_on` too when one is given."""
    definition = world.db.get(EventDefinition, world.run.event_definition_id)
    assert definition is not None
    highest = world.db.execute(
        select(func.max(Challenge.order_num)).where(Challenge.event_definition_id == definition.id)
    ).scalar_one()
    dependent = make_challenge(
        world.db,
        definition,
        order_num=highest + 1,
        minigame_id=f"dependent-{uuid.uuid4().hex[:8]}",
    )
    make_challenge_dependency(world.db, dependent, world.challenge)
    if also_depends_on is not None:
        make_challenge_dependency(world.db, dependent, also_depends_on)
    row = make_team_challenge(
        world.db, for_team or world.team, dependent, state=TeamChallengeState.locked
    )
    return dependent, row


def token_for(world: World, **override: Any) -> str:
    """A callback token for the world's attempt, signed here under the derived key — never by the
    code under test. `override` replaces a claim."""
    claims: dict[str, Any] = {
        "event_id": str(world.run.id),
        "team_id": str(world.team.id),
        "challenge_id": str(world.challenge.id),
        "minigame_id": world.challenge.minigame_id,
        "jti": str(world.row.callback_jti),
        "exp": int(time.time()) + 3600,
    }
    claims.update(override)
    key = callback_key(ensure_signing_key(world.settings))
    return jwt.encode(claims, key, algorithm="HS256")
