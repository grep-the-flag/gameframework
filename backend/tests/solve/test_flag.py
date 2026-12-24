"""M3-Task-Plan.md Task 14: `POST /api/v1/challenges/{id}/flag` (api-surface.md §2.7, "The flag
route's checks are ordered"; data-model.md §3.12, §6; SDK contract §5.1, §6).

The route runs seven ordered checks and the first that refuses is the one answered: the solve
mode, already solved, the run, the challenge's state, the rate limit, the compare, the solve. The
first four read and write nothing; the fifth counts the submission on the team's row in a
transaction of its own that is committed before anything else happens; the seventh is Task 13's
`solve_challenge` with the session user as the solver, the one solve path there is.

What the file binds, beyond the ordering: a counted attempt is committed (it survives the `422`
that follows it, and a `rollback` after the route cannot take it back); the compare is
`hmac.compare_digest` over UTF-8 bytes — asserted on the function, not on a timing; the rate limit
is keyed by the `(team, challenge)` row and nothing else; and the submitted value is in no log
line, no response and no stored column, per outcome.
"""

import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from gameframework.config import Settings, get_settings
from gameframework.db.base import Base
from gameframework.db.models.authoring import (
    Challenge,
    EventDefinition,
    RewardType,
    ScoringMode,
)
from gameframework.db.models.feedback import AuditLog
from gameframework.db.models.identity import Role, User
from gameframework.db.models.infrastructure import Job
from gameframework.db.models.play import ScoreEntry, TeamChallenge, TeamChallengeState, VaultEntry
from gameframework.db.models.runs import EventRun, RunStatus, Team
from gameframework.db.models.runtime import SolveMode
from gameframework.db.session import get_session
from gameframework.main import app
from gameframework.services import flag as flag_service
from gameframework.services import jobs
from gameframework.services import solve as solve_service
from gameframework.services.passwords import hash_password
from gameframework.services.rewards import generate_reward
from gameframework.services.secrets import ensure_signing_key

from ..api.problem_schema import assert_is_a_problem
from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_minigame_instance,
    make_participation,
    make_reward_definition,
    make_team,
    make_team_challenge,
    make_user,
    sign_in_directly,
)
from ..provisioning.conftest import World, login
from .conftest import MakeSolveWorld, add_team

State = TeamChallengeState
SOLVED = {"state": "solved"}
PROBLEM_MEMBERS = {"type", "title", "status", "code", "request_id"}


def _path(challenge_id: uuid.UUID | str) -> str:
    return f"/api/v1/challenges/{challenge_id}/flag"


@dataclass
class Flagged:
    """A world whose challenge is a `flag` game: its team holds a generated `token`, which is the
    flag, and its players can log in. `flag` is the truth the vault holds."""

    world: World
    client: TestClient
    flag: str
    rival: Team | None = None  # another team with an `active` row for the same challenge

    def login(self, user: User | None = None) -> User:
        user = user or self.world.users[1]  # a teammate, not the captain
        self.client.cookies.clear()
        response = self.client.post(
            "/api/v1/auth/login", json={"username": user.username, "password": user.username}
        )
        assert response.status_code == 200, response.text
        return user

    def submit(self, value: str, challenge_id: uuid.UUID | None = None) -> httpx.Response:
        return self.client.post(
            _path(challenge_id or self.world.challenge.id), json={"flag": value}
        )

    def row(self, team: Team | None = None, challenge_id: uuid.UUID | None = None) -> TeamChallenge:
        """The row as the database holds it, whatever the session believes."""
        return self.world.db.execute(
            select(TeamChallenge)
            .where(
                TeamChallenge.team_id == (team or self.world.team).id,
                TeamChallenge.challenge_id == (challenge_id or self.world.challenge.id),
            )
            .execution_options(populate_existing=True)
        ).scalar_one()

    def awards(self) -> list[ScoreEntry]:
        return list(
            self.world.db.execute(
                select(ScoreEntry).where(ScoreEntry.team_id == self.world.team.id)
            ).scalars()
        )

    def wrong(self) -> str:
        return f"WRONG-{uuid.uuid4().hex}"

    def exhaust(self, submissions: int = 10) -> None:
        """`submissions` wrong flags, each of them refused as wrong and not as limited."""
        for _ in range(submissions):
            response = self.submit(self.wrong())
            assert response.status_code == 422, response.text

    def backdate_window(self, seconds: float) -> None:
        row = self.row()
        row.flag_window_started_at = datetime.now(UTC) - timedelta(seconds=seconds)
        self.world.db.commit()


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[World], None]:
    """The world's settings are the app's: its data directory holds the key sessions are signed
    under, and its vault key is the one the flag was stored under."""

    def settings_of(world: World) -> None:
        def override() -> Settings:
            return world.settings

        monkeypatch.setitem(app.dependency_overrides, get_settings, override)

    return settings_of


