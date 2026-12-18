"""M3 Task 20, check O-a (1.5), kept as a test of the suite: every route the application mounts is a
row of the authorization matrix (api-surface.md §2.17, `matrix.py`) or one of its named exclusions,
each naming the suite that covers it. The generated suite is complete against §2.17; this is what
makes it complete against the routes that exist, so a route added without a row, or without a named
reason for having none, fails here."""

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from starlette.routing import compile_path

from gameframework.main import app

from .matrix import MATRIX, NAMED_EXCLUSIONS, RouteContext

REPOSITORY = Path(__file__).resolve().parents[3]
CONTEXT = RouteContext(
    team_id=uuid.UUID(int=1),
    run_id=uuid.UUID(int=2),
    challenge_id=uuid.UUID(int=3),
    user_id=uuid.UUID(int=4),
    blocked_id=uuid.UUID(int=5),
    job_id=uuid.UUID(int=6),
    definition_id=uuid.UUID(int=7),
    revision=1,
)


def _mounted(routes: list[Any], prefix: str = "") -> Iterator[tuple[str, str]]:
    """(method, full path) of every route, through the routers this FastAPI keeps nested."""
    for route in routes:
        if type(route).__name__ == "_IncludedRouter":
            inner = getattr(route.include_context, "prefix", "") or ""
            yield from _mounted(route.original_router.routes, prefix + inner)
            continue
        if type(route).__name__ in ("WebSocketRoute", "APIWebSocketRoute"):
            yield "WEBSOCKET", prefix + route.path
            continue
        # A Starlette `Route` without a method list (api/proxy.py `Unserved`) matches every method.
        methods = getattr(route, "methods", None) or {"ANY"}
        for method in sorted(set(methods) - {"HEAD", "OPTIONS"}):
            yield method, prefix + route.path


def test_every_mounted_route_is_a_row_of_2_17_or_a_named_exclusion() -> None:
    rows = [(row.route.method, "/api/v1" + row.route.build(CONTEXT)[0]) for row in MATRIX]
    assert len(rows) == len(MATRIX) > 0
    mounted = sorted(set(_mounted(app.routes)))
    # The control: the walk reaches the routers the application includes.
    assert set(NAMED_EXCLUSIONS) <= set(mounted)

    outside = []
    for method, path in mounted:
        if (method, path) in NAMED_EXCLUSIONS:
            continue
        regex = compile_path(path)[0]
        if any(m == method and regex.match(built) for m, built in rows):
            continue
        outside.append(f"{method} {path}")

    assert outside == [], "\n".join(["outside §2.17 and its exclusions:", *outside])


def test_every_named_exclusion_names_a_suite_that_exists() -> None:
    missing = {
        f"{method} {path}": suite
        for (method, path), suite in NAMED_EXCLUSIONS.items()
        if not (REPOSITORY / suite).is_file()
    }
    assert missing == {}
