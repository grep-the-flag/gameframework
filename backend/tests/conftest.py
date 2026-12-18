"""Shared test fixtures — the only test-isolation mechanism for this milestone
(M2 Task 1a; see AGENTS.md and M2-Task-Plan.md Task 1a). Every later task's
suite uses these rather than building its own session, client or database.

The data factories below live here for the same reason: Tasks 3 through 19
all need minimal valid rows to build fixtures on top of, and a test module
importing helpers from another test module (rather than from conftest.py)
would let an unrelated suite's change break this one. One mechanism, one
place.

Not used by tests/db/test_migrations.py: `alembic upgrade head`/`downgrade
base` are DDL over a whole database and cannot run inside a wrapping
transaction, so that suite gets a database of its own per test, independently
of the template database built here.
"""

import atexit
import os
import shutil
import tempfile

# The one source for the test configuration. `from gameframework.main import
# app` below builds `Settings` at import, so these defaults come first: a
# default set after that import reaches nothing. `setdefault`, never
# assignment — a value a developer or a CI job sets explicitly still wins.
# Production never loads this file, so `Settings` keeps every no-default rule
# (ADR-0007, M2 Task 3) and the tests that build a `Settings` with a value
# missing on purpose are unaffected.
#
# GF_DATABASE_URL: the same name as .env.example and compose.yaml, so the repo
# has one variable rather than a per-context alias. The value is CI's service
# container and the Compose dev database. The role is the postgres image's
# bootstrap superuser, so it has CREATEDB — required because tests/db's
# fixture creates and drops scratch databases of its own for the
# migration-chain tests.
os.environ.setdefault(
    "GF_DATABASE_URL",
    "postgresql+psycopg://gameframework:gameframework@localhost:5432/gameframework",
)
# frontend_origin has no default (M2 Task 2): a misconfigured install must fail
# at startup rather than silently trust a documentation domain.
os.environ.setdefault("GF_FRONTEND_ORIGIN", "https://app.event.example.com")
# data_dir has no default either (M2 Task 3, ADR-0007): the framework draws the
# session-signing key into a file there, and that file is the one thing the
# `from gameframework.main import app` below needs to succeed at collection —
# every test, not just auth, would otherwise fail before running. A fresh
# directory per test process, never a fixed path, so two local runs never
# share a signing key — and the directory goes with the process, because it
# holds that key: removed at exit, and only when this file created it, never a
# `GF_DATA_DIR` the caller set.
if "GF_DATA_DIR" not in os.environ:
    _data_dir = tempfile.mkdtemp(prefix="gameframework-data-")
    atexit.register(shutil.rmtree, _data_dir, ignore_errors=True)
    os.environ["GF_DATA_DIR"] = _data_dir
# cookie_domain has no default either (M2 Task 3 Step 4, ADR-0007,
# api-surface.md §2.2): the session cookie's `Domain=` attribute is derived
# from it. Bare domain, no leading dot — the app supplies the dot itself.
os.environ.setdefault("GF_COOKIE_DOMAIN", "event.example.com")
# player_tcp_host/event_domain have no default either (M2 Task 13): the run
# preflight resolves <label>.event_domain into an instance hostname and hashes
# both into its config hash, and neither has a plausible-looking wrong value to
# fall back on.
os.environ.setdefault("GF_PLAYER_TCP_HOST", "event.example.com")
os.environ.setdefault("GF_EVENT_DOMAIN", "event.example.com")
# tcp_port_range has no default either, though for a different reason than the
# settings above: a range too small makes the preflight refuse loudly rather
# than fail silently. It is required because an operator who never chose one
# has opened no firewall rule for it.
os.environ.setdefault("GF_TCP_PORT_RANGE", "20000-29999")
# player_network_cidr has no default either (M3 Task 6, ADR-0008 rule 7, data-model.md §3.16):
# every route the proxy publishes accepts this one network as its source, and a guessed value would
# accept a network players are not on. RFC 5737's TEST-NET-1, which no real player network is.
os.environ.setdefault("GF_PLAYER_NETWORK_CIDR", "192.0.2.0/24")
# proxy_secret has no default either (M3 Task 6): the route it guards lists every minigame hostname.
# A test value of the agent secret's form, never a deployment's.
os.environ.setdefault("GF_PROXY_SECRET", "test-proxy-secret-0123456789-abcdef")
# agent_url and agent_secret have no default either (the stack always runs the agent): the backend's
# client of it is built from them. The secret is a test value of the agent secret's form, never a
# deployment's.
os.environ.setdefault("GF_AGENT_URL", "http://gf-agent:8000")
os.environ.setdefault("GF_AGENT_SECRET", "test-agent-secret-0123456789-abcdef")
# The vault key (`<version>:<base64 of 32 bytes>`): the run preflight and the start job refuse to go
# on without one, so a test that is not about the vault runs with one configured. A test of the
# vault's absence builds its `Settings` with the key unset.
os.environ.setdefault("GF_VAULT_KEY", "1:dGVzdC12YXVsdC1rZXktMDEyMzQ1Njc4OWFiY2RlZmc=")

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Connection, create_engine, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session