Build = Callable[..., Flagged]


@pytest.fixture
def flagged(
    client: TestClient, make_solve_world: MakeSolveWorld, serve: Callable[[World], None]
) -> Build:
    def build(*, keep_open: bool = True, **kwargs: Any) -> Flagged:
        kwargs.setdefault("solve_mode", "flag")
        kwargs.setdefault("produces", (("flag", RewardType.token),))
        world = make_solve_world(**kwargs)
        serve(world)
        for user in world.users:
            user.password_hash = hash_password(user.username)
        flag = ""
        if kwargs["produces"]:
            stored = generate_reward(
                world.db, world.run, world.team, world.produced["flag"], world.settings
            )
            flag = stored["token"]
        rival = None
        if keep_open:
            # Another team's open row: this team's solve does not finish the run.
            rival, _row = add_team(world)
        world.db.commit()
        built = Flagged(world, client, flag, rival)
        built.login()
        return built

    return build


# =============================================================== a solve


def test_the_correct_flag_solves_and_records_the_submitter(flagged: Build) -> None:
    f = flagged()
    f.world.challenge.points = 37
    f.world.db.commit()
    assert f.awards() == []  # nothing was awarded before
    assert f.row().solved_by_user_id is None

    response = f.submit(f.flag)

    assert response.status_code == 200, response.text
    assert response.json() == SOLVED
    row = f.row()
    assert row.state is State.solved
    assert row.solved_by_user_id == f.world.users[1].id  # the teammate, not the captain
    [award] = f.awards()
    assert award.points_delta == 37


def test_the_captain_who_submits_is_the_one_recorded(flagged: Build) -> None:
    f = flagged()
    captain = f.login(f.world.users[0])

    response = f.submit(f.flag)

    assert response.status_code == 200, response.text
    assert f.row().solved_by_user_id == captain.id


