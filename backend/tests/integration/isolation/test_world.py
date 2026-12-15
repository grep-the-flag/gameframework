"""What the run's helpers make of an answer: a stream that ends with what is done to it and not
before, and a proxy that is put back."""

import threading
import time
from typing import Any

import pytest

from ..harness import Stack
from . import world

STACK = Stack("p", {}, None, "10.0.0.10", "c", {})  # pyright: ignore[reportArgumentType]


class Stream:
    """A stream as `compose.Staying` keeps it: what it said, and when."""

    def __init__(self, going: bool) -> None:
        self.said: list[Any] = [200, 1, 2]
        self.times = [time.monotonic()] * 3
        self.over = threading.Event()
        if not going:
            self.end()
        else:
            threading.Thread(target=self._say, daemon=True).start()

    def _say(self) -> None:
        number = 2
        while not self.over.wait(0.01):
            number += 1
            self.times.append(time.monotonic())
            self.said.append(number)

    def end(self) -> None:
        self.over.set()
        self.times.append(time.monotonic())
        self.said.append("ended")


def test_a_stream_that_ends_with_what_is_done_is_taken_as_such() -> None:
    stream = Stream(going=True)
    world.ends_with(stream, stream.end, seconds=2)
    assert stream.said[-1] == "ended"


def nothing(stream: Stream) -> None:
    """Something is done that the stream does not notice."""


@pytest.mark.parametrize(
    ("going", "reason"),
    [(False, "the stream to be going on before"), (True, "the stream to end")],
    ids=["ended before", "does not end"],
)
def test_a_stream_that_ends_for_another_reason_is_not(going: bool, reason: str) -> None:
    stream = Stream(going)
    with pytest.raises(AssertionError, match=reason):
        world.ends_with(stream, lambda: nothing(stream), seconds=0.5)
    stream.over.set()


def proxy_answers(monkeypatch: pytest.MonkeyPatch, status: int, report: dict[str, Any]) -> None:
    """The stack as `no_entrypoints` sees it, the proxy healthy whatever it carries."""

    def command(self: Stack, name: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return status, report

    def container(self: Stack, service: str) -> str:
        return "traefik"

    def inspect(self: Stack, container: str) -> dict[str, Any]:
        return {"State": {"Health": {"Status": "healthy"}}}

    for stands_in in (command, container, inspect):
        monkeypatch.setattr(Stack, stands_in.__name__, stands_in)


GONE = {"configured": [], "bound": [], "missing": []}


def test_a_proxy_put_back_without_entrypoints_is_what_the_next_suite_gets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_answers(monkeypatch, 200, GONE)
    world.no_entrypoints(STACK)


@pytest.mark.parametrize(
    ("status", "report"),
    [(503, {"code": "runtime_unavailable"}), (200, {**GONE, "configured": [20000]})],
    ids=["the command failed", "it still carries the run's"],
)
def test_a_proxy_that_was_not_put_back_is_named(
    monkeypatch: pytest.MonkeyPatch, status: int, report: dict[str, Any]
) -> None:
    proxy_answers(monkeypatch, status, report)
    with pytest.raises(AssertionError, match="the proxy was not put back"):
        world.no_entrypoints(STACK)