from gameframework.api.deps import get_orchestrator
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import (
    Challenge,
    ChallengeDependency,
    DefinitionStatus,
    DependencySource,
    EventDefinition,
    RewardDefinition,
    RewardType,
    ScoringMode,
    UnlockMode,
)
from gameframework.db.models.identity import BlockedAddress, Role, User
from gameframework.db.models.infrastructure import ArtifactType, InstalledArtifact, Job, JobState
from gameframework.db.models.play import TeamChallenge, TeamChallengeState
from gameframework.db.models.runs import EventParticipation, EventRun, ExportState, RunStatus, Team
from gameframework.db.models.runtime import (
    InstanceHealth,
    MinigameInstance,
    MinigamePort,
    PortSource,
    SolveMode,
)
from gameframework.db.session import get_session
from gameframework.main import app
from gameframework.services import jobs, start_job
from gameframework.services.preflight import pinned_reference
from gameframework.services.sessions import (
    BINDING_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    issue_session,
    session_binding,
)

from .fake_agent import FakeAgent

BACKEND_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


def _alembic_config(url: URL) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False))
    return cfg


def _terminate_backends(admin_connection: Connection, db_name: str) -> None:
    """Postgres refuses CREATE/DROP DATABASE while another session holds a
    connection to it. Every fixture here closes its own connections at
    teardown, but this is cheap insurance against a leaked one (a stray
    manual psql session, a not-yet-garbage-collected engine) rather than
    something the normal flow relies on — the same defensive call
    tests/db/test_migrations.py already makes before its own DROP DATABASE.
    """
    admin_connection.execute(
        text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = :db AND pid <> pg_backend_pid()"
        ),
        {"db": db_name},
    )


