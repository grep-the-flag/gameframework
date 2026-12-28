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
import ipaddress
import json
import math
import re
import subprocess
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from gameframework.api.middleware import REQUEST_ID_HEADER
from gameframework.services.proxy_config import PROXY_SECRET_HEADER
from gameframework.services.sessions import (
    BINDING_COOKIE_NAME,
    PRESESSION_COOKIE_NAME,
    SESSION_COOKIE_NAME,
)

from ..stack.compose_cli import REQUIRED
from .harness import (
    CLEARED,
    DECODE_ERROR,
    FRAMED,
    LEFT_OPEN,
    PYTHON_IMAGE,
    STREAMING_WEB,
    Player,
    Stack,
    await_poll,
    browse,
    docker,
    player_network,
    polls,
    proxy_log,
    scan,
    seed_event,
    send_from,
    set_run_status,
    streaming_web_body,
    time_forward_auth,
)

pytestmark = pytest.mark.integration

DOMAIN = REQUIRED["GF_EVENT_DOMAIN"]
# The event domain's parent: the harness's domain has three labels, so a page may set a cookie
# for it.
PARENT_DOMAIN = DOMAIN.split(".", 1)[1]
UNKNOWN_HOST = f"nosuch.{DOMAIN}"
FRAMEWORK_HOST = REQUIRED["GF_FRONTEND_ORIGIN"].removeprefix("https://")
FORGED = "00000000-0000-4000-8000-000000000000"
Response = dict[str, Any]


def request(
    host: str,
    path: str = "/",
    *,
    token: str | None = None,
    binding: str | None = None,
    cookie: str | None = None,
    headers: list[tuple[str, str]] | None = None,
    request_id: str = "hygiene",
    method: str = "GET",
    data: str | None = None,
) -> dict[str, Any]:
    # `binding` is host-only at the framework's host: a browser sends it there and to no game.
    # `data` is the body, sent with its length.
    sent = [(REQUEST_ID_HEADER, request_id), *(headers or [])]
    pairs = [(SESSION_COOKIE_NAME, token), (BINDING_COOKIE_NAME, binding)]
    cookies = [f"{name}={value}" for name, value in pairs if value is not None]
    if cookie is not None:
        cookies.append(cookie)
    if cookies:
        sent.append(("Cookie", "; ".join(cookies)))
    built = {"method": method, "host": host, "path": path, "headers": [list(h) for h in sent]}
    if data is not None:
        built["body"] = data
    return built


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


def binding(seeded: dict[str, Any], label: str) -> str:
    return seeded["players"][label]["binding"]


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


# The routed games, deployed through the agent, and the player entitled to each.
DEPLOYED = {"ahab": "a", "moby": "d"}


@pytest.fixture(scope="module")
def deployed(stack: Stack, seeded: dict[str, Any]) -> Iterator[dict[str, dict[str, Any]]]:
    """The agent's answer to each routed game's deploy: its containers and networks."""
    status, preloaded = stack.command("preload_image", {"image_ref": stack.images[STREAMING_WEB]})
    assert status == 200, preloaded
    answers: dict[str, dict[str, Any]] = {}
    try:
        for game in DEPLOYED:
            body = streaming_web_body(
                stack.images, seeded["instances"][game], seeded["run_id"], game
            )
            status, answers[game] = stack.command("deploy_instance", body)
            assert status == 200, answers[game]
        yield answers
    finally:
        for game in DEPLOYED:
            stack.command("remove_instance", {"instance_id": seeded["instances"][game]})


@pytest.fixture(scope="module")
def player(
    stack: Stack, edge: Player, seeded: dict[str, Any], deployed: dict[str, dict[str, Any]]
) -> Player:
    # Traefik polls the backend for its routes: wait until each game's is served and its container
    # answers through it.
    deadline = time.monotonic() + 120
    for game, label in DEPLOYED.items():
        ready = request(seeded["hosts"][game], "/headers", token=token(seeded, label))
        while (answer := edge.send([ready])[0])["status"] != 200:
            assert time.monotonic() < deadline, (game, answer, proxy_log(stack)[-4000:])
            time.sleep(2)
    return edge


