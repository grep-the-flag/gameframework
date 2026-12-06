"""H6 fixture: the companion of pair-web, a frontend.

It serves a page, and keeps the per-team markers its main container sets. Setting one needs the
peer credential, a file the agent writes into both containers; reading one is open, like the page.
"""

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MARKERS: dict[str, str] = {}


def secret(name: str) -> bytes:
    with open(f"/run/gameframework/{name}", "rb") as file:
        return file.read()


class Companion(BaseHTTPRequestHandler):
    def reply(self, status: int, body: str) -> None:
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/":
            self.reply(200, "pair-web")
        elif self.path.startswith("/marker/") and self.path[8:] in MARKERS:
            self.reply(200, MARKERS[self.path[8:]])
        else:
            self.reply(404, "")

    def do_POST(self) -> None:
        if self.path != "/marker":
            return self.reply(404, "")
        presented = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(presented, b"Bearer " + secret("peer-token")):
            return self.reply(401, "")
        team = self.rfile.read(int(self.headers["Content-Length"])).decode()
        MARKERS[team] = f"marked:{team}"
        self.reply(200, MARKERS[team])


ThreadingHTTPServer(("0.0.0.0", 8080), Companion).serve_forever()
