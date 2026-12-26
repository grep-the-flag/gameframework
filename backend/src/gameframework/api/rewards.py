"""`GET /me/team/rewards` (api-surface.md §2.7, §2.17; M3-Task-Plan.md Task 16): the team's earned
loot, the vault's one read path — the produced values of every challenge the caller's own team has
solved, each in the producer's projection (SDK contract §6) and none in the consumer's.

Three things are left out by construction and not by a check on what was found. The team is the one
the live session's participation names, so there is no parameter to take it from. The rows are those
of challenges whose `team_challenge` is `solved`, so a value the vault already holds for a challenge
still being played is never looked at. And the projection is chosen here, as `Direction.produces`,
and never passed in. Reading the loot writes no audit row (ADR-0010, §2.17): it is authorized by
team membership alone, and a row per page load would bury the entries that matter.

The lifecycle is decided on the resolved run before the team is resolved, so a participant still
without a team in a `created` run is told the run is not running and is not told `404` (§2.7).
"""

import json

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from gameframework.api.deps import current_session
from gameframework.api.errors import ProblemError, not_found
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import Challenge, RewardDefinition, RewardType
from gameframework.db.models.identity import Role
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import RunStatus
from gameframework.db.session import get_session
from gameframework.services.rewards import Direction, project
from gameframework.services.runs import resolve_current_run, resolve_current_team
from gameframework.services.sessions import AuthContext
from gameframework.services.vault import read_vault_value

router = APIRouter(tags=["rewards"])

# Through `finished`: the loot of a run finished by its last solve stays the team's (§2.7).
_READABLE = (RunStatus.running, RunStatus.paused, RunStatus.finished)


class TeamRewardOut(BaseModel):
    challenge_id: str
    name: str
    type: RewardType
    value: str | dict[str, str]


class TeamRewardsResponse(BaseModel):
    # The caller, so a page shows the loot only for the account it shows (§2.7).
    user_id: str
    items: list[TeamRewardOut]


@router.get("/me/team/rewards")
def team_rewards(
    auth: AuthContext = Depends(current_session(Role.player)),
    db: DbSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TeamRewardsResponse:
    run = resolve_current_run(db, auth.user)
    if run is None:
        not_found("object_not_found")
    if run.status not in _READABLE:
        raise ProblemError(409, "run_not_running", extensions={"run_status": run.status.value})
    team = resolve_current_team(db, auth.user)
    if team is None:
        not_found("object_not_found")

    produced = (
        db.execute(
            select(RewardDefinition)
            .join(Challenge, Challenge.id == RewardDefinition.producer_challenge_id)
            .join(TeamChallenge, TeamChallenge.challenge_id == Challenge.id)
            .where(
                TeamChallenge.team_id == team.id,
                TeamChallenge.state == TeamChallengeState.solved,
            )
            .order_by(Challenge.order_num, RewardDefinition.name)
        )
        .scalars()
        .all()
    )
    items: list[TeamRewardOut] = []
    for reward in produced:
        stored = read_vault_value(db, team=team, reward_definition=reward, settings=settings)
        if stored is None:
            continue
        items.append(
            TeamRewardOut(
                challenge_id=str(reward.producer_challenge_id),
                name=reward.name,
                type=reward.type,
                value=project(json.loads(stored), reward.type, Direction.produces),
            )
        )
    return TeamRewardsResponse(user_id=str(auth.user.id), items=items)
