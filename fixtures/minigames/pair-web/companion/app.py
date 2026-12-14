"""H6 fixture: the companion of pair-web, a frontend.

It serves a page, and keeps the per-team markers its main container sets, in memory: a companion
that is restarted comes back without them. Setting or removing one needs the peer credential, a
file the agent writes into both containers; reading them is open, like the page.

`/whoami` asks the main container's and passes the caller's `X-Team-Id` on, if the caller is the
proxy: an address in `proxy-subnets` (SDK contract §4.1).
"""

import hmac
import ipaddress
import json
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MARKERS: dict[str, str] = {}


def secret(name: str) -> bytes:
    with open(f"/run/gameframework/{name}", "rb") as file:
        return file.read()


def is_the_proxy(address: str) -> bool:
    with open("/run/gameframework/proxy-subnets") as file:
        ranges = [ipaddress.ip_network(line) for line in file.read().split()]
    return any(ipaddress.ip_address(address) in known for known in ranges)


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
        elif self.path == "/whoami":
            team = self.headers.get("X-Team-Id")
            known = team is not None and is_the_proxy(self.client_address[0])
            request = urllib.request.Request(
                "http://main:8080/whoami", headers={"X-Team-Id": team} if known else {}
            )
            with urllib.request.urlopen(request, timeout=5) as answer:
                self.reply(200, answer.read().decode())
        elif self.path == "/markers":
            self.reply(200, json.dumps(sorted(MARKERS)))
        elif self.path.startswith("/marker/") and self.path[8:] in MARKERS:
            self.reply(200, MARKERS[self.path[8:]])
        else:
            self.reply(404, "")

    def do_DELETE(self) -> None:
        if not self.path.startswith("/marker/"):
            return self.reply(404, "")
        presented = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(presented, b"Bearer " + secret("peer-token").strip()):
            return self.reply(401, "")
        MARKERS.pop(self.path[8:], None)
        self.reply(200, "")

    def do_POST(self) -> None:
        if self.path != "/marker":
            return self.reply(404, "")
        presented = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(presented, b"Bearer " + secret("peer-token").strip()):
            return self.reply(401, "")
        team = self.rfile.read(int(self.headers["Content-Length"])).decode()
        MARKERS[team] = f"marked:{team}"
        self.reply(200, MARKERS[team])


ThreadingHTTPServer(("0.0.0.0", 8080), Companion).serve_forever()
