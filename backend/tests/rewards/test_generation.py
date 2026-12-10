"""M3 Task 11 Step 3: per-team reward generation (SDK contract section 6; data-model.md sections
3.13, 3.9 and 7).

What each reward type is made of, how it is stored, and what holds when two writers generate the
same thing at once. Projections - which member of a stored value a producer or a consumer receives -
are Step 4's; nothing here selects a member.
"""

import base64
import ipaddress
import json
import logging
import re
import secrets
import struct
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.x509.oid import ExtendedKeyUsageOID, ExtensionOID, NameOID
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import RewardDefinition, RewardType
from gameframework.db.models.play import VaultEntry
from gameframework.db.models.runs import EventRun, Team
from gameframework.services import alphabet, otp, rewards
from gameframework.services.rewards import generate_reward
from gameframework.services.sha512_crypt import sha512_crypt
from gameframework.services.vault import (
    TeamRunMismatchError,
    VaultAuthenticationError,
    VaultCrypto,
    VaultUnavailableError,
    read_vault_value,
)

from ..conftest import (
    make_challenge,
    make_event_definition,
    make_event_run,
    make_reward_definition,
    make_team,
)

_VAULT_KEY_VERSION = 3
_CRYPT_ALPHABET = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ED25519_OID = x509.ObjectIdentifier("1.3.101.112")
_ALL_TYPES = [RewardType.token, RewardType.ssh_keypair, RewardType.password, RewardType.ssl_cert]
_MEMBERS = {
    RewardType.token: ["token"],
    RewardType.ssh_keypair: ["private_key", "public_key"],
    RewardType.password: ["password", "password_hash"],
    RewardType.ssl_cert: ["ca_certificate", "certificate", "private_key"],
}


def _settings(**overrides: object) -> Settings:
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
        vault_key=f"{_VAULT_KEY_VERSION}:{base64.b64encode(secrets.token_bytes(32)).decode()}",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _world(db: Session) -> SimpleNamespace:
    definition = make_event_definition(db)
    return SimpleNamespace(
        definition=definition,
        run=make_event_run(db, definition=definition),
        challenge=make_challenge(db, definition=definition),
    )


def _reward(
    db: Session, world: SimpleNamespace, reward_type: RewardType, name: str | None = None
) -> RewardDefinition:
    return make_reward_definition(
        db,
        challenge=world.challenge,
        type=reward_type,
        name=name or f"reward_{uuid.uuid4().hex[:8]}",
    )


def _stored(
    db: Session, team: Team, reward: RewardDefinition, settings: Settings
) -> dict[str, str]:
    """The stored truth: what the vault holds for this team and reward, read back independently of
    any value `generate_reward` returned."""
    raw = read_vault_value(db, team=team, reward_definition=reward, settings=settings)
    assert raw is not None
    return json.loads(raw.decode("utf-8"))


def _stored_run_ca(db: Session, run: EventRun, settings: Settings) -> dict[str, str]:
    db.refresh(run, ["run_ca_encrypted"])
    assert run.run_ca_encrypted is not None
    return json.loads(VaultCrypto(settings).decrypt(run.run_ca_encrypted, run.id))


def _column_envelope(db: Session, run: EventRun) -> bytes | None:
    """The CA column as the database holds it now, by a fresh SELECT: never the ORM instance's
    attribute, which can be stale."""
    return db.execute(
        text("SELECT run_ca_encrypted FROM event_run WHERE id = :id"), {"id": run.id}
    ).scalar_one()


