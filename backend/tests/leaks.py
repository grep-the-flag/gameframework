"""Whether a decoded JSON document holds a secret, whatever the secret looks like.

Looked for in the document's JSON text instead, a secret of several lines — a key in PEM — is never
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