def test_the_flag_route_is_the_solve_of_task_13_not_a_second_one(
    flagged: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route reaches the ledger, the unlocks and the teardown through `solve_challenge`, with
    the session user as the solver, and writes none of them itself."""
    f = flagged()
    calls: list[dict[str, Any]] = []
    real = solve_service.solve_challenge

    def spy(db: Any, run: Any, team: Any, challenge: Any, **kwargs: Any) -> Any:
        calls.append({"team": team.id, "challenge": challenge.id, **kwargs})
        return real(db, run, team, challenge, **kwargs)

    monkeypatch.setattr("gameframework.api.challenges.solve_challenge", spy)

    response = f.submit(f.flag)

    assert response.status_code == 200, response.text
    [call] = calls
    assert call["solver"].id == f.world.users[1].id
    assert call["team"] == f.world.team.id
    assert call["challenge"] == f.world.challenge.id
    assert callable(call["admit"])
    teardowns = f.world.db.execute(
        select(func.count()).select_from(Job).where(Job.job_type == jobs.TEARDOWN_JOB_TYPE)
    ).scalar_one()
    assert teardowns == 1


# =============================================================== a wrong flag


def test_a_wrong_flag_is_422_flag_incorrect_and_costs_nothing(flagged: Build) -> None:
    f = flagged()
    assert f.awards() == []  # the pre-assertion: no entry existed, so none appearing is the route's

    response = f.submit(f.wrong())

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "flag_incorrect"
    assert set(body) == PROBLEM_MEMBERS  # no detail, no field, nothing of the submission
    assert f.awards() == []
    row = f.row()
    assert row.state is State.active
    assert row.solved_by_user_id is None
    assert row.solved_at is None


def _leading(flag: str) -> str:
    return f"  {flag}"


def _trailing(flag: str) -> str:
    return f"{flag}  "


def _tab_and_newline(flag: str) -> str:
    return f"\t {flag}\n"


def _crlf(flag: str) -> str:
    return f"\r\n{flag}\r\n"


@pytest.mark.parametrize(
    "decorate",
    [_leading, _trailing, _tab_and_newline, _crlf],
    ids=["leading", "trailing", "tab-and-newline", "crlf"],
)
def test_whitespace_around_the_flag_is_stripped_and_the_flag_accepted(
    flagged: Build, decorate: Callable[[str], str]
) -> None:
    f = flagged()

    response = f.submit(decorate(f.flag))

    assert response.status_code == 200, response.text
    assert f.row().state is State.solved


def test_whitespace_inside_the_flag_is_not_stripped(flagged: Build) -> None:
    f = flagged()
    inner = f.flag[:5] + " " + f.flag[5:]
    assert "".join(inner.split()) == f.flag  # the same flag, were every space removed

    response = f.submit(inner)

    assert response.status_code == 422
    assert response.json()["code"] == "flag_incorrect"
    assert f.row().state is State.active


def test_a_change_of_case_is_not_the_flag(flagged: Build) -> None:
    f = flagged()
    assert f.flag != f.flag.lower()  # a base32 token is upper case

    response = f.submit(f.flag.lower())

    assert response.status_code == 422
    assert response.json()["code"] == "flag_incorrect"
    assert f.row().state is State.active


def test_a_flag_with_one_character_changed_is_not_the_flag(flagged: Build) -> None:
    f = flagged()
    changed = f.flag[:-1] + ("A" if f.flag[-1] != "A" else "B")

    response = f.submit(changed)

    assert response.status_code == 422
    assert f.row().state is State.active


def test_a_flag_is_a_string_of_at_most_256_characters(flagged: Build) -> None:
    f = flagged()

    at_the_limit = f.submit("x" * 256)
    over = f.submit("x" * 257)
    missing = f.client.post(_path(f.world.challenge.id), json={})
    not_a_string = f.client.post(_path(f.world.challenge.id), json={"flag": 7})

    assert at_the_limit.json()["code"] == "flag_incorrect"  # validated, compared, wrong
    for refused in (over, missing, not_a_string):
        assert refused.status_code == 422
        assert refused.json()["code"] == "request_invalid"
    assert over.json()["fields"][0]["field"] == "body.flag"
    # The validation failures were refused before the route ran: only the first was counted.
    assert f.row().flag_window_attempts == 1


def test_the_compare_is_hmac_compare_digest_over_utf8_bytes(
    flagged: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asserted on the function the route compares with, not on a timing: the submission, stripped
    and encoded, against the vault's token, encoded."""
    f = flagged()
    seen: list[tuple[object, object]] = []

    def spy(a: bytes, b: bytes) -> bool:
        seen.append((a, b))
        return a == b

    monkeypatch.setattr(flag_service, "hmac", SimpleNamespace(compare_digest=spy))

    response = f.submit(f"  {f.flag}  ")

    assert response.status_code == 200, response.text
    assert seen == [(f.flag.encode("utf-8"), f.flag.encode("utf-8"))]


def test_a_non_ascii_submission_is_compared_as_utf8_and_refused(flagged: Build) -> None:
    """`compare_digest` raises on a `str` with a non-ASCII character; bytes never do."""
    f = flagged()

    response = f.submit("flag-é中")

    assert response.status_code == 422
    assert response.json()["code"] == "flag_incorrect"


def test_a_challenge_with_no_flag_to_compare_is_a_server_fault_and_not_a_solve(
    flagged: Build,
) -> None:
    """An `active` flag row whose team holds no `token`: nothing can match it, and answering
    `flag_incorrect` would tell the player they are wrong when the framework is."""
    f = flagged()
    f.world.db.execute(delete(VaultEntry).where(VaultEntry.team_id == f.world.team.id))
    f.world.db.commit()

    with pytest.raises(flag_service.FlagUnavailableError):
        f.submit(f.flag)

    assert f.row().state is State.active
    assert f.awards() == []


# =============================================================== the rate limit


def test_the_tenth_submission_in_a_window_is_not_limited_and_the_eleventh_is(
    flagged: Build,
) -> None:
    f = flagged()

    f.exhaust(10)  # every one of the first ten is a 422, not a 429
    eleventh = f.submit(f.wrong())

    assert eleventh.status_code == 429
    body = eleventh.json()
    assert body["code"] == "rate_limited"
    assert set(body) == PROBLEM_MEMBERS
    assert 1 <= int(eleventh.headers["Retry-After"]) <= 60
    assert f.row().flag_window_attempts == 11  # every submission that reaches the step counts


def test_retry_after_is_the_seconds_left_in_the_window(flagged: Build) -> None:
    f = flagged()
    f.exhaust(10)
    f.backdate_window(20)

    response = f.submit(f.wrong())

    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) in (39, 40)