def _cert(pem: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate(pem.encode())


def _extension(cert: x509.Certificate, oid: x509.ObjectIdentifier) -> x509.Extension[Any]:
    return cert.extensions.get_extension_for_oid(oid)


def _load[T](session: Session, model: type[T], primary_key: uuid.UUID) -> T:
    """The row as another session sees it."""
    loaded = session.get(model, primary_key)
    assert loaded is not None
    return loaded


def _frozen(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


# --- the alphabet is one constant ---------------------------------------------------------------


def test_the_unambiguous_alphabet_is_letters_and_digits_without_0_O_1_l() -> None:
    assert alphabet.UNAMBIGUOUS_ALPHABET == (
        "ABCDEFGHIJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    )


def test_the_otp_and_the_password_generator_use_the_same_alphabet_object() -> None:
    assert otp.UNAMBIGUOUS_ALPHABET is alphabet.UNAMBIGUOUS_ALPHABET
    assert rewards.UNAMBIGUOUS_ALPHABET is alphabet.UNAMBIGUOUS_ALPHABET


# --- token ------------------------------------------------------------------------------------


def test_a_token_is_twenty_csprng_bytes_as_unpadded_uppercase_base32(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    drawn: list[int] = []

    def fixed_bytes(count: int) -> bytes:
        drawn.append(count)
        return bytes(range(count))

    monkeypatch.setattr(secrets, "token_bytes", fixed_bytes)
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    value = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.token), _settings()
    )

    # 20 bytes asked of the CSPRNG, rendered base32 (RFC 4648, uppercase), no padding.
    assert 20 in drawn
    assert value == {"token": "AAAQEAYEAUDAOCAJBIFQYDIOB4IBCEQT"}


def test_a_token_is_thirty_two_characters_of_the_base32_alphabet_and_decodes_to_twenty_bytes(
    db_session: Session,
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    token = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.token), _settings()
    )["token"]

    assert re.fullmatch(r"[A-Z2-7]{32}", token)
    assert len(base64.b32decode(token)) == 20


# --- ssh_keypair ------------------------------------------------------------------------------


def _openssh_private_key_fields(pem: str) -> tuple[bytes, bytes, bytes, bytes, bytes]:
    """(cipher, kdf, key type, public key, comment) read from an unencrypted OpenSSH private key
    file, by the format's own layout (PROTOCOL.key), not by a library that might normalise it."""
    body = b"".join(pem.encode().splitlines()[1:-1])
    blob = base64.b64decode(body)
    assert blob.startswith(b"openssh-key-v1\x00")
    offset = len(b"openssh-key-v1\x00")

    def read_string() -> bytes:
        nonlocal offset
        (length,) = struct.unpack_from(">I", blob, offset)
        offset += 4
        data = blob[offset : offset + length]
        offset += length
        return data

    cipher, kdf, _kdf_options = read_string(), read_string(), read_string()
    (key_count,) = struct.unpack_from(">I", blob, offset)
    offset += 4
    assert key_count == 1
    read_string()  # the public key blob
    private = read_string()
    check_one, check_two = struct.unpack_from(">II", private, 0)
    assert check_one == check_two
    offset = 8
    blob = private

    key_type = read_string()
    public_key = read_string()
    read_string()  # the 64-byte private half
    comment = read_string()
    return cipher, kdf, key_type, public_key, comment


def test_an_ssh_keypair_is_an_unencrypted_ed25519_key_in_opensshs_own_format(
    db_session: Session,
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    value = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.ssh_keypair), _settings()
    )

    private_pem = value["private_key"]
    assert private_pem.startswith("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    key = serialization.load_ssh_private_key(private_pem.encode(), password=None)
    assert isinstance(key, Ed25519PrivateKey)
    cipher, kdf, key_type, _public, comment = _openssh_private_key_fields(private_pem)
    assert (cipher, kdf, key_type) == (b"none", b"none", b"ssh-ed25519")
    assert comment == b""


def test_the_openssh_private_key_ends_in_a_newline(db_session: Session) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    private_pem = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.ssh_keypair), _settings()
    )["private_key"]

    assert private_pem.endswith("-----END OPENSSH PRIVATE KEY-----\n")


def test_the_openssh_public_key_is_one_line_without_comment_or_trailing_newline(
    db_session: Session,
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    value = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.ssh_keypair), _settings()
    )

    public = value["public_key"]
    assert re.fullmatch(r"ssh-ed25519 AAAA[A-Za-z0-9+/]+=*", public)
    assert not public.endswith("\n")
    private = serialization.load_ssh_private_key(value["private_key"].encode(), password=None)
    assert public.encode() == private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )


# --- password ---------------------------------------------------------------------------------


def test_a_password_is_twenty_characters_of_the_unambiguous_alphabet(db_session: Session) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    password = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.password), _settings()
    )["password"]

    assert len(password) == 20
    assert set(password) <= set(alphabet.UNAMBIGUOUS_ALPHABET)


