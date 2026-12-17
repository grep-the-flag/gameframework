"""The owned Traefik plugin, running in the stack's own proxy (M3-Task-Plan.md Task 7 Step 3).

Daniel's ruling (Task 7 Step 2 report): the plugin runs on Yaegi v2, with Hijack, Unwrap and Flush
passed through and an upgrade's 101 head filtered on the hijacked connection, on the condition that
this is proved live in the pinned Traefik — a WebSocket echoes, a Set-Cookie carrying Domain on the
101 is filtered, a server-sent event stream's head arrives and its events stream. Under Yaegi v1,
Traefik's default, that stream never sends its head.

The proxy is the stack's own: `docker compose up --build traefik` from compose.yaml, so its image
(deploy/traefik-plugin/Dockerfile's `proxy` stage) and its command line, the local-plugin flag
included, are the ones production runs. An override gives it a project name of its own and
publishes `websecure` on loopback. The API's stand-in on the edge answers every poll with a
configuration whose plugin middlewares are the renderer's own (HYGIENE_MIDDLEWARES), in front of
the streaming-web fixture (fixtures/minigames/streaming-web/). Forward-auth and the full chain are
Task 8's proxy-hygiene suite; this binds the plugin and its runtime.

One forward-auth binding lives here since Task 8 Step 2, because this is the live proxy that has a
route set: Daniel's ruling that the renderer's forwardAuth runs with `trustForwardHeader: false`
was conditional on proving live that a client's own X-Forwarded-Host and X-Forwarded-Uri never
reach the auth server, which receives the request's real Host and URI instead. The stand-in answers
`/internal/forward-auth` with 200 and logs the two headers. test_edge_proxy.py's stand-in serves
the empty route set its health test is about, so it is not the place.
"""

import base64
import http.client
import json
import os
import secrets
import socket
import ssl
import subprocess
import time
from collections.abc import Iterator

import pytest

from gameframework.services.proxy_config import (
    FORWARD_AUTH,
    FORWARD_AUTH_MIDDLEWARE,
    FRAMEWORK_HYGIENE,
    GAME_HYGIENE,
    HYGIENE_MIDDLEWARES,
    TRAEFIK_PLUGIN,
)

from .compose_cli import COMPOSE_FILE, REPO, REQUIRED, compose, free_subnets

# Live against the daemon: run by CI's integration job, never by backend-test.
pytestmark = pytest.mark.integration

LOOPBACK = "127.0.0.1"
FIXTURE = REPO / "fixtures" / "minigames" / "streaming-web"
# Serves the configuration; the ingress's pinned image, as test_edge_proxy.py's stand-in.
STUB_IMAGE = (
    "nginxinc/nginx-unprivileged:alpine@sha256:"
    "b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e"
)
GAME_HOST = "game.event.test"
FRAMEWORK_HOST = "app.event.test"
UNCONFIGURED_HOST = "none.event.test"
FORWARDED_HOST = "auth.event.test"
UNCONFIGURED = "gf-hygiene-unconfigured"
# What the fixture answers on every path, and the one cookie of them the game mode lets through.
PLANTED = [
    "planted=1; Domain=.event.example.com; Path=/",
    "__Secure-gf_session=forged; Path=/; Secure; HttpOnly",
    "game=1; Path=/",
]
GAME_OWN = ["game=1; Path=/"]
SESSION = "__Secure-gf_session"
PRESESSION = "__Host-gf_presession"


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def _router(host: str, middlewares: list[str]) -> dict[str, object]:
    # As the renderer writes a router: websecure alone, with TLS.
    return {
        "rule": f"Host(`{host}`)",
        "entryPoints": ["websecure"],
        "tls": {},
        "middlewares": middlewares,
        "service": "fixture",
    }


