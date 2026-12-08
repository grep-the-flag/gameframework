"""The proxy-hygiene suite, first half (M3-Task-Plan.md Task 8 Step 3; api-surface.md §2.3;
ADR-0008 rules 1, 2, 4, 5, 6 and 8; ADR-0007).

Every request goes through the real edge: the H4 stack's own Traefik, its routes polled from the
real backend, forward-auth answered by the real backend, the owned plugin in its real chain. The
client sits on a network whose subnet is GF_PLAYER_NETWORK_CIDR (harness.player_network), so every
route's allowlist accepts it, and it names each host exactly as a test spells it.

The event state is seeded (harness.seed_event, standing in for Tasks 10 and 12): one running run,
game `ahab` routed and deployed through the agent — the streaming-web fixture, whose /headers path
answers every request header that reached it — and game `gone`, whose pinned artifact is not in the
local store, so the renderer skips its router and its host falls to the catch-all. Team A has ahab
active, team B has gone active, team C has nothing active.

"Byte-identical" is rule 8's (Daniel's ruling, Task 8 Step 2): for the same X-Request-ID, the same
status, the same body and every header but `Date`.
"""

import base64
import json
import re
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from gameframework.api.middleware import REQUEST_ID_HEADER
from gameframework.services.proxy_config import PROXY_SECRET_HEADER
from gameframework.services.sessions import PRESESSION_COOKIE_NAME, SESSION_COOKIE_NAME

from ..stack.compose_cli import REQUIRED
from .harness import (
    DECODE_ERROR,
    STREAMING_WEB,
    Player,
    Stack,
    await_poll,
    player_network,
    polls,
    proxy_log,
    seed_event,
    set_run_status,
    streaming_web_body,
)

pytestmark = pytest.mark.integration

DOMAIN = REQUIRED["GF_EVENT_DOMAIN"]
UNKNOWN_HOST = f"nosuch.{DOMAIN}"
FRAMEWORK_HOST = REQUIRED["GF_FRONTEND_ORIGIN"].removeprefix("https://")
FORGED = "00000000-0000-4000-8000-000000000000"
Response = dict[str, Any]


def request(
    host: str,
    path: str = "/",
    *,
    token: str | None = None,
    cookie: str | None = None,
    headers: list[tuple[str, str]] | None = None,
    request_id: str = "hygiene",
) -> dict[str, Any]:
    sent = [(REQUEST_ID_HEADER, request_id), *(headers or [])]
    if token is not None:
        cookie = f"{SESSION_COOKIE_NAME}={token}" + (f"; {cookie}" if cookie else "")
    if cookie is not None:
        sent.append(("Cookie", cookie))
    return {"method": "GET", "host": host, "path": path, "headers": [list(h) for h in sent]}


def body(response: Response) -> bytes:
    return base64.b64decode(response["body"])


def values(headers: list[list[str]], name: str) -> list[str]:
    return [value for key, value in headers if key.lower() == name.lower()]


def without_date(response: Response) -> tuple[int, bytes, list[tuple[str, str]]]:
    kept = [(key, value) for key, value in response["headers"] if key.lower() != "date"]
    return response["status"], body(response), kept


def game_saw(response: Response) -> list[list[str]]:
    """The request headers the streaming-web fixture received, from its /headers answer."""
    assert response["status"] == 200, response
    return json.loads(body(response))["headers"]


def cgi(name: str) -> str:
    """The variable a CGI-style backend reads a header as: uppercased, every character but a letter
    or a digit an underscore — where X_Team_Id and X.Team.Id are X-Team-Id."""
    return "HTTP_" + re.sub(r"[^A-Z0-9]", "_", name.upper())


def token(seeded: dict[str, Any], label: str | None) -> str | None:
    return seeded["players"][label]["token"] if label else None


# --- the world --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def edge(stack: Stack) -> Iterator[Player]:
    with player_network(stack) as client:
        yield client


