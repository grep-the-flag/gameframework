"""The callback token's key and the loader the worker reads the signing key through
(api-surface.md §2.9; ADR-0007 "Session model" — Signing key and CSRF; M3-Task-Plan.md Task 13
Step 2).

`callback_key` is `csrf_key`'s construction under a second `info` label: derived from the signing
key, so no second key file exists and a rotation of the signing key ends callback tokens with
everything else it backs. `read_signing_key` is the worker's half: it only reads. A worker that
created a key of its own would mint tokens the API refuses, every one, with nothing but a live
callback to show it — so a missing file is a named error, and nothing is written.
"""

from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from gameframework.config import Settings, get_settings
from gameframework.services.secrets import (
    SigningKeyMissingError,
    callback_key,
    csrf_key,
    ensure_signing_key,
    read_signing_key,
)

CALLBACK_LABEL = b"gameframework-callback-v1"


def _settings(data_dir: Path) -> Settings:
    return get_settings().model_copy(update={"data_dir": data_dir})


def _hkdf(key: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(key)


def test_the_callback_key_is_hkdf_sha256_of_the_signing_key_under_its_own_label() -> None:
    signing_key = bytes(range(32))

    assert callback_key(signing_key) == _hkdf(signing_key, CALLBACK_LABEL)


def test_the_callback_key_is_neither_the_signing_key_nor_the_csrf_key() -> None:
    signing_key = bytes(range(32))

    derived = callback_key(signing_key)

    assert len(derived) == 32
    assert derived not in (signing_key, csrf_key(signing_key))


def test_the_callback_key_follows_the_signing_key() -> None:
    assert callback_key(bytes(range(32))) != callback_key(bytes(reversed(range(32))))


def test_the_loader_returns_the_key_the_api_created(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "data")
    created = ensure_signing_key(settings)

    assert read_signing_key(settings) == created


def test_a_missing_key_file_is_a_named_error_and_the_directory_is_unchanged(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "unrelated.txt").write_text("x")
    before = sorted(path.name for path in data_dir.iterdir())

    with pytest.raises(SigningKeyMissingError):
        read_signing_key(_settings(data_dir))

    assert sorted(path.name for path in data_dir.iterdir()) == before


def test_a_missing_data_directory_is_not_created_by_the_loader(tmp_path: Path) -> None:
    data_dir = tmp_path / "never-made"

    with pytest.raises(SigningKeyMissingError):
        read_signing_key(_settings(data_dir))

    assert not data_dir.exists()


def test_a_key_file_of_the_wrong_length_is_refused_like_the_api_refuses_it(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "session-signing.key").write_bytes(b"short")

    with pytest.raises(ValueError, match="expected 32"):
        read_signing_key(_settings(data_dir))