@pytest.fixture(scope="session")
def template_db_url() -> Iterator[URL]:
    """A database migrated to head exactly once for the whole test session.
    `db_session` opens its own connection to it per test; `fresh_install_db`
    clones it wholesale via CREATE DATABASE ... TEMPLATE. Session-scoped
    because migrating it is the expensive part and nothing here mutates it
    afterwards — every consumer either wraps a rolled-back transaction
    around its own connection or clones the whole database instead of
    writing to this one directly.
    """
    base_url = make_url(get_settings().database_url)
    db_name = f"test_template_{uuid.uuid4().hex}"
    admin_engine = create_engine(base_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        template_url = base_url.set(database=db_name)
        command.upgrade(_alembic_config(template_url), "head")
        yield template_url
    finally:
        with admin_engine.connect() as conn:
            _terminate_backends(conn, db_name)
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
        admin_engine.dispose()


@pytest.fixture()
def db_session(template_db_url: URL) -> Iterator[Session]:
    """One connection per test, wrapped in an outer transaction that is
    always rolled back at teardown — nothing a test does here is ever visible
    to another test or another connection.

    The session joins that transaction with `join_transaction_mode=
    "create_savepoint"`: SQLAlchemy issues a SAVEPOINT under the outer
    transaction and re-issues a fresh one on the next statement after a
    rollback, rather than leaving the connection's transaction aborted the
    way a bare `IntegrityError` would. This is the mechanism the constraint
    suite (Task 1a Step 3) exists to exercise: every test there triggers an
    `IntegrityError`, calls `.rollback()`, and keeps going in the same test
    on the same connection. Verified directly against Postgres before
    relying on it — see the Step 2 report.
    """
    engine = create_engine(template_db_url)
    try:
        connection = engine.connect()
        outer_transaction = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            outer_transaction.rollback()
            connection.close()
    finally:
        engine.dispose()


@pytest.fixture()
def fresh_install_db(template_db_url: URL) -> Iterator[Session]:
    """A brand-new database cloned from the migrated template, wholly its
    own — not wrapped in a rollback transaction like `db_session`. Bootstrap
    tests (Task 5) need this because "a fresh installation has exactly one
    admin" and "two fresh installs differ" describe a database nothing else
    has ever written to, which a shared schema rolled back per test cannot
    express. Cloning (CREATE DATABASE ... TEMPLATE) copies the whole
    migrated database at the filesystem level, so nothing here re-runs
    Alembic. Paid for only by the tests that ask for it.
    """
    base_url = make_url(get_settings().database_url)
    db_name = f"test_fresh_{uuid.uuid4().hex}"
    admin_engine = create_engine(base_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            # Postgres refuses to clone a template that has other sessions
            # connected to it — belt-and-suspenders alongside db_session's
            # own per-test engine disposal (see the Step 2 report for the
            # verification against a deliberately-held-open connection).
            _terminate_backends(conn, template_db_url.database or "")
            conn.execute(text(f'CREATE DATABASE "{db_name}" TEMPLATE "{template_db_url.database}"'))
        fresh_url = base_url.set(database=db_name)
        fresh_engine = create_engine(fresh_url)
        try:
            with Session(fresh_engine) as session:
                yield session
        finally:
            fresh_engine.dispose()
    finally:
        with admin_engine.connect() as conn:
            _terminate_backends(conn, db_name)
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
        admin_engine.dispose()


class _CsrfInjectingTestClient(TestClient):
    """`client`'s own class (M2-Task-Plan.md Task 3 Step 6): every
    mutating request gets a live `X-CSRF-Token` for free, fetched from
    `GET /auth/csrf` on this same client — sharing its cookie jar, so the
    token binds to whatever `sid` or pre-session cookie the jar already
    holds — unless the caller already set the header. The fix belongs
    here, in the fixture, rather than at each of the login matrix's and
    the lifecycle suite's own call sites: a helper each author has to
    remember to call would let a forgotten one read as a bug in the
    route instead of a missing test-fixture call.
    """

    _MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        if method.upper() in self._MUTATING_METHODS:
            headers = httpx.Headers(kwargs.get("headers"))
            if "x-csrf-token" not in headers:
                token_response = self.get("/api/v1/auth/csrf")
                if token_response.status_code != 200:
                    raise AssertionError(
                        "client fixture: GET /auth/csrf returned "
                        f"{token_response.status_code}, expected 200 — "
                        f"body: {token_response.text}"
                    )
                token = token_response.json()["csrf_token"]
                headers["X-CSRF-Token"] = token
                kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


def _test_client(db_session: Session, client_cls: type[TestClient]) -> Iterator[TestClient]:
    """The HTTPS API client every route test drives, at
    `https://app.event.example.com` — matching ADR-0007's domain-wide cookie
    (`Domain=.event.example.com`) and the `__Host-`-prefixed pre-session
    cookie, neither of which a compliant client stores over plain
    `http://testserver`. Runs the ASGI lifespan (`with TestClient(...) as
    ...`) so Task 3/5's startup hooks (signing key, initial admin) run per
    test once they exist.

    `app.dependency_overrides[get_session]` is bound to this fixture's own
    `db_session`, not a new one, so a route's writes and the test's own
    assertions read one transaction. Task 1a ships no route to prove that
    with; verified instead with a temporary diagnostic route added directly
    to `app` — see the Step 2 report for the method and result.

    `client=("127.0.0.1", 50000)` (Task 4 Step 5): Starlette's own default
    peer, `("testclient", 50000)`, is not a parseable IP address, and
    `services/blocking.py`'s `normalize_source` — an `ipaddress` parse of
    the resolved source on every `POST /auth/login`/`POST /auth/password`
    call — has no reason to tolerate one, since a real deployment's socket
    peer is always a real address. A loopback address here is what makes
    every existing test's login/password calls keep working now that those
    two routes resolve a source on every request; tests needing a
    *distinguishable* source of their own (`test_blocking.py`) build their
    own client rather than relying on this one.
    """

    def override_get_session() -> Iterator[Session]:
        yield db_session

    def override_get_orchestrator() -> FakeAgent:
        # Every image present and the callback ingress running and healthy (FakeAgent's default),
        # so a test that is not about the runtime sees a runtime with nothing wrong. A test that is
        # about it overrides this with a strict `FakeAgent` of its own.
        return FakeAgent(all_images_present=True)

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_orchestrator] = override_get_orchestrator
    try:
        with client_cls(
            app, base_url="https://app.event.example.com", client=("127.0.0.1", 50000)
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_orchestrator, None)


@pytest.fixture()
def raw_client(db_session: Session) -> Iterator[TestClient]:
    """The plain client, with no CSRF injection — what `test_csrf.py` and
    `test_restricted_session.py` drive instead of `client`: every test in
    those two files asserts something about a token being absent, wrong
    or hand-minted, so an injecting client would destroy every one of
    them (Task 3 Step 6).

    Raw duplicate cookies (Task 3's duplicate-session-cookie rejection):
    pass `headers={"Cookie": "a=1; a=2"}` on that one call. httpx never
    overwrites an explicit `Cookie` header with the jar's — but the
    suppression is total, not per-name: `http.cookiejar.CookieJar.
    add_cookie_header` only contributes a `Cookie` header when the request
    doesn't already carry one, so a request with an explicit header gets
    *none* of the jar's cookies, not just a deduplicated version of it. A
    raw-header call must therefore spell out every cookie the route needs —
    session cookie(s) *and* CSRF — or it fails for a reason that has nothing
    to do with the thing under test (a missing CSRF cookie reads as a CSRF
    bug, not the duplicate-cookie behaviour being exercised). Every other
    test uses `client.cookies`, the normal jar, which does not have this
    problem because it never sets a literal header itself.
    """
    yield from _test_client(db_session, TestClient)


@pytest.fixture()
def client(db_session: Session) -> Iterator[TestClient]:
    """The injecting client (`_CsrfInjectingTestClient` above) every
    non-CSRF-specific route test drives: a mutating call gets a live
    token for free, so the login matrix and the session-lifecycle suite
    need not fetch or attach one themselves.
    """
    yield from _test_client(db_session, _CsrfInjectingTestClient)


class JobExecutor:
    """H1 — the job executor helper (M3-Task-Plan.md, "How each orchestration task is verified
    without a live event").

    It drives **one tick** of the runner deterministically — claim, run, assert — with no
    background loop and no sleeping, against real PostgreSQL through the one shared `db_session`
    fixture. Time is the only thing it owns: the runner takes `now` as an argument, so a test moves
    a lease past its expiry or a backoff past its due time by passing a later instant, not by
    waiting.

    It is a helper, not a second isolation mechanism: it takes the session the caller already
    holds (M2 Task 1a).
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.handlers: dict[str, jobs.Handler] = {}
        # Ids of the jobs a handler was actually invoked for, in order — what
        # "the handler was not called" is asserted against.
        self.invoked: list[uuid.UUID] = []

    def now(self) -> datetime:
        return datetime.now(UTC)

    def register(self, job_type: str, handler: jobs.Handler) -> None:
        def recording(db: Session, job: Job, lease: jobs.Lease) -> None:
            self.invoked.append(job.id)
            handler(db, job, lease)

        self.handlers[job_type] = recording

    def tick(self, worker_id: str = "worker-1", *, now: datetime | None = None) -> Job | None:
        return jobs.run_once(
            self.db, worker_id, self.handlers, now=now if now is not None else self.now()
        )


@pytest.fixture()
def executor(db_session: Session) -> JobExecutor:
    return JobExecutor(db_session)


class StartJobs:
    """The one way a test gets a run started through the route (api-surface.md §2.6): `start`
    enqueues a durable job and answers `202`, and the run is `created` until a worker has run it.
    `settle` is that worker, for the jobs due now: the `start` handler on the H1 executor, over a
    `FakeAgent` whose store holds every image the run's instances pin and whose instances all
    answer health, so a start whose preconditions held runs to `running`. A test about the job
    itself — a failing agent, an unhealthy instance, a lost lease — drives the executor itself
    (tests/runs/test_start_job.py)."""

    def __init__(self, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
        self._db = db
        self.agent = FakeAgent()
        settings = get_settings().model_copy(update={"vault_key": (1, os.urandom(32))})

        def healthy(url: str) -> bool:
            return True

        def agent_for(_settings: Settings) -> FakeAgent:
            return self.agent

        monkeypatch.setattr(start_job, "get_settings", lambda: settings)
        monkeypatch.setattr(start_job, "orchestrator_from_settings", agent_for)
        monkeypatch.setattr(start_job, "probe_health", healthy)
        self._executor = JobExecutor(db)
        self._executor.register(jobs.START_JOB_TYPE, start_job.handle)

    def settle(self) -> list[Job]:
        """Run every job that is due, and return them in the order they ran."""
        for instance in self._db.execute(select(MinigameInstance)).scalars():
            self.agent.set_image(pinned_reference(instance.image_ref, instance.image_digest))
            if instance.companion_image_ref and instance.companion_image_digest:
                self.agent.set_image(
                    pinned_reference(instance.companion_image_ref, instance.companion_image_digest)
                )
        ran: list[Job] = []
        while (job := self._executor.tick()) is not None:
            ran.append(job)
        return ran

    def start(self, client: TestClient, run_id: uuid.UUID | str) -> httpx.Response:
        """`POST /runs/{id}/transition` `start`, then the job it enqueued, if it enqueued one.
        Returns the route's own response."""
        response = client.post(f"/api/v1/runs/{run_id}/transition", json={"action": "start"})
        if response.status_code == 202:
            self.settle()
        return response


@pytest.fixture()
def start_jobs(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> StartJobs:
    return StartJobs(db_session, monkeypatch)


# --------------------------------------------------------------------------
# data factories — minimal valid rows, every NOT NULL column filled; callers
# override only the column(s) they care about. Every factory commits (not
# just flushes): a durable checkpoint, so a later rollback for an expected
# violation elsewhere in the same test can't also undo a prerequisite row —
# see the Step 3 report for the empirical case that motivated this.
# --------------------------------------------------------------------------


def make_user(db_session: Session, **overrides: object) -> User:
    defaults: dict[str, Any] = dict(
        username=f"user-{uuid.uuid4().hex}",
        password_hash="hash",
        role=Role.player,
        is_active=True,
        must_change_password=False,
        preferred_language="en",
    )
    defaults.update(overrides)
    user = User(**defaults)  # type: ignore[arg-type]
    db_session.add(user)
    db_session.commit()
    return user


def present_session(client: TestClient, token: str, sid: uuid.UUID) -> None:
    """Puts in `client`'s jar the two cookies a login sets — the session cookie and the binding the
    API requires beside it (ADR-0007, Session model) — for a test that mints the session itself."""
    client.cookies.set(SESSION_COOKIE_NAME, token)
    client.cookies.set(BINDING_COOKIE_NAME, session_binding(sid, get_settings()))


def sign_in_directly(client: TestClient, db_session: Session, user: User) -> None:
    """Gives `client` a session of `user` that the test issues itself, with `issue_session` and the
    binding beside it, and not through `POST /auth/login`. For a test whose premise is a session the
    login route would refuse: a player that belongs to no run (M3 Task 20, item (f)), or one whose
    participation arrives after the session does. Any session `client` held is dropped. The keys are
    those of the settings the application serves with, an override of `get_settings` included."""
    settings = app.dependency_overrides.get(get_settings, get_settings)()
    token, session_row = issue_session(db_session, user, settings)
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, token)
    client.cookies.set(BINDING_COOKIE_NAME, session_binding(session_row.id, settings))


def make_login_participation(db_session: Session, user: User) -> EventParticipation:
    """The participation a player needs to be allowed to log in, for a test that only has to be
    logged in (M3 Task 20, item (f)): in a `finished` run, the one state that neither refuses the
    login, as a `created` run does, nor takes the installation's one active run from the test's
    own."""
    run = make_event_run(db_session, status=RunStatus.finished)
    return make_participation(db_session, user=user, run=run)


def make_event_definition(db_session: Session, **overrides: object) -> EventDefinition:
    defaults: dict[str, Any] = dict(
        slug="demo",
        source_version="1.0.0",
        name={"en": "Demo"},
        story={"en": "Story"},
        status=DefinitionStatus.draft,
        revision=1,
        unlock_mode=UnlockMode.manual,
        scoring_mode=ScoringMode.casual,
        language_default="en",
        contract_version=">=0.1,<1.0",
        gamemaster_enabled=False,
        privacy_notice_md="notice",
    )
    defaults.update(overrides)
    definition = EventDefinition(**defaults)  # type: ignore[arg-type]
    db_session.add(definition)
    db_session.commit()
    return definition


def make_challenge(
    db_session: Session, definition: EventDefinition | None = None, **overrides: object
) -> Challenge:
    definition = definition or make_event_definition(db_session)
    defaults: dict[str, Any] = dict(
        event_definition_id=definition.id,
        slug=f"chal-{uuid.uuid4().hex[:8]}",
        order_num=1,
        title={"en": "Title"},
        text={"en": "Text"},
        minigame_id="demo-minigame",
        minigame_version_range=">=1.0,<2.0",
        minigame_version="1.0.0",
        minigame_image_digest="sha256:" + "0" * 64,
        minigame_host_label=f"host-{uuid.uuid4().hex[:8]}",
        points=10,
        hint_cost=1,
    )
    defaults.update(overrides)
    if "hint_cap" not in overrides:
        # data-model.md §3.5: "hint_cap ... default = points".
        defaults["hint_cap"] = defaults["points"]
    challenge = Challenge(**defaults)  # type: ignore[arg-type]
    db_session.add(challenge)
    db_session.commit()
    return challenge


def make_challenge_dependency(
    db_session: Session, challenge: Challenge, depends_on: Challenge, **overrides: object
) -> ChallengeDependency:
    defaults: dict[str, Any] = dict(
        challenge_id=challenge.id,
        depends_on_id=depends_on.id,
        source=DependencySource.explicit,
    )
    defaults.update(overrides)
    dependency = ChallengeDependency(**defaults)  # type: ignore[arg-type]
    db_session.add(dependency)
    db_session.commit()
    return dependency


def make_event_run(
    db_session: Session, definition: EventDefinition | None = None, **overrides: object
) -> EventRun:
    definition = definition or make_event_definition(db_session)
    defaults: dict[str, Any] = dict(
        event_definition_id=definition.id,
        definition_revision=1,
        status=RunStatus.created,
        unlock_mode=UnlockMode.manual,
        scoring_mode=ScoringMode.casual,
        participation_mode="teams",
        gamemaster_enabled=False,
        language_default="en",
        grace_period_days=7,
        export_state=ExportState.pending,
    )
    defaults.update(overrides)
    run = EventRun(**defaults)  # type: ignore[arg-type]
    db_session.add(run)
    db_session.commit()
    return run


def make_team(db_session: Session, run: EventRun | None = None, **overrides: object) -> Team:
    run = run or make_event_run(db_session)
    captain = overrides.pop("captain", None) or make_user(db_session)
    defaults: dict[str, Any] = dict(
        event_run_id=run.id,
        name="Team",
        handle=f"team-{uuid.uuid4().hex[:8]}",
        captain_user_id=captain.id,  # type: ignore[union-attr]
    )
    defaults.update(overrides)
    team = Team(**defaults)  # type: ignore[arg-type]
    db_session.add(team)
    db_session.commit()
    return team


def make_team_challenge(
    db_session: Session, team: Team, challenge: Challenge, **overrides: object
) -> TeamChallenge:
    defaults: dict[str, Any] = dict(
        team_id=team.id,
        challenge_id=challenge.id,
        state=TeamChallengeState.startable,
        provision_attempts=0,
    )
    defaults.update(overrides)
    team_challenge = TeamChallenge(**defaults)  # type: ignore[arg-type]
    db_session.add(team_challenge)
    db_session.commit()
    return team_challenge


def make_participation(
    db_session: Session, user: User | None = None, run: EventRun | None = None, **overrides: object
) -> EventParticipation:
    user = user or make_user(db_session)
    run = run or make_event_run(db_session)
    defaults: dict[str, Any] = dict(
        user_id=user.id,
        event_run_id=run.id,
        handle=f"p-{uuid.uuid4().hex[:8]}",
    )
    defaults.update(overrides)
    participation = EventParticipation(**defaults)  # type: ignore[arg-type]
    db_session.add(participation)
    db_session.commit()
    return participation


def make_minigame_instance(
    db_session: Session, run: EventRun | None = None, **overrides: object
) -> MinigameInstance:
    run = run or make_event_run(db_session)
    defaults: dict[str, Any] = dict(
        event_run_id=run.id,
        minigame_id=f"minigame-{uuid.uuid4().hex[:8]}",
        solve_mode=SolveMode.flag,
        image_ref="registry/demo:1.0.0",
        image_digest="sha256:" + "1" * 64,
        health=InstanceHealth.unknown,
    )
    defaults.update(overrides)
    instance = MinigameInstance(**defaults)  # type: ignore[arg-type]
    db_session.add(instance)
    db_session.commit()
    return instance


def make_minigame_port(
    db_session: Session, instance: MinigameInstance, **overrides: object
) -> MinigamePort:
    defaults: dict[str, Any] = dict(
        minigame_instance_id=instance.id,
        container_port=22,
        host_port=9000,
        source=PortSource.allocated,
    )
    defaults.update(overrides)
    port = MinigamePort(**defaults)  # type: ignore[arg-type]
    db_session.add(port)
    db_session.commit()
    return port


def make_reward_definition(
    db_session: Session, challenge: Challenge | None = None, **overrides: object
) -> RewardDefinition:
    challenge = challenge or make_challenge(db_session)
    defaults: dict[str, Any] = dict(
        producer_challenge_id=challenge.id,
        name="Reward",
        type=RewardType.token,
    )
    defaults.update(overrides)
    reward = RewardDefinition(**defaults)  # type: ignore[arg-type]
    db_session.add(reward)
    db_session.commit()
    return reward


def make_minigame_manifest(
    minigame_id: str, version: str = "1.0.0", **overrides: Any
) -> dict[str, Any]:
    """A complete, valid `minigame.yaml` document.

    The SDK validates every manifest a resolver hands it (`validate_event`
    runs `validate_minigame` over each one, sdk-contract-v1.md §3.4), so an
    installed artifact whose manifest is partial can no longer be imported,
    published or preflighted. `callback` keeps the default free of a flag
    token slot that every event would then have to wire — a test that
    needs `tcp_ports` (refused beside `callback`, check 11) or a reward
    slot says so in `overrides`, which replace the defaults key by key.
    """
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "contract": ">=0.1,<1.0",
        "id": minigame_id,
        "version": version,
        "name": {"en": minigame_id},
        "description": {"en": minigame_id},
        "image": f"ghcr.io/org/{minigame_id}",
        "http": {"port": 8000},
        "solve_mode": "callback",
        "rewards": {},
        "resources": {"cpu": "0.5", "memory": "512M"},
    }
    manifest.update(overrides)
    return manifest


