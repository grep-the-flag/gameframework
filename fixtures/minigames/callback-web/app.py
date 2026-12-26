"""H4 fixture: a single-container `solve_mode: callback` game that speaks the whole lifecycle of SDK
contract §4 and reports a solve by calling the callback it was handed (§4.3, §5.3).

`/internal/health` is open. Every other `/internal/` path needs the management credential — the
file the agent writes (orchestrator agent contract §4), compared in constant time. The player
surface is `GET /`, on the same port: a page the proxy forwards for the team that holds an active
challenge, and for no one else.

Provision checks the body against §4.3 and answers `400` for one the framework should not have
sent — above all one without the `callback` object, whose `url` must be the callback ingress
(`http://callback.<event domain>/api/v1/callback/solved`, plain HTTP) and whose `token` must look
like a token. The callback is kept per team **beyond the team's teardown**, which a real game does
not do: here it is what lets a test show the framework's answer to a report made after the team
was torn down.

Two management-authenticated test hooks stand in for the game noticing a win:

- `POST /internal/test/fire?team_id=<id>&mode=read`: POST the kept token to the kept URL with
  `urllib`, plain HTTP, and answer the status and body the framework gave.
- `...&mode=drop`: send the same request and read nothing of the answer — the response a game
  never saw — then close the connection.

Two more hold a provision until a test releases it (M4 Task 16: the page's "being prepared" must be
observed): `POST /internal/test/hold` makes every provision that follows answer `provisioning` on
`/internal/status` and nothing else, and `POST /internal/test/release` ends the hold and the state
of every team held by it. The report is held the same way by its nature: it leaves when a test fires
it.

`GET /internal/test/state` answers what the image holds for TLS (the number of CA certificates the
default context loads) and, per team, the callback's URL and whether a token was received: never
the token itself. Nothing is ever logged but the endpoint, the team and the status: no token, no
credential.
"""

import hmac
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import ParseResult, parse_qs, urlparse

HANDLE = re.compile(r"^[a-z][a-z0-9-]{1,27}$")
TEAMS: dict[str, dict] = {}
# Kept past teardown, for the test hooks only.
CALLBACKS: dict[str, dict] = {}
# Whether provisions that follow are held, and the teams that one holds.
HOLD = {"on": False}
HELD: set[str] = set()


def token() -> bytes:
    with open("/run/gameframework/management-token", "rb") as file:
        return file.read().strip()


def valid_callback(callback: object) -> bool:
    if not isinstance(callback, dict):
        return False
    url, jwt = callback.get("url"), callback.get("token")
    return (
        isinstance(url, str)
        and url.startswith("http://callback.")
        and url.endswith("/api/v1/callback/solved")
        and isinstance(jwt, str)
        and jwt.count(".") == 2
    )


def valid(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    try:
        uuid.UUID(body["team_id"])
        players = body["players"]
        return (
            isinstance(body["team_handle"], str)
            and isinstance(players, list)
            and all(HANDLE.match(p["handle"]) and uuid.UUID(p["user_id"]) for p in players)
            and body["rewards"] == {}
            and valid_callback(body.get("callback"))
        )
    except (KeyError, TypeError, ValueError):
        return False


def fire_read(callback: dict) -> dict:
    request = urllib.request.Request(
        callback["url"],
        data=json.dumps({"token": callback["token"]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return {"status": response.status, "body": json.loads(response.read())}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "body": json.loads(error.read() or b"null")}


def fire_drop(callback: dict) -> dict:
    url = urlparse(callback["url"])
    payload = json.dumps({"token": callback["token"]}).encode()
    head = (
        f"POST {url.path} HTTP/1.1\r\nHost: {url.netloc}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection((url.hostname, url.port or 80), timeout=15) as connection:
        connection.sendall(head + payload)
        # The answer is never read: long enough for the framework to have received, solved and
        # answered, and the answer is lost on the floor.
        time.sleep(1.5)
    return {"sent": True}


class Game(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict | None, team: str = "-", note: str = "") -> None:
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        print(
            f"callback-web {urlparse(self.path).path} team={team} status={status}{note}",
            flush=True,
        )

    def authorized(self) -> bool:
        presented = self.headers.get("Authorization", "").encode()
        return hmac.compare_digest(presented, b"Bearer " + token())

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/":
            payload = b"callback-web"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if url.path == "/internal/health":
            return self.reply(200, {"status": "ok"})
        if url.path not in ("/internal/status", "/internal/test/state"):
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        if url.path == "/internal/test/state":
            stats = ssl.create_default_context().cert_store_stats()
            kept = {
                team: {"url": c["url"], "token_received": bool(c["token"])}
                for team, c in CALLBACKS.items()
            }
            return self.reply(200, {"ca_certificates": stats["x509_ca"], "callbacks": kept})
        team = parse_qs(url.query).get("team_id", [None])[0]
        if team is None:
            teams = [
                {"team_id": t, "state": "provisioning" if t in HELD else "ready"} for t in TEAMS
            ]
            return self.reply(200, {"state": "ok", "teams": teams})
        if team not in TEAMS:
            return self.reply(404, None, team)
        state = "provisioning" if team in HELD else "ready"
        self.reply(200, {"team_id": team, "state": state}, team)

    def do_POST(self) -> None:
        url = urlparse(self.path)
        if url.path == "/internal/test/fire":
            return self.fire(url)
        if url.path in ("/internal/test/hold", "/internal/test/release"):
            if not self.authorized():
                return self.reply(401, None)
            HOLD["on"] = url.path.endswith("/hold")
            if not HOLD["on"]:
                HELD.clear()
            return self.reply(200, {"hold": HOLD["on"]})
        if url.path not in ("/internal/provision", "/internal/teardown"):
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        except ValueError:
            return self.reply(400, None)
        if url.path == "/internal/teardown":
            team = str(body.get("team_id"))
            TEAMS.pop(team, None)
            HELD.discard(team)
            return self.reply(200, {"state": "removed"}, team)
        if not valid(body):
            return self.reply(400, None)
        team = body["team_id"]
        TEAMS[team] = {"handle": body["team_handle"], "players": len(body["players"])}
        CALLBACKS[team] = body["callback"]
        if HOLD["on"]:
            HELD.add(team)
        self.reply(202, {"state": "provisioning"}, team)

    def fire(self, url: ParseResult) -> None:
        if not self.authorized():
            return self.reply(401, None)
        query = parse_qs(url.query)
        team = query.get("team_id", [""])[0]
        mode = query.get("mode", ["read"])[0]
        callback = CALLBACKS.get(team)
        if callback is None or mode not in ("read", "drop"):
            return self.reply(404, None, team)
        answer = fire_read(callback) if mode == "read" else fire_drop(callback)
        self.reply(200, answer, team, note=f" fired={mode} answered={answer.get('status', '-')}")


ThreadingHTTPServer(("0.0.0.0", 8080), Game).serve_forever()