def catch_all_answers(stack: Stack, edge: Player) -> tuple[Response, str]:
    """After two more polls, what an unknown host answers and Traefik's log: the configuration
    the backend renders now was fetched, and either accepted or refused in the log."""
    await_poll(stack, polls(stack))
    return edge.send([request(UNKNOWN_HOST)])[0], proxy_log(stack)


@pytest.fixture(scope="module")
def without_a_run(stack: Stack, edge: Player) -> tuple[Response, str]:
    """The edge before anything is seeded: the installation with no run at all."""
    deadline = time.monotonic() + 120
    while edge.send([request(UNKNOWN_HOST)])[0]["status"] != 403:
        assert time.monotonic() < deadline, proxy_log(stack)[-4000:]
        time.sleep(2)
    return catch_all_answers(stack, edge)


@pytest.fixture(scope="module")
def seeded(stack: Stack, without_a_run: tuple[Response, str]) -> dict[str, Any]:
    # After `without_a_run`, which must see the database empty.
    return seed_event(stack)


@pytest.fixture(scope="module")
def player(stack: Stack, edge: Player, seeded: dict[str, Any]) -> Iterator[Player]:
    instance_id = seeded["instances"]["ahab"]
    status, preloaded = stack.command("preload_image", {"image_ref": stack.images[STREAMING_WEB]})
    assert status == 200, preloaded
    status, deployed = stack.command(
        "deploy_instance", streaming_web_body(stack.images, instance_id, seeded["run_id"])
    )
    assert status == 200, deployed
    try:
        # Traefik polls the backend for its routes: wait until ahab's is served and its container
        # answers through it.
        ready = request(seeded["hosts"]["ahab"], "/headers", token=token(seeded, "a"))
        deadline = time.monotonic() + 120
        while (answer := edge.send([ready])[0])["status"] != 200:
            assert time.monotonic() < deadline, (answer, proxy_log(stack)[-4000:])
            time.sleep(2)
        yield edge
    finally:
        stack.command("remove_instance", {"instance_id": instance_id})


# --- 0. Traefik accepts the configuration in every state B1 reaches ---------------------------
# Daniel's ruling (Task 8 Step 3): Traefik v3.8.0 refused the whole document over an empty TCP map
# and then served no route at all. Here: no decoder error in its log, and the catch-all answers.
# A running run with TCP rows is Task 10's, which creates the entrypoints.


def test_traefik_accepts_the_configuration_with_no_run_at_all(
    without_a_run: tuple[Response, str],
) -> None:
    answer, log = without_a_run
    assert DECODE_ERROR not in log
    assert answer["status"] == 403


def test_traefik_accepts_the_configuration_of_a_running_run_without_tcp_rows(
    stack: Stack, player: Player
) -> None:
    answer, log = catch_all_answers(stack, player)
    assert DECODE_ERROR not in log
    assert answer["status"] == 403


def test_traefik_accepts_the_configuration_of_a_paused_run(
    stack: Stack, player: Player, seeded: dict[str, Any]
) -> None:
    set_run_status(stack, seeded["run_id"], "paused")
    try:
        answer, log = catch_all_answers(stack, player)
    finally:
        set_run_status(stack, seeded["run_id"], "running")
    assert DECODE_ERROR not in log
    assert answer["status"] == 403


# --- 1. identity headers: forward-auth's, and only forward-auth's ----------------------------

SPOOFED = [
    ("X-Team-Id", FORGED),
    ("X-User-Id", FORGED),
    ("X_Team_Id", FORGED),
    ("X.Team.Id", FORGED),
    ("X_User_Id", FORGED),
    ("X.User.Id", FORGED),
]


def test_the_entitled_team_reaches_its_game_with_forward_auths_identity_alone(
    player: Player, seeded: dict[str, Any]
) -> None:
    # ADR-0008 rule 1: inbound identity headers are stripped and only forward-auth's are set — in
    # every spelling a CGI-style game would read as the same variable (aliasHeadersStrategy).
    answer = player.send(
        [request(seeded["hosts"]["ahab"], "/headers", token=token(seeded, "a"), headers=SPOOFED)]
    )[0]

    seen = game_saw(answer)
    identity = sorted(
        (key, value) for key, value in seen if cgi(key) in ("HTTP_X_TEAM_ID", "HTTP_X_USER_ID")
    )
    assert identity == [
        ("X-Team-Id", seeded["players"]["a"]["team"]),
        ("X-User-Id", seeded["players"]["a"]["user"]),
    ]
    assert FORGED not in json.dumps(seen)


