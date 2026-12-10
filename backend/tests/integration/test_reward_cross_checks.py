"""M3 Task 11 Step 4: three live cross-checks of what reward generation produces, against the
tools that will consume it (SDK contract section 6).

The unit suite proves a generated value is what the contract says; these prove the real tools agree.
OpenSSH loads the stored private key and derives the stored public key; OpenSSL verifies the stored
leaf against the stored CA for the player TCP host, and refuses it for another; and `openssl passwd
-6` reproduces the stored `sha512-crypt` hash from the stored salt and password.

One image, by digest, carries every tool: the Playwright image the proxy-hygiene harness already
pins (`harness.BROWSER_IMAGE`, Ubuntu 24.04, OpenSSH 9.6 and OpenSSL 3.0). It is reused, not added,
so there is no second pin to keep current, and nothing is installed on the host or in the image.
Each tool runs as `docker run --rm` with the values passed in the container's environment.

The values are drawn by the generators and taken through the stored JSON form, as the vault stores
them. The integration job has no database, so they are not read back from one; the vault round trip
is the unit suite's (tests/rewards/test_generation.py).
"""

import base64
import ipaddress
import json
import os
import secrets
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from gameframework.config import Settings
from gameframework.services import rewards

from .harness import BROWSER_IMAGE

pytestmark = pytest.mark.integration

TOOLS_IMAGE = BROWSER_IMAGE
PLAYER_TCP_HOST = "play.event.example.com"
PLAYER_TCP_IP = "192.0.2.10"


def _settings(player_tcp_host: str) -> Settings:
    defaults: dict[str, Any] = dict(
        database_url="postgresql+psycopg://test:test@localhost/test",
        frontend_origin="https://app.event.example.com",
        data_dir=Path("/tmp/gameframework-rewards-test"),
        cookie_domain="event.example.com",
        dropin_dir=Path("/tmp/gameframework-rewards-test/dropin"),
        player_tcp_host=player_tcp_host,
        event_domain="event.example.com",
        tcp_port_range=(20000, 29999),
        player_network_cidr=ipaddress.ip_network("192.0.2.0/24"),
        proxy_secret=SecretStr("test-proxy-secret-0123456789-abcdef"),
        vault_key=f"1:{base64.b64encode(secrets.token_bytes(32)).decode()}",
    )
    return Settings(**defaults)


def _stored(value: rewards.Value) -> dict[str, str]:
    """What the vault holds for `value`: its stored plaintext, parsed."""
    return json.loads(rewards._dump(value))  # pyright: ignore[reportPrivateUsage]


def _leaf_under_a_new_ca(player_tcp_host: str) -> dict[str, str]:
    ca = rewards._load_ca(  # pyright: ignore[reportPrivateUsage]
        rewards._dump(rewards._new_ca(uuid.uuid4()))  # pyright: ignore[reportPrivateUsage]
    )
    return _stored(
        rewards._issue_leaf(  # pyright: ignore[reportPrivateUsage]
            ca, "gate_tls", _settings(player_tcp_host)
        )
    )


