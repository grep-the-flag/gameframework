"""The callback ingress against the running container (M3-Task-Plan.md Task 5 Step 2a).

Contract §2.2: the ingress forwards `POST /api/v1/callback/solved` to the API and refuses
everything else. The container is the stack's own — `docker compose up` of the
`callback-ingress` service from compose.yaml, so its image, configuration mount, sysctl and
healthcheck are the ones production runs; an override renames the container alone, so the
test never collides with a stack running on the same daemon. Around it, the two things the
stack does not hold:

- the API, as a stub answering under the service name `backend` on the stack's
  `callback-upstream` network, echoing the request line it received, the body's length and any
  `X-Forwarded-For` — the solved route does not exist in the API yet, and a forwarded request
  has to be told apart from a refused one;
- a game, on an internal network the ingress is joined to under `callback.<event_domain>`,
  the way the agent joins it to each instance's callback network (contract §3.3, §5.1 step 5).

Every request comes from the game's side, as a game's would.
"""

import json
import secrets
import subprocess
from collections.abc import Callable, Iterator
from typing import NamedTuple

import pytest

from .compose_cli import COMPOSE_FILE, REQUIRED, compose

# Live against the daemon: run by CI's integration job, never by backend-test.
pytestmark = pytest.mark.integration

SOLVED = "/api/v1/callback/solved"
# The alias the agent joins the ingress under: `callback.host`, `callback.<event_domain>`
# (contract §5.1; api-surface.md §2.9).
ALIAS = f"callback.{REQUIRED['GF_EVENT_DOMAIN']}"
TOKEN_BODY = '{"token":"t"}'
# The ingress's body limit (`client_max_body_size 8k`): a callback carries one token.
BODY_LIMIT = 8 * 1024

STUB_API = """\
server {
    listen 8000;
    location / {
        # A paused run answers 503 (SDK contract §4.3): asked for by a header, for one test.
        if ($http_x_stub_status = "503") {
            return 503 "api paused";
        }
        set $line "upstream $request_method $request_uri $http_content_length";
        return 200 "$line xff=$http_x_forwarded_for";
    }
}
"""


class Response(NamedTuple):
    status: int
    body: str

    @property
    def forwarded(self) -> bool:
        return self.body.startswith("upstream ")


def reached_the_api(length: int) -> Response:
    """What the stub answers for the one route, arriving as itself with a body of this length and
    no X-Forwarded-For."""
    return Response(200, f"upstream POST {SOLVED} {length} xff=")


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


@pytest.fixture(scope="module")
def ingress(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    project = f"gftest-ingress-{secrets.token_hex(4)}"
    names = {
        "ingress": f"{project}-ingress",
        "api": f"{project}-api",
        "game": f"{project}-game",
        # A second game with an address of its own, for the rate limit, which is per address.
        "burst": f"{project}-burst",
        "callback": f"{project}-callback",
    }
    workdir = tmp_path_factory.mktemp("ingress")
    override = workdir / "override.yaml"
    override.write_text(f"services:\n  callback-ingress:\n    container_name: {names['ingress']}\n")
    stub = workdir / "stub.conf"
    stub.write_text(STUB_API)
    files = (COMPOSE_FILE, override)
    stack = json.loads(compose("config", "--format", "json", env=REQUIRED).stdout)
    image = stack["services"]["callback-ingress"]["image"]
    try:
        compose(
            "up", "--detach", "--no-deps", "--wait", "--wait-timeout", "90", "callback-ingress",
            env=REQUIRED, files=files, project=project, timeout=180,
        )  # fmt: skip
        docker(
            "run", "--detach", "--name", names["api"],
            "--network", f"{project}_callback-upstream", "--network-alias", "backend",
            "--volume", f"{stub}:/etc/nginx/conf.d/default.conf:ro", image,
        )  # fmt: skip
        docker("network", "create", "--internal", names["callback"])
        docker("network", "connect", "--alias", ALIAS, names["callback"], names["ingress"])
        for client in ("game", "burst"):
            docker(
                "run", "--detach", "--name", names[client], "--network", names["callback"],
                "--dns-search", ".", "--entrypoint", "sleep", image, "600",
            )  # fmt: skip
        yield names
    finally:
        docker("rm", "--force", names["game"], names["burst"], names["api"], check=False)
        compose(
            "down", "--volumes", "--remove-orphans",
            env=REQUIRED, files=files, project=project, check=False,
        )  # fmt: skip
        docker("network", "rm", names["callback"], check=False)


@pytest.fixture(scope="module")
def send(ingress: dict[str, str]) -> Callable[..., Response]:
    def request(
        method: str, path: str, *, data: str | None = None, headers: tuple[str, ...] = ()
    ) -> Response:
        command = ["curl", "--silent", "--path-as-is", "--max-time", "10"]
        command += ["--head"] if method == "HEAD" else ["--request", method]
        for header in headers:
            command += ["--header", header]
        if data is not None:
            command += ["--data-binary", data]
        command += ["--write-out", "\n%{http_code}", f"http://{ALIAS}{path}"]
        output = docker("exec", ingress["game"], *command).stdout
        body, _, status = output.rpartition("\n")
        return Response(int(status), body)

    return request


def test_the_ingress_reports_healthy_through_its_stack_healthcheck(
    ingress: dict[str, str],
) -> None:
    # Contract §6: what the agent reports and the preflight reads is the runtime's own status.
    state = json.loads(docker("inspect", "--format", "{{json .State}}", ingress["ingress"]).stdout)
    assert (state.get("Health") or {}).get("Status") == "healthy"


def test_a_solved_callback_reaches_the_api(send: Callable[..., Response]) -> None:
    response = send("POST", SOLVED, data=TOKEN_BODY)
    assert response == reached_the_api(len(TOKEN_BODY))


@pytest.mark.parametrize(
    "path",
    [
        f"{SOLVED}?debug=1",
        f"{SOLVED}?",
        "/api/v1/callback/x/../solved",
        "/api/v1/callback/./solved",
        f"{SOLVED}/.",
        "/api/v1/callback/x/%2e%2e/solved",
        "/api/v1/callback/x/%2E%2E/solved",
    ],
    ids=[
        "query",
        "empty-query",
        "dot-dot",
        "dot",
        "trailing-dot",
        "encoded-dot-dot",
        "encoded-upper",
    ],
)
def test_a_query_string_or_a_dot_segment_is_404(send: Callable[..., Response], path: str) -> None:
    # Daniel's ruling (Task 5 Step 2a): a request with either is refused, not normalized to the
    # route — the request target must be the route, exactly.
    response = send("POST", path, data=TOKEN_BODY)
    assert response.status == 404
    assert not response.forwarded


def test_a_percent_encoded_spelling_of_the_route_is_404(send: Callable[..., Response]) -> None:
    # The same rule's consequence for an encoded unreserved character: `%73` is `s`, and nginx
    # would decode it to the route.
    response = send("POST", "/api/v1/callback/%73olved", data=TOKEN_BODY)
    assert response.status == 404
    assert not response.forwarded


def test_a_body_at_the_limit_reaches_the_api(send: Callable[..., Response]) -> None:
    response = send("POST", SOLVED, data="a" * BODY_LIMIT)
    assert response == reached_the_api(BODY_LIMIT)


def test_a_body_over_the_limit_is_413_and_never_reaches_the_api(
    send: Callable[..., Response],
) -> None:
    response = send("POST", SOLVED, data="a" * (BODY_LIMIT + 1))
    assert response.status == 413
    assert not response.forwarded


@pytest.mark.parametrize(
    "headers",
    [(), ("X-Forwarded-For: 203.0.113.9",)],
    ids=["none-sent", "game-sent"],
)
def test_the_api_receives_no_x_forwarded_for(
    send: Callable[..., Response], headers: tuple[str, ...]
) -> None:
    # Daniel's ruling: the ingress sets none, and one a game sends does not pass through it.
    response = send("POST", SOLVED, data=TOKEN_BODY, headers=headers)
    assert response == reached_the_api(len(TOKEN_BODY))


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_every_other_method_on_the_solved_path_is_404(
    send: Callable[..., Response], method: str
) -> None:
    response = send(method, SOLVED)
    assert response.status == 404
    assert not response.forwarded


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/healthz",
        "/api/v1/health",
        "/api/v1/auth/login",
        "/api/v1/callback",
        f"{SOLVED}/",
        f"{SOLVED}x",
        "/api/v1/callback/SOLVED",
        f"/{SOLVED}",
        "/api/v1//callback/solved",
        f"{SOLVED}%2F",
        "/internal/forward-auth",
    ],
)
def test_every_other_path_is_404(send: Callable[..., Response], path: str) -> None:
    response = send("POST", path, data=TOKEN_BODY)
    assert response.status == 404
    assert not response.forwarded


