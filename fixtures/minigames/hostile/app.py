"""H6 fixture: the containers the isolation suites stand in, and the far ends they talk to. It
attacks nothing by itself: the suites run their probes in it, with its own rights.

One image, three roles, told apart by the credential files the agent wrote (orchestrator agent
contract §4):

- `management-token` and `peer-token`: the main container of a pair, its web surface on 8080;
- `peer-token` alone: its companion, a TCP port on 9001;
- `management-token` alone: a game of one container, the lifecycle on 8080, a TCP port on 9002.

Without either file it ends: a container nobody gave a credential is a failed deploy and no role.

A main container speaks the lifecycle of SDK contract §4, with its teams in memory. `GET /act` acts
for the team in `X-Team-Id` if the request comes from the container's own proxy attachment, an
address in `proxy-subnets`, and for nobody otherwise: this game declares `tcp_ports`, so nothing
that arrives over the game network is believed (SDK contract §4.1). It answers the team it acted
for, the header it was sent and the address it saw; `GET /acted` answers for whom it has acted.
`GET /stream` sends that team numbered events until the team is torn down, which ends what is open
of it as well as what comes next (SDK contract §4.5); a team it does not hold gets none.

Every answer names the container, its role and the port, so that one from the wrong end shows. It
ends on SIGTERM at once: as process 1 it would not otherwise.
"""

import hmac
import ipaddress
import json
import signal
import socket
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

RUN = Path("/run/gameframework")
ROLES = {
    frozenset({"management-token", "peer-token"}): ("main", None),
    frozenset({"peer-token"}): ("companion", 9001),
    frozenset({"management-token"}): ("single", 9002),
}
HTTP_PORT = 8080
EVENT_SECONDS = 0.25
# Each team it holds, and what is set once it no longer does.
TEAMS: dict[str, threading.Event] = {}
ACTED: list[str] = []


def credentials() -> frozenset[str]:
    return frozenset(
        name for name in ("management-token", "peer-token") if (RUN / name).exists()
    )


ROLE, TCP_PORT = ROLES.get(credentials(), ("nobody", None))


def me(port: int) -> dict[str, object]:
    # The runtime gives a container its own id as its hostname.
    return {"container": socket.gethostname(), "role": ROLE, "port": port}


def from_the_proxy(address: str) -> bool:
    try:
        ranges = (RUN / "proxy-subnets").read_text().split()
    except FileNotFoundError:
        return False
    return any(ipaddress.ip_address(address) in ipaddress.ip_network(known) for known in ranges)


class Dialled(socketserver.BaseRequestHandler):
    """Says who it is, and then back whatever it hears."""

    def handle(self) -> None:
        self.request.sendall(json.dumps(me(self.server.server_address[1])).encode() + b"\n")
        while heard := self.request.recv(4096):
            self.request.sendall(heard)


class Game(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict | None = None) -> None:
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def authorized(self) -> bool:
        presented = self.headers.get("Authorization", "").encode()
        token = (RUN / "management-token").read_bytes().strip()
        return hmac.compare_digest(presented, b"Bearer " + token)

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/internal/health":
            return self.reply(200, {"status": "ok"})
        if url.path == "/act":
            return self.act()
        if url.path == "/stream":
            return self.stream()
        if url.path == "/acted":
            return self.reply(200, {**me(HTTP_PORT), "acted": ACTED})
        if url.path != "/internal/status":
            return self.reply(404)
        if not self.authorized():
            return self.reply(401)
        team = parse_qs(url.query).get("team_id", [None])[0]
        if team is None:
            ready = [{"team_id": known, "state": "ready"} for known in sorted(TEAMS)]
            return self.reply(200, {"state": "ok", "teams": ready})
        if team not in TEAMS:
            return self.reply(404)
        self.reply(200, {"team_id": team, "state": "ready"})

    def team(self) -> str | None:
        """Whom the request is for, where that can be believed."""
        return self.headers.get("X-Team-Id") if from_the_proxy(self.client_address[0]) else None

    def act(self) -> None:
        team, claimed = self.team(), self.headers.get("X-Team-Id")
        if team is not None:
            ACTED.append(team)
        seen = {"team": team, "claimed": claimed, "source": self.client_address[0]}
        self.reply(200, {**me(HTTP_PORT), **seen})

    def stream(self) -> None:
        removed = TEAMS.get(self.team() or "")
        if removed is None:
            return self.reply(403)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        number = 0
        while not removed.wait(EVENT_SECONDS):
            number += 1
            self.wfile.write(f"data: {number}\n\n".encode())

    def do_POST(self) -> None:
        if self.path not in ("/internal/provision", "/internal/teardown"):
            return self.reply(404)
        if not self.authorized():
            return self.reply(401)
        team = str(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["team_id"])
        if self.path == "/internal/teardown":
            if removed := TEAMS.pop(team, None):
                removed.set()
            return self.reply(200, {"state": "removed"})
        TEAMS.setdefault(team, threading.Event())
        self.reply(202, {"state": "provisioning"})


def main() -> None:
    if ROLE == "nobody":
        sys.exit("no credential file: nobody deployed this")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    servers: list[socketserver.BaseServer] = []
    if TCP_PORT is not None:
        servers.append(socketserver.ThreadingTCPServer(("0.0.0.0", TCP_PORT), Dialled))
    if ROLE != "companion":
        servers.append(ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Game))
    for server in servers:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Event().wait()


main()
