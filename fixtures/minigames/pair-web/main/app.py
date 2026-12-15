"""H6 fixture: the main container of pair-web, a backend beside a frontend companion.

It speaks the SDK contract's lifecycle endpoints and nothing else. `/internal/health` is open;
`/internal/provision`, `/internal/status` and `/internal/teardown` need the management credential.
Provision sets a per-team marker in the companion over the game network, authenticated by the peer
credential; status answers `ready` only for a team whose marker the companion still holds, and
`404` for one it does not — a companion that was recreated and came back empty is the same repair
as a recreated main container (SDK contract §4.1); teardown removes the marker. Both credentials are the
files the agent writes (orchestrator agent contract §4), never an environment variable. The
companion is reached under the alias `companion`, the manifest default.

`/whoami` answers the team in `X-Team-Id` and the address the request came from. It believes the
header although it comes over the game network and not from the proxy: this game declares no
`tcp_ports`, so no player runs anything in the companion that relays it (SDK contract §4.1).
"""

import hmac
import json
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

COMPANION_BASE = "http://companion:8080"


def secret(name: str) -> bytes:
    with open(f"/run/gameframework/{name}", "rb") as file:
        return file.read()


class Main(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict | None) -> None:
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def authorized(self) -> bool:
        presented = self.headers.get("Authorization", "").encode()
        return hmac.compare_digest(presented, b"Bearer " + secret("management-token").strip())

    def companion(self, method: str, path: str, data: bytes | None = None) -> tuple[int, bytes]:
        request = urllib.request.Request(
            COMPANION_BASE + path,
            data=data,
            headers={"Authorization": "Bearer " + secret("peer-token").decode().strip()},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, answer.read()
        except urllib.error.HTTPError as error:
            return error.code, b""

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/internal/health":
            return self.reply(200, {"status": "ok"})
        if url.path == "/whoami":
            team = self.headers.get("X-Team-Id")
            return self.reply(200, {"team": team, "source": self.client_address[0]})
        if url.path != "/internal/status":
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        team = parse_qs(url.query).get("team_id", [None])[0]
        if team is None:
            _, listed = self.companion("GET", "/markers")
            teams = [{"team_id": t, "state": "ready"} for t in json.loads(listed)]
            return self.reply(200, {"state": "ok", "teams": teams})
        status, _ = self.companion("GET", f"/marker/{team}")
        if status != 200:
            return self.reply(404, None)
        self.reply(200, {"team_id": team, "state": "ready"})

    def do_POST(self) -> None:
        if self.path not in ("/internal/provision", "/internal/teardown"):
            return self.reply(404, None)
        if not self.authorized():
            return self.reply(401, None)
        team = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["team_id"]
        try:
            if self.path == "/internal/teardown":
                self.companion("DELETE", f"/marker/{team}")
                return self.reply(200, {"state": "removed"})
            status, _ = self.companion("POST", "/marker", team.encode())
        except Exception as error:
            return self.reply(502, {"error": f"{type(error).__name__}: {error}"})
        if status != 200:
            return self.reply(502, {"error": f"the companion answered {status}"})
        self.reply(202, {"state": "provisioning"})


ThreadingHTTPServer(("0.0.0.0", 8080), Main).serve_forever()
