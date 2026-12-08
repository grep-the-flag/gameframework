"""The H4 stack, once per test session: compose.yaml pins its container names and control-plane
subnet, so one stack runs per daemon, and every integration module reads the same one."""

from collections.abc import Iterator

import pytest

from .harness import Stack, production_stack


@pytest.fixture(scope="session")
def stack() -> Iterator[Stack]:
    with production_stack() as running:
        yield running
