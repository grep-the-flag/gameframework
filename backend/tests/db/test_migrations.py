"""Alembic migration chain: upgrade, downgrade, and idempotency.

DDL over a whole schema cannot run inside a wrapping transaction, so these
tests do not use Task 1a's shared, rollback-based fixtures — each test
creates and drops a real PostgreSQL database of its own.
"""

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, make_url

BACKEND_DIR = Path(__file__).resolve().parents[2]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"

# The last revision of M2 — what an installation upgrades *from*.
M2_HEAD = "747148e09c2b"

# The revision before `event_run.run_ca_encrypted` — what that column's installation upgrades from.
INSTANCE_CREDENTIALS_HEAD = "3c9d41e7b2a8"

# The revision before `team_challenge.callback_jti` — what that column's installation upgrades from.
RUN_CA_HEAD = "4101ec596b23"

ADMIN_DATABASE_URL = os.environ.get(
    "GF_DATABASE_URL",
    "postgresql+psycopg://gameframework:gameframework@localhost:5432/gameframework",
)


def _table_names(database_url: URL) -> set[str]:
    engine = create_engine(database_url)
    try:
        return set(inspect(engine).get_table_names(schema="public"))
    finally:
        engine.dispose()


def _column_names(database_url: URL, table: str) -> set[str]:
    engine = create_engine(database_url)
    try:
        return {column["name"] for column in inspect(engine).get_columns(table, schema="public")}
    finally:
        engine.dispose()


def _enum_type_names(database_url: URL) -> set[str]:
    """Postgres enum types in the public schema.

    A separate catalog object (pg_type) from the tables that reference
    them — dropping those tables does not drop the enum type itself.
    """
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT t.typname FROM pg_type t "
                    "JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE t.typtype = 'e' AND n.nspname = 'public'"
                )
            )
            return {row[0] for row in rows}
    finally:
        engine.dispose()


def _alembic_config(database_url: URL) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", database_url.render_as_string(hide_password=False))
    return cfg