# --- 2. cookies, both ways -------------------------------------------------------------------


def test_the_framework_cookies_are_stripped_and_a_game_cookie_passes(
    player: Player, seeded: dict[str, Any]
) -> None:
    # ADR-0008 rule 2: the session cookie (which forward-auth has read) and the pre-session cookie
    # never reach the game; the game's own cookie does.
    answer = player.send(
        [
            request(
                seeded["hosts"]["ahab"],
                "/headers",
                token=token(seeded, "a"),
                cookie=f"{PRESESSION_COOKIE_NAME}=planted; game=abc",
            )
        ]
    )[0]

    assert values(game_saw(answer), "Cookie") == ["game=abc"]


def test_only_a_host_only_game_cookie_reaches_the_client(
    player: Player, seeded: dict[str, Any]
) -> None:
    # ADR-0008 rule 5: the game sets a parent-domain cookie, a forged session cookie, a forged
    # pre-session cookie and its own host-only one (fixtures/minigames/streaming-web/, /headers).
    answer = player.send([request(seeded["hosts"]["ahab"], "/headers", token=token(seeded, "a"))])[
        0
    ]

    assert answer["status"] == 200
    assert values(answer["headers"], "Set-Cookie") == ["game=1; Path=/"]


# --- 3. the proxy secret never reaches a game ------------------------------------------------


def test_the_proxy_secret_never_reaches_the_game(player: Player, seeded: dict[str, Any]) -> None:
    # Task 8 Step 2's sandwich: set before forwardAuth, removed after it. A client sending the
    # header itself, in either spelling, gets it removed too.
    secret = REQUIRED["GF_PROXY_SECRET"]
    sent = [(PROXY_SECRET_HEADER, secret), (PROXY_SECRET_HEADER.replace("-", "_"), secret)]
    answer = player.send(
        [request(seeded["hosts"]["ahab"], "/headers", token=token(seeded, "a"), headers=sent)]
    )[0]

    seen = game_saw(answer)
    assert [key for key, _ in seen if cgi(key) == cgi(PROXY_SECRET_HEADER)] == []
    assert secret not in json.dumps(seen)
    assert secret not in json.dumps(answer["headers"])


# --- 4. rule 8: an unknown host answers exactly like an unauthorized one ---------------------

SPELLINGS: dict[str, Callable[[str], str]] = {
    "plain": lambda host: host,
    "uppercase": str.upper,
    "port": lambda host: f"{host}:443",
    "trailing-dot": lambda host: f"{host}.",
}
# Callers for whom ahab is a real but unauthorized host.
CALLERS = {"no-session": None, "no-active-challenge": "c", "active-on-another-game": "b"}


@pytest.mark.parametrize("caller", list(CALLERS))
@pytest.mark.parametrize("spelling", list(SPELLINGS))
def test_an_unknown_host_and_an_unauthorized_one_answer_byte_identically(
    player: Player, seeded: dict[str, Any], spelling: str, caller: str
) -> None:
    spell, cookie = SPELLINGS[spelling], token(seeded, CALLERS[caller])

    unknown, unauthorized = player.send(
        [
            request(spell(UNKNOWN_HOST), token=cookie, request_id="rule-8"),
            request(spell(seeded["hosts"]["ahab"]), token=cookie, request_id="rule-8"),
        ]
    )

    assert unknown["status"] == 403
    assert without_date(unauthorized) == without_date(unknown)


# --- 5. /internal/ is refused everywhere; the API's /internal/ routes are reached by no router --