def test_the_password_and_its_salt_are_drawn_from_the_csprng_over_their_own_alphabets(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sequences: list[str] = []

    def first_of(sequence: str) -> str:
        sequences.append(sequence)
        return sequence[0]

    monkeypatch.setattr(secrets, "choice", first_of)
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    value = generate_reward(
        db_session, world.run, team, _reward(db_session, world, RewardType.password), _settings()
    )

    # Every draw was over one of exactly two alphabets: the password's and the crypt salt's.
    assert set(sequences) == {alphabet.UNAMBIGUOUS_ALPHABET, _CRYPT_ALPHABET}
    assert value["password"] == "A" * 20
    assert value["password_hash"] == sha512_crypt("A" * 20, "$6$" + "." * 16)


def test_the_stored_hash_is_a_sixteen_character_salted_sha512_crypt_without_a_rounds_field(
    db_session: Session,
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, RewardType.password)
    settings = _settings()
    generate_reward(db_session, world.run, team, reward, settings)

    stored = _stored(db_session, team, reward, settings)

    assert re.fullmatch(r"\$6\$[./0-9A-Za-z]{16}\$[./0-9A-Za-z]{86}", stored["password_hash"])
    assert "rounds=" not in stored["password_hash"]


def test_the_stored_hash_verifies_the_stored_password_and_no_other(db_session: Session) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, RewardType.password)
    settings = _settings()
    generate_reward(db_session, world.run, team, reward, settings)

    stored = _stored(db_session, team, reward, settings)

    assert sha512_crypt(stored["password"], stored["password_hash"]) == stored["password_hash"]
    assert (
        sha512_crypt(stored["password"] + "x", stored["password_hash"]) != stored["password_hash"]
    )


# --- ssl_cert: the per-run CA and the leaf ----------------------------------------------------


def _leaf(
    db: Session, world: SimpleNamespace, settings: Settings, name: str = "tls_endpoint"
) -> tuple[dict[str, str], x509.Certificate, x509.Certificate]:
    team = make_team(db, run=world.run)
    value = generate_reward(
        db, world.run, team, _reward(db, world, RewardType.ssl_cert, name), settings
    )
    return value, _cert(value["certificate"]), _cert(value["ca_certificate"])


def test_the_ca_is_an_ed25519_self_signed_certificate_named_for_the_run(
    db_session: Session,
) -> None:
    world = _world(db_session)

    _value, _leaf_cert, ca = _leaf(db_session, world, _settings())

    assert ca.signature_algorithm_oid == _ED25519_OID
    assert isinstance(ca.public_key(), Ed25519PublicKey)
    assert ca.issuer == ca.subject
    ca.verify_directly_issued_by(ca)
    assert ca.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
        f"Gameframework Run CA {world.run.id}"
    )
    assert len(ca.subject) == 1


def test_the_ca_basic_constraints_are_critical_ca_with_path_length_zero(
    db_session: Session,
) -> None:
    world = _world(db_session)

    _value, _leaf_cert, ca = _leaf(db_session, world, _settings())

    extension = _extension(ca, ExtensionOID.BASIC_CONSTRAINTS)
    assert extension.critical
    assert extension.value.ca is True
    assert extension.value.path_length == 0


def test_the_ca_key_usage_is_critical_certificate_signing_alone(db_session: Session) -> None:
    world = _world(db_session)

    _value, _leaf_cert, ca = _leaf(db_session, world, _settings())

    extension = _extension(ca, ExtensionOID.KEY_USAGE)
    usage = extension.value
    assert extension.critical
    assert usage.key_cert_sign is True
    assert not any(
        (
            usage.digital_signature,
            usage.content_commitment,
            usage.key_encipherment,
            usage.data_encipherment,
            usage.key_agreement,
            usage.crl_sign,
        )
    )


def test_the_ca_carries_a_subject_key_identifier_and_no_other_extension(
    db_session: Session,
) -> None:
    world = _world(db_session)

    _value, _leaf_cert, ca = _leaf(db_session, world, _settings())

    skid = _extension(ca, ExtensionOID.SUBJECT_KEY_IDENTIFIER).value
    assert skid == x509.SubjectKeyIdentifier.from_public_key(ca.public_key())
    # In particular no name constraints (Daniel's ruling).
    assert {extension.oid for extension in ca.extensions} == {
        ExtensionOID.BASIC_CONSTRAINTS,
        ExtensionOID.KEY_USAGE,
        ExtensionOID.SUBJECT_KEY_IDENTIFIER,
    }