@pytest.fixture
def fresh_database_url() -> Iterator[URL]:
    """Yield the URL of a brand-new, empty PostgreSQL database; drop it after."""
    admin_url = make_url(ADMIN_DATABASE_URL)
    db_name = f"test_migrations_{uuid.uuid4().hex}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        try:
            yield admin_url.set(database=db_name)
        finally:
            with admin_engine.connect() as conn:
                # A live connection (e.g. left by alembic's env.py) blocks DROP DATABASE.
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :db AND pid <> pg_backend_pid()"
                    ),
                    {"db": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    finally:
        admin_engine.dispose()


def test_upgrade_head_succeeds_on_empty_database(fresh_database_url: URL) -> None:
    assert _table_names(fresh_database_url) == set()

    command.upgrade(_alembic_config(fresh_database_url), "head")

    # data-model.md §3 defines 26 tables (3.1 through 3.26); Alembic adds its
    # own bookkeeping table on top.
    assert len(_table_names(fresh_database_url)) == 27


def test_downgrade_base_returns_to_empty(fresh_database_url: URL) -> None:
    assert _table_names(fresh_database_url) == set()
    assert _enum_type_names(fresh_database_url) == set()
    cfg = _alembic_config(fresh_database_url)

    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")

    # Alembic creates its own bookkeeping table on the first upgrade and
    # never drops it on downgrade to base, so "empty" here means no
    # application tables and no leftover enum types — not a literally
    # empty schema.
    assert _table_names(fresh_database_url) == {"alembic_version"}
    assert _enum_type_names(fresh_database_url) == set()


def test_upgrade_head_is_idempotent(fresh_database_url: URL) -> None:
    cfg = _alembic_config(fresh_database_url)

    command.upgrade(cfg, "head")
    first_tables = _table_names(fresh_database_url)
    first_enums = _enum_type_names(fresh_database_url)

    command.upgrade(cfg, "head")

    assert _table_names(fresh_database_url) == first_tables
    assert _enum_type_names(fresh_database_url) == first_enums


def test_upgrade_from_the_m2_head_keeps_existing_rows_and_defaults_the_companion_columns(
    fresh_database_url: URL,
) -> None:
    """An installation upgrades with rows in the tables the revision alters.
    Rows written at the M2 head — one per altered table, each carrying a
    value the revision must not touch — are single-container rows after the
    upgrade: no companion anywhere, every published port on the main
    container (data-model.md §3.5, §3.15, §3.16, §3.26)."""
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, M2_HEAD)
    ids = {name: uuid.uuid4() for name in ("definition", "run", "instance", "port")}

    engine = create_engine(fresh_database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO installed_artifact (id, type, artifact_id, version, manifest, "
                    "image_digest, verified) VALUES (:id, 'minigame', 'old-game', '1.0.0', "
                    "'{}', :digest, false)"
                ),
                {"id": uuid.uuid4(), "digest": "sha256:" + "a" * 64},
            )
            conn.execute(
                text(
                    "INSERT INTO event_definition (id, slug, source_version, name, story, status, "
                    "revision, unlock_mode, scoring_mode, language_default, contract_version, "
                    "gamemaster_enabled, privacy_notice_md) VALUES (:id, 'old', '1.0.0', "
                    "'{}', '{}', 'published', 1, 'manual', 'casual', 'en', '>=0.1,<1.0', "
                    "false, 'notice')"
                ),
                {"id": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO challenge (id, event_definition_id, slug, order_num, title, text, "
                    "minigame_id, minigame_version_range, minigame_version, "
                    "minigame_image_digest, minigame_host_label, points, hint_cost) "
                    "VALUES (:id, :definition, 'chal', 1, '{}', '{}', 'old-game', "
                    "'>=1.0,<2.0', '1.0.0', :digest, 'old-game', 10, 0)"
                ),
                {
                    "id": uuid.uuid4(),
                    "definition": ids["definition"],
                    "digest": "sha256:" + "a" * 64,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO event_run (id, event_definition_id, definition_revision, status, "
                    "unlock_mode, scoring_mode, participation_mode, gamemaster_enabled, "
                    "language_default, grace_period_days, export_state) VALUES (:id, :definition, "
                    "1, 'created', 'manual', 'casual', 'teams', false, 'en', 7, 'pending')"
                ),
                {"id": ids["run"], "definition": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO minigame_instance (id, event_run_id, minigame_id, solve_mode, "
                    "image_ref, image_digest, health) VALUES (:id, :run, 'old-game', 'flag', "
                    "'registry/old-game@' || :digest, :digest, 'unknown')"
                ),
                {"id": ids["instance"], "run": ids["run"], "digest": "sha256:" + "a" * 64},
            )
            conn.execute(
                text(
                    "INSERT INTO minigame_port (id, minigame_instance_id, container_port, "
                    "host_port, source) VALUES (:id, :instance, 22, 20000, 'allocated')"
                ),
                {"id": ids["port"], "instance": ids["instance"]},
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            artifact = conn.execute(
                text("SELECT image_digest, companion_image_digest FROM installed_artifact")
            ).one()
            challenge = conn.execute(
                text("SELECT minigame_image_digest, minigame_companion_image_digest FROM challenge")
            ).one()
            instance = conn.execute(
                text(
                    "SELECT image_digest, companion_image_ref, companion_image_digest, "
                    "companion_container_ref FROM minigame_instance"
                )
            ).one()
            port = conn.execute(
                text("SELECT container_port, host_port, container FROM minigame_port")
            ).one()
    finally:
        engine.dispose()

    assert tuple(artifact) == ("sha256:" + "a" * 64, None)
    assert tuple(challenge) == ("sha256:" + "a" * 64, None)
    assert tuple(instance) == ("sha256:" + "a" * 64, None, None, None)
    assert tuple(port) == (22, 20000, "main")


def test_downgrade_to_the_m2_head_removes_the_companion_columns_and_the_container_enum(
    fresh_database_url: URL,
) -> None:
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, "head")
    assert "container" in _column_names(fresh_database_url, "minigame_port")

    command.downgrade(cfg, M2_HEAD)

    assert _column_names(fresh_database_url, "minigame_port") == {
        "id",
        "minigame_instance_id",
        "container_port",
        "host_port",
        "source",
        "override_reason",
        "released_at",
        "created_at",
    }
    assert "companion_image_digest" not in _column_names(fresh_database_url, "installed_artifact")
    assert "minigame_companion_image_digest" not in _column_names(fresh_database_url, "challenge")
    assert not {
        "companion_image_ref",
        "companion_image_digest",
        "companion_container_ref",
    } & _column_names(fresh_database_url, "minigame_instance")
    assert "minigame_port_container" not in _enum_type_names(fresh_database_url)


def _column_type(database_url: URL, table: str, column: str) -> tuple[str, str]:
    """(data_type, is_nullable) of one column, from the catalog rather than from the model."""
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT data_type, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
                ),
                {"t": table, "c": column},
            ).one()
            return row[0], row[1]
    finally:
        engine.dispose()


def test_upgrade_adds_run_ca_encrypted_as_a_nullable_bytea_and_leaves_existing_runs_null(
    fresh_database_url: URL,
) -> None:
    """data-model.md §3.9: `run_ca_encrypted` is a nullable `bytea` — null until the run first
    needs a CA, and forever for an event producing no `ssl_cert`. A run row written before the
    revision therefore has no CA after it, and nothing else about it moves."""
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, INSTANCE_CREDENTIALS_HEAD)
    assert "run_ca_encrypted" not in _column_names(fresh_database_url, "event_run")
    ids = {name: uuid.uuid4() for name in ("definition", "run")}

    engine = create_engine(fresh_database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO event_definition (id, slug, source_version, name, story, status, "
                    "revision, unlock_mode, scoring_mode, language_default, contract_version, "
                    "gamemaster_enabled, privacy_notice_md) VALUES (:id, 'old', '1.0.0', "
                    "'{}', '{}', 'published', 1, 'manual', 'casual', 'en', '>=0.1,<1.0', "
                    "false, 'notice')"
                ),
                {"id": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO event_run (id, event_definition_id, definition_revision, status, "
                    "unlock_mode, scoring_mode, participation_mode, gamemaster_enabled, "
                    "language_default, grace_period_days, export_state) VALUES (:id, :definition, "
                    "7, 'created', 'manual', 'casual', 'teams', false, 'en', 11, 'pending')"
                ),
                {"id": ids["run"], "definition": ids["definition"]},
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            run = conn.execute(
                text(
                    "SELECT run_ca_encrypted, definition_revision, grace_period_days FROM event_run"
                )
            ).one()
    finally:
        engine.dispose()

    assert _column_type(fresh_database_url, "event_run", "run_ca_encrypted") == ("bytea", "YES")
    assert tuple(run) == (None, 7, 11)


def test_downgrade_to_the_instance_credentials_head_removes_run_ca_encrypted(
    fresh_database_url: URL,
) -> None:
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, "head")
    assert "run_ca_encrypted" in _column_names(fresh_database_url, "event_run")

    command.downgrade(cfg, INSTANCE_CREDENTIALS_HEAD)

    assert "run_ca_encrypted" not in _column_names(fresh_database_url, "event_run")
    # The revision below it is untouched: its own columns are still there.
    assert "management_token_encrypted" in _column_names(fresh_database_url, "minigame_instance")


def test_upgrade_adds_callback_jti_as_a_nullable_uuid_and_leaves_existing_rows_null(
    fresh_database_url: URL,
) -> None:
    """data-model.md §3.12: `callback_jti` is a nullable `uuid`, drawn when a challenge is
    started. A row written before the revision names no attempt after it, and nothing else about
    it moves."""
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, RUN_CA_HEAD)
    assert "callback_jti" not in _column_names(fresh_database_url, "team_challenge")
    ids = {name: uuid.uuid4() for name in ("definition", "run", "challenge", "team", "user")}

    engine = create_engine(fresh_database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO event_definition (id, slug, source_version, name, story, status, "
                    "revision, unlock_mode, scoring_mode, language_default, contract_version, "
                    "gamemaster_enabled, privacy_notice_md) VALUES (:id, 'old', '1.0.0', "
                    "'{}', '{}', 'published', 1, 'manual', 'casual', 'en', '>=0.1,<1.0', "
                    "false, 'notice')"
                ),
                {"id": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO event_run (id, event_definition_id, definition_revision, status, "
                    "unlock_mode, scoring_mode, participation_mode, gamemaster_enabled, "
                    "language_default, grace_period_days, export_state) VALUES (:id, :definition, "
                    "7, 'running', 'manual', 'casual', 'teams', false, 'en', 11, 'pending')"
                ),
                {"id": ids["run"], "definition": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO challenge (id, event_definition_id, slug, order_num, title, text, "
                    "minigame_id, minigame_version_range, minigame_version, "
                    "minigame_image_digest, minigame_host_label, points, hint_cost) "
                    "VALUES (:id, :definition, 'chal', 1, '{}', '{}', 'old-game', "
                    "'>=1.0,<2.0', '1.0.0', :digest, 'old-game', 10, 0)"
                ),
                {
                    "id": ids["challenge"],
                    "definition": ids["definition"],
                    "digest": "sha256:" + "a" * 64,
                },
            )
            conn.execute(
                text(
                    'INSERT INTO "user" (id, username, password_hash, role, preferred_language, '
                    "is_active, must_change_password) VALUES (:id, 'old-captain', 'x', 'player', "
                    "'en', true, false)"
                ),
                {"id": ids["user"]},
            )
            conn.execute(
                text(
                    "INSERT INTO team (id, event_run_id, name, handle, captain_user_id) "
                    "VALUES (:id, :run, 'Old team', 'team-old', :captain)"
                ),
                {"id": ids["team"], "run": ids["run"], "captain": ids["user"]},
            )
            conn.execute(
                text(
                    "INSERT INTO team_challenge (team_id, challenge_id, state, started_at, "
                    "provision_attempts) VALUES (:team, :challenge, 'active', now(), 3)"
                ),
                {"team": ids["team"], "challenge": ids["challenge"]},
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT callback_jti, state, provision_attempts FROM team_challenge")
            ).one()
    finally:
        engine.dispose()

    assert _column_type(fresh_database_url, "team_challenge", "callback_jti") == ("uuid", "YES")
    assert tuple(row) == (None, "active", 3)


def test_downgrade_to_the_run_ca_head_removes_callback_jti(fresh_database_url: URL) -> None:
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, "head")
    assert "callback_jti" in _column_names(fresh_database_url, "team_challenge")

    command.downgrade(cfg, RUN_CA_HEAD)

    assert "callback_jti" not in _column_names(fresh_database_url, "team_challenge")
    # The revision below it is untouched: its own column is still there.
    assert "run_ca_encrypted" in _column_names(fresh_database_url, "event_run")


# The revision before the flag window columns — what that pair of columns upgrades from.
CALLBACK_JTI_HEAD = "b7e2f4a91c3d"


def test_upgrade_adds_the_flag_window_columns_and_leaves_existing_rows_with_no_window(
    fresh_database_url: URL,
) -> None:
    """data-model.md §3.12: `flag_window_started_at` is a nullable timestamptz and
    `flag_window_attempts` an int defaulting to 0. A row written before the revision has no window
    open and no submission counted, and nothing else about it moves."""
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, CALLBACK_JTI_HEAD)
    columns = _column_names(fresh_database_url, "team_challenge")
    assert "flag_window_started_at" not in columns
    assert "flag_window_attempts" not in columns
    ids = {name: uuid.uuid4() for name in ("definition", "run", "challenge", "team", "user")}

    engine = create_engine(fresh_database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO event_definition (id, slug, source_version, name, story, status, "
                    "revision, unlock_mode, scoring_mode, language_default, contract_version, "
                    "gamemaster_enabled, privacy_notice_md) VALUES (:id, 'old', '1.0.0', "
                    "'{}', '{}', 'published', 1, 'manual', 'casual', 'en', '>=0.1,<1.0', "
                    "false, 'notice')"
                ),
                {"id": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO event_run (id, event_definition_id, definition_revision, status, "
                    "unlock_mode, scoring_mode, participation_mode, gamemaster_enabled, "
                    "language_default, grace_period_days, export_state) VALUES (:id, :definition, "
                    "7, 'running', 'manual', 'casual', 'teams', false, 'en', 11, 'pending')"
                ),
                {"id": ids["run"], "definition": ids["definition"]},
            )
            conn.execute(
                text(
                    "INSERT INTO challenge (id, event_definition_id, slug, order_num, title, text, "
                    "minigame_id, minigame_version_range, minigame_version, "
                    "minigame_image_digest, minigame_host_label, points, hint_cost) "
                    "VALUES (:id, :definition, 'chal', 1, '{}', '{}', 'old-game', "
                    "'>=1.0,<2.0', '1.0.0', :digest, 'old-game', 10, 0)"
                ),
                {
                    "id": ids["challenge"],
                    "definition": ids["definition"],
                    "digest": "sha256:" + "a" * 64,
                },
            )
            conn.execute(
                text(
                    'INSERT INTO "user" (id, username, password_hash, role, preferred_language, '
                    "is_active, must_change_password) VALUES (:id, 'old-captain', 'x', 'player', "
                    "'en', true, false)"
                ),
                {"id": ids["user"]},
            )
            conn.execute(
                text(
                    "INSERT INTO team (id, event_run_id, name, handle, captain_user_id) "
                    "VALUES (:id, :run, 'Old team', 'team-old', :captain)"
                ),
                {"id": ids["team"], "run": ids["run"], "captain": ids["user"]},
            )
            conn.execute(
                text(
                    "INSERT INTO team_challenge (team_id, challenge_id, state, started_at, "
                    "provision_attempts) VALUES (:team, :challenge, 'active', now(), 3)"
                ),
                {"team": ids["team"], "challenge": ids["challenge"]},
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT flag_window_started_at, flag_window_attempts, state, "
                    "provision_attempts FROM team_challenge"
                )
            ).one()
    finally:
        engine.dispose()

    assert _column_type(fresh_database_url, "team_challenge", "flag_window_started_at") == (
        "timestamp with time zone",
        "YES",
    )
    assert _column_type(fresh_database_url, "team_challenge", "flag_window_attempts") == (
        "integer",
        "NO",
    )
    assert tuple(row) == (None, 0, "active", 3)


def test_downgrade_to_the_callback_jti_head_removes_the_flag_window_columns(
    fresh_database_url: URL,
) -> None:
    cfg = _alembic_config(fresh_database_url)
    command.upgrade(cfg, "head")
    columns = _column_names(fresh_database_url, "team_challenge")
    assert {"flag_window_started_at", "flag_window_attempts"} <= columns

    command.downgrade(cfg, CALLBACK_JTI_HEAD)

    columns = _column_names(fresh_database_url, "team_challenge")
    assert "flag_window_started_at" not in columns
    assert "flag_window_attempts" not in columns
    # The revision below it is untouched: its own column is still there.
    assert "callback_jti" in columns