def test_the_health_listener_is_not_reachable_from_a_game(ingress: dict[str, str]) -> None:
    # The healthcheck's own endpoint answers on the container's loopback only: a game sees one
    # route and nothing else, not even the health probe. curl exit 7: connection refused.
    result = docker(
        "exec", ingress["game"], "curl", "--silent", "--max-time", "10",
        f"http://{ALIAS}:8081/healthz", check=False,
    )  # fmt: skip
    assert result.returncode == 7


# Daniel's ruling (Task 5 Step 2a): `limit_req` per source address on the solved route, rate
# 5r/s, burst 50, nodelay, and excess answered 503 — which SDK contract §4.3 tells a game to retry
# with backoff — with Retry-After.
BURST = 50
SENT = 80


def test_a_burst_of_solved_callbacks_passes_and_the_excess_is_503_with_retry_after(
    ingress: dict[str, str],
) -> None:
    # All at once, from one address: the burst and the one request the rate allows pass, and every
    # other is refused 503 with Retry-After, never forwarded. A token or two may refill while the
    # requests are in flight.
    request = [
        "--silent", "--output", "/dev/null", "--request", "POST", "--data-binary", TOKEN_BODY,
        "--write-out", "%{http_code} %header{retry-after}\\n", f"http://{ALIAS}{SOLVED}",
    ]  # fmt: skip
    command = ["curl", "--parallel", "--parallel-immediate", "--parallel-max", str(SENT)]
    for index in range(SENT):
        command += [*(["--next"] if index else []), *request]
    lines = docker("exec", ingress["burst"], *command).stdout.splitlines()
    outcomes = [tuple(line.split(" ", 1)) for line in lines]
    assert len(outcomes) == SENT
    passed = [outcome for outcome in outcomes if outcome[0] == "200"]
    refused = [outcome for outcome in outcomes if outcome[0] != "200"]
    assert BURST + 1 <= len(passed) <= BURST + 3, outcomes
    assert passed == [("200", "")] * len(passed)
    assert refused == [("503", "1")] * len(refused)


def test_a_503_the_api_answers_itself_passes_through_as_it_is(
    ingress: dict[str, str],
) -> None:
    # A paused run's 503 is the API's, with its own body: the throttle's Retry-After is not added
    # to it, and the ingress does not replace it.
    output = docker(
        "exec", ingress["game"], "curl", "--silent", "--request", "POST",
        "--header", "X-Stub-Status: 503", "--data-binary", TOKEN_BODY,
        "--write-out", "\\n%{http_code} [%header{retry-after}]", f"http://{ALIAS}{SOLVED}",
    ).stdout  # fmt: skip
    assert output == "api paused\n503 []"
