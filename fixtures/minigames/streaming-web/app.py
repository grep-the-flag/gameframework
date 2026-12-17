"""Fixture: a web surface that streams, for the owned proxy plugin (ADR-0008 rules 2, 5 and 6;
M3-Task-Plan.md Task 7).

Every response a game can give through the proxy, each one planting a parent-domain cookie and a
forged framework cookie beside the game's own host-only one, so a test sees what the plugin lets
through on each path:

- GET /ws: an upgrade to a WebSocket that echoes every frame — the 101 head is written straight
  onto the connection, which is where the proxy writes it too;
- GET /events: server-sent events, one every quarter second, until the client goes;
- GET /headers: every request header that arrived, name and value in order, as JSON — what the
  proxy-hygiene suite (M3 Task 8 Step 3) reads to show what reached the game — with a forged
  pre-session cookie and a forged session binding planted beside the others;
- GET /plant?value=<v>&path=<p>&above=<n>[&later=1]: a page whose script plants a cookie of the
  session's name, `__Secure-gf_session=<v>`, for the parent domain <n> labels above its own host,
  at Path <p>, through `document.cookie` — at once, or with `later` when its `plant()` is called:
  the client-side half of cookie planting, which no proxy rule can see (ADR-0007; M3 Task 8
  Step 3);
- GET /clear-site-data: a page answered with `Clear-Site-Data: "cookies"`, which clears the
  cookies of the whole site, the framework's session included (M3 Task 20, E-b-1);
- every other path: the Cookie fields that arrived, as JSON.

It is also enough of a game to be started (SDK contract §4), for the browser case that moves a
team on to it (M3 Task 20, item (l)): POST /internal/provision holds the team, GET
/internal/status answers it, or without a team the list of them, POST /internal/teardown drops
it. It checks no credential: what these suites ask of it is what the proxy lets through. Any
other POST is answered like any other path, and /ws takes a query, by which a test tells one
handshake from another.

Every request is logged to stdout, so a test can show what never reached the game.
"""

import base64
import hashlib
import json
import struct
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import BinaryIO
from urllib.parse import parse_qs, urlsplit

# RFC 6455 §1.3.
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CLOSE = 0x8
TEAMS: set[str] = set()
SET_COOKIES = [
    "planted=1; Domain=.event.example.com; Path=/",
    "__Secure-gf_session=forged; Path=/; Secure; HttpOnly",
    "game=1; Path=/",
]
HEADERS_SET_COOKIES = [
    *SET_COOKIES,
    "__Host-gf_presession=forged; Path=/; Secure",
    "__Host-gf_binding=forged; Path=/; Secure",
]
# The value and the Path come from the query string; the parent domain is the page's own host with
# `above` labels taken off its front. With `later` the page plants when told to: a page loaded
# while the player held a session, and still open after they logged out.
PLANT = b"""<!doctype html>
<title>plant</title>
<script>
const query = new URLSearchParams(location.search);
function plant() {
  const parent = location.hostname.split(".").slice(Number(query.get("above"))).join(".");
  document.cookie = "__Secure-gf_session=" + query.get("value") + "; Domain=" + parent
    + "; Path=" + query.get("path") + "; Secure; SameSite=Lax";
}
if (!query.has("later")) plant();
</script>
"""


def read_exactly(stream: BinaryIO, size: int) -> bytes | None:
    data = stream.read(size)
    return data if len(data) == size else None


def read_frame(stream: BinaryIO) -> tuple[int, bytes] | None:
    head = read_exactly(stream, 2)
    if head is None:
        return None
    opcode, length = head[0] & 0x0F, head[1] & 0x7F
    if length in (126, 127):
        size = 2 if length == 126 else 8
        extended = read_exactly(stream, size)
        if extended is None:
            return None
        (length,) = struct.unpack(">H" if size == 2 else ">Q", extended)
    mask = read_exactly(stream, 4) if head[1] & 0x80 else b"\0\0\0\0"
    payload = read_exactly(stream, length)
    if mask is None or payload is None:
        return None
    return opcode, bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))


def write_frame(stream: BinaryIO, opcode: int, payload: bytes) -> None:
    head = bytes([0x80 | opcode])
    if len(payload) < 126:
        head += bytes([len(payload)])
    elif len(payload) < 1 << 16:
        head += bytes([126]) + struct.pack(">H", len(payload))
    else:
        head += bytes([127]) + struct.pack(">Q", len(payload))
    stream.write(head + payload)
    stream.flush()


class Surface(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        print(f"{self.command} {self.path}", flush=True)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/ws":
            self.websocket()
        elif self.path == "/events":
            self.events()
        elif self.path == "/headers":
            self.headers_seen()
        elif self.path.startswith("/plant?"):
            self.plant()
        elif self.path == "/clear-site-data":
            self.clear_site_data()
        elif url.path == "/internal/status":
            self.status(parse_qs(url.query).get("team_id", [None])[0])
        else:
            self.cookies()

    def do_POST(self) -> None:
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/internal/provision":
            TEAMS.add(str(json.loads(sent)["team_id"]))
            self.answer(202, {"state": "provisioning"})
        elif self.path == "/internal/teardown":
            TEAMS.discard(str(json.loads(sent)["team_id"]))
            self.answer(200, {"state": "removed"})
        else:
            self.cookies()

    def answer(self, status: int, body: dict[str, object]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def status(self, team: str | None) -> None:
        if team is None:
            teams = [{"team_id": held, "state": "ready"} for held in sorted(TEAMS)]
            self.answer(200, {"state": "ok", "teams": teams})
        elif team in TEAMS:
            self.answer(200, {"team_id": team, "state": "ready"})
        else:
            self.answer(404, {})

    def clear_site_data(self) -> None:
        page = b"<!doctype html><title>cleared</title>"
        self.send_response(200)
        self.send_header("Clear-Site-Data", '"cookies"')
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def cookies(self) -> None:
        body = json.dumps({"cookie": self.headers.get_all("Cookie") or []}).encode()
        self.send_response(200)
        for value in SET_COOKIES:
            self.send_header("Set-Cookie", value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def headers_seen(self) -> None:
        body = json.dumps({"headers": [[name, value] for name, value in self.headers.items()]})
        self.send_response(200)
        for value in HEADERS_SET_COOKIES:
            self.send_header("Set-Cookie", value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def plant(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(PLANT)))
        self.end_headers()
        self.wfile.write(PLANT)

    def events(self) -> None:
        self.send_response(200)
        for value in SET_COOKIES:
            self.send_header("Set-Cookie", value)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for event in range(1, 241):
                self.wfile.write(f"data: {event}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.25)
        except OSError:
            return

    def websocket(self) -> None:
        self.log_request(101)
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1((key + WEBSOCKET_GUID).encode()).digest())
        head = [
            "HTTP/1.1 101 Switching Protocols",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Accept: {accept.decode()}",
            *(f"Set-Cookie: {value}" for value in SET_COOKIES),
        ]
        self.wfile.write(("\r\n".join(head) + "\r\n\r\n").encode())
        self.wfile.flush()
        self.close_connection = True
        while (frame := read_frame(self.rfile)) is not None:
            opcode, payload = frame
            write_frame(self.wfile, opcode, payload)
            if opcode == CLOSE:
                return


ThreadingHTTPServer(("0.0.0.0", 8000), Surface).serve_forever()