def test_the_eleventh_is_limited_even_when_it_is_the_correct_flag(flagged: Build) -> None:
    f = flagged()
    f.exhaust(10)

    response = f.submit(f.flag)

    assert response.status_code == 429
    assert f.row().state is State.active  # the compare never ran
    assert f.awards() == []


def test_the_window_is_fixed_at_60_seconds_and_a_new_one_resets_the_count(flagged: Build) -> None:
    f = flagged()
    f.exhaust(10)
    assert f.submit(f.wrong()).status_code == 429
    f.backdate_window(59)

    still_inside = f.submit(f.wrong())
    f.backdate_window(61)
    after = f.submit(f.wrong())

    assert still_inside.status_code == 429
    assert after.status_code == 422  # a new window, and this is its first submission
    row = f.row()
    assert row.flag_window_attempts == 1
    assert row.flag_window_started_at is not None
    assert datetime.now(UTC) - row.flag_window_started_at < timedelta(seconds=30)


def test_the_first_submission_opens_the_window(flagged: Build) -> None:
    f = flagged()
    row = f.row()
    assert row.flag_window_started_at is None
    assert row.flag_window_attempts == 0

    before = datetime.now(UTC)
    f.submit(f.wrong())

    row = f.row()
    assert row.flag_window_attempts == 1
    assert row.flag_window_started_at is not None
    assert before <= row.flag_window_started_at <= datetime.now(UTC)


def test_a_correct_submission_is_counted_too(flagged: Build) -> None:
    f = flagged()

    response = f.submit(f.flag)

    assert response.status_code == 200, response.text
    assert f.row().flag_window_attempts == 1


def test_a_counted_wrong_attempt_survives_the_422(flagged: Build) -> None:
    """The count is committed before the compare: whatever the session does afterwards, a rollback
    included, it is still there. A count taken in the solve's transaction would be undone by the
    refusal that follows it."""
    f = flagged()

    response = f.submit(f.wrong())
    f.world.db.rollback()

    assert response.status_code == 422
    assert f.row().flag_window_attempts == 1


def test_a_second_team_on_the_same_challenge_is_not_limited_by_the_first(flagged: Build) -> None:
    f = flagged()
    other_team, other_player = _team_with_a_player(f)
    f.exhaust(10)
    assert f.submit(f.wrong()).status_code == 429  # the first team is at its limit

    f.login(other_player)
    response = f.submit(f.wrong())

    assert response.status_code == 422, (
        response.text
    )  # and the second team's first submission is just wrong
    assert f.row(other_team).flag_window_attempts == 1
    assert f.row().flag_window_attempts == 11


def test_the_same_team_on_another_challenge_is_not_limited_by_the_first(flagged: Build) -> None:
    f = flagged()
    second, second_row, second_flag = _second_challenge(f)
    f.exhaust(10)
    assert f.submit(f.wrong()).status_code == 429
    # The team finishes with the first challenge and starts the second: one `active` row at a time.
    f.row().state = State.startable
    f.world.db.commit()
    second_row.state = State.active
    f.world.db.commit()

    response = f.submit(f.wrong(), second.id)
    correct = f.submit(second_flag, second.id)

    assert response.status_code == 422  # not 429: its own row has counted one
    assert correct.status_code == 200, correct.text
    assert f.row(challenge_id=second.id).flag_window_attempts == 2
    assert f.row().flag_window_attempts == 11


# =============================================================== the order of the checks


def test_a_flag_on_a_callback_challenge_is_409_solve_mode_mismatch_and_counts_nothing(
    flagged: Build,
) -> None:
    f = flagged(solve_mode="callback", produces=())

    response = f.submit("anything")

    assert response.status_code == 409
    assert response.json()["code"] == "solve_mode_mismatch"
    row = f.row()
    assert row.flag_window_attempts == 0
    assert row.flag_window_started_at is None
    assert row.state is State.active
    assert f.awards() == []


def test_the_solve_mode_is_checked_before_the_row_is_read_as_solved(flagged: Build) -> None:
    f = flagged(solve_mode="callback", produces=(), row_state=State.solved)

    response = f.submit("anything")

    assert response.status_code == 409
    assert response.json()["code"] == "solve_mode_mismatch"


