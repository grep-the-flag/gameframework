"""Whether a secret shows where it must not, whatever it looks like: in a decoded JSON document, or
in a log.

Looked for in a document's JSON text instead, a secret of several lines — a key in PEM — is never
found: JSON writes its line breaks as `\\n`. So every text of the document is looked at as it is."""

from collections.abc import Iterator
from typing import Any, cast


def holds(document: object, secret: str) -> bool:
    return any(secret in text for text in _texts(document))


def _texts(document: object) -> Iterator[str]:
    """Every text in the document, the names of its members included."""
    if isinstance(document, str):
        yield document
    elif isinstance(document, dict):
        for name, value in cast(dict[str, Any], document).items():
            yield name
            yield from _texts(value)
    elif isinstance(document, list):
        for item in cast(list[Any], document):
            yield from _texts(item)


def logged(log: str, secret: str) -> bool:
    """One line of it is enough: whoever logs a key may log it in JSON, where its line breaks are
    two other characters, or a piece of it. Lines too short to say anything do not count."""
    lines = [line for line in secret.splitlines() if len(line) >= 16]
    return any(line in log for line in lines or [secret])
