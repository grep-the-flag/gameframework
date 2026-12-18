"""M3-Task-Plan.md Task 9: the run preflight's runtime half — the pinned images present in the
agent's local store, and the callback ingress (api-surface.md §2.6; orchestrator-agent-contract.md
§5.5, §6; SDK contract §3.4 check 14); and Task 18 Step 3a, the daemon's own confinement
(orchestrator-agent-contract.md §3.4, §6).

Every test here drives a strict `FakeAgent` (H2) through the route: no image is present unless the
test says so, and the ingress is running and healthy unless the test scripts it otherwise. The
shared `client` fixtures hand the M2 suites a permissive agent instead; that is the only thing
those suites see of this task.
"""

import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import gameframework_sdk.validation as sdk_validation
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.api.deps import get_orchestrator
from gameframework.config import Settings, get_settings
from gameframework.db.models.identity import Role, User
from gameframework.db.models.runs import EventRun
from gameframework.db.models.runtime import MinigameInstance
from gameframework.main import app
from gameframework.services.orchestrator import AgentError, HttpOrchestrator
from gameframework.services.orchestrator_models import (
    ContainerDiskLimit,
    ContainerState,
    Health,
    QueryObservedStateRequest,
)
from gameframework.services.passwords import hash_password
from gameframework.services.preflight import compute_config_hash

from ..conftest import (
    make_companion_block,
    make_installed_artifact,
    make_minigame_manifest,
    make_participation,
    make_team,
    make_user,
)
from ..fake_agent import FakeAgent

ADMIN_PASSWORD = "Admin-Passw0rd!"


@dataclass(frozen=True)
class Game:
    """One minigame as the store holds it and the run pins it."""

    id: str
    main_char: str = "a"
    companion_char: str | None = None
    manifest_image: str | None = None  # None: the repository, with no digest

    @property
    def main_digest(self) -> str:
        return "sha256:" + self.main_char * 64

    @property
    def companion_digest(self) -> str | None:
        return None if self.companion_char is None else "sha256:" + self.companion_char * 64

    @property
    def main_ref(self) -> str:
        return f"ghcr.io/org/{self.id}@{self.main_digest}"

    @property
    def companion_ref(self) -> str:
        assert self.companion_digest is not None
        return f"ghcr.io/org/{self.id}-companion@{self.companion_digest}"


@pytest.fixture
def agent(client: TestClient) -> FakeAgent:
    """A strict `FakeAgent` in place of the permissive one `client` installs; `client` removes the
    override at its own teardown."""
    fake = FakeAgent()
    app.dependency_overrides[get_orchestrator] = lambda: fake
    return fake


def _stock(agent: FakeAgent, *games: Game) -> None:
    for game in games:
        agent.set_image(game.main_ref)
        if game.companion_digest is not None:
            agent.set_image(game.companion_ref)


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


def _run_of(client: TestClient, db_session: Session, *games: Game) -> EventRun:
    """A published definition with one challenge per game, a run of it and one teamed
    participation — the minimal roster the database half passes on."""
    _login_as_admin(client, db_session)
    for game in games:
        companion = (
            {"companion": make_companion_block(game.id, game.companion_digest)}
            if game.companion_digest is not None
            else {}
        )
        make_installed_artifact(
            db_session,
            artifact_id=game.id,
            version="1.0.0",
            manifest=make_minigame_manifest(
                game.id,
                "1.0.0",
                image=game.manifest_image or f"ghcr.io/org/{game.id}",
                **companion,
            ),
            image_digest=game.main_digest,
            companion_image_digest=game.companion_digest,
        )
    challenges: list[dict[str, object]] = []
    for order, game in enumerate(games, start=1):
        challenges.append(
            {
                "id": f"chal-{order}",
                "order": order,
                "title": {"en": game.id},
                "text": {"en": game.id},
                "minigame": {"id": game.id, "version": ">=1.0,<2.0"},
                "points": 10,
            }
        )
    draft = client.post("/api/v1/event-definitions")
    assert draft.status_code == 201, draft.text
    patched = client.patch(
        f"/api/v1/event-definitions/{draft.json()['id']}",
        json={"challenges": challenges},
        headers={"If-Match": "1"},
    )
    assert patched.status_code == 200, patched.text
    published = client.post(f"/api/v1/event-definitions/{patched.json()['id']}/publish")
    assert published.status_code == 200, published.text
    created = client.post(f"/api/v1/event-definitions/{published.json()['id']}/runs")
    assert created.status_code == 201, created.text
    run = db_session.get(EventRun, uuid.UUID(created.json()["id"]))
    assert run is not None
    make_participation(db_session, run=run, team_id=make_team(db_session, run=run).id)
    return run


