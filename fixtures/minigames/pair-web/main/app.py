"""H6 fixture: the main container of pair-web, a backend beside a frontend companion.

It speaks the SDK contract's lifecycle endpoints and nothing else. `/internal/health` is open;
`/internal/provision` needs the management credential, and sets a per-team marker in the
companion over the game network, authenticated by the peer credential. Both credentials are the
files the agent writes (orchestrator agent contract §4), never an environment variable. The
companion is reached under the alias `companion`, the manifest default.
"""

import hmac
import json
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COMPANION = "http://companion:8080/marker"


def secret(name: str) -> bytes:
    with open(f"/run/gameframework/{name}", "rb") as file:
        return file.read()


class Main(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/internal/health":
            self.reply(200, {"status": "ok"})
        else:
            self.reply(404, {})

    def do_POST(self) -> None:
        if self.path != "/internal/provision":
            return self.reply(404, {})
        presented = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(presented, b"Bearer " + secret("management-token")):
            return self.reply(401, {})
        team = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["team_id"]
        request = urllib.request.Request(
            COMPANION,
            data=team.encode(),
            headers={"Authorization": "Bearer " + secret("peer-token").decode()},
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=5).close()
        except Exception as error:
            return self.reply(502, {"error": f"{type(error).__name__}: {error}"})
        self.reply(200, {"team_id": team})


ThreadingHTTPServer(("0.0.0.0", 8080), Main).serve_forever()
