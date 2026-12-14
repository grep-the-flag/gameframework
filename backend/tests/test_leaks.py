"""`leaks.holds` finds a secret in a decoded JSON document wherever it stands. A key in PEM has
several lines, and JSON writes a line break as two other characters: looked for in the document's
text, such a key is never found, in a document that holds it either."""

import json

import pytest

from .leaks import holds, logged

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


# ---------------------------------------------------------------- in a log

LINE = "QyNTUxOQAAACBthisisoneofthelinesofakey"
LONG = f"-----BEGIN KEY-----\n{LINE}\nsecondlineofthesamekeyAAAA\nAw==\n-----END KEY-----\n"


@pytest.mark.parametrize(
    "line",
    [
        f"INFO provisioned with {json.dumps({'private_key': LONG})}",
        f"INFO provisioned with { ({'private_key': LONG}) }",
        f"INFO {LONG}",
        f"INFO wrote {LINE} to the file",
    ],
    ids=["in JSON", "as Python shows it", "as it is", "one line of it"],
)
def test_a_key_is_found_in_a_log_however_it_was_written_there(line: str) -> None:
    assert logged(f"INFO before\n{line}\nINFO after\n", LONG)


def test_a_log_without_the_key_is_not_taken_for_one_with_it() -> None:
    """A certificate's last line can be as short as `Aw==`, which says nothing on its own."""
    assert not logged("INFO nonce Aw== accepted\n", LONG)


def test_a_secret_of_one_line_is_found_in_a_log_whole_and_however_short() -> None:
    assert logged("INFO password hunter2 set", "hunter2")
    assert not logged("INFO password set", "hunter2")
