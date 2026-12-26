"""H4/H6 fixture: a single-container flag game that speaks the whole lifecycle of SDK contract §4.

`/internal/health` is open. `/internal/provision`, `/internal/status` and `/internal/teardown` need
the management credential — the file the agent writes (orchestrator agent contract §4), compared in
constant time. Per-team state is a dict in memory, so a restart of the container is a game that
came back without its teams: the `404` on status that the framework's sweep acts on.

Provision checks the body it receives against §4.3 — the ids, the handles, the produced flag a flag
game embeds — and answers `400` for a body the framework should not have sent, so that what a
test shows over this fixture is the real wire. One team handle is scripted to fail its first
provision with a `422` (a permanent refusal) and to succeed afterwards: the provision failure of
Step 5, and the manual retry that clears it.

A switch refuses every provision with the same `422` for as long as a test has it armed (M4 Task 16,
PLAN-026): `POST /internal/test/refuse` arms it and `POST /internal/test/accept` lifts it. A team
created through the public routes has a handle nobody chose, so no scripted handle can fail it; the
switch does, and the scripted `team-fail` keeps failing its first provision as before.

`POST /internal/test/flag?team_id=` answers the flag a provisioned team was given, to the management
credential alone, so that a browser test can type it (M4 Task 17); teardown forgets both together.

Every lifecycle call is logged to stdout as `lifecycle <endpoint> team=<id> status=<code>`: never a
credential, never a reward value.
"""

import hmac
import json
import re
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

FAILS_ONCE = "team-fail"
HANDLE = re.compile(r"^[a-z][a-z0-9-]{1,27}$")
TEAMS: dict[str, dict] = {}
FAILED: set[str] = set()
SWITCH = {"refuse": False}


def token() -> bytes:
    with open("/run/gameframework/management-token", "rb") as file:
        return file.read().strip()


def valid(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    try:
        uuid.UUID(body["team_id"])
        players = body["players"]
        flag = body["rewards"]["flag"]
        return (
            isinstance(body["team_handle"], str)
            and isinstance(players, list)
            and all(HANDLE.match(p["handle"]) and uuid.UUID(p["user_id"]) for p in players)
            and flag["type"] == "token"
            and flag["direction"] == "produces"
            and isinstance(flag["value"], str)
            and len(flag["value"]) > 0
            and "callback" not in body
            and "team_name" not in body
        )
    except (KeyError, TypeError, ValueError):
        return False


class Game(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict | None, team: str = "-") -> None:
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        print(f"lifecycle {urlparse(self.path).path} team={team} status={status}", flush=True)

    def authorized(self) -> bool:
        presented = self.headers.get("Authorization", "").encode()
        return hmac.compare_digest(presented, b"Bearer " + token())

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/internal/health":
            return self.reply(200, {"status": "ok"})
        if url.path != "/internal/status":
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        team = parse_qs(url.query).get("team_id", [None])[0]
        if team is None:
            teams = [{"team_id": t, "state": "ready"} for t in TEAMS]
            return self.reply(200, {"state": "ok", "teams": teams})
        if team not in TEAMS:
            return self.reply(404, None, team)
        self.reply(200, {"team_id": team, "state": "ready"}, team)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path in ("/internal/test/refuse", "/internal/test/accept"):
            if not self.authorized():
                return self.reply(401, None)
            SWITCH["refuse"] = path.endswith("/refuse")
            return self.reply(200, {"refuse": SWITCH["refuse"]})
        if path == "/internal/test/flag":
            if not self.authorized():
                return self.reply(401, None)
            team = parse_qs(urlparse(self.path).query).get("team_id", [""])[0]
            if team not in TEAMS:
                return self.reply(404, None, team)
            return self.reply(200, {"flag": TEAMS[team]["flag"]}, team)
        if path not in ("/internal/provision", "/internal/teardown"):
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        except ValueError:
            return self.reply(400, None)
        if path == "/internal/teardown":
            team = str(body.get("team_id"))
            TEAMS.pop(team, None)
            return self.reply(200, {"state": "removed"}, team)
        if not valid(body):
            return self.reply(400, None)
        team = body["team_id"]
        if SWITCH["refuse"]:
            return self.reply(422, None, team)
        if body["team_handle"] == FAILS_ONCE and team not in FAILED:
            FAILED.add(team)
            return self.reply(422, None, team)
        TEAMS[team] = {
            "handle": body["team_handle"],
            "players": len(body["players"]),
            "flag": body["rewards"]["flag"]["value"],
        }
        self.reply(202, {"state": "provisioning"}, team)


ThreadingHTTPServer(("0.0.0.0", 8080), Game).serve_forever()