CONFIGURATION = {
    "http": {
        "routers": {
            "game": _router(GAME_HOST, [GAME_HYGIENE]),
            "framework": _router(FRAMEWORK_HOST, [FRAMEWORK_HYGIENE]),
            "unconfigured": _router(UNCONFIGURED_HOST, [UNCONFIGURED]),
            # The renderer's own forwardAuth, its address the stand-in's (`backend:8000`).
            "forwarded": _router(FORWARDED_HOST, [FORWARD_AUTH]),
        },
        "middlewares": {
            **HYGIENE_MIDDLEWARES,
            UNCONFIGURED: {"plugin": {TRAEFIK_PLUGIN: {}}},
            FORWARD_AUTH: FORWARD_AUTH_MIDDLEWARE,
        },
        "services": {"fixture": {"loadBalancer": {"servers": [{"url": "http://fixture:8000"}]}}},
    }
}


def _unverified() -> ssl.SSLContext:
    # Traefik's default certificate: the test reads the proxy, not its TLS setup.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class Proxy:
    def __init__(self, port: int, proxy: str, fixture: str, api: str) -> None:
        self.port = port
        self.proxy = proxy
        self.fixture = fixture
        self.api = api

    def tls(self, host: str) -> ssl.SSLSocket:
        raw = socket.create_connection((LOOPBACK, self.port), timeout=5)
        return _unverified().wrap_socket(raw, server_hostname=host)

    def get(
        self,
        host: str,
        path: str,
        cookie: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, list[str], bytes]:
        connection = http.client.HTTPSConnection(
            LOOPBACK, self.port, timeout=5, context=_unverified()
        )
        try:
            # skip_host: the Host header is the router's, not the address connected to.
            connection.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", host)
            if cookie is not None:
                connection.putheader("Cookie", cookie)
            for name, value in (headers or {}).items():
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            return response.status, response.headers.get_all("Set-Cookie") or [], response.read()
        finally:
            connection.close()

    def seen(self) -> list[str]:
        """Every request line the fixture logged."""
        return docker("logs", self.fixture).stdout.splitlines()

    def auth_calls(self) -> list[str]:
        """Every forward-auth call the stand-in logged, with the two forwarded headers."""
        logs = docker("logs", self.api)
        lines = (logs.stdout + logs.stderr).splitlines()
        return [line for line in lines if line.startswith("AUTH ")]

    def errors(self) -> str:
        """Traefik's log, at the stack's level (error): it writes it to stdout."""
        logs = docker("logs", self.proxy)
        return logs.stdout + logs.stderr


def _head(sock: ssl.SSLSocket) -> tuple[int, list[str], bytes]:
    """The response head read off `sock`: status, Set-Cookie values, and what followed it."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        assert chunk, f"the connection closed inside the head: {data!r}"
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    cookies = [
        value.strip()
        for name, _, value in (line.partition(":") for line in lines[1:])
        if name.strip().lower() == "set-cookie"
    ]
    return int(lines[0].split()[1]), cookies, rest


@pytest.fixture(scope="module")
def proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Proxy]:
    project = f"gftest-plugin-{secrets.token_hex(4)}"
    container = f"{project}-traefik"
    api = f"{project}-api"
    fixture = f"{project}-fixture"
    image = f"{project}-streaming-web"
    workdir = tmp_path_factory.mktemp("plugin")
    configuration = workdir / "configuration.json"
    configuration.write_text(json.dumps(CONFIGURATION))
    configuration.chmod(0o644)
    stub = workdir / "stub.conf"
    stub.write_text(
        "log_format auth 'AUTH host=[$http_x_forwarded_host] uri=[$http_x_forwarded_uri]';\n"
        "server {\n"
        "    listen 8000;\n"
        "    root /srv;\n"
        "    location = /internal/forward-auth {\n"
        "        access_log /dev/stdout auth;\n"
        "        return 200;\n"
        "    }\n"
        "    location / {\n"
        "        default_type application/json;\n"
        "        try_files /configuration.json =404;\n"
        "    }\n"
        "}\n"
    )
    # compose.yaml fixes edge's subnet and the proxy's address on it (M3 Task 20, item (e)), which
    # the session's H4 stack holds: this project takes a free range, the address in the same place.
    [edge_subnet] = free_subnets(1)
    override = workdir / "override.yaml"
    override.write_text(
        f"""\
