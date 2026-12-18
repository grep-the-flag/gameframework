"""M3 Task 20, check O-a (1.5), kept as a test of the suite: every route the application mounts is a
row of the authorization matrix (api-surface.md §2.17, `matrix.py`) or one of its named exclusions,
each naming the suite that covers it. The generated suite is complete against §2.17; this is what
makes it complete against the routes that exist, so a route added without a row, or without a named
reason for having none, fails here."""

import uuid
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI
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
        methods = set(getattr(route, "methods", None) or {"ANY"})
        # The one `HEAD` that is no route of its own: the one a plain Starlette `Route` derives
        # from its `GET`. A `HEAD` or an `OPTIONS` that anything else declares is one (CODE-014).
        if type(route).__name__ == "Route" and "GET" in methods:
            methods.discard("HEAD")
        for method in sorted(methods):
            yield method, prefix + route.path


def _collected(routes: list[Any]) -> list[tuple[str, str]]:
    """What the permanent test compares: every registration, one entry each, so that a pair
    registered twice is twice in it."""
    return sorted(_mounted(routes))


def _outside(
    mounted: list[tuple[str, str]],
    rows: list[tuple[str, str]],
    exclusions: Iterable[tuple[str, str]],
) -> list[str]:
    """What the application mounts that is neither a row nor a named exclusion."""
    outside = []
    for pair, count in Counter(mounted).items():
        if count > 1:
            outside.append(f"{pair[0]} {pair[1]} is registered {count} times")
    served = sorted({pair for pair in mounted if pair not in exclusions})
    for method, path in served:
        regex = compile_path(path)[0]
        if not any(m == method and regex.match(built) for m, built in rows):
            outside.append(f"{method} {path}")
    # A row covers the route its example matches. An example that two routes match covers neither
    # for certain: one of them is covered by a row that is not its own (CODE-014).
    for method, built in rows:
        matching = [p for m, p in served if m == method and compile_path(p)[0].match(built)]
        if len(matching) > 1:
            outside.append(
                f"{method} {built} is matched by {len(matching)} routes: {', '.join(matching)}"
            )
    return outside


def test_every_mounted_route_is_a_row_of_2_17_or_a_named_exclusion() -> None:
    rows = [(row.route.method, "/api/v1" + row.route.build(CONTEXT)[0]) for row in MATRIX]
    assert len(rows) == len(MATRIX) > 0
    mounted = _collected(app.routes)
    # The control: the walk reaches the routers the application includes.
    assert set(NAMED_EXCLUSIONS) <= set(mounted)

    outside = _outside(mounted, rows, NAMED_EXCLUSIONS)

    assert outside == [], "\n".join(["outside §2.17 and its exclusions:", *outside])


def _plain(request: object) -> None: ...


def test_an_explicit_head_or_options_route_is_walked_and_a_derived_head_is_not() -> None:
    """CODE-014: the walk once dropped every `HEAD` and `OPTIONS`, so a route declared for either,
    which answers on its own and which no row names, passed. What a plain Starlette route derives
    from its `GET` is not a route of its own, and is not walked: it is the control."""
    application = FastAPI()
    application.add_api_route("/read", _plain, methods=["GET"])
    application.add_api_route("/probe", _plain, methods=["HEAD"])
    application.add_api_route("/ask", _plain, methods=["OPTIONS"])
    application.add_route("/plain", _plain, methods=["GET"])  # type: ignore[arg-type]

    walked = set(_mounted(application.routes))

    assert {("GET", "/read"), ("HEAD", "/probe"), ("OPTIONS", "/ask"), ("GET", "/plain")} <= walked
    assert ("HEAD", "/plain") not in walked


EXAMPLE = f"/api/v1/users/{uuid.UUID(int=4)}"


def test_two_templates_that_one_example_matches_are_reported_as_overlapping() -> None:
    """CODE-014: a row covers a route when its example path matches the route's template, so a
    second template that the same example matches was covered by a row that is not its own, and
    the shadowed route went unseen."""
    rows = [("GET", EXAMPLE)]
    mounted = [("GET", "/api/v1/users/{name}"), ("GET", "/api/v1/users/{user_id}")]

    outside = _outside(mounted, rows, {})

    assert len(outside) == 1, outside
    assert "is matched by 2 routes" in outside[0], outside


def test_a_route_registered_twice_is_reported_whatever_it_is_registered_for() -> None:
    """CODE-025. The collection the permanent test compares counted each method and template once,
    so a second handler registered for the same pair, which the first shadows, went unseen; so did a
    second registration of a named exclusion."""
    application = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    for path in ("/api/v1/users/{user_id}", "/internal/forward-auth"):
        application.add_api_route(path, _plain, methods=["GET"])
        application.add_api_route(path, _plain, methods=["GET"])
    rows = [("GET", EXAMPLE)]

    outside = _outside(_collected(application.routes), rows, {("GET", "/internal/forward-auth")})

    assert len(outside) == 2, outside
    assert all("registered 2 times" in line for line in outside), outside
    assert {line.split(" is registered")[0] for line in outside} == {
        "GET /api/v1/users/{user_id}",
        "GET /internal/forward-auth",
    }


def test_one_template_per_example_and_an_excluded_catch_all_are_not_overlapping() -> None:
    """The controls of the report above: the row's own route is no overlap, and neither is a
    catch-all that is a named exclusion, which every example under it matches by design."""
    rows = [("GET", EXAMPLE)]
    catch_all = ("GET", "/api/v1/{rest:path}")

    assert _outside([("GET", "/api/v1/users/{user_id}")], rows, {}) == []
    assert _outside([("GET", "/api/v1/users/{user_id}"), catch_all], rows, {catch_all}) == []


def test_every_named_exclusion_names_a_suite_that_exists() -> None:
    missing = {
        f"{method} {path}": suite
        for (method, path), suite in NAMED_EXCLUSIONS.items()
        if not (REPOSITORY / suite).is_file()
    }
    assert missing == {}
