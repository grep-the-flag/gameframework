"""Reward generation (M3-Task-Plan.md Task 11; SDK contract section 6 "What the vault generates, per
type" and "The certificate profile"; data-model.md sections 3.13, 3.9 and 7).

`generate_reward` makes one value per (team, reward definition), stores it in the vault and returns
the stored value decoded. A value is generated at most once: the row is written by an insert that
does nothing on the unique key and read back, so a repeat, or a writer racing this one, receives
the first value — the stable-across-retries property SDK contract section 4.3 requires. It never
commits: generation is part of the caller's transaction (data-model.md section 6).

What is stored is everything both projections of the reward are built from, as one JSON object with
sorted keys, UTF-8 (section 3.13) — `token`; `private_key` and `public_key`; `password` and
`password_hash`; `private_key`, `certificate` and `ca_certificate`. Which members a producer or a
consumer receives is a selection from it (Step 4); nothing here is recomputed at provision, and in
particular the `sha512-crypt` hash is computed once, here, and kept with the password.

Everything is drawn from the operating system's CSPRNG (`secrets`, and the key generators of
`cryptography`). No manifest field selects an algorithm or a length. Nothing here logs: the only log
lines of a generation are the vault's own, which carry `key_version` and no value.
"""

import base64
import ipaddress
import json
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, NamedTuple

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import RewardDefinition, RewardType
from gameframework.db.models.runs import EventRun, Team
from gameframework.services.alphabet import UNAMBIGUOUS_ALPHABET
from gameframework.services.sha512_crypt import CRYPT_ALPHABET, sha512_crypt
from gameframework.services.vault import (
    VaultCrypto,
    check_scope,
    read_run_ca,
    store_run_ca,
    store_vault_value,
)

_TOKEN_BYTES = 20
_PASSWORD_LENGTH = 20
_SALT_LENGTH = 16
# SDK contract section 6, the certificate profile: both certificates start one hour before their
# creation (clock skew); the CA lives 365 days and every leaf ends with it.
_CLOCK_SKEW = timedelta(hours=1)
_CA_LIFETIME = timedelta(days=365)
_LOCALHOST = "localhost"

Value = dict[str, str]


def _now() -> datetime:
    return datetime.now(UTC)


def _dump(value: Value) -> bytes:
    return json.dumps(value, sort_keys=True).encode("utf-8")


def _private_key_pem(key: Ed25519PrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


def _certificate_pem(certificate: x509.Certificate) -> str:
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _generate_token() -> Value:
    return {"token": base64.b32encode(secrets.token_bytes(_TOKEN_BYTES)).decode("ascii")}


def _generate_ssh_keypair() -> Value:
    key = Ed25519PrivateKey.generate()
    return {
        "private_key": key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "public_key": key.public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode("ascii"),
    }


def _generate_password() -> Value:
    password = "".join(secrets.choice(UNAMBIGUOUS_ALPHABET) for _ in range(_PASSWORD_LENGTH))
    salt = "".join(secrets.choice(CRYPT_ALPHABET) for _ in range(_SALT_LENGTH))
    return {"password": password, "password_hash": sha512_crypt(password, f"$6${salt}")}


class RunCaExpiredError(Exception):
    """The run's CA has expired, so a leaf asked for now would be signed by an expired issuer —
    already invalid at issue, or past what the certificate library will build. A run's `ssl_cert`
    rewards do not outlive one year from the first (SDK contract section 6); a run that long needs
    a new CA, which is not something generation does silently.
    """


class _Ca(NamedTuple):
    key: Ed25519PrivateKey
    certificate: x509.Certificate
    pem: str


def _new_ca(run_id: uuid.UUID) -> Value:
    """The run's CA: Ed25519, self-signed, `CN=Gameframework Run CA <run id>`, a CA with path length
    zero, signing certificates and nothing else, valid from one hour before now for 365 days."""
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Gameframework Run CA {run_id}")])
    now = _now()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _CLOCK_SKEW)
        .not_valid_after(now + _CA_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, None)
    )
    return {"private_key": _private_key_pem(key), "certificate": _certificate_pem(certificate)}


def _load_ca(plaintext: bytes) -> _Ca:
    ca: Value = json.loads(plaintext)
    key = serialization.load_pem_private_key(ca["private_key"].encode("ascii"), password=None)
    assert isinstance(key, Ed25519PrivateKey)  # it was written as one, by whichever writer won
    certificate = x509.load_pem_x509_certificate(ca["certificate"].encode("ascii"))
    return _Ca(key, certificate, ca["certificate"])


def _run_ca(db: Session, run: EventRun, settings: Settings) -> _Ca:
    """The run's CA, made on the run's first `ssl_cert` and stored on the run. Where two first
    leaves race, each draws a CA but only the first to be stored survives, and both sign with that
    one: `store_run_ca` answers with what the column holds, not with what was passed."""
    stored = read_run_ca(db, run=run, settings=settings)
    if stored is None:
        stored = store_run_ca(db, run=run, plaintext=_dump(_new_ca(run.id)), settings=settings)
    return _load_ca(stored)