def _in_the_tools_image(script: str, **environment: str) -> subprocess.CompletedProcess[str]:
    arguments = ["docker", "run", "--rm", "--entrypoint", "sh"]
    for name in environment:
        arguments += ["-e", name]  # by name: the value comes from this process's environment
    arguments += [TOOLS_IMAGE, "-c", script]
    return subprocess.run(
        arguments,
        env={**os.environ, **environment},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


@pytest.fixture(scope="module")
def ssh_keypair() -> dict[str, str]:
    return _stored(rewards._generate_ssh_keypair())  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(scope="module")
def password() -> dict[str, str]:
    return _stored(rewards._generate_password())  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(scope="module")
def leaf_for_the_host() -> dict[str, str]:
    return _leaf_under_a_new_ca(PLAYER_TCP_HOST)


@pytest.fixture(scope="module")
def leaf_for_the_ip() -> dict[str, str]:
    return _leaf_under_a_new_ca(PLAYER_TCP_IP)


@pytest.fixture(scope="module")
def another_runs_ca() -> str:
    return _leaf_under_a_new_ca(PLAYER_TCP_HOST)["ca_certificate"]


def test_openssh_derives_exactly_the_stored_public_key_from_the_stored_private_key(
    ssh_keypair: dict[str, str],
) -> None:
    # OpenSSH reads the key file as it is stored: no trailing newline, no load.
    result = _in_the_tools_image(
        'umask 077; printf "%s" "$PRIVATE_KEY" > /tmp/key && ssh-keygen -y -f /tmp/key',
        PRIVATE_KEY=ssh_keypair["private_key"],
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ssh_keypair["public_key"] + "\n"


_VERIFY = (
    'printf "%s" "$CA" > /tmp/ca.pem && printf "%s" "$LEAF" > /tmp/leaf.pem && '
    "openssl verify -CAfile /tmp/ca.pem -purpose sslserver {check} /tmp/leaf.pem"
)


def test_openssl_verifies_the_leaf_against_the_ca_for_the_player_tcp_host(
    leaf_for_the_host: dict[str, str],
) -> None:
    result = _in_the_tools_image(
        _VERIFY.format(check='-verify_hostname "$HOST"'),
        CA=leaf_for_the_host["ca_certificate"],
        LEAF=leaf_for_the_host["certificate"],
        HOST=PLAYER_TCP_HOST,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "/tmp/leaf.pem: OK"


def test_openssl_verifies_the_same_leaf_for_localhost(leaf_for_the_host: dict[str, str]) -> None:
    result = _in_the_tools_image(
        _VERIFY.format(check='-verify_hostname "$HOST"'),
        CA=leaf_for_the_host["ca_certificate"],
        LEAF=leaf_for_the_host["certificate"],
        HOST="localhost",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_openssl_refuses_the_leaf_for_another_hostname(leaf_for_the_host: dict[str, str]) -> None:
    result = _in_the_tools_image(
        _VERIFY.format(check='-verify_hostname "$HOST"'),
        CA=leaf_for_the_host["ca_certificate"],
        LEAF=leaf_for_the_host["certificate"],
        HOST="elsewhere.example.org",
    )

    assert result.returncode != 0
    assert "hostname mismatch" in result.stdout + result.stderr


def test_openssl_refuses_the_leaf_under_another_runs_ca(
    leaf_for_the_host: dict[str, str], another_runs_ca: str
) -> None:
    result = _in_the_tools_image(
        _VERIFY.format(check='-verify_hostname "$HOST"'),
        CA=another_runs_ca,
        LEAF=leaf_for_the_host["certificate"],
        HOST=PLAYER_TCP_HOST,
    )

    assert result.returncode != 0


def test_openssl_verifies_a_leaf_for_an_ip_literal_host_by_address(
    leaf_for_the_ip: dict[str, str],
) -> None:
    accepted = _in_the_tools_image(
        _VERIFY.format(check='-verify_ip "$ADDRESS"'),
        CA=leaf_for_the_ip["ca_certificate"],
        LEAF=leaf_for_the_ip["certificate"],
        ADDRESS=PLAYER_TCP_IP,
    )
    refused = _in_the_tools_image(
        _VERIFY.format(check='-verify_ip "$ADDRESS"'),
        CA=leaf_for_the_ip["ca_certificate"],
        LEAF=leaf_for_the_ip["certificate"],
        ADDRESS="192.0.2.99",
    )

    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert refused.returncode != 0


def test_openssl_passwd_reproduces_the_stored_hash_from_the_stored_salt_and_password(
    password: dict[str, str],
) -> None:
    salt = password["password_hash"].split("$")[2]

    result = _in_the_tools_image(
        'openssl passwd -6 -salt "$SALT" "$PASSWORD"',
        SALT=salt,
        PASSWORD=password["password"],
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == password["password_hash"]
