"""`$6$` sha512-crypt, from its specification: Ulrich Drepper, "Unix crypt using SHA-256 and
SHA-512", version 0.6 (https://www.akkadia.org/drepper/SHA-crypt.txt). SDK contract section 6: a
`password` reward's consumer receives its hash in this scheme, computed once at generation.

Python's `crypt` module is removed in 3.13 and never produced `$6$` on macOS, and the project adds
no dependency for one function, so the algorithm is written out here and bound by the
specification's own test vectors (`tests/rewards/test_sha512_crypt.py`). The step numbers in the
comments are the specification's.

`sha512_crypt(password, setting)` is `crypt(3)`'s shape: `setting` is `$6$[rounds=N$]salt[$...]`,
read up to the salt's closing `$`, so a stored hash given back as the setting reproduces itself,
which is how a hash is checked.
"""

import hashlib

_PREFIX = "$6$"
_ROUNDS_PREFIX = "rounds="
_DEFAULT_ROUNDS = 5000
_MIN_ROUNDS = 1000
_MAX_ROUNDS = 999_999_999
_MAX_SALT_LENGTH = 16
_DIGEST_SIZE = 64
# The scheme's own base-64 alphabet (step 22e); a salt is drawn from the same 64 characters.
CRYPT_ALPHABET = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# Step 22e: each triple is the digest's byte indices for one group, in the order the specification
# gives them (its columns "#3 #2 #1"); the last digest byte stands alone and yields two characters.
_ENCODING_GROUPS = (
    (0, 21, 42),
    (22, 43, 1),
    (44, 2, 23),
    (3, 24, 45),
    (25, 46, 4),
    (47, 5, 26),
    (6, 27, 48),
    (28, 49, 7),
    (50, 8, 29),
    (9, 30, 51),
    (31, 52, 10),
    (53, 11, 32),
    (12, 33, 54),
    (34, 55, 13),
    (56, 14, 35),
    (15, 36, 57),
    (37, 58, 16),
    (59, 17, 38),
    (18, 39, 60),
    (40, 61, 19),
    (62, 20, 41),
)


def _parse_setting(setting: str) -> tuple[int | None, bytes]:
    """The explicit rounds count (clamped, as the output states it) and the salt; `ValueError` if
    the setting is not a sha512-crypt one."""
    if not setting.startswith(_PREFIX):
        raise ValueError("not a sha512-crypt setting: it must start with $6$")
    rest = setting[len(_PREFIX) :]
    rounds: int | None = None
    if rest.startswith(_ROUNDS_PREFIX):
        count, separator, rest = rest[len(_ROUNDS_PREFIX) :].partition("$")
        if not separator or not (count.isascii() and count.isdigit()):
            raise ValueError("not a sha512-crypt setting: malformed rounds= field")
        rounds = min(max(int(count), _MIN_ROUNDS), _MAX_ROUNDS)
    salt = rest.split("$", 1)[0][:_MAX_SALT_LENGTH]
    return rounds, salt.encode()


def _stretch(digest: bytes, length: int) -> bytes:
    """Steps 16 and 20: the digest repeated to `length` bytes, the last repeat cut short."""
    return (digest * (length // _DIGEST_SIZE + 1))[:length]


def _encode(digest: bytes) -> str:
    characters: list[str] = []
    for high, middle, low in _ENCODING_GROUPS:
        value = (digest[high] << 16) | (digest[middle] << 8) | digest[low]
        characters.extend(CRYPT_ALPHABET[(value >> shift) & 0x3F] for shift in (0, 6, 12, 18))
    last = digest[63]
    characters.extend(CRYPT_ALPHABET[(last >> shift) & 0x3F] for shift in (0, 6))
    return "".join(characters)


def sha512_crypt(password: str, setting: str) -> str:
    explicit_rounds, salt = _parse_setting(setting)
    secret = password.encode()

    # Steps 4-8: digest B.
    digest_b = hashlib.sha512(secret + salt + secret).digest()

    # Steps 1-3, 9-12: digest A.
    digest_a = hashlib.sha512(secret + salt)
    digest_a.update(digest_b * (len(secret) // _DIGEST_SIZE))
    digest_a.update(digest_b[: len(secret) % _DIGEST_SIZE])
    remaining = len(secret)
    while remaining:
        digest_a.update(digest_b if remaining & 1 else secret)
        remaining >>= 1
    digest_a_bytes = digest_a.digest()

    # Steps 13-16: the byte sequence P.
    sequence_p = _stretch(hashlib.sha512(secret * len(secret)).digest(), len(secret))

    # Steps 17-20: the byte sequence S.
    sequence_s = _stretch(
        hashlib.sha512(salt * (16 + digest_a_bytes[0])).digest(),
        len(salt),
    )

    # Step 21: the rounds.
    digest_c = digest_a_bytes
    for round_number in range(_DEFAULT_ROUNDS if explicit_rounds is None else explicit_rounds):
        round_digest = hashlib.sha512()
        round_digest.update(sequence_p if round_number & 1 else digest_c)
        if round_number % 3:
            round_digest.update(sequence_s)
        if round_number % 7:
            round_digest.update(sequence_p)
        round_digest.update(digest_c if round_number & 1 else sequence_p)
        digest_c = round_digest.digest()

    # Step 22: the output string.
    rounds_field = "" if explicit_rounds is None else f"{_ROUNDS_PREFIX}{explicit_rounds}$"
    return f"{_PREFIX}{rounds_field}{salt.decode()}${_encode(digest_c)}"