INTERNAL_PATHS = [
    "/internal/",
    "/internal/forward-auth",
    "/internal/traefik-config",
    "/%69nternal/traefik-config",
    "/internal%2Ftraefik-config",
    "//internal/traefik-config",
    "/./internal/traefik-config",
    "/api/v1/../../internal/traefik-config",
    "/api/v1/%2e%2e/%2e%2e/internal/traefik-config",
]
# (game, the player whose session rides along): the entitled team on its game's router; the
# entitled team of the skipped game on the catch-all — the one caller forward-auth lets through
# there, so the plugin is what answers; a player on the framework's own host, whose two routers
# (/api/v1 and everything else) both sit behind the plugin's framework mode.
ROUTES = {"game-router": ("ahab", "a"), "catch-all": ("gone", "b"), "framework": (None, "a")}


@pytest.mark.parametrize("route", list(ROUTES))
def test_internal_is_refused_with_404_and_the_apis_internal_routes_are_reached_by_no_router(
    player: Player, seeded: dict[str, Any], route: str
) -> None:
    # ADR-0008 rule 6. The client carries a live session and the proxy secret, so a request that
    # reached the API's /internal/traefik-config would answer 200 with the configuration, and one
    # that reached a game would answer the game's 200: a 404 is neither.
    game, label = ROUTES[route]
    host = seeded["hosts"][game] if game else FRAMEWORK_HOST
    secret = [(PROXY_SECRET_HEADER, REQUIRED["GF_PROXY_SECRET"])]

    answers = player.send(
        [request(host, path, token=token(seeded, label), headers=secret) for path in INTERNAL_PATHS]
    )

    paired = list(zip(INTERNAL_PATHS, answers, strict=True))
    observed = {path: answer["status"] for path, answer in paired}
    assert observed == dict.fromkeys(INTERNAL_PATHS, 404), {
        path: body(answer)[:200] for path, answer in paired
    }


# --- 6. pause --------------------------------------------------------------------------------


def test_a_paused_run_denies_the_entitled_team_and_a_resumed_one_admits_it(
    stack: Stack, player: Player, seeded: dict[str, Any]
) -> None:
    # api-surface.md §2.6: a pause denies every team — with the one denial (rule 8) — and resuming
    # restores access. The routers stay: a paused run keeps its HTTP routers (Task 6).
    host, cookie = seeded["hosts"]["ahab"], token(seeded, "a")
    set_run_status(stack, seeded["run_id"], "paused")
    try:
        paused, reference = player.send(
            [
                request(host, "/headers", token=cookie, request_id="pause"),
                request(UNKNOWN_HOST, "/headers", token=cookie, request_id="pause"),
            ]
        )
    finally:
        set_run_status(stack, seeded["run_id"], "running")
    resumed = player.send([request(host, "/headers", token=cookie)])[0]

    assert reference["status"] == 403
    assert without_date(paused) == without_date(reference)
    assert resumed["status"] == 200


# --- 7. a game whose router is skipped -------------------------------------------------------


def test_the_skipped_games_host_answers_noop_to_its_team_and_the_denial_to_every_other(
    player: Player, seeded: dict[str, Any]
) -> None:
    # Its host falls to the catch-all: forward-auth authorizes the team whose game it is, and then
    # noop@internal answers. What that answer is, is recorded here, not judged (Daniel, Task 8).
    gone = seeded["hosts"]["gone"]
    callers = {"b-entitled": "b", "a": "a", "c": "c", "no-session": None}
    answers = player.send(
        [
            request(host, token=token(seeded, label), request_id="skipped")
            for label in callers.values()
            for host in (gone, UNKNOWN_HOST)
        ]
    )
    pairs = dict(zip(callers, zip(answers[::2], answers[1::2], strict=True), strict=True))

    entitled, denial = pairs["b-entitled"]
    print(  # the record this test exists for (run with -rP)
        "noop@internal answered the entitled team:",
        entitled["status"],
        [(key, value) for key, value in entitled["headers"] if key.lower() != "date"],
        body(entitled)[:200],
    )
    assert without_date(entitled) != without_date(denial)
    for name in ("a", "c", "no-session"):
        skipped, reference = pairs[name]
        assert reference["status"] == 403, name
        assert without_date(skipped) == without_date(reference), name
