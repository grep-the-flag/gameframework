"""Whether a secret shows where it must not, whatever it looks like: in a decoded JSON document, or
in a log.

Looked for in a document's JSON text instead, a secret of several lines — a key in PEM — is never
found: JSON writes its line breaks as `\\n`. So every text of the document is looked at as it is."""

import hashlib
import logging
import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any, cast

# A name the framework or a manifest gives: no key and no flag looks like it.
_FIELD = re.compile(r"[a-z0-9_]{1,40}")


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


def closed(document: object) -> object:
    """The document with every text in it replaced by a mark of it, names of members kept where they
    are names of fields. Compared with another closed document it differs where the first did, and
    prints no text."""
    if isinstance(document, str):
        return f"<{hashlib.sha256(document.encode()).hexdigest()}>"
    if isinstance(document, dict):
        return {
            name if _FIELD.fullmatch(name) else str(closed(name)): closed(value)
            for name, value in cast(dict[str, Any], document).items()
        }
    if isinstance(document, list):
        return [closed(item) for item in cast(list[Any], document)]
    return document


class _Keep(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@contextmanager
def kept_log() -> Generator[list[str]]:
    """Every line logged inside, for a test to search. pytest prints what reached its own handlers
    under a failed test, so for that time nothing reaches them."""
    root, keep = logging.getLogger(), _Keep()
    keep.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    handlers, level = root.handlers, root.level
    root.handlers = [keep]
    root.setLevel(logging.DEBUG)
    try:
        yield keep.lines
    finally:
        root.handlers = handlers
        root.setLevel(level)
