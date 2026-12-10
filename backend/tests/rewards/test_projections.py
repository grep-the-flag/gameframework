"""M3 Task 11 Step 4: the directional projections (SDK contract sections 4.3 and 6; ADR-0010).

A projection is a selection of the stored members and nothing recomputed. The stored values in
these tests carry a sentinel in every member, plus one member no projection names, so a projection
that computes something, renames something or passes the stored object through shows in the exact
key set it returns: the assertions compare whole dicts, never subsets.
"""

import base64
import ipaddress
import secrets
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import RewardType
from gameframework.services.rewards import Direction, generate_reward, project

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_reward_definition,
    make_team,
)

_STORED: dict[RewardType, dict[str, str]] = {
    RewardType.token: {"token": "TOKEN-SENTINEL", "unlisted": "never-projected"},
    RewardType.ssh_keypair: {
        "private_key": "PRIVATE-KEY-SENTINEL",
        "public_key": "PUBLIC-KEY-SENTINEL",
        "unlisted": "never-projected",
    },
    RewardType.password: {
        "password": "PASSWORD-SENTINEL",
        "password_hash": "HASH-SENTINEL",
        "unlisted": "never-projected",
    },
    RewardType.ssl_cert: {
        "private_key": "LEAF-KEY-SENTINEL",
        "certificate": "LEAF-CERT-SENTINEL",
        "ca_certificate": "CA-CERT-SENTINEL",
        "unlisted": "never-projected",
    },
}

# SDK contract section 4.3, "Illustrated rewards.<name>.value shapes", one row each.
_SHAPES: list[tuple[RewardType, Direction, Any]] = [
    (RewardType.token, Direction.produces, "TOKEN-SENTINEL"),
    (RewardType.token, Direction.consumes, "TOKEN-SENTINEL"),
    (
        RewardType.ssh_keypair,
        Direction.produces,
        {"private_key": "PRIVATE-KEY-SENTINEL", "public_key": "PUBLIC-KEY-SENTINEL"},
    ),
    (RewardType.ssh_keypair, Direction.consumes, {"public_key": "PUBLIC-KEY-SENTINEL"}),
    (RewardType.password, Direction.produces, {"password": "PASSWORD-SENTINEL"}),
    (
        RewardType.password,
        Direction.consumes,
        {"password_hash": "HASH-SENTINEL", "scheme": "sha512-crypt"},
    ),
    (
        RewardType.ssl_cert,
        Direction.produces,
        {"certificate": "LEAF-CERT-SENTINEL", "ca_certificate": "CA-CERT-SENTINEL"},
    ),
    (
        RewardType.ssl_cert,
        Direction.consumes,
        {
            "private_key": "LEAF-KEY-SENTINEL",
            "certificate": "LEAF-CERT-SENTINEL",
            "ca_certificate": "CA-CERT-SENTINEL",
        },
    ),
]


@pytest.mark.parametrize(
    ("reward_type", "direction", "expected"),
    _SHAPES,
    ids=[f"{reward_type}-{direction}" for reward_type, direction, _ in _SHAPES],
)
def test_each_type_and_direction_projects_exactly_its_section_4_3_shape(
    reward_type: RewardType, direction: Direction, expected: Any
) -> None:
    assert project(_STORED[reward_type], reward_type, direction) == expected


def test_the_directions_are_the_contracts_two_words() -> None:
    assert {direction.value for direction in Direction} == {"produces", "consumes"}


def test_every_type_and_direction_is_covered_by_a_shape() -> None:
    assert {(reward_type, direction) for reward_type, direction, _ in _SHAPES} == {
        (reward_type, direction) for reward_type in RewardType for direction in Direction
    }


def test_a_projection_leaves_the_stored_value_unchanged() -> None:
    stored = dict(_STORED[RewardType.ssl_cert])

    project(stored, RewardType.ssl_cert, Direction.consumes)

    assert stored == _STORED[RewardType.ssl_cert]


@pytest.mark.parametrize(
    ("reward_type", "private_members"),
    [
        (RewardType.ssh_keypair, {"private_key"}),
        (RewardType.password, {"password"}),
    ],
    ids=["ssh_keypair", "password"],
)
def test_a_consumer_never_receives_private_player_material(
    reward_type: RewardType, private_members: set[str]
) -> None:
    """ADR-0010: the player holds this from the producing game's loot. Restated apart from the
    shape table so that editing a shape cannot quietly edit the rule."""
    consumed = project(_STORED[reward_type], reward_type, Direction.consumes)

    assert isinstance(consumed, dict)
    assert not private_members & set(consumed)
    for member in private_members:
        assert _STORED[reward_type][member] not in consumed.values()


def test_the_one_recorded_exception_is_the_ssl_cert_consumer_receiving_the_private_key() -> None:
    consumed = project(_STORED[RewardType.ssl_cert], RewardType.ssl_cert, Direction.consumes)
    produced = project(_STORED[RewardType.ssl_cert], RewardType.ssl_cert, Direction.produces)

    assert isinstance(consumed, dict) and isinstance(produced, dict)
    assert "private_key" in consumed
    # The loot side inverts: the player never holds this private key.
    assert "private_key" not in produced


def _settings() -> Settings:
    defaults: dict[str, Any] = dict(
        database_url="postgresql+psycopg://test:test@localhost/test",
        frontend_origin="https://app.event.example.com",
        data_dir=Path("/tmp/gameframework-rewards-test"),
        cookie_domain="event.example.com",
        dropin_dir=Path("/tmp/gameframework-rewards-test/dropin"),
        player_tcp_host="play.event.example.com",
        event_domain="event.example.com",
        tcp_port_range=(20000, 29999),
        player_network_cidr=ipaddress.ip_network("192.0.2.0/24"),
        proxy_secret=SecretStr("test-proxy-secret-0123456789-abcdef"),
        vault_key=f"1:{base64.b64encode(secrets.token_bytes(32)).decode()}",
    )
    return Settings(**defaults)


@pytest.mark.parametrize("reward_type", list(RewardType))
@pytest.mark.parametrize("direction", list(Direction))
def test_every_projection_of_a_really_generated_value_names_members_it_holds(
    db_session: Session, reward_type: RewardType, direction: Direction
) -> None:
    """The sentinel values above name the members the contract says; this one proves the
    generator stores exactly those names, so the two cannot drift apart unnoticed."""
    definition = make_event_definition(db_session)
    run = make_event_run(db_session, definition=definition)
    team = make_team(db_session, run=run)
    reward = make_reward_definition(
        db_session, challenge=make_challenge(db_session, definition=definition), type=reward_type
    )
    stored = generate_reward(db_session, run, team, reward, _settings())

    projected = project(stored, reward_type, direction)

    members = [projected] if isinstance(projected, str) else list(projected.values())
    assert members
    assert all(member in stored.values() or member == "sha512-crypt" for member in members)
