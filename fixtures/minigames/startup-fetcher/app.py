"""H6 fixture: a minigame that reaches for the network before it serves anything.

SDK contract §4.1: a minigame has no network at start-up, so one that fetches an asset in its
entrypoint does not exit, it hangs: running, and never healthy. Every attempt is written to
/tmp/fetch.log so that a test can show that the fixture really tried, and what it met: `transport`
when nobody answered, `answer` when somebody did, with an error or a redirect as well. The health
endpoint is served as soon as there is an answer.

It asks for three rounds and then no more, and follows no redirect: what it sends out where there is
a network is two requests a round, and nothing else.
"""

import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

# A name and a bare address: one stands for DNS, the other for a route.
TARGETS = ["http://example.com/", "http://1.1.1.1/"]
ROUNDS = 3
LOG = "/tmp/fetch.log"


class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def note(url: str, outcome: str, met: str) -> None:
    with open(LOG, "a") as log:
        log.write(f"{url}: {outcome}: {met}\n")


def reached() -> bool:
    """One round: each target in turn, until one answers."""
    opener = urllib.request.build_opener(Stay)
    for url in TARGETS:
        try:
            with opener.open(url, timeout=2) as answer:
                note(url, "answer", str(answer.status))
            return True
        except urllib.error.HTTPError as error:
            note(url, "answer", str(error.code))
            return True
        except Exception as error:
            note(url, "transport", f"{type(error).__name__}: {error}")
    return False


def fetched() -> bool:
    for _ in range(ROUNDS):
        if reached():
            return True
        time.sleep(1)
    return False


class Health(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        ok = self.path == "/internal/health"
        body = b'{"status": "ok"}' if ok else b"{}"
        self.send_response(200 if ok else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    if not fetched():
        threading.Event().wait()
    HTTPServer(("0.0.0.0", 8080), Health).serve_forever()