def _report(client: TestClient, run: EventRun) -> dict[str, Any]:
    response = client.post(f"/api/v1/runs/{run.id}/preflight")
    assert response.status_code == 200, response.text
    return response.json()


def _preflight(client: TestClient, run: EventRun) -> tuple[bool, list[str]]:
    report = _report(client, run)
    return report["passed"], report["errors"]


def _queries(agent: FakeAgent) -> list[list[str]]:
    return [
        list(request.image_refs)
        for command, request in agent.calls
        if command == "query_observed_state" and isinstance(request, QueryObservedStateRequest)
    ]


@contextmanager
def _settings(**update: object) -> Generator[None]:
    settings = get_settings().model_copy(update=update)
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_settings, None)


# ---------------------------------------------------------------------------
# image presence
# ---------------------------------------------------------------------------


def test_a_run_whose_pinned_images_are_all_present_passes_on_one_query_and_never_pulls(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    solo, duo, other = Game("mini-solo", "a"), Game("mini-duo", "b", "c"), Game("mini-other", "d")
    _stock(agent, solo, duo, other)
    run = _run_of(client, db_session, solo, duo, other)

    passed, errors = _preflight(client, run)

    assert (passed, errors) == (True, [])
    # One query for the whole run, asking for every pinned image — the companion's included — and
    # nothing else: the preflight looks up and never pulls.
    assert [command for command, _ in agent.calls] == ["query_observed_state"]
    [asked] = _queries(agent)
    assert sorted(asked) == sorted([solo.main_ref, duo.main_ref, duo.companion_ref, other.main_ref])


def test_a_missing_main_image_fails_naming_the_minigame_and_the_main_image_by_reference(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    present, missing = Game("mini-present", "a"), Game("mini-missing", "b")
    _stock(agent, present)
    run = _run_of(client, db_session, present, missing)

    passed, errors = _preflight(client, run)

    assert passed is False
    [error] = errors
    assert "mini-missing" in error
    assert "main image" in error
    assert missing.main_ref in error


def test_a_companion_image_alone_missing_fails_naming_the_companion(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    duo = Game("mini-duo", "a", "c")
    agent.set_image(duo.main_ref)  # the main image is there, the companion's is not
    run = _run_of(client, db_session, duo)

    passed, errors = _preflight(client, run)

    assert passed is False
    [error] = errors
    assert "mini-duo" in error
    assert "companion image" in error
    assert duo.companion_ref in error
    assert "main image" not in error
    assert duo.main_ref not in error


def test_a_main_image_alone_missing_of_a_two_container_minigame_names_only_the_main(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    duo = Game("mini-duo", "a", "c")
    agent.set_image(duo.companion_ref)
    run = _run_of(client, db_session, duo)

    passed, errors = _preflight(client, run)

    assert passed is False
    [error] = errors
    assert "main image" in error
    assert duo.main_ref in error
    assert "companion image" not in error


def test_both_images_of_a_two_container_minigame_missing_are_two_findings(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    duo = Game("mini-duo", "a", "c")
    run = _run_of(client, db_session, duo)

    passed, errors = _preflight(client, run)

    assert passed is False
    assert len(errors) == 2
    assert sum("main image" in error for error in errors) == 1
    assert sum("companion image" in error for error in errors) == 1


@pytest.mark.parametrize(
    "manifest_image",
    [
        pytest.param(None, id="repository-only"),
        pytest.param("ghcr.io/org/mini-pin@sha256:" + "9" * 64, id="carrying-another-digest"),
    ],
)
def test_the_reference_asked_for_is_the_manifests_repository_at_the_pinned_digest(
    client: TestClient, db_session: Session, agent: FakeAgent, manifest_image: str | None
) -> None:
    """The pin is the authority: whatever digest the manifest's `image` carries, if it carries one,
    the agent is asked about the digest the run pinned."""
    game = Game("mini-pin", "a", manifest_image=manifest_image)
    _stock(agent, game)
    run = _run_of(client, db_session, game)

    passed, errors = _preflight(client, run)

    assert (passed, errors) == (True, [])
    assert _queries(agent) == [[game.main_ref]]


# ---------------------------------------------------------------------------
# the callback ingress
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "health", "cause"),
    [
        pytest.param("exited", "healthy", "not running (state: exited)", id="exited"),
        pytest.param("missing", "none", "not running (state: missing)", id="missing"),
        pytest.param("running", "unhealthy", "not healthy (health: unhealthy)", id="unhealthy"),
        pytest.param("running", "starting", "not healthy (health: starting)", id="starting"),
        pytest.param("running", "none", "not healthy (health: none)", id="no-healthcheck"),
    ],
)
def test_a_callback_ingress_that_is_not_running_and_healthy_fails_naming_its_cause(
    client: TestClient,
    db_session: Session,
    agent: FakeAgent,
    state: ContainerState,
    health: Health,
    cause: str,
) -> None:
    game = Game("mini-solo")
    _stock(agent, game)
    agent.script_callback_ingress(state=state, health=health)
    run = _run_of(client, db_session, game)

    passed, errors = _preflight(client, run)

    assert passed is False
    [error] = errors
    assert "callback ingress" in error
    assert cause in error


def test_a_callback_ingress_running_and_healthy_passes(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    game = Game("mini-solo")
    _stock(agent, game)
    agent.script_callback_ingress(state="running", health="healthy")
    run = _run_of(client, db_session, game)

    assert _preflight(client, run) == (True, [])


def test_an_ingress_that_goes_down_after_a_pass_takes_the_pass_with_it(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    """The last preflight is the one that counts (api-surface.md §2.6). Nothing the runtime checks
    read is in the config hash, so the hash is still current here and cannot be what refuses the
    start: the cleared pass is."""
    game = Game("mini-solo")
    _stock(agent, game)
    run = _run_of(client, db_session, game)
    assert _preflight(client, run) == (True, [])
    agent.script_callback_ingress(state="exited", health="unhealthy")

    assert _preflight(client, run)[0] is False

    db_session.refresh(run)
    assert run.preflight_passed_at is None
    assert run.preflight_config_hash == compute_config_hash(db_session, run, get_settings())
    start = client.post(f"/api/v1/runs/{run.id}/transition", json={"action": "start"})
    assert (start.status_code, start.json()["code"]) == (409, "preflight_not_current")


def test_callback_missing_from_the_effective_reserved_labels_fails(
    client: TestClient, db_session: Session, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SDK contract §3.4 check 14: `callback` is the floor of the reserved list. Configuration only
    adds to it, so the one way it goes missing is the floor itself being altered; the preflight
    asserts it rather than trusting it."""
    game = Game("mini-solo")
    _stock(agent, game)
    run = _run_of(client, db_session, game)
    monkeypatch.setattr(sdk_validation, "RESERVED_HOST_LABELS", frozenset())

    passed, errors = _preflight(client, run)

    assert passed is False
    [error] = errors
    assert "callback" in error
    assert "reserved" in error


def test_the_installations_own_reserved_labels_count_towards_the_effective_set(
    client: TestClient, db_session: Session, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The effective set is the floor together with the installation's labels, so `callback`
    listed by the operator is enough where the floor has lost it."""
    game = Game("mini-solo")
    _stock(agent, game)
    run = _run_of(client, db_session, game)
    monkeypatch.setattr(sdk_validation, "RESERVED_HOST_LABELS", frozenset())

    with _settings(reserved_host_labels=["callback"]):
        assert _preflight(client, run) == (True, [])


# ---------------------------------------------------------------------------
# the agent unreachable or answering an error: a named result, never a 500
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        pytest.param(
            AgentError(None, None, "ConnectError", transient=True),
            "orchestrator agent unreachable (ConnectError)",
            id="refused-connection",
        ),
        pytest.param(
            AgentError(503, "runtime_unavailable", None, transient=True),
            "orchestrator agent unreachable (runtime_unavailable)",
            id="transient-5xx",
        ),
        pytest.param(
            AgentError(504, None, None, transient=True),
            "orchestrator agent unreachable (status 504)",
            id="transient-5xx-without-a-code",
        ),
        pytest.param(
            AgentError(401, "unauthenticated", None, transient=False),
            "orchestrator agent answered an error (unauthenticated)",
            id="permanent-4xx",
        ),
        pytest.param(
            AgentError(200, "invalid_response", None, transient=False),
            "orchestrator agent answered an error (invalid_response)",
            id="answer-that-is-not-the-contracts",
        ),
        pytest.param(
            AgentError(404, None, None, transient=False),
            "orchestrator agent answered an error (status 404)",
            id="permanent-without-a-code",
        ),
    ],
)
def test_an_agent_that_cannot_answer_fails_the_preflight_with_a_named_result(
    client: TestClient,
    db_session: Session,
    agent: FakeAgent,
    failure: AgentError,
    expected: str,
) -> None:
    game = Game("mini-solo")
    _stock(agent, game)
    agent.fail_next("query_observed_state", failure)
    run = _run_of(client, db_session, game)

    passed, errors = _preflight(client, run)

    # Neither the images nor the ingress could be read, so neither is reported as failing.
    assert (passed, errors) == (False, [expected])
    db_session.refresh(run)
    assert run.preflight_passed_at is None
    assert run.preflight_config_hash is None
    assert (
        db_session.execute(
            select(MinigameInstance).where(MinigameInstance.event_run_id == run.id)
        ).first()
        is None
    )


def test_an_agent_failure_is_reported_beside_the_database_halfs_findings(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    game = Game("mini-solo")
    agent.fail_next("query_observed_state", AgentError(None, None, "ConnectError", transient=True))
    run = _run_of(client, db_session, game)
    make_participation(db_session, run=run, team_id=None)

    passed, errors = _preflight(client, run)

    assert passed is False
    assert len(errors) == 2
    assert any("has no team" in error for error in errors)
    assert any("orchestrator agent unreachable" in error for error in errors)


# ---------------------------------------------------------------------------
# the daemon's confinement (orchestrator-agent-contract.md §3.4)
# ---------------------------------------------------------------------------

NO_SECCOMP = "the container runtime reports no seccomp confinement"
NO_USER_NAMESPACE = "the container runtime reports no user-namespace remap and is not rootless"
NO_MANDATORY_ACCESS = "the container runtime reports neither AppArmor nor SELinux"
SECCOMP, USERNS, APPARMOR = "name=seccomp,profile=builtin", "name=userns", "name=apparmor"


def _unconfined(entry: str) -> str:
    return f"the container runtime reports an unconfined profile ({entry})"


@pytest.mark.parametrize(
    ("options", "errors", "warnings"),
    [
        pytest.param([SECCOMP, USERNS, APPARMOR], [], [], id="everything"),
        pytest.param([SECCOMP, USERNS, "name=selinux"], [], [], id="selinux-for-apparmor"),
        pytest.param([SECCOMP, "name=rootless", APPARMOR], [], [], id="rootless-for-userns"),
        pytest.param(
            ["name=seccomp,profile=/etc/docker/own.json", USERNS, APPARMOR], [], [],
            id="a-seccomp-profile-of-the-operators-own",
        ),
        pytest.param([SECCOMP, APPARMOR], [], [NO_USER_NAMESPACE], id="no-userns"),
        pytest.param([SECCOMP, USERNS], [], [NO_MANDATORY_ACCESS], id="no-apparmor-or-selinux"),
        pytest.param(
            [SECCOMP, "name=cgroupns"], [], [NO_USER_NAMESPACE, NO_MANDATORY_ACCESS],
            id="two-warnings-fail-nothing",
        ),
        pytest.param([USERNS, APPARMOR], [NO_SECCOMP], [], id="no-seccomp"),
        pytest.param(
            [], [NO_SECCOMP], [NO_USER_NAMESPACE, NO_MANDATORY_ACCESS], id="nothing-at-all"
        ),
        pytest.param(
            ["name=seccomp,profile=unconfined", USERNS, APPARMOR],
            [_unconfined("name=seccomp,profile=unconfined")], [],
            id="seccomp-unconfined",
        ),
        pytest.param(
            [SECCOMP, "name=seccomp,profile=unconfined", USERNS, APPARMOR],
            [_unconfined("name=seccomp,profile=unconfined")], [],
            id="one-of-two-seccomp-entries-unconfined",
        ),
        pytest.param(
            [SECCOMP, USERNS, "name=apparmor,profile=unconfined"],
            [_unconfined("name=apparmor,profile=unconfined")], [],
            id="apparmor-unconfined",
        ),
        pytest.param(
            [SECCOMP, USERNS, APPARMOR, "name=other,mode=x,profile=unconfined"],
            [_unconfined("name=other,mode=x,profile=unconfined")], [],
            id="any-other-option-unconfined",
        ),
        # An entry that is not of the form names nothing, whatever it looks like.
        pytest.param(
            ["seccomp", "userns", "apparmor"],
            [NO_SECCOMP], [NO_USER_NAMESPACE, NO_MANDATORY_ACCESS],
            id="not-the-form-docker-reports",
        ),
    ],
)  # fmt: skip
def test_the_daemons_confinement_is_checked_as_it_reports_it(
    client: TestClient, db_session: Session, agent: FakeAgent,
    options: list[str], errors: list[str], warnings: list[str],
) -> None:  # fmt: skip
    game = Game("mini-solo")
    _stock(agent, game)
    agent.script_runtime(driver="compose", security_options=options)
    run = _run_of(client, db_session, game)

    report = _report(client, run)

    assert report == {"passed": not errors, "errors": errors, "warnings": warnings}
    db_session.refresh(run)
    assert (run.preflight_passed_at is not None) is (not errors)


def test_a_failing_preflight_tells_its_warnings_too(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    game = Game("mini-solo")
    _stock(agent, game)
    agent.script_callback_ingress(state="exited", health="unhealthy")
    run = _run_of(client, db_session, game)
    make_participation(db_session, run=run, team_id=None)

    report = _report(client, run)

    assert report["passed"] is False
    assert len(report["errors"]) == 2
    assert report["warnings"] == [NO_USER_NAMESPACE, NO_MANDATORY_ACCESS]


def test_where_the_agent_did_not_answer_there_is_nothing_to_warn_of(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    game = Game("mini-solo")
    agent.fail_next("query_observed_state", AgentError(None, None, "ConnectError", transient=True))
    run = _run_of(client, db_session, game)

    report = _report(client, run)

    assert (len(report["errors"]), report["warnings"]) == (1, [])


# ---------------------------------------------------------------------------
# the disk bound (orchestrator-agent-contract.md §3.4, §6; M3 Task 20, item (h), Q7, Q16, S2)
# ---------------------------------------------------------------------------

NO_DISK_BOUND = (
    "the disk bound is switched off (GF_AGENT_CONTAINER_DISK_LIMIT is empty): a game can fill the "
    "host's disk"
)


def _not_enforced(size: int) -> str:
    return (
        f"the container runtime does not enforce the disk bound of {size} bytes "
        "(GF_AGENT_CONTAINER_DISK_LIMIT): the agent's probe at its start saw no quota enforced"
    )


def test_a_configured_bound_the_daemon_does_not_enforce_fails_the_preflight(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    # S2: a High does not stand behind a warning. With a bound configured and no quota enforced,
    # the agent gives no game container the bound, and the run does not start.
    game = Game("mini-solo")
    _stock(agent, game)
    agent.script_runtime(
        driver="compose",
        security_options=[SECCOMP, USERNS, APPARMOR],
        container_disk_limit=ContainerDiskLimit(bytes=1024**3, enforced=False),
    )
    run = _run_of(client, db_session, game)

    report = _report(client, run)

    assert report == {"passed": False, "errors": [_not_enforced(1024**3)], "warnings": []}
    db_session.refresh(run)
    assert run.preflight_passed_at is None


def test_a_bound_switched_off_is_a_warning(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    # Q16, `(h)-2`: an operator may switch the bound off, and the preflight names it at every run.
    game = Game("mini-solo")
    _stock(agent, game)
    agent.script_runtime(
        driver="compose", security_options=[SECCOMP, USERNS, APPARMOR], container_disk_limit=None
    )
    run = _run_of(client, db_session, game)

    report = _report(client, run)

    assert report == {"passed": True, "errors": [], "warnings": [NO_DISK_BOUND]}
    db_session.refresh(run)
    assert run.preflight_passed_at is not None


# ---------------------------------------------------------------------------
# the dependency every test above replaces
# ---------------------------------------------------------------------------


def test_the_dependency_is_the_real_client_where_the_agent_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GF_AGENT_URL", "http://gf-agent:8000")
    monkeypatch.setenv("GF_AGENT_SECRET", "test-agent-secret-0123456789-abcdef")

    assert isinstance(get_orchestrator(Settings()), HttpOrchestrator)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# nothing new enters the config hash
# ---------------------------------------------------------------------------


def test_what_the_agent_reports_is_not_part_of_the_config_hash(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    """The hash is a function of the database and the configuration (data-model.md §3.9). A second
    preflight against an agent that reports another runtime, one with nothing to warn of, leaves it
    where the first put it, and it equals the hash computed with no agent in sight."""
    game = Game("mini-solo")
    _stock(agent, game)
    run = _run_of(client, db_session, game)
    warned = _report(client, run)
    assert (warned["passed"], len(warned["warnings"])) == (True, 2)
    db_session.refresh(run)
    first = run.preflight_config_hash
    assert first == compute_config_hash(db_session, run, get_settings())

    other = FakeAgent()
    _stock(other, game)
    other.set_image("ghcr.io/org/unrelated@sha256:" + "e" * 64)
    other.script_runtime(driver="swarm", security_options=[SECCOMP, USERNS, APPARMOR])
    app.dependency_overrides[get_orchestrator] = lambda: other

    assert _report(client, run) == {"passed": True, "errors": [], "warnings": []}
    db_session.refresh(run)
    assert run.preflight_config_hash == first


# ---------------------------------------------------------------------------
# the vault key
# ---------------------------------------------------------------------------


def test_a_missing_vault_key_is_its_own_named_preflight_failure(
    client: TestClient, db_session: Session, agent: FakeAgent
) -> None:
    """The start job draws every instance's credentials under the vault envelope, so a run that
    could not even begin to deploy is not passed — and the report names the key, not the job that
    would have failed on it."""
    game = Game("mini-solo", "a")
    _stock(agent, game)
    run = _run_of(client, db_session, game)

    with _settings(vault_key=None):
        passed, errors = _preflight(client, run)

    assert passed is False
    assert errors == ["the vault key is not configured (GF_VAULT_KEY)"]
    db_session.refresh(run)
    assert run.preflight_passed_at is None
    assert db_session.execute(select(MinigameInstance)).scalars().all() == []
