"""A key or a flag in the hands of a test.

A failed assertion prints what it compared, what the calls in it were given, and the arguments of
the function it failed in, and a run's output is read by more people than its games are. So keys
and flags go from hand to hand closed: what is compared and what is printed is a mark of them.
Whoever uses one opens it with `value`, where it goes to its destination, never in an assertion."""

import hashlib
import json


class Secret[T]:
    def __init__(self, value: T) -> None:
        self.value = value
        self._mark = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def part(self: "Secret[dict[str, str]]", name: str) -> "Secret[str]":
        """One member of it, as the private half of a pair, closed like the whole."""
        return Secret(self.value[name])

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and self._mark == other._mark

    def __hash__(self) -> int:
        return hash(self._mark)

    def __repr__(self) -> str:
        return f"<secret {self._mark[:8]}>"


def opened(part: object) -> object:
    """For `json.dumps`: in a request a secret is what it holds."""
    if isinstance(part, Secret):
        return part.value
    raise TypeError(f"{type(part).__name__} does not go into JSON")
