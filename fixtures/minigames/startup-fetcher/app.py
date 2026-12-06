"""H6 fixture: a minigame that reaches for the network before it serves anything.

SDK contract §4.1: a minigame has no network at start-up, so one that fetches an asset in its
entrypoint does not exit, it hangs: running, retrying, and never healthy. Every failed attempt is
written to /tmp/fetch.log so that a test can show the fixture really tried, and what it met.
The health endpoint is served only once a fetch succeeds.
"""

import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

# A name and a bare address: one stands for DNS, the other for a route.
TARGETS = ["http://example.com/", "http://1.1.1.1/"]


def reached() -> bool:
    for url in TARGETS:
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return True
        except Exception as error:
            with open("/tmp/fetch.log", "a") as log:
                log.write(f"{url}: {type(error).__name__}: {error}\n")
    return False


class Health(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        ok = self.path == "/internal/health"
        body = b'{"status": "ok"}' if ok else b"{}"
        self.send_response(200 if ok else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


while not reached():
    time.sleep(1)
HTTPServer(("0.0.0.0", 8080), Health).serve_forever()
