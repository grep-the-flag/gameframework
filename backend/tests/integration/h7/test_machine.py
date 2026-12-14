"""The players' machine behaves as a browser on the players' network does. The script itself runs
here, as a process of its own, and the edge is a small TLS server on this computer: what it was
asked, under which name and with which cookies, is what it answers."""

import base64
import datetime
import json
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

SCRIPT = Path(__file__).parent / "machine.py"
DOMAIN = "event.test"
SESSION = "__Secure-gf_session=abc; Domain=.event.test; Path=/; Secure; HttpOnly; SameSite=Lax"
PRESESSION = "__Host-gf_presession=xyz; Path=/; Secure; HttpOnly; SameSite=Lax"


class Edge(BaseHTTPRequestHandler):
    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        seen = {
            "method": self.command,
            "path": self.path,
            "host": self.headers["Host"],
            "sni": getattr(self.connection, "asked_for", None),
            "cookies": sorted((self.headers.get("Cookie") or "").split("; ")),
            "type": self.headers.get("Content-Type"),
            "body": base64.b64encode(body).decode(),
        }
        self.send_response({"/away": 302, "/refused": 409}.get(self.path, 200))
        if self.path == "/away":
            self.send_header("Location", "/elsewhere")
        if self.path == "/login":
            self.send_header("Set-Cookie", SESSION)
            self.send_header("Set-Cookie", PRESESSION)
        self.end_headers()
        self.wfile.write(json.dumps(seen).encode())

    do_GET = do_POST = _answer

    def log_message(self, format: str, *args: object) -> None:
        pass


def certificate(directory: Path) -> Path:
    key, name = (
        generate_private_key(SECP256R1()),
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "nobody asked for this name")]),
    )
    now = datetime.datetime.now(datetime.UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, SHA256())
    )
    path = directory / "edge.pem"
    path.write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        + made.public_bytes(Encoding.PEM)
    )
    return path


@pytest.fixture(scope="module")
def port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate(tmp_path_factory.mktemp("edge")))

    def asked(connection: Any, name: str | None, _: ssl.SSLContext) -> None:
        connection.asked_for = name

    context.sni_callback = asked
    server = ThreadingHTTPServer(("127.0.0.1", 0), Edge)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


class Browser:
    def __init__(self, port: int) -> None:
        self.port = port
        self.process = subprocess.Popen(
            [sys.executable, "-u", str(SCRIPT), DOMAIN, "127.0.0.1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )  # fmt: skip

    def ask(self, url: str, method: str = "GET", **more: Any) -> dict[str, Any]:
        assert self.process.stdin is not None and self.process.stdout is not None
        asked = {"method": method, "url": url.replace("PORT", str(self.port)), **more}
        self.process.stdin.write(json.dumps(asked) + "\n")
        self.process.stdin.flush()
        answer: dict[str, Any] = json.loads(self.process.stdout.readline())
        return answer

    def seen(self, url: str, method: str = "GET", **more: Any) -> dict[str, Any]:
        """What the edge was asked."""
        seen: dict[str, Any] = json.loads(base64.b64decode(self.ask(url, method, **more)["body"]))
        return seen


@pytest.fixture
def browser(port: int) -> Iterator[Browser]:
    opened = Browser(port)
    yield opened
    opened.process.kill()
    opened.process.wait()


def test_every_name_of_the_event_is_the_edge_and_the_edge_is_told_which(browser: Browser) -> None:
    """No name of these resolves here: an installation's wildcard entry does that."""
    for name in ("app.event.test", "a-cabin.event.test"):
        seen = browser.seen(f"https://{name}:PORT/somewhere?x=1")
        assert (seen["sni"], seen["path"]) == (name, "/somewhere?x=1")
        assert seen["host"] == f"{name}:{browser.port}"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org:PORT/",
        "https://event.test.example.org:PORT/",
        "https://notevent.test:PORT/",
        "http://app.event.test:PORT/",
    ],
)
def test_any_other_name_and_plain_http_is_asked_of_nobody(browser: Browser, url: str) -> None:
    assert browser.ask(url) == {"error": "not a page of this event"}


def test_the_session_goes_to_every_page_of_the_event_and_a_host_cookie_to_its_own_alone(
    browser: Browser,
) -> None:
    browser.ask("https://app.event.test:PORT/login", "POST")

    app = browser.seen("https://app.event.test:PORT/")
    game = browser.seen("https://ahab.event.test:PORT/")

    assert app["cookies"] == ["__Host-gf_presession=xyz", "__Secure-gf_session=abc"]
    assert game["cookies"] == ["__Secure-gf_session=abc"]


def test_two_people_share_no_session(browser: Browser, port: int) -> None:
    browser.ask("https://app.event.test:PORT/login", "POST")
    somebody_else = Browser(port)
    try:
        assert somebody_else.seen("https://app.event.test:PORT/")["cookies"] == [""]
    finally:
        somebody_else.process.kill()
        somebody_else.process.wait()


def test_headers_and_body_arrive_as_they_were_given(browser: Browser) -> None:
    body = "Schlüssel\n".encode()

    seen = browser.seen(
        "https://app.event.test:PORT/", "POST",
        headers={"Content-Type": "application/x-test"}, body=base64.b64encode(body).decode(),
    )  # fmt: skip

    assert (seen["method"], seen["type"]) == ("POST", "application/x-test")
    assert base64.b64decode(seen["body"]) == body


def test_a_refusal_and_a_redirect_are_answers_like_any_other(browser: Browser) -> None:
    assert browser.ask("https://app.event.test:PORT/refused")["status"] == 409
    away = browser.ask("https://app.event.test:PORT/away")
    assert away["status"] == 302
    assert ["Location", "/elsewhere"] in away["headers"]


def test_an_edge_that_does_not_answer_is_said_and_the_next_request_goes_out(
    browser: Browser,
) -> None:
    """`start` replaces the proxy: for a moment nobody is there."""
    assert "refused" in browser.ask("https://app.event.test:1/")["error"]
    assert browser.ask("https://app.event.test:PORT/")["status"] == 200