def _subject_alternative_names(host: str) -> list[x509.GeneralName]:
    """The player TCP host — an `iPAddress` for an IP literal, a lowercased `dNSName` otherwise
    (`Settings` already requires one of the two) — and `localhost`, which is not listed twice when
    the host is itself `localhost`."""
    localhost = x509.DNSName(_LOCALHOST)
    try:
        names: list[x509.GeneralName] = [x509.IPAddress(ipaddress.ip_address(host))]
    except ValueError:
        names = [x509.DNSName(host.lower())]
    return names if localhost in names else [*names, localhost]


def _issue_leaf(ca: _Ca, name: str, settings: Settings) -> Value:
    """An Ed25519 leaf for the reward `name`, signed by `ca`: a server certificate for exactly the
    player TCP host and `localhost` — never a game's HTTP hostname — valid from one hour before now
    until the CA expires."""
    now = _now()
    if ca.certificate.not_valid_after_utc <= now:
        raise RunCaExpiredError(
            f"the CA {ca.certificate.subject.rfc4514_string()} expired at "
            f"{ca.certificate.not_valid_after_utc.isoformat()}; no leaf can be issued under it"
        )
    ca_key, ca_certificate, ca_pem = ca
    key = Ed25519PrivateKey.generate()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _CLOCK_SKEW)
        .not_valid_after(ca_certificate.not_valid_after_utc)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.SubjectAlternativeName(_subject_alternative_names(settings.player_tcp_host)),
            critical=False,
        )
        .sign(ca_key, None)
    )
    return {
        "private_key": _private_key_pem(key),
        "certificate": _certificate_pem(certificate),
        "ca_certificate": ca_pem,
    }


def _generate_ssl_cert(db: Session, run: EventRun, name: str, settings: Settings) -> Value:
    return _issue_leaf(_run_ca(db, run, settings), name, settings)


class Direction(StrEnum):
    """Which way a reward flows relative to the game it is handed to (SDK contract section 6): the
    producing game receives the loot to embed, a consuming game the material that grants access."""

    produces = "produces"
    consumes = "consumes"


# The one projected member that is not selected from the stored value: the scheme the stored
# `password_hash` is in, which section 4.3 names beside it.
_PASSWORD_HASH_SCHEME = "sha512-crypt"

Projection = str | dict[str, str]


def project(value: Value, reward_type: RewardType, direction: Direction) -> Projection:
    """The section 4.3 `rewards.<name>.value` for `direction`: a selection of the stored members,
    nothing recomputed (data-model.md section 3.13). Least privilege generates every shape
    (section 6): a consumer receives verifier or public material only, with `ssl_cert` the one
    recorded exception — its consumer operates the TLS endpoint, so it receives the private key,
    and the player's loot is the public half.
    """
    produces = direction is Direction.produces
    match reward_type:
        case RewardType.token:
            return value["token"]
        case RewardType.ssh_keypair:
            if produces:
                return {"private_key": value["private_key"], "public_key": value["public_key"]}
            return {"public_key": value["public_key"]}
        case RewardType.password:
            if produces:
                return {"password": value["password"]}
            return {"password_hash": value["password_hash"], "scheme": _PASSWORD_HASH_SCHEME}
        case RewardType.ssl_cert:
            public = {
                "certificate": value["certificate"],
                "ca_certificate": value["ca_certificate"],
            }
            return public if produces else {"private_key": value["private_key"], **public}


_GENERATORS: dict[RewardType, Callable[[], Value]] = {
    RewardType.token: _generate_token,
    RewardType.ssh_keypair: _generate_ssh_keypair,
    RewardType.password: _generate_password,
}


def generate_reward(
    db: Session,
    run: EventRun,
    team: Team,
    reward_definition: RewardDefinition,
    settings: Settings,
) -> Value:
    """The stored value for this team and reward, generated and stored first if there is none.

    Fails closed before generating anything — no vault key, or a team or reward that does not
    belong to the run — so a refused call has made no CA and written no row.
    """
    crypto = VaultCrypto(settings)
    check_scope(db, run=run, team=team, reward_definition=reward_definition)
    value: Value = (
        _generate_ssl_cert(db, run, reward_definition.name, settings)
        if reward_definition.type is RewardType.ssl_cert
        else _GENERATORS[reward_definition.type]()
    )
    entry = store_vault_value(
        db,
        run=run,
        team=team,
        reward_definition=reward_definition,
        value=_dump(value),
        settings=settings,
    )
    stored: Any = json.loads(crypto.decrypt(entry.encrypted_value, entry.id))
    return stored