# --- 0. Traefik accepts the configuration in every state B1 reaches ---------------------------
# Daniel's ruling (Task 8 Step 3): Traefik refused the whole document over an empty TCP map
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
    # ADR-0008 rule 2: the session cookie (which forward-auth has read), the session binding and
    # the pre-session cookie never reach the game; the game's own cookie does.
    answer = player.send(
        [
            request(
                seeded["hosts"]["ahab"],
                "/headers",
                token=token(seeded, "a"),
                binding=binding(seeded, "a"),
                cookie=f"{PRESESSION_COOKIE_NAME}=planted; game=abc",
            )
        ]
    )[0]

    assert values(game_saw(answer), "Cookie") == ["game=abc"]


def test_only_a_host_only_game_cookie_reaches_the_client(
    player: Player, seeded: dict[str, Any]
) -> None:
    # ADR-0008 rule 5: the game sets a parent-domain cookie, a forged session cookie, a forged
    # pre-session cookie, a forged binding and its own host-only one
    # (fixtures/minigames/streaming-web/, /headers).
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
    bound = None if game else binding(seeded, label)

    answers = player.send(
        [
            request(host, path, token=token(seeded, label), binding=bound, headers=secret)
            for path in INTERNAL_PATHS
        ]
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


# --- 8. the planted cookie, from a real browser (ADR-0007; ADR-0008 rule 5's client-side twin) --

# How the game's page plants the other user's session: at which Path, for how many labels above its
# own host (one is the event domain, two its parent), and whether the player has logged out first.
# The session cookie's own Path is `/`; a longer one RFC 6265 §5.4 sends first on every request
# under it.
CASES: dict[str, dict[str, Any]] = {
    "same-path": {"path": "/"},
    "longer-path": {"path": "/api/v1"},
    "parent-domain": {"path": "/", "above": 2},
    "logged-out": {"path": "/api/v1", "logout": True},
}


@pytest.fixture(scope="module")
def planted(seeded: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The other user's session of each case: its own, so that a case which revokes it leaves the
    other cases' sessions live."""
    return dict(zip(CASES, seeded["plants"], strict=True))


@pytest.fixture(scope="module")
def browsed(
    player: Player, seeded: dict[str, Any], planted: dict[str, dict[str, str]]
) -> dict[str, dict[str, Any]]:
    records = browse(
        player.network,
        {
            "proxy": player.proxy_address,
            "framework": FRAMEWORK_HOST,
            "game": seeded["hosts"]["ahab"],
            "username": seeded["players"]["a"]["username"],
            "password": seeded["password"],
            "cases": {
                name: plan | {"planted": planted[name]["token"]} for name, plan in CASES.items()
            },
        },
    )
    print("browser cases:", json.dumps(records))  # the record (run with -rP)
    return {record["case"]: record for record in records}


def problem_code(answer: dict[str, Any]) -> str | None:
    try:
        return json.loads(answer["body"]).get("code")
    except ValueError:
        return None


@pytest.mark.parametrize("case", list(CASES))
def test_before_the_planting_the_logged_in_player_reaches_the_api_and_the_game(
    browsed: dict[str, dict[str, Any]], seeded: dict[str, Any], case: str
) -> None:
    # Daniel's ruling: the positive control, so the test cannot pass on a driver with no session.
    record = browsed[case]
    assert record["login"]["status"] == 200, record["login"]
    assert record["control_api"]["status"] == 200, record["control_api"]
    assert json.loads(record["control_api"]["body"])["user_id"] == seeded["players"]["a"]["user"]
    assert record["control_game"]["status"] == 200, record["control_game"]


def sessions(jar: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The session cookies of a jar, without their bindings."""
    return [c for c in jar if c["name"] == SESSION_COOKIE_NAME]


def used_alone(player: Player, token: str, binding: str) -> tuple[int, str | None]:
    """What the API answers one session presented on its own, with its own binding: a refusal is
    then the revocation's and not the missing binding's."""
    [answer] = player.send(
        [request(FRAMEWORK_HOST, "/api/v1/auth/session", token=token, binding=binding)]
    )
    return answer["status"], problem_code({"body": body(answer).decode()})


def test_a_plant_at_the_session_cookies_own_path_is_refused_by_the_browser(
    browsed: dict[str, dict[str, Any]],
    seeded: dict[str, Any],
    planted: dict[str, dict[str, str]],
) -> None:
    # Chrome's behaviour, measured on the pinned image (HeadlessChrome 159.0.8154.6): a script
    # cannot overwrite an HttpOnly cookie of the same name, Domain and Path, so the page's
    # document.cookie leaves the jar as it was — one cookie, the player's own, and the player is
    # still player A (Daniel's ruling, Task 8 Step 3, Finding 2).
    record = browsed["same-path"]
    jar = sessions(record["jar_after_plant"])
    assert [(c["path"], c["httpOnly"]) for c in jar] == [("/", True)], jar
    assert jar[0]["value"] != planted["same-path"]["token"]
    player_a = seeded["players"]["a"]["user"]
    assert record["game_after"]["status"] == 200, record["game_after"]
    for step in ("api_first", "api_second"):
        assert record[step]["status"] == 200, record[step]
        assert json.loads(record[step]["body"])["user_id"] == player_a


def test_a_plant_at_a_longer_path_leaves_no_session_at_all(
    player: Player,
    browsed: dict[str, dict[str, Any]],
    planted: dict[str, dict[str, str]],
) -> None:
    # The planted value sorts first under /api/v1 (RFC 6265 §5.4). ADR-0007 with Daniel's ruling
    # on Finding 1: both sessions are revoked, and every cookie of the name is expired.
    record = browsed["longer-path"]
    assert len(sessions(record["jar_after_plant"])) == 2, record["jar_after_plant"]
    # The game host answers the forward-auth denial (rule 8's one answer).
    assert record["game_after"]["status"] == 403, record["game_after"]
    assert problem_code(record["game_after"]) == "forward_auth_denied"
    # The next API call answers 401 session_cookie_ambiguous, and the jar is empty after it.
    assert record["api_first"]["status"] == 401, record["api_first"]
    assert problem_code(record["api_first"]) == "session_cookie_ambiguous"
    assert record["jar_after_first"] == [], record["jar_after_first"]
    # The call after that carries no session.
    assert record["api_second"]["status"] == 401, record["api_second"]
    assert problem_code(record["api_second"]) == "session_required"
    # The other user's session, used alone, is refused now: it was revoked, not just expired.
    other = planted["longer-path"]
    assert used_alone(player, other["token"], other["binding"]) == (401, "session_invalid")


def test_a_plant_on_the_parent_domain_at_the_same_path_leaves_no_session_at_all(
    player: Player,
    browsed: dict[str, dict[str, Any]],
    planted: dict[str, dict[str, str]],
) -> None:
    # At the parent domain and Path `/` the script's cookie is not the HttpOnly one's twin, so the
    # browser holds both. RFC 6265 §5.4 orders equal paths by creation time, not by domain.
    record = browsed["parent-domain"]
    jar = sessions(record["jar_after_plant"])
    assert sorted((c["domain"], c["path"]) for c in jar) == sorted(
        [(f".{DOMAIN}", "/"), (f".{PARENT_DOMAIN}", "/")]
    ), record["jar_after_plant"]
    assert record["game_after"]["status"] == 403, record["game_after"]
    assert problem_code(record["game_after"]) == "forward_auth_denied"
    assert record["api_first"]["status"] == 401, record["api_first"]
    assert problem_code(record["api_first"]) == "session_cookie_ambiguous"
    # No cookie of the session's name, the plant at the parent domain included, and no binding.
    assert record["jar_after_first"] == [], record["jar_after_first"]
    assert record["api_second"]["status"] == 401, record["api_second"]
    assert problem_code(record["api_second"]) == "session_required"
    # Both sessions are revoked: the player's own, as the browser held it, and the planted one.
    [own] = [c["value"] for c in jar if c["domain"] == f".{DOMAIN}"]
    [own_binding] = [
        c["value"] for c in record["jar_after_plant"] if c["name"] == BINDING_COOKIE_NAME
    ]
    other = planted["parent-domain"]
    assert used_alone(player, own, own_binding) == (401, "session_invalid")
    assert used_alone(player, other["token"], other["binding"]) == (401, "session_invalid")


def test_a_plant_while_logged_out_does_not_authenticate_the_api(
    browsed: dict[str, dict[str, Any]], planted: dict[str, dict[str, str]]
) -> None:
    # M3 Task 20, item (a): the planted session is the only one on its path, and it is a live one.
    # The API wants the host-only binding beside it, which no page of a game can set.
    record = browsed["logged-out"]
    assert record["logout"]["status"] == 200, record["logout"]
    assert record["jar_after_logout"] == [], record["jar_after_logout"]
    [only] = record["jar_after_plant"]
    assert (only["name"], only["value"]) == (SESSION_COOKIE_NAME, planted["logged-out"]["token"])
    assert record["api_first"]["status"] == 401, record["api_first"]
    assert problem_code(record["api_first"]) == "session_invalid"


@pytest.mark.parametrize("case", list(CASES))
def test_no_response_identifies_the_other_user(
    browsed: dict[str, dict[str, Any]], seeded: dict[str, Any], case: str
) -> None:
    other = seeded["players"]["e"]
    answers = {
        step: answer
        for step, answer in browsed[case].items()
        if isinstance(answer, dict) and "status" in answer
    }
    for step, answer in answers.items():
        text = json.dumps([answer["body"], answer["headers"]])
        assert other["user"] not in text, step
        assert other["username"] not in text, step
        assert other["team"] not in text, step


# --- 9. the source policy, HTTP half (ADR-0008 rule 7) ---------------------------------------


@pytest.fixture(scope="module")
def inside(stack: Stack, deployed: dict[str, dict[str, Any]]) -> tuple[str, str]:
    """ahab's main container, and the proxy's address on that instance's own proxy network."""
    answer = deployed["ahab"]
    container = next(c["handle"] for c in answer["containers"] if c["role"] == "main")
    network = next(n["name"] for n in answer["networks"] if n["kind"] == "proxy-main")
    proxy = stack.inspect(stack.container("traefik"))["NetworkSettings"]["Networks"][network]
    return container, proxy["IPAddress"]


def targets(seeded: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each published route, with a valid session cookie of the player entitled to it."""
    return {
        "framework-api": request(
            FRAMEWORK_HOST,
            "/api/v1/auth/session",
            token=token(seeded, "a"),
            binding=binding(seeded, "a"),
        ),
        "framework-frontend": request(
            FRAMEWORK_HOST, "/", token=token(seeded, "a"), binding=binding(seeded, "a")
        ),
        "own-game": request(seeded["hosts"]["ahab"], "/headers", token=token(seeded, "a")),
        "other-game": request(seeded["hosts"]["moby"], "/headers", token=token(seeded, "d")),
    }


def test_from_the_player_network_every_route_answers(
    player: Player, seeded: dict[str, Any]
) -> None:
    # The positive control of the refusals below: the same requests, from inside the CIDR.
    named = targets(seeded)
    answers = player.send(list(named.values()))
    assert {name: a["status"] for name, a in zip(named, answers, strict=True)} == dict.fromkeys(
        named, 200
    )


def test_from_inside_an_instance_every_route_is_refused_by_the_allowlist(
    player: Player, seeded: dict[str, Any], inside: tuple[str, str]
) -> None:
    # Over the instance's own proxy network, with a forged Host for the framework's routes, its
    # own game's host and another game's: the allowlist answers, before forward-auth is asked.
    # Traefik's ipAllowList refusal is a bare 403 "Forbidden", unlike forward-auth's denial.
    container, proxy = inside
    named = targets(seeded)
    named["forwarded-for-inside-the-cidr"] = request(
        seeded["hosts"]["ahab"],
        "/headers",
        token=token(seeded, "a"),
        headers=[("X-Forwarded-For", "198.51.100.7")],
    )
    answers = send_from(container, proxy, list(named.values()))
    observed = {name: (a["status"], body(a)) for name, a in zip(named, answers, strict=True)}
    assert observed == dict.fromkeys(named, (403, b"Forbidden"))


# --- 10. measured, not judged: what the proxy answers inside an instance -----------------------

PING = """\
import sys, urllib.error, urllib.request
try:
    with urllib.request.urlopen(f"http://{sys.argv[1]}:8080/ping", timeout=5) as response:
        print(response.status, response.read()[:200])
except urllib.error.HTTPError as error:
    print(error.code, error.read()[:200])
except OSError as error:
    print("no answer:", error)
"""


def test_record_the_proxys_listening_ports_and_its_ping_from_inside_an_instance(
    player: Player, inside: tuple[str, str]
) -> None:
    # Daniel's instruction: measure and report, do not judge.
    container, proxy = inside
    found = scan(container, [proxy])
    ping = subprocess.run(
        ["docker", "exec", container, "python", "-c", PING, proxy],
        capture_output=True, text=True, check=True, timeout=60,
    ).stdout.strip()  # fmt: skip
    print("open ports on the proxy, from inside an instance:", [port for _, port in found])
    print("the ping entrypoint, from inside an instance:", ping)
    assert docker("inspect", container).returncode == 0


# --- Step 4: forward-auth's cost ------------------------------------------------------------


def nearest_rank(ordered: list[float], percent: float) -> float:
    return ordered[max(0, math.ceil(percent / 100 * len(ordered)) - 1)]


def test_forward_auth_p95_over_1000_sequential_calls_is_under_50_ms(
    stack: Stack, player: Player, seeded: dict[str, Any]
) -> None:
    # M3-Task-Plan.md Task 8 Step 4: the allowed path, every query it makes, as Traefik calls it;
    # warm (the stack has been serving this module) plus 50 untimed calls first.
    timings = sorted(
        time_forward_auth(
            stack,
            f"{SESSION_COOKIE_NAME}={token(seeded, 'a')}",
            seeded["hosts"]["ahab"],
            warm=50,
            calls=1000,
        )
    )
    p50, p95, p99 = (nearest_rank(timings, p) * 1000 for p in (50, 95, 99))
    print(
        f"forward-auth over {len(timings)} calls: p50 {p50:.2f} ms, p95 {p95:.2f} ms, "
        f"p99 {p99:.2f} ms, max {timings[-1] * 1000:.2f} ms"
    )
    assert len(timings) == 1000
    assert p95 < 50


# --- 11. M3 Task 20, item (e): the client's own address, behind the proxy ---------------------
# M3 Task 20, item (e): the API trusts the proxy's fixed address on `edge` alone
# and reads the one X-Forwarded-For entry the proxy wrote, the entrypoints having dropped the
# client's own (they trust no forwarded header). Five failures then block the client that made them
# (ADR-0007), and nobody else. Last in the module: a block lasts 15 minutes, and its clients'
# addresses are taken by nothing else here.

WRONG_PASSWORD = "not the password"
# Two further clients on the player network, at addresses the daemon gives nobody else here.
PLAYER_NETWORK = ipaddress.ip_network(REQUIRED["GF_PLAYER_NETWORK_CIDR"])
FAILING = {"five-failures": str(PLAYER_NETWORK[200]), "forged": str(PLAYER_NETWORK[201])}


@contextmanager
def another_client(player: Player, address: str) -> Generator[Player]:
    """A second client on the player network beside the module's own, at `address`, removed
    afterwards."""
    name = f"{player.container}-{address.rsplit('.', 1)[-1]}"
    docker(
        "run", "--detach", "--name", name, "--network", player.network, "--ip", address,
        "--entrypoint", "sleep", PYTHON_IMAGE, "600",
    )  # fmt: skip
    try:
        yield Player(name, player.proxy_address, player.network)
    finally:
        docker("rm", "--force", name, check=False)


def address_of(stack: Stack, client: Player) -> str:
    return stack.inspect(client.container)["NetworkSettings"]["Networks"][client.network][
        "IPAddress"
    ]


def presession(client: Player) -> tuple[str, str]:
    """The pre-session token and cookie the login route requires (api-surface.md §2.2)."""
    [answer] = client.send([request(FRAMEWORK_HOST, "/api/v1/auth/csrf")])
    assert answer["status"] == 200, answer
    [cookie] = [
        value.split(";", 1)[0]
        for value in values(answer["headers"], "Set-Cookie")
        if value.startswith(f"{PRESESSION_COOKIE_NAME}=")
    ]
    return json.loads(body(answer))["csrf_token"], cookie


def login(
    username: str,
    password: str,
    csrf: tuple[str, str],
    forwarded_for: str | None = None,
) -> dict[str, Any]:
    token, cookie = csrf
    sent = [("X-CSRF-Token", token), ("Content-Type", "application/json")]
    if forwarded_for is not None:
        sent.append(("X-Forwarded-For", forwarded_for))
    return request(
        FRAMEWORK_HOST,
        "/api/v1/auth/login",
        cookie=cookie,
        headers=sent,
        method="POST",
        data=json.dumps({"username": username, "password": password}),
    )


def outcome(answer: Response) -> tuple[int, str | None]:
    return answer["status"], problem_code({"body": body(answer).decode()})


def test_five_failures_from_one_player_do_not_block_a_second(
    player: Player, seeded: dict[str, Any]
) -> None:
    # Player A's account, the one the seed gives a password.
    username, password = seeded["players"]["a"]["username"], seeded["password"]
    with another_client(player, FAILING["five-failures"]) as first:
        csrf = presession(first)
        failures = first.send([login(username, WRONG_PASSWORD, csrf) for _ in range(5)])
        assert [outcome(answer) for answer in failures] == [(401, "invalid_credentials")] * 5
        second = player.send([login(username, password, presession(player))])[0]
        assert outcome(second) == (200, None), body(second)
        # The control: the five did block someone — the client that made them.
        again = first.send([login(username, password, csrf)])[0]
        assert outcome(again) == (429, "source_blocked")


def test_a_client_sent_x_forwarded_for_neither_blocks_nor_frees_anyone(
    stack: Stack, player: Player, seeded: dict[str, Any]
) -> None:
    username, password = seeded["players"]["a"]["username"], seeded["password"]
    second_address = address_of(stack, player)
    with another_client(player, FAILING["forged"]) as first:
        csrf = presession(first)
        failures = first.send(
            [login(username, WRONG_PASSWORD, csrf, second_address) for _ in range(5)]
        )
        assert [outcome(answer) for answer in failures] == [(401, "invalid_credentials")] * 5
        # The failures named the second; the second still logs in.
        second = player.send([login(username, password, presession(player))])[0]
        assert outcome(second) == (200, None), body(second)
        # The first is blocked, whomever it names now.
        again = first.send([login(username, password, csrf, "198.51.100.77")])[0]
        assert outcome(again) == (429, "source_blocked")


def test_the_edge_overwrites_a_client_sent_x_forwarded_for(
    stack: Stack, player: Player, seeded: dict[str, Any]
) -> None:
    # What reaches a backend is one entry, the client's own address on the player network, however
    # many the client sent: one value, two in one field, two fields. A game's echo shows it; the
    # API reads the same header from the same entrypoint (the cases above).
    own = address_of(stack, player)
    host, cookie = seeded["hosts"]["ahab"], token(seeded, "a")
    sent = {
        "one": [("X-Forwarded-For", "192.0.2.7")],
        "two-in-one-field": [("X-Forwarded-For", "192.0.2.7, 203.0.113.9")],
        "two-fields": [("X-Forwarded-For", "192.0.2.7"), ("X-Forwarded-For", "203.0.113.9")],
    }
    answers = player.send(
        [request(host, "/headers", token=cookie, headers=extra) for extra in sent.values()]
    )
    seen = {
        name: values(game_saw(answer), "X-Forwarded-For")
        for name, answer in zip(sent, answers, strict=True)
    }
    assert seen == dict.fromkeys(sent, [own])


# --- 11. the callback route is not an edge route (M3 Task 20, item (d)) ------------------------

# The spellings of the plugin's own suite (deploy/traefik-plugin/, callbackSpellings), here through
# the whole edge.
CALLBACK_SPELLINGS = [
    "/api/v1/callback/solved",
    "/api/v1/callback/solved/",
    "/api/v1/callback/solved?probe=1",
    "/API/V1/CALLBACK/SOLVED",
    "/Api/v1/Callback/Solved",
    "/api/v1/callback/%73olved",
    "/api/v1/callback%2fsolved",
    "/api/v1/callback%2Fsolved",
    "/%61pi/v1/callback/solved",
    "/api/v1/callback/%2573olved",
    "/%252561pi/v1/callback/solved",
    "//api/v1//callback/solved",
    "/api/./v1/callback/solved",
    "/api/v1/x/../callback/solved",
    "/api/v1/%2e%2e/v1/callback/solved",
    "/api/v1/callback/solved/.",
    "/api/v1/callback/solved/x/..",
    "/api/v1/callback/solved/../x",
    "/api/v1\\callback\\solved",
    "/api/v1/callback%5csolved",
    "/api/v1%5Ccallback%5Csolved",
    "/api/v1/callback%255csolved",
]
# The one whose dot segments the proxy resolves before the plugin sees it: by then it is
# /api/v1/callback/x, which no route serves, and the API says so.
RESOLVED_ELSEWHERE = "/api/v1/callback/solved/../x"


def test_the_callback_route_is_refused_at_the_edge_in_every_spelling(
    player: Player, seeded: dict[str, Any]
) -> None:
    # A game reaches the route through the callback ingress alone, which forwards to the API
    # directly. A bare 404 with no body is the plugin's: the API answers a token it refuses with
    # Problem Details.
    sent = [
        request(
            FRAMEWORK_HOST,
            path,
            method="POST",
            headers=[("Content-Type", "application/json")],
            data=json.dumps({"token": "not-a-token"}),
        )
        for path in CALLBACK_SPELLINGS
    ]

    answers = player.send(sent)

    observed = {
        path: (answer["status"], body(answer))
        for path, answer in zip(CALLBACK_SPELLINGS, answers, strict=True)
    }
    status, problem = observed.pop(RESOLVED_ELSEWHERE)
    assert (status, problem_code({"body": problem.decode()})) == (404, "route_not_found")
    assert observed == dict.fromkeys(observed, (404, b""))


# --- 12. no page frames the framework's (M3 Task 20, E-a-1) -----------------------------------


def test_the_framework_answers_refuse_framing(player: Player, seeded: dict[str, Any]) -> None:
    document, api = player.send(
        [request(FRAMEWORK_HOST, "/"), request(FRAMEWORK_HOST, "/api/v1/health")]
    )

    for answer in (document, api):
        assert answer["status"] == 200, answer
        assert values(answer["headers"], "X-Frame-Options") == ["DENY"], answer["headers"]
    # The API's policy refuses framing and no more; the app's document carries its whole one.
    policy = values(api["headers"], "Content-Security-Policy")
    assert policy == ["frame-ancestors 'none'"], api["headers"]
    [app_policy] = values(document["headers"], "Content-Security-Policy")
    assert app_policy.startswith("default-src 'none'; script-src 'self';"), app_policy
    assert app_policy.endswith("; frame-ancestors 'none'"), app_policy


def browser_of(player: Player, seeded: dict[str, Any], label: str) -> dict[str, Any]:
    """The configuration every browser scenario takes: where the hosts are and who logs in."""
    return {
        "proxy": player.proxy_address,
        "framework": FRAMEWORK_HOST,
        "game": seeded["hosts"]["ahab"],
        "username": seeded["players"][label]["username"],
        "password": seeded["password"],
    }


def game_log(deployed: dict[str, dict[str, Any]], game: str) -> str:
    """What the game's main container wrote: one line for each request that reached it."""
    [main] = [c["handle"] for c in deployed[game]["containers"] if c["role"] == "main"]
    written = docker("logs", main)
    return written.stdout + written.stderr


def test_a_games_page_cannot_frame_the_framework(player: Player, seeded: dict[str, Any]) -> None:
    record = browse(player.network, browser_of(player, seeded, "a"), FRAMED)

    assert record["login"]["status"] == 200, record["login"]
    assert record["loaded"] is True, record
    [frame] = record["frames"]
    assert frame["unreachable"] == f"https://{FRAMEWORK_HOST}/", record


# --- 13. a game cannot clear the player's cookies (M3 Task 20, E-b-1) --------------------------


def test_a_games_clear_site_data_logs_nobody_out(
    player: Player, seeded: dict[str, Any], deployed: dict[str, dict[str, Any]]
) -> None:
    record = browse(player.network, browser_of(player, seeded, "a"), CLEARED)

    assert record["login"]["status"] == 200, record["login"]
    # The control: the game's page was asked for and answered.
    assert "GET /clear-site-data" in game_log(deployed, "ahab")
    assert {c["name"] for c in record["jar_before"]} == {SESSION_COOKIE_NAME, BINDING_COOKIE_NAME}
    assert record["jar_after"] == record["jar_before"]
    assert record["session_after"]["status"] == 200, record["session_after"]


# --- 14. a page of one game does not act in the next (M3 Task 20, item (l)) --------------------


def test_a_page_left_open_cannot_post_to_the_teams_next_game(
    player: Player, seeded: dict[str, Any], deployed: dict[str, dict[str, Any]]
) -> None:
    record = browse(
        player.network,
        browser_of(player, seeded, "f")
        | {
            "first_host": seeded["hosts"]["ahab"],
            "second_host": seeded["hosts"]["moby"],
            "first": seeded["challenges"]["ahab"],
            "second": seeded["challenges"]["moby"],
            "flag": seeded["flag"],
        },
        LEFT_OPEN,
    )

    # The control of the whole case: the first game served the page that is left open.
    # A page the proxy refused would still have loaded, and the two answers below would be the
    # refusal of a page with no origin of the game's.
    assert "GET /?by=first-page" in game_log(deployed, "ahab")
    # The team moved on: the first solved through its flag route, the second started and active.
    assert record["login"]["status"] == 200, record["login"]
    assert record["flag"]["status"] == 200, record["flag"]
    assert record["start"]["status"] == 200, record["start"]
    assert record["second_state"] == "active", record
    # The control: the second game's own page posts and opens a socket, and both arrive.
    assert record["own_post"]["status"] == 200, record["own_post"]
    assert record["own_socket"] == "open", record
    log = game_log(deployed, "moby")
    assert "POST /posted?by=own" in log and "GET /ws?by=own" in log, log
    # The page left open sent both, and the second game records neither.
    assert record["left_post"] == "sent", record
    assert "by=left-open" not in log, log
    assert record["left_socket"] == "refused", record