def make_companion_block(minigame_id: str, digest: str, **overrides: Any) -> dict[str, Any]:
    """The `companion:` block of a two-container `minigame.yaml` (sdk-contract-v1.md
    §2.1, ADR-0022), its image digest-pinned the way a drop-in's must be."""
    block: dict[str, Any] = {
        "image": f"ghcr.io/org/{minigame_id}-companion@{digest}",
        "resources": {"cpu": "0.25", "memory": "128M"},
    }
    block.update(overrides)
    return block


def make_installed_artifact(db_session: Session, **overrides: object) -> InstalledArtifact:
    defaults: dict[str, Any] = dict(
        type=ArtifactType.minigame,
        artifact_id=f"artifact-{uuid.uuid4().hex[:8]}",
        version="1.0.0",
        verified=False,
    )
    defaults.update(overrides)
    defaults.setdefault(
        "manifest", make_minigame_manifest(defaults["artifact_id"], defaults["version"])
    )
    artifact = InstalledArtifact(**defaults)  # type: ignore[arg-type]
    db_session.add(artifact)
    db_session.commit()
    return artifact


def make_job(db_session: Session, **overrides: object) -> Job:
    defaults: dict[str, Any] = dict(
        job_type="provision",
        business_key=f"key-{uuid.uuid4().hex[:8]}",
        payload={},
        state=JobState.pending,
        next_attempt_at=datetime.now(UTC),
    )
    defaults.update(overrides)
    job = Job(**defaults)  # type: ignore[arg-type]
    db_session.add(job)
    db_session.commit()
    return job


def make_blocked_address(db_session: Session, **overrides: object) -> BlockedAddress:
    defaults: dict[str, Any] = dict(
        address=f"10.0.{uuid.uuid4().int % 256}.{uuid.uuid4().int % 256}/32",
        last_attempt_at=datetime.now(UTC),
    )
    defaults.update(overrides)
    blocked = BlockedAddress(**defaults)  # type: ignore[arg-type]
    db_session.add(blocked)
    db_session.commit()
    return blocked
