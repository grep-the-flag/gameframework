"""The callback ingress against the running container (M3-Task-Plan.md Task 5 Step 2a).

Contract §2.2: the ingress forwards `POST /api/v1/callback/solved` to the API and refuses
everything else. The container is the stack's own — `docker compose up` of the
`callback-ingress` service from compose.yaml, so its image, configuration mount, sysctl and
healthcheck are the ones production runs; an override renames the container alone, so the
test never collides with a stack running on the same daemon. Around it, the two things the
stack does not hold:

- the API, as a stub answering under the service name `backend` on the stack's
  `callback-upstream` network, echoing the request line it received — the solved route does
  not exist in the API yet, and a forwarded request has to be told apart from a refused one;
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

SOLVED = "/api/v1/callback/solved"
# The alias the agent joins the ingress under: `callback.host`, `callback.<event_domain>`
# (contract §5.1; api-surface.md §2.9).
ALIAS = f"callback.{REQUIRED['GF_EVENT_DOMAIN']}"
TOKEN_BODY = '{"token":"t"}'

STUB_API = """\
server {
    listen 8000;
    location / {
        return 200 "upstream $request_method $request_uri $http_content_length";
    }
}
"""


class Response(NamedTuple):
    status: int
    body: str

    @property
    def forwarded(self) -> bool:
        return self.body.startswith("upstream ")


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


@pytest.fixture(scope="module")
def ingress(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    project = f"gftest-ingress-{secrets.token_hex(4)}"
    names = {
        "ingress": f"{project}-ingress",
        "api": f"{project}-api",
        "game": f"{project}-game",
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
        docker(
            "run", "--detach", "--name", names["game"], "--network", names["callback"],
            "--dns-search", ".", "--entrypoint", "sleep", image, "600",
        )  # fmt: skip
        yield names
    finally:
        docker("rm", "--force", names["game"], names["api"], check=False)
        compose(
            "down", "--volumes", "--remove-orphans",
            env=REQUIRED, files=files, project=project, check=False,
        )  # fmt: skip
        docker("network", "rm", names["callback"], check=False)


@pytest.fixture(scope="module")
def send(ingress: dict[str, str]) -> Callable[..., Response]:
    def request(method: str, path: str, *, data: str | None = None) -> Response:
        command = ["curl", "--silent", "--path-as-is", "--max-time", "10"]
        command += ["--head"] if method == "HEAD" else ["--request", method]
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
    assert response == Response(200, f"upstream POST {SOLVED} {len(TOKEN_BODY)}")


@pytest.mark.parametrize(
    "path",
    [f"{SOLVED}?debug=1", "/api/v1/callback/x/../solved"],
    ids=["query", "dot-segment"],
)
def test_the_api_receives_exactly_the_solved_path(send: Callable[..., Response], path: str) -> None:
    # A form nginx resolves to the one location reaches the API as that path and nothing else.
    response = send("POST", path, data=TOKEN_BODY)
    assert response == Response(200, f"upstream POST {SOLVED} {len(TOKEN_BODY)}")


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