def test_a_solved_row_is_200_and_nothing_is_counted(flagged: Build) -> None:
    f = flagged(row_state=State.solved)
    assert f.awards() == []

    response = f.submit(f.wrong())  # not even compared

    assert response.status_code == 200
    assert response.json() == SOLVED
    row = f.row()
    assert row.flag_window_attempts == 0
    assert row.flag_window_started_at is None
    assert f.awards() == []


def test_a_solved_row_at_the_limit_is_200_and_not_429(flagged: Build) -> None:
    f = flagged(row_state=State.solved)
    row = f.row()
    row.flag_window_started_at = datetime.now(UTC)
    row.flag_window_attempts = 10
    f.world.db.commit()

    response = f.submit(f.wrong())

    assert response.status_code == 200
    assert response.json() == SOLVED
    assert f.row().flag_window_attempts == 10


def test_a_solved_row_of_a_finished_run_is_still_200(flagged: Build) -> None:
    """The last solve of a run finishes the run: a teammate's racing submission is acknowledged,
    as the callback's retry is (api-surface.md §2.9, check 4)."""
    f = flagged(row_state=State.solved, run_status=RunStatus.finished)

    response = f.submit(f.flag)

    assert response.status_code == 200
    assert response.json() == SOLVED


def test_a_paused_run_is_503_run_paused_and_counts_nothing(flagged: Build) -> None:
    f = flagged(run_status=RunStatus.paused)

    response = f.submit(f.flag)

    assert response.status_code == 503
    assert response.json()["code"] == "run_paused"
    assert f.row().flag_window_attempts == 0
    assert f.row().state is State.active


def test_the_paused_run_answer_validates_against_the_declared_problem(flagged: Build) -> None:
    """The one status `tests/api/test_problem_vocabulary.py` cannot build without this file's
    fixtures: a real `503` held against the schema's `Problem` (M4 Task 6)."""
    f = flagged(run_status=RunStatus.paused)

    assert_is_a_problem(f.submit(f.flag), status=503, code="run_paused")
    assert f.awards() == []


def test_a_finished_run_is_409_run_not_running_with_run_status_and_counts_nothing(
    flagged: Build,
) -> None:
    f = flagged(run_status=RunStatus.finished)

    response = f.submit(f.flag)

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "run_not_running"
    assert body["run_status"] == "finished"
    assert f.row().flag_window_attempts == 0
    assert f.awards() == []


def test_a_row_still_provisioning_is_409_challenge_not_active_and_counts_nothing(
    flagged: Build,
) -> None:
    f = flagged(row_state=State.provisioning)

    response = f.submit(f.flag)

    assert response.status_code == 409
    assert response.json()["code"] == "challenge_not_active"
    row = f.row()
    assert row.flag_window_attempts == 0
    assert row.state is State.provisioning
    assert f.awards() == []


def test_the_run_is_checked_before_the_rows_state(flagged: Build) -> None:
    f = flagged(run_status=RunStatus.paused, row_state=State.provisioning)

    response = f.submit(f.flag)

    assert response.status_code == 503
    assert response.json()["code"] == "run_paused"


# =============================================================== the checks again, after the locks


def _race(monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], None]) -> None:
    """What happens in another transaction between the route's checks and the solve's locks: the
    change is made in the database behind the caller's objects, and the real solve then runs."""
    real = solve_service.solve_challenge

    def raced(db: Any, run: Any, team: Any, challenge: Any, **kwargs: Any) -> Any:
        change(db)
        return real(db, run, team, challenge, **kwargs)

    monkeypatch.setattr("gameframework.api.challenges.solve_challenge", raced)