services:
  traefik:
    container_name: {container}
    ports: !override
      - "{LOOPBACK}::443"
    networks:
      edge:
        ipv4_address: "{edge_subnet.network_address + 10}"
networks:
  edge:
    ipam:
      config: !override
        - subnet: "{edge_subnet}"
  proxy-probe:
    name: {project}-probe
"""
    )
    env = dict(REQUIRED)
    files = (COMPOSE_FILE, override)
    try:
        compose(
            "up", "--detach", "--build", "--wait", "--wait-timeout", "120", "traefik",
            env=env, files=files, project=project, timeout=600,
        )  # fmt: skip
        docker("build", "--quiet", "--tag", image, str(FIXTURE))
        edge = f"{project}_edge"
        docker(
            "run", "--detach", "--name", fixture, "--network", edge, "--network-alias", "fixture",
            image,
        )  # fmt: skip
        docker(
            "run", "--detach", "--name", api, "--network", edge, "--network-alias", "backend",
            "--volume", f"{stub}:/etc/nginx/conf.d/default.conf:ro",
            "--volume", f"{configuration}:/srv/configuration.json:ro",
            STUB_IMAGE,
        )  # fmt: skip
        published = docker("port", container, "443/tcp").stdout.split()[0]
        ready = Proxy(int(published.rsplit(":", 1)[1]), container, fixture, api)
        # Traefik polls the stand-in every few seconds: wait for the game's route to be served.
        deadline = time.monotonic() + 60
        while True:
            try:
                if ready.get(GAME_HOST, "/ready")[0] == 200:
                    break
            except OSError:
                pass
            assert time.monotonic() < deadline, ready.errors()[-4000:]
            time.sleep(1)
        yield ready
    finally:
        docker("rm", "--force", api, fixture, check=False)
        docker("image", "rm", "--force", image, check=False)
        compose(
            "down", "--volumes", "--remove-orphans", "--rmi", "local",
            env=env, files=files, project=project, check=False, timeout=300,
        )  # fmt: skip


def test_the_plugin_loads_in_the_stacks_proxy(proxy: Proxy) -> None:
    # A plugin Traefik cannot load disables every plugin and every router naming one: the whole
    # site would answer 404. Logged at error level, which is the stack's. The route the fixture
    # waited on reached the game, so the refusals below are the plugin's, not a missing route.
    assert "Plugins are disabled" not in proxy.errors()
    assert "GET /ready" in proxy.seen()


def test_a_websocket_upgrades_and_echoes_with_its_101_filtered(proxy: Proxy) -> None:
    key = base64.b64encode(os.urandom(16)).decode()
    with proxy.tls(GAME_HOST) as sock:
        sock.sendall(
            f"GET /ws HTTP/1.1\r\nHost: {GAME_HOST}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        status, cookies, rest = _head(sock)
        assert (status, cookies) == (101, GAME_OWN)
        # One masked text frame (RFC 6455 §5.2); the fixture echoes it unmasked.
        mask = os.urandom(4)
        payload = b"ping"
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        sock.sendall(bytes([0x81, 0x80 | len(payload)]) + mask + masked)
        frame = rest
        while len(frame) < 2 + len(payload):
            chunk = sock.recv(4096)
            assert chunk, f"the connection closed before the echo: {frame!r}"
            frame += chunk
        assert frame[: 2 + len(payload)] == bytes([0x81, len(payload)]) + payload


def test_an_event_stream_arrives_at_once_filtered_and_streams(proxy: Proxy) -> None:
    # The fixture sends an event every quarter second for a minute: the head and the first event
    # must arrive while it streams, and the next ones as they are sent, not in one buffer at the
    # end.
    with proxy.tls(GAME_HOST) as sock:
        started = time.monotonic()
        sock.sendall(f"GET /events HTTP/1.1\r\nHost: {GAME_HOST}\r\n\r\n".encode())
        status, cookies, body = _head(sock)
        assert (status, cookies) == (200, GAME_OWN)
        # The head's arrival first: the first event may come in the same read.
        arrivals = [time.monotonic() - started]
        while body.count(b"data: ") < 3:
            chunk = sock.recv(4096)
            assert chunk, f"the stream ended: {body!r}"
            body += chunk
            arrivals.append(time.monotonic() - started)
        assert b"data: 1\n\n" in body and b"data: 3\n\n" in body
        assert arrivals[0] < 2, arrivals
        assert arrivals[-1] - arrivals[0] >= 0.3, arrivals


def test_game_mode_strips_the_framework_cookies_and_filters_set_cookie(proxy: Proxy) -> None:
    status, cookies, body = proxy.get(
        GAME_HOST, "/play", cookie=f"{SESSION}=jwt; game=abc; {PRESESSION}=pre"
    )
    assert (status, cookies) == (200, GAME_OWN)
    assert json.loads(body) == {"cookie": ["game=abc"]}


def test_framework_mode_leaves_the_frameworks_cookies_alone(proxy: Proxy) -> None:
    sent = f"{SESSION}=jwt; {PRESESSION}=pre"
    status, cookies, body = proxy.get(FRAMEWORK_HOST, "/api/v1/auth/session", cookie=sent)
    assert (status, cookies) == (200, PLANTED)
    assert json.loads(body) == {"cookie": [sent]}


@pytest.mark.parametrize("host", [GAME_HOST, FRAMEWORK_HOST])
@pytest.mark.parametrize(
    "path",
    [
        "/internal/health",
        "/INTERNAL/status",
        "/%69nternal/provision",
        "/%2569nternal/teardown",
        "/%5cinternal/health",
        "/game/%2e%2e/internal/health",
        "/game/%00",
    ],
)
def test_internal_is_refused_on_both_modes_before_the_game(
    proxy: Proxy, host: str, path: str
) -> None:
    status, _, _ = proxy.get(host, path)
    assert status == 404
    assert [line for line in proxy.seen() if "nternal" in line or "%00" in line] == []


def test_an_instance_without_a_mode_serves_nothing(proxy: Proxy) -> None:
    # No default mode: Traefik refuses to build the router, and its host is not served.
    status, _, _ = proxy.get(UNCONFIGURED_HOST, "/unconfigured")
    assert status == 404
    assert [line for line in proxy.seen() if "/unconfigured" in line] == []
    assert f"{UNCONFIGURED}@http: mode must be" in proxy.errors()


def test_forward_auth_is_asked_about_the_routed_host_and_uri_never_the_clients(
    proxy: Proxy,
) -> None:
    # Daniel's ruling (Task 8 Step 2). Two layers stand between a client's X-Forwarded-* and the
    # auth server: the entrypoint, which trusts no source and deletes them, and forwardAuth with
    # trustForwardHeader: false, which deletes them again and sets its own. This proves what the
    # two do together on the stack's own Traefik; each layer alone is bound in test_compose.py and
    # test_traefik_config.py. A probe value tells this request's line from every other.
    probe = secrets.token_hex(8)
    path = f"/routed/path?probe={probe}"

    status, _, _ = proxy.get(
        FORWARDED_HOST,
        path,
        headers={
            "X-Forwarded-Host": GAME_HOST,
            "X-Forwarded-Uri": f"/spoofed?probe={probe}",
        },
    )

    assert status == 200
    assert [line for line in proxy.auth_calls() if probe in line] == [
        f"AUTH host=[{FORWARDED_HOST}] uri=[{path}]"
    ]