def test_the_ca_is_valid_from_one_hour_before_its_creation_for_365_days(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = datetime(2030, 3, 1, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(rewards, "_now", _frozen(created))
    world = _world(db_session)

    _value, _leaf_cert, ca = _leaf(db_session, world, _settings())

    assert ca.not_valid_before_utc == created - timedelta(hours=1)
    assert ca.not_valid_after_utc == created + timedelta(days=365)


def test_the_validity_follows_the_clock_and_not_a_constant(db_session: Session) -> None:
    before = datetime.now(UTC)
    world = _world(db_session)

    _value, leaf, ca = _leaf(db_session, world, _settings())

    after = datetime.now(UTC)
    slack = timedelta(seconds=2)  # X.509 times carry whole seconds
    for cert in (ca, leaf):
        assert before - slack <= cert.not_valid_before_utc + timedelta(hours=1) <= after
    assert ca.not_valid_after_utc - ca.not_valid_before_utc == timedelta(days=365, hours=1)


def test_the_leaf_is_an_ed25519_certificate_signed_by_the_run_ca_and_named_for_the_reward(
    db_session: Session,
) -> None:
    world = _world(db_session)

    value, leaf, ca = _leaf(db_session, world, _settings(), name="gate_tls")

    assert leaf.signature_algorithm_oid == _ED25519_OID
    assert isinstance(leaf.public_key(), Ed25519PublicKey)
    assert leaf.issuer == ca.subject
    leaf.verify_directly_issued_by(ca)
    assert leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "gate_tls"
    assert len(leaf.subject) == 1
    private = serialization.load_pem_private_key(value["private_key"].encode(), password=None)
    assert isinstance(private, Ed25519PrivateKey)
    assert private.public_key() == leaf.public_key()


def test_the_leaf_subject_is_the_reward_name_whatever_the_name(db_session: Session) -> None:
    world = _world(db_session)
    settings = _settings()

    _first, first, _ca = _leaf(db_session, world, settings, name="alpha_cert")
    _second, second, _ca2 = _leaf(db_session, world, settings, name="beta_cert")

    assert first.subject != second.subject


def test_the_leaf_basic_constraints_are_critical_and_not_a_ca(db_session: Session) -> None:
    world = _world(db_session)

    _value, leaf, _ca = _leaf(db_session, world, _settings())

    extension = _extension(leaf, ExtensionOID.BASIC_CONSTRAINTS)
    assert extension.critical
    assert extension.value.ca is False
    assert extension.value.path_length is None


def test_the_leaf_key_usage_is_critical_digital_signature_alone(db_session: Session) -> None:
    world = _world(db_session)

    _value, leaf, _ca = _leaf(db_session, world, _settings())

    extension = _extension(leaf, ExtensionOID.KEY_USAGE)
    usage = extension.value
    assert extension.critical
    assert usage.digital_signature is True
    assert not any(
        (
            usage.content_commitment,
            usage.key_encipherment,
            usage.data_encipherment,
            usage.key_agreement,
            usage.key_cert_sign,
            usage.crl_sign,
        )
    )


def test_the_leaf_extended_key_usage_is_server_authentication_alone(db_session: Session) -> None:
    world = _world(db_session)

    _value, leaf, _ca = _leaf(db_session, world, _settings())

    assert list(_extension(leaf, ExtensionOID.EXTENDED_KEY_USAGE).value) == [
        ExtendedKeyUsageOID.SERVER_AUTH
    ]


def test_the_leaf_identifies_itself_and_its_issuer_and_carries_nothing_else(
    db_session: Session,
) -> None:
    world = _world(db_session)

    _value, leaf, ca = _leaf(db_session, world, _settings())

    assert _extension(leaf, ExtensionOID.SUBJECT_KEY_IDENTIFIER).value == (
        x509.SubjectKeyIdentifier.from_public_key(leaf.public_key())
    )
    assert _extension(leaf, ExtensionOID.AUTHORITY_KEY_IDENTIFIER).value.key_identifier == (
        _extension(ca, ExtensionOID.SUBJECT_KEY_IDENTIFIER).value.digest
    )
    assert {extension.oid for extension in leaf.extensions} == {
        ExtensionOID.BASIC_CONSTRAINTS,
        ExtensionOID.KEY_USAGE,
        ExtensionOID.EXTENDED_KEY_USAGE,
        ExtensionOID.AUTHORITY_KEY_IDENTIFIER,
        ExtensionOID.SUBJECT_KEY_IDENTIFIER,
        ExtensionOID.SUBJECT_ALTERNATIVE_NAME,
    }


def test_serial_numbers_are_positive_and_differ_between_the_ca_and_every_leaf(
    db_session: Session,
) -> None:
    world = _world(db_session)
    settings = _settings()

    _first, first, ca = _leaf(db_session, world, settings, name="first_cert")
    _second, second, _ca = _leaf(db_session, world, settings, name="second_cert")

    serials = [ca.serial_number, first.serial_number, second.serial_number]
    assert all(serial > 0 for serial in serials)
    assert len(set(serials)) == 3


def test_a_leaf_is_valid_from_one_hour_before_its_creation_until_the_ca_expires(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = datetime(2030, 3, 1, 12, 0, 0, tzinfo=UTC)
    later = created + timedelta(days=40, minutes=7)
    world = _world(db_session)
    settings = _settings()
    monkeypatch.setattr(rewards, "_now", _frozen(created))
    _first, first, ca = _leaf(db_session, world, settings, name="first_cert")
    monkeypatch.setattr(rewards, "_now", _frozen(later))

    _second, second, _ca = _leaf(db_session, world, settings, name="second_cert")

    # The leaf's start is its own creation; its end is the CA's, whenever the leaf was made.
    assert first.not_valid_before_utc == created - timedelta(hours=1)
    assert second.not_valid_before_utc == later - timedelta(hours=1)
    assert first.not_valid_after_utc == ca.not_valid_after_utc == created + timedelta(days=365)
    assert second.not_valid_after_utc == ca.not_valid_after_utc


def _alternative_names(cert: x509.Certificate) -> x509.GeneralNames:
    return _extension(cert, ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value


@pytest.mark.parametrize(
    ("host", "expected_dns", "expected_ips"),
    [
        ("play.event.example.com", ["play.event.example.com", "localhost"], []),
        ("tcp.other-event.test", ["tcp.other-event.test", "localhost"], []),
        ("192.0.2.10", ["localhost"], [ipaddress.ip_address("192.0.2.10")]),
        ("2001:db8::1", ["localhost"], [ipaddress.ip_address("2001:db8::1")]),
    ],
    ids=["dns-name", "another-dns-name", "ipv4-literal", "ipv6-literal"],
)
def test_the_leaf_names_the_player_tcp_host_and_localhost_and_nothing_else(
    db_session: Session, host: str, expected_dns: list[str], expected_ips: list[Any]
) -> None:
    world = _world(db_session)

    _value, leaf, _ca = _leaf(db_session, world, _settings(player_tcp_host=host))

    names = _alternative_names(leaf)
    assert len(names) == 2
    assert sorted(names.get_values_for_type(x509.DNSName)) == sorted(expected_dns)
    assert names.get_values_for_type(x509.IPAddress) == expected_ips


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST"], ids=["lowercase", "uppercase"])
def test_when_the_player_tcp_host_is_localhost_the_san_holds_it_once(
    db_session: Session, host: str
) -> None:
    world = _world(db_session)
    # Settings refuses the uppercase form at startup; the certificate does not rely on that.
    settings = _settings().model_copy(update={"player_tcp_host": host})

    _value, leaf, _ca = _leaf(db_session, world, settings)

    assert list(_alternative_names(leaf)) == [x509.DNSName("localhost")]


def test_a_dns_host_is_lowercased_in_the_certificate(db_session: Session) -> None:
    world = _world(db_session)
    # Settings refuses an uppercase host at startup; the certificate does not rely on that.
    settings = _settings().model_copy(update={"player_tcp_host": "Play.Event.Example.COM"})

    _value, leaf, _ca = _leaf(db_session, world, settings)

    assert _alternative_names(leaf).get_values_for_type(x509.DNSName) == [
        "play.event.example.com",
        "localhost",
    ]


def test_the_leaf_never_carries_a_games_http_hostname(db_session: Session) -> None:
    world = _world(db_session)
    settings = _settings()

    _value, leaf, _ca = _leaf(db_session, world, settings)

    names = _alternative_names(leaf).get_values_for_type(x509.DNSName)
    assert names == [settings.player_tcp_host, "localhost"]
    assert not any(world.challenge.minigame_host_label in name for name in names)


def test_the_pem_forms_are_x509_and_unencrypted_pkcs8_each_ending_in_a_newline(
    db_session: Session,
) -> None:
    world = _world(db_session)

    value, _leaf_cert, _ca = _leaf(db_session, world, _settings())

    for member in ("certificate", "ca_certificate"):
        assert value[member].startswith("-----BEGIN CERTIFICATE-----\n")
        assert value[member].endswith("-----END CERTIFICATE-----\n")
    assert value["private_key"].startswith("-----BEGIN PRIVATE KEY-----\n")
    assert value["private_key"].endswith("-----END PRIVATE KEY-----\n")


def test_the_ca_is_stored_on_the_run_under_the_envelope_bound_to_the_runs_id(
    db_session: Session,
) -> None:
    world = _world(db_session)
    settings = _settings()
    assert world.run.run_ca_encrypted is None

    value, _leaf_cert, ca = _leaf(db_session, world, settings)

    db_session.refresh(world.run, ["run_ca_encrypted"])
    envelope = world.run.run_ca_encrypted
    assert envelope is not None
    assert envelope[0] == _VAULT_KEY_VERSION
    stored = _stored_run_ca(db_session, world.run, settings)
    assert list(stored) == ["certificate", "private_key"]
    assert stored["certificate"] == value["ca_certificate"]
    private = serialization.load_pem_private_key(stored["private_key"].encode(), password=None)
    assert private.public_key() == ca.public_key()
    with pytest.raises(VaultAuthenticationError):
        VaultCrypto(settings).decrypt(envelope, uuid.uuid4())


def test_two_ssl_certs_of_one_run_chain_to_the_one_stored_ca(db_session: Session) -> None:
    world = _world(db_session)
    settings = _settings()

    first_value, first, first_ca = _leaf(db_session, world, settings, name="first_cert")
    envelope_after_first = _column_envelope(db_session, world.run)
    assert envelope_after_first is not None  # the first leaf stored the CA
    second_value, second, second_ca = _leaf(db_session, world, settings, name="second_cert")

    stored = _stored_run_ca(db_session, world.run, settings)
    assert first_value["ca_certificate"] == second_value["ca_certificate"] == stored["certificate"]
    first.verify_directly_issued_by(_cert(stored["certificate"]))
    second.verify_directly_issued_by(_cert(stored["certificate"]))
    assert first_ca == second_ca
    # The second leaf left the column alone: the very same envelope, not a re-encrypted copy.
    assert _column_envelope(db_session, world.run) == envelope_after_first


def test_two_runs_have_two_cas(db_session: Session) -> None:
    first_world = _world(db_session)
    second_run = make_event_run(db_session, definition=first_world.definition)
    second_world = SimpleNamespace(
        definition=first_world.definition, run=second_run, challenge=first_world.challenge
    )
    settings = _settings()

    _v1, _l1, first_ca = _leaf(db_session, first_world, settings)
    _v2, _l2, second_ca = _leaf(db_session, second_world, settings)

    assert first_ca != second_ca
    assert second_ca.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
        f"Gameframework Run CA {second_run.id}"
    )


@pytest.mark.parametrize(
    "reward_type", [RewardType.token, RewardType.ssh_keypair, RewardType.password]
)
def test_the_ca_is_generated_lazily_and_only_for_ssl_cert(
    db_session: Session, reward_type: RewardType
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)

    generate_reward(
        db_session, world.run, team, _reward(db_session, world, reward_type), _settings()
    )

    db_session.refresh(world.run, ["run_ca_encrypted"])
    assert world.run.run_ca_encrypted is None


@pytest.mark.parametrize(
    "after_expiry", [timedelta(0), timedelta(days=30)], ids=["at-expiry", "long-after"]
)
def test_a_leaf_requested_after_the_ca_expired_is_a_named_error(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, after_expiry: timedelta
) -> None:
    created = datetime(2030, 3, 1, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(rewards, "_now", _frozen(created))
    world = _world(db_session)
    settings = _settings()
    _leaf(db_session, world, settings, name="first_cert")
    monkeypatch.setattr(rewards, "_now", _frozen(created + timedelta(days=365) + after_expiry))

    with pytest.raises(rewards.RunCaExpiredError) as excinfo:
        _leaf(db_session, world, settings, name="second_cert")

    # The library's own ValueError is what a leaf outliving its CA used to raise (or, at the very
    # moment of expiry, nothing at all: an already-expired leaf).
    assert not isinstance(excinfo.value, ValueError)
    assert str(world.run.id) in str(excinfo.value)
    assert db_session.execute(select(func.count()).select_from(VaultEntry)).scalar_one() == 1


def test_a_leaf_requested_the_second_before_the_ca_expires_is_still_issued(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = datetime(2030, 3, 1, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(rewards, "_now", _frozen(created))
    world = _world(db_session)
    settings = _settings()
    _leaf(db_session, world, settings, name="first_cert")
    monkeypatch.setattr(
        rewards, "_now", _frozen(created + timedelta(days=365) - timedelta(seconds=1))
    )

    _value, leaf, ca = _leaf(db_session, world, settings, name="second_cert")

    assert leaf.not_valid_after_utc == ca.not_valid_after_utc


# --- per team, and stored once ---------------------------------------------------------------


@pytest.mark.parametrize("reward_type", _ALL_TYPES)
def test_two_teams_get_two_values_that_never_collide(
    db_session: Session, reward_type: RewardType
) -> None:
    world = _world(db_session)
    reward = _reward(db_session, world, reward_type)
    settings = _settings()
    first_team = make_team(db_session, run=world.run)
    second_team = make_team(db_session, run=world.run)

    first = generate_reward(db_session, world.run, first_team, reward, settings)
    second = generate_reward(db_session, world.run, second_team, reward, settings)

    assert first != second
    shared = {"ca_certificate"}  # one CA per run, by design
    for member in _MEMBERS[reward_type]:
        if member not in shared:
            assert first[member] != second[member], member
    assert _stored(db_session, first_team, reward, settings) == first
    assert _stored(db_session, second_team, reward, settings) == second


@pytest.mark.parametrize("reward_type", _ALL_TYPES)
def test_a_repeat_generation_returns_the_stored_value_and_leaves_the_row_alone(
    db_session: Session, reward_type: RewardType
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, reward_type)
    settings = _settings()
    first = generate_reward(db_session, world.run, team, reward, settings)
    truth = _stored(db_session, team, reward, settings)
    envelope = db_session.execute(select(VaultEntry.encrypted_value)).scalar_one()
    assert first == truth

    again = generate_reward(db_session, world.run, team, reward, settings)

    # Against the stored truth read independently, never against the previous call.
    assert again == truth
    assert _stored(db_session, team, reward, settings) == truth
    assert db_session.execute(select(func.count()).select_from(VaultEntry)).scalar_one() == 1
    assert db_session.execute(select(VaultEntry.encrypted_value)).scalar_one() == envelope


@pytest.mark.parametrize("reward_type", _ALL_TYPES)
def test_the_stored_plaintext_is_sorted_utf8_json_holding_everything_a_projection_needs(
    db_session: Session, reward_type: RewardType
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, reward_type)
    settings = _settings()
    generate_reward(db_session, world.run, team, reward, settings)
    entry = db_session.execute(select(VaultEntry)).scalar_one()

    plaintext = VaultCrypto(settings).decrypt(entry.encrypted_value, entry.id)

    parsed = json.loads(plaintext.decode("utf-8"))
    assert list(parsed) == sorted(_MEMBERS[reward_type])
    assert all(isinstance(member, str) for member in parsed.values())
    assert entry.encrypted_value[0] == _VAULT_KEY_VERSION


# --- two writers at once, on real connections ------------------------------------------------


def _backend_pid(session: Session) -> int:
    return session.execute(text("SELECT pg_backend_pid()")).scalar_one()


def _wait_until_blocked(observer: Session, pid: int) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        waiting = observer.execute(
            text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
        ).scalar_one_or_none()
        if waiting == "Lock":
            return
        time.sleep(0.02)
    raise AssertionError(f"backend {pid} never blocked on a lock")


def _concurrent_pair(
    observer: Session,
    first_work: Callable[[Session], dict[str, str]],
    second_work: Callable[[Session], dict[str, str]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Run `first_work` on one real connection and leave it uncommitted, start `second_work` on
    another, wait until that one is blocked behind the first, then commit the first. Returns both
    results; the second's exception, if it raised, is re-raised."""
    engine = observer.get_bind()
    first, second = Session(engine), Session(engine)
    outcome: dict[str, Any] = {}
    try:
        second_pid = _backend_pid(second)
        assert (
            len({_backend_pid(first), second_pid, _backend_pid(observer)}) == 3
        )  # three connections

        outcome["first"] = first_work(first)

        def worker() -> None:
            try:
                outcome["second"] = second_work(second)
                second.commit()
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread below
                outcome["error"] = exc

        thread = threading.Thread(target=worker)
        thread.start()
        _wait_until_blocked(observer, second_pid)
        first.commit()
        thread.join(timeout=15)
        assert not thread.is_alive()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["first"], outcome["second"]
    finally:
        first.close()
        second.close()


def test_two_concurrent_generations_of_one_value_converge_on_the_stored_one(
    fresh_install_db: Session,
) -> None:
    world = _world(fresh_install_db)
    team = make_team(fresh_install_db, run=world.run)
    reward = _reward(fresh_install_db, world, RewardType.token)
    settings = _settings()

    def generate(session: Session) -> dict[str, str]:
        return generate_reward(
            session,
            _load(session, EventRun, world.run.id),
            _load(session, Team, team.id),
            _load(session, RewardDefinition, reward.id),
            settings,
        )

    first, second = _concurrent_pair(fresh_install_db, generate, generate)

    truth = _stored(fresh_install_db, team, reward, settings)
    assert first == second == truth
    assert fresh_install_db.execute(select(func.count()).select_from(VaultEntry)).scalar_one() == 1


def test_two_concurrent_first_leaves_chain_to_the_one_stored_ca(
    fresh_install_db: Session,
) -> None:
    world = _world(fresh_install_db)
    team_one = make_team(fresh_install_db, run=world.run)
    team_two = make_team(fresh_install_db, run=world.run)
    reward_one = _reward(fresh_install_db, world, RewardType.ssl_cert, "first_cert")
    reward_two = _reward(fresh_install_db, world, RewardType.ssl_cert, "second_cert")
    settings = _settings()

    def generate_for(team: Team, reward: RewardDefinition) -> Callable[[Session], dict[str, str]]:
        def work(session: Session) -> dict[str, str]:
            return generate_reward(
                session,
                _load(session, EventRun, world.run.id),
                _load(session, Team, team.id),
                _load(session, RewardDefinition, reward.id),
                settings,
            )

        return work

    first, second = _concurrent_pair(
        fresh_install_db, generate_for(team_one, reward_one), generate_for(team_two, reward_two)
    )

    stored = _stored_run_ca(fresh_install_db, world.run, settings)
    ca = _cert(stored["certificate"])
    assert first["ca_certificate"] == second["ca_certificate"] == stored["certificate"]
    _cert(first["certificate"]).verify_directly_issued_by(ca)
    _cert(second["certificate"]).verify_directly_issued_by(ca)


# --- no value in any log line, per operation -------------------------------------------------


def _secret_strings(
    db: Session, run: EventRun, value: dict[str, str], settings: Settings
) -> list[str]:
    strings = list(value.values())
    if "ca_certificate" in value:
        strings.append(_stored_run_ca(db, run, settings)["private_key"])
    pieces: list[str] = []
    for string in strings:
        pieces.append(string)
        pieces.extend(line for line in string.splitlines() if len(line) >= 16)
    return pieces


@pytest.mark.parametrize("operation", ["first", "repeat"])
@pytest.mark.parametrize("reward_type", _ALL_TYPES)
def test_no_generated_value_reaches_a_log_line(
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    reward_type: RewardType,
    operation: str,
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, reward_type)
    settings = _settings()
    if operation == "repeat":
        generate_reward(db_session, world.run, team, reward, settings)

    with caplog.at_level(logging.DEBUG):
        value = generate_reward(db_session, world.run, team, reward, settings)

    joined = "\n".join(record.getMessage() for record in caplog.records)
    for secret in _secret_strings(db_session, world.run, value, settings):
        assert secret not in joined
    if operation == "first":
        assert f"vault encrypt: key_version={_VAULT_KEY_VERSION}" in joined


def test_the_ca_private_key_reaches_no_log_line_when_the_ca_is_made(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, RewardType.ssl_cert)
    settings = _settings()

    with caplog.at_level(logging.DEBUG):
        generate_reward(db_session, world.run, team, reward, settings)

    joined = "\n".join(record.getMessage() for record in caplog.records)
    ca_key = _stored_run_ca(db_session, world.run, settings)["private_key"]
    assert ca_key not in joined
    assert all(line not in joined for line in ca_key.splitlines() if len(line) >= 16)
    assert joined.count(f"vault encrypt: key_version={_VAULT_KEY_VERSION}") == 2  # entry and CA


# --- composition into the caller's transaction, failing closed, scope -------------------------


@pytest.mark.parametrize("reward_type", [RewardType.token, RewardType.ssl_cert])
def test_generate_reward_does_not_commit(db_session: Session, reward_type: RewardType) -> None:
    """The fixture's savepoint isolation swallows a stray commit, so the claim is bound the way
    `store_vault_value`'s is: roll back the test's own session and find nothing left behind."""
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, reward_type)

    generate_reward(db_session, world.run, team, reward, _settings())
    db_session.rollback()

    assert db_session.execute(select(func.count()).select_from(VaultEntry)).scalar_one() == 0
    db_session.refresh(world.run, ["run_ca_encrypted"])
    assert world.run.run_ca_encrypted is None


@pytest.mark.parametrize("reward_type", _ALL_TYPES)
def test_with_no_vault_key_nothing_is_generated_or_written(
    db_session: Session, reward_type: RewardType
) -> None:
    world = _world(db_session)
    team = make_team(db_session, run=world.run)
    reward = _reward(db_session, world, reward_type)

    with pytest.raises(VaultUnavailableError):
        generate_reward(db_session, world.run, team, reward, _settings(vault_key=None))

    assert db_session.execute(select(func.count()).select_from(VaultEntry)).scalar_one() == 0
    db_session.refresh(world.run, ["run_ca_encrypted"])
    assert world.run.run_ca_encrypted is None


def test_a_team_of_another_run_is_refused_before_any_ca_is_made(db_session: Session) -> None:
    world = _world(db_session)
    other_run = make_event_run(db_session, definition=world.definition)
    foreign_team = make_team(db_session, run=other_run)
    reward = _reward(db_session, world, RewardType.ssl_cert)

    with pytest.raises(TeamRunMismatchError):
        generate_reward(db_session, world.run, foreign_team, reward, _settings())

    assert db_session.execute(select(func.count()).select_from(VaultEntry)).scalar_one() == 0
    db_session.refresh(world.run, ["run_ca_encrypted"])
    assert world.run.run_ca_encrypted is None
