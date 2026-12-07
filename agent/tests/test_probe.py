"""The agent's own probes of the proxy (contract §5.6, steps 2 and 3), against real sockets on this
machine's loopback: the ping is an HTTP `GET /ping` answered `200`, and an entrypoint is bound when
a TCP connect to it is accepted. Inside the stack the same prober runs in the agent's container
over the probe network (backend/tests/stack/test_edge_proxy.py)."""

import http.server
import socket
import threading
import time
from collections.abc import Iterator

import pytest

from gfagent.probe import SocketProber

LOOPBACK = "127.0.0.1"


class _Handler(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        status = self.status if self.path == "/ping" else 404
        self.send_response(status)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


def _serve(status: int) -> Iterator[int]:
    handler = type("Handler", (_Handler,), {"status": status})
    server = http.server.ThreadingHTTPServer((LOOPBACK, 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def answering() -> Iterator[int]:
    yield from _serve(200)


@pytest.fixture
def refusing() -> Iterator[int]:
    yield from _serve(503)


@pytest.fixture
def silent() -> Iterator[int]:
    # Accepts the connection and never answers.
    listener = socket.socket()
    listener.bind((LOOPBACK, 0))
    listener.listen()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()


@pytest.fixture
def closed() -> int:
    # A port nothing listens on: asked of the kernel, then let go.
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def test_a_ping_answered_200_is_healthy(answering: int) -> None:
    assert SocketProber(timeout=2.0).ping(LOOPBACK, answering) is True


def test_a_ping_answered_otherwise_is_not(refusing: int) -> None:
    assert SocketProber(timeout=2.0).ping(LOOPBACK, refusing) is False


def test_no_listener_is_no_ping(closed: int) -> None:
    assert SocketProber(timeout=2.0).ping(LOOPBACK, closed) is False


def test_a_listener_that_never_answers_is_no_ping_within_the_timeout(silent: int) -> None:
    started = time.monotonic()
    assert SocketProber(timeout=0.5).ping(LOOPBACK, silent) is False
    assert time.monotonic() - started < 2.0


def test_an_accepted_connect_is_bound(silent: int) -> None:
    assert SocketProber(timeout=2.0).connect(LOOPBACK, silent) is True


def test_a_refused_connect_is_missing(closed: int) -> None:
    assert SocketProber(timeout=2.0).connect(LOOPBACK, closed) is False
