"""`$6$` sha512-crypt, implemented from its specification (SDK contract section 6: the
`password` reward's consumer receives it as `sha512-crypt`, computed once at generation).

Python's `crypt` module is removed in 3.13 and never produced `$6$` on macOS, and no dependency is
added, so `services.sha512_crypt` follows the algorithm text.
"""

import re

import pytest

from gameframework.services.sha512_crypt import sha512_crypt

# Ulrich Drepper, "Unix crypt using SHA-256 and SHA-512", version 0.6 (2016-08-31),
# https://www.akkadia.org/drepper/SHA-crypt.txt - the `tests2` table of the SHA-512 reference
# implementation (`sha512crypt.c`) in the appendix, transcribed by script from the specification
# text, not typed. Columns: the crypt setting, the password, the expected output. One vector has no
# `rounds=` field (the form generation writes), five carry one, and the last carries a count below
# the minimum, which the output states as the 1000 actually used.
_SPECIFICATION_VECTORS = [
    (
        "$6$saltstring",
        "Hello world!",
        "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1",
    ),
    (
        "$6$rounds=10000$saltstringsaltstring",
        "Hello world!",
        "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vOuZeHBy/YTBmSK6H9qs/y3RnOaw5v.",
    ),
    (
        "$6$rounds=5000$toolongsaltstring",
        "This is just a test",
        "$6$rounds=5000$toolongsaltstrin$lQ8jolhgVRVhY4b5pZKaysCLi0QBxGoNeKQzQ3glMhwllF7oGDZxUhx1yxdYcz/e1JSbq3y6JMxxl8audkUEm0",
    ),
    (
        "$6$rounds=1400$anotherlongsaltstring",
        "a very much longer text to encrypt.  This one even stretches over morethan one line.",
        "$6$rounds=1400$anotherlongsalts$POfYwTEok97VWcjxIiSOjiykti.o/pQs.wPvMxQ6Fm7I6IoYN3CmLs66x9t0oSwbtEW7o7UmJEiDwGqd8p4ur1",
    ),
    (
        "$6$rounds=77777$short",
        "we have a short salt string but not a short password",
        "$6$rounds=77777$short$WuQyW2YR.hBNpjjRhpYD/ifIw05xdfeEyQoMxIXbkvr0gge1a1x3yRULJ5CCaUeOxFmtlcGZelFl5CxtgfiAc0",
    ),
    (
        "$6$rounds=123456$asaltof16chars..",
        "a short string",
        "$6$rounds=123456$asaltof16chars..$BtCwjqMJGx5hrJhZywWvt0RLE8uZ4oPwcelCjmw2kSYu.Ec6ycULevoBK25fs2xXgMNrCzIMVcgEJAstJeonj1",
    ),
    (
        "$6$rounds=10$roundstoolow",
        "the minimum number is still observed",
        "$6$rounds=1000$roundstoolow$kUMsbe306n21p9R.FRkW3IGn.S9NPN0x50YhH1xhLsPuWGsUSklZt58jaTfF4ZEQpyUNGc0dqbpBYYBaHHrsX.",
    ),
]


@pytest.mark.parametrize(
    ("setting", "password", "expected"),
    _SPECIFICATION_VECTORS,
    ids=[
        "no-rounds-field",
        "rounds-10000-salt-truncated-to-16",
        "rounds-5000-explicit-default",
        "rounds-1400-long-password",
        "rounds-77777-short-salt",
        "rounds-123456-salt-of-16",
        "rounds-below-minimum-observed-as-1000",
    ],
)
def test_the_specifications_own_vectors(setting: str, password: str, expected: str) -> None:
    assert sha512_crypt(password, setting) == expected


def test_the_vector_table_covers_the_form_without_a_rounds_field() -> None:
    """The form generation writes is the one the table's first row carries; a table that lost it
    would leave the production form unbound."""
    assert [vector for vector in _SPECIFICATION_VECTORS if "rounds=" not in vector[0]]


def test_a_full_hash_as_the_setting_reproduces_itself() -> None:
    """crypt(3) reads the salt up to its closing `$` and ignores the rest, so verification is the
    stored hash given back as the setting."""
    _setting, password, expected = _SPECIFICATION_VECTORS[0]
    assert sha512_crypt(password, expected) == expected
    assert sha512_crypt("another password", expected) != expected


@pytest.mark.parametrize(
    "setting",
    ["$5$saltstring", "saltstring", "$6$rounds=$salt", "$6$rounds=abc$salt", "$6$rounds=12345"],
    ids=["other-scheme", "no-prefix", "empty-rounds", "non-numeric-rounds", "rounds-without-salt"],
)
def test_a_setting_that_is_not_a_sha512_crypt_setting_is_refused(setting: str) -> None:
    with pytest.raises(ValueError, match=re.escape("sha512-crypt")):
        sha512_crypt("password", setting)
