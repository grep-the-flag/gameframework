"""`leaks.holds` finds a secret in a decoded JSON document wherever it stands. A key in PEM has
several lines, and JSON writes a line break as two other characters: looked for in the document's
text, such a key is never found, in a document that holds it either."""

import pytest

from .leaks import holds

KEY = "-----BEGIN KEY-----\nc2VjcmV0\nbGluZXM=\n-----END KEY-----\n"


@pytest.mark.parametrize(
    "document",
    [
        KEY,
        {"rewards": {"key": {"value": {"private_key": KEY}}}},
        {"extra": [{"note": KEY}]},
        {"extra": f"before {KEY} after"},
        {KEY: "as a name"},
    ],
    ids=["itself", "where it belongs", "in a list", "inside a longer text", "as a name"],
)
def test_a_secret_of_several_lines_is_found_wherever_it_stands(document: object) -> None:
    assert holds(document, KEY)


def test_a_secret_of_one_line_is_found_as_before() -> None:
    assert holds({"rewards": ["a", {"password": "correct horse"}]}, "correct horse")


def test_what_a_document_does_not_hold_is_not_found() -> None:
    document = {"rewards": {"key": {"public_key": "ssh-ed25519 AAAA"}}, "other": [1, True, None]}
    assert not holds(document, KEY)