def test_a_row_solved_between_the_checks_and_the_lock_answers_200(
    flagged: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teammate's solve committed after this route read the row `active`: the locks find a solve
    that has happened, and the answer is the same `200`, never an error."""
    f = flagged()
    _race(
        monkeypatch,
        lambda db: db.execute(
            update(TeamChallenge)
            .where(TeamChallenge.team_id == f.world.team.id)
            .values(state=State.solved, solved_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        ),
    )

    response = f.submit(f.flag)

    assert response.status_code == 200
    assert response.json() == SOLVED
    assert f.awards() == []  # the other transaction's solve is the one that counts


def test_a_run_paused_between_the_checks_and_the_lock_answers_503_and_does_not_solve(
    flagged: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = flagged()
    _race(
        monkeypatch,
        lambda db: db.execute(
            update(EventRun)
            .where(EventRun.id == f.world.run.id)
            .values(status=RunStatus.paused)
            .execution_options(synchronize_session=False)
        ),
    )

    response = f.submit(f.flag)

    assert response.status_code == 503
    assert response.json()["code"] == "run_paused"
    assert f.awards() == []
    assert f.row().state is State.active


# =============================================================== who may call it


def test_a_player_of_a_team_whose_run_has_no_such_challenge_gets_404(flagged: Build) -> None:
    f = flagged()
    definition = make_event_definition(f.world.db, slug=f"other-{uuid.uuid4().hex[:8]}")
    other_run = make_event_run(f.world.db, definition, status=RunStatus.finished)
    stranger = make_user(f.world.db, username="stranger", password_hash=hash_password("stranger"))
    stranger_team = make_team(f.world.db, other_run, captain=stranger)
    make_participation(f.world.db, stranger, other_run, team_id=stranger_team.id)
    f.login(stranger)

    response = f.submit(f.flag)

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"
    assert f.row().flag_window_attempts == 0
    assert f.row().state is State.active


def test_a_challenge_that_exists_nowhere_is_404(flagged: Build) -> None:
    f = flagged()

    response = f.submit(f.flag, uuid.uuid4())

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"


def test_a_player_with_no_participation_in_any_run_gets_404(flagged: Build) -> None:
    f = flagged()
    unplaced = make_user(f.world.db, username="unplaced", password_hash=hash_password("unplaced"))
    # The login route refuses an account that belongs to no run (api-surface.md §2.2), so the
    # session is issued directly, with `issue_session`, and not through it.
    sign_in_directly(f.client, f.world.db, unplaced)

    response = f.submit(f.flag)

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "object_not_found"
    assert f.row().flag_window_attempts == 0


def test_a_participant_with_no_team_yet_gets_404(flagged: Build) -> None:
    f = flagged()
    f.world.participations[1].team_id = None
    f.world.db.commit()

    response = f.submit(f.flag)

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"


def test_a_team_with_no_row_for_the_challenge_gets_404(flagged: Build) -> None:
    """A run that has not started has no `team_challenge` rows yet (data-model.md §3.12)."""
    f = flagged()
    f.world.db.execute(delete(TeamChallenge).where(TeamChallenge.team_id == f.world.team.id))
    f.world.db.commit()

    response = f.submit(f.flag)

    assert response.status_code == 404
    assert response.json()["code"] == "object_not_found"


def test_a_missing_csrf_token_is_refused_and_nothing_is_counted(
    raw_client: TestClient, make_solve_world: MakeSolveWorld, serve: Callable[[World], None]
) -> None:
    world = make_solve_world(solve_mode="flag", produces=(("flag", RewardType.token),))
    serve(world)
    flag = generate_reward(world.db, world.run, world.team, world.produced["flag"], world.settings)
    user = world.users[1]
    user.password_hash = hash_password(user.username)
    world.db.commit()
    response = raw_client.post(
        "/api/v1/auth/login",
        json={"username": user.username, "password": user.username},
        headers={"X-CSRF-Token": raw_client.get("/api/v1/auth/csrf").json()["csrf_token"]},
    )
    assert response.status_code == 200, response.text

    refused = raw_client.post(_path(world.challenge.id), json={"flag": flag["token"]})
    forged = raw_client.post(
        _path(world.challenge.id),
        json={"flag": flag["token"]},
        headers={"X-CSRF-Token": "forged"},
    )

    for answer in (refused, forged):
        assert answer.status_code == 403
        assert answer.json()["code"] == "csrf_token_invalid"
    world.db.refresh(world.row)
    assert world.row.state is State.active
    assert world.row.flag_window_attempts == 0


def test_a_staff_session_is_refused_the_route_by_role(
    client: TestClient, make_solve_world: MakeSolveWorld, serve: Callable[[World], None]
) -> None:
    world = make_solve_world(solve_mode="flag", produces=(("flag", RewardType.token),))
    serve(world)
    login(client, world.db, Role.admin)

    response = client.post(_path(world.challenge.id), json={"flag": "x"})

    assert response.status_code == 403
    assert response.json()["code"] == "role_denied"


def test_no_session_is_401(raw_client: TestClient) -> None:
    response = raw_client.post(_path(uuid.uuid4()), json={"flag": "x"})

    assert response.status_code == 401
    assert response.json()["code"] == "session_required"


# =============================================================== the submission is nowhere


def _dump_database(db: Session) -> str:
    """Every row of every table, as text."""
    parts: list[str] = []
    for table in Base.metadata.sorted_tables:
        parts.extend(repr(tuple(row)) for row in db.execute(select(table)).all())
    return "\n".join(parts)


def _correct(f: Flagged) -> tuple[str, int]:
    return f.flag, 200


def _wrong(f: Flagged) -> tuple[str, int]:
    return f.wrong(), 422


def _too_long(f: Flagged) -> tuple[str, int]:
    return "L" * 200 + uuid.uuid4().hex + "L" * 100, 422


def _limited(f: Flagged) -> tuple[str, int]:
    f.exhaust(10)
    return f.wrong(), 429


def _padded(f: Flagged) -> tuple[str, int]:
    return f"  {f.flag}\t", 200


def _already(f: Flagged) -> tuple[str, int]:
    return f.wrong(), 200


def _mismatch(f: Flagged) -> tuple[str, int]:
    return f.wrong(), 409


def _paused(f: Flagged) -> tuple[str, int]:
    return f.wrong(), 503


OUTCOMES: dict[str, tuple[dict[str, Any], Callable[[Flagged], tuple[str, int]]]] = {
    "solved": ({}, _correct),
    "solved-with-padding": ({}, _padded),
    "flag-incorrect": ({}, _wrong),
    "request-invalid": ({}, _too_long),
    "rate-limited": ({}, _limited),
    "solve-mode-mismatch": ({"solve_mode": "callback", "produces": ()}, _mismatch),
    "already-solved": ({"row_state": State.solved}, _already),
    "run-paused": ({"run_status": RunStatus.paused}, _paused),
    "run-finished": ({"run_status": RunStatus.finished}, _mismatch),
    "challenge-not-active": ({"row_state": State.provisioning}, _mismatch),
}


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_the_submitted_value_is_in_no_log_no_response_and_no_stored_column(
    flagged: Build, caplog: pytest.LogCaptureFixture, outcome: str
) -> None:
    kwargs, choose = OUTCOMES[outcome]
    f = flagged(**kwargs)
    caplog.set_level(logging.DEBUG)

    submitted, expected_status = choose(f)
    response = f.submit(submitted)

    assert response.status_code == expected_status, response.text
    secret = submitted.strip()
    headers = "\n".join(f"{k}: {v}" for k, v in response.headers.items())
    stored = _dump_database(f.world.db)
    assert secret not in response.text
    assert secret not in headers
    assert secret not in caplog.text
    assert secret not in stored
    if f.flag:
        # The vault's token is the flag; it is stored only enciphered, and never said.
        assert f.flag not in caplog.text
        assert f.flag not in stored
        assert f.flag not in response.text


# =============================================================== two teammates, one flag


def _team_with_a_player(f: Flagged) -> tuple[Team, User]:
    """The rival team, given a player to submit for it and a token of its own."""
    team = f.rival
    assert team is not None
    user = make_user(
        f.world.db, username=f"p-{team.id}", password_hash=hash_password(f"p-{team.id}")
    )
    make_participation(f.world.db, user, f.world.run, team_id=team.id)
    generate_reward(f.world.db, f.world.run, team, f.world.produced["flag"], f.world.settings)
    f.world.db.commit()
    return team, user


def _second_challenge(f: Flagged) -> tuple[Challenge, TeamChallenge, str]:
    """Another `flag` challenge of the same definition and its row for the world's team,
    `startable`, with the token the team holds for it."""
    db, world = f.world.db, f.world
    definition = db.get(EventDefinition, world.run.event_definition_id)
    assert definition is not None
    highest = db.execute(
        select(func.max(Challenge.order_num)).where(Challenge.event_definition_id == definition.id)
    ).scalar_one()
    challenge = make_challenge(
        db, definition, order_num=highest + 1, minigame_id=f"second-{uuid.uuid4().hex[:8]}"
    )
    make_minigame_instance(
        db, world.run, minigame_id=challenge.minigame_id, solve_mode=SolveMode.flag
    )
    reward = make_reward_definition(db, challenge, name="flag", type=RewardType.token)
    flag = generate_reward(db, world.run, world.team, reward, world.settings)["token"]
    row = make_team_challenge(
        db,
        world.team,
        challenge,
        state=State.startable,
        started_at=world.row.started_at,
        callback_jti=uuid.uuid4(),
    )
    return challenge, row, flag


@pytest.fixture
def real_engine(fresh_install_db: Session) -> Iterator[Engine]:
    """Requests served by sessions of their own, on a committed database: the savepoint fixture
    holds one connection and could say nothing about a lock another backend holds."""
    engine = fresh_install_db.get_bind().engine  # type: ignore[union-attr]

    def get_real_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = get_real_session
    try:
        yield engine
    finally:
        app.dependency_overrides.pop(get_session, None)


def test_two_teammates_racing_the_correct_flag_make_one_solve_and_both_are_answered_200(
    fresh_install_db: Session,
    real_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = fresh_install_db
    settings = get_settings().model_copy(
        update={"vault_key": (1, b"k" * 32), "data_dir": tmp_path / "data"}
    )
    ensure_signing_key(settings)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setattr(solve_service, "get_settings", lambda: settings)

    definition = make_event_definition(db)
    run = make_event_run(
        db, definition, status=RunStatus.running, scoring_mode=ScoringMode.challenge
    )
    challenge = make_challenge(db, definition, minigame_id="race-flag-game", points=10)
    make_minigame_instance(db, run, minigame_id=challenge.minigame_id, solve_mode=SolveMode.flag)
    reward = make_reward_definition(db, challenge, name="flag", type=RewardType.token)
    team = make_team(db, run)
    rival = make_team(db, run)  # its open row keeps the run running after this team's solve
    for each in (team, rival):
        make_team_challenge(
            db,
            each,
            challenge,
            state=State.active,
            started_at=datetime.now(UTC),
            callback_jti=uuid.uuid4(),
        )
    flag = generate_reward(db, run, team, reward, settings)["token"]
    mates = [
        make_user(db, username=f"mate-{i}", password_hash=hash_password(f"mate-{i}"))
        for i in range(2)
    ]
    for mate in mates:
        make_participation(db, mate, run, team_id=team.id)
    db.commit()
    challenge_id, team_id = challenge.id, team.id
    mate_logins = [(mate.id, mate.username) for mate in mates]

    barrier = threading.Barrier(2, timeout=5.0)
    real = solve_service.solve_challenge

    def together(*args: Any, **kwargs: Any) -> Any:
        try:
            barrier.wait()  # both are at the solve's door before either takes the run's lock
        except threading.BrokenBarrierError:
            pass
        return real(*args, **kwargs)

    monkeypatch.setattr("gameframework.api.challenges.solve_challenge", together)

    def submit_as(username: str) -> httpx.Response:
        # No lifespan: the installation's bootstrap has nothing to do with the race.
        http = TestClient(
            app, base_url="https://app.event.example.com", client=("127.0.0.1", 50000)
        )
        pre_session = http.get("/api/v1/auth/csrf").json()["csrf_token"]
        logged_in = http.post(
            "/api/v1/auth/login",
            json={"username": username, "password": username},
            headers={"X-CSRF-Token": pre_session},
        )
        assert logged_in.status_code == 200, logged_in.text
        csrf = http.get("/api/v1/auth/csrf").json()["csrf_token"]
        return http.post(_path(challenge_id), json={"flag": flag}, headers={"X-CSRF-Token": csrf})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit_as, username) for _id, username in mate_logins]
        answers = [future.result(timeout=60) for future in futures]

    assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
    assert [a.json() for a in answers] == [SOLVED, SOLVED]
    with Session(real_engine) as check:
        awards = check.scalar(select(func.count()).select_from(ScoreEntry))
        solved = check.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "challenge_solved")
        )
        teardowns = check.scalar(
            select(func.count()).select_from(Job).where(Job.job_type == jobs.TEARDOWN_JOB_TYPE)
        )
        row = check.get(TeamChallenge, (team_id, challenge_id))
        assert row is not None
        solver = row.solved_by_user_id
        attempts = row.flag_window_attempts
    assert awards == 1
    assert solved == 1
    assert teardowns == 1
    assert solver in {user_id for user_id, _name in mate_logins}
    assert attempts == 2  # both submissions were counted, each in its own short transaction


def test_a_lone_surrogate_in_the_submission_is_refused_and_never_an_encoding_error(
    flagged: Build,
) -> None:
    """JSON can spell a code point no UTF-8 string holds. Validation refuses it before the route
    runs, so the encode that precedes the compare never meets one."""
    f = flagged()

    response = f.client.post(
        _path(f.world.challenge.id),
        content=b'{"flag": "\\ud800"}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["code"] == "request_invalid"
