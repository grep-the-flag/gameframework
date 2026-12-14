"""One person's browser on the players' machine, run there as

    python -u machine.py <event domain> <the edge's address>

and alive as long as the person plays. It reads one request a line from its standard input and
writes one answer a line, both JSON: `{"method", "url", "headers", "body"}`, the last two optional,
and `{"status", "headers", "body"}`, or `{"error"}` where there was no answer. Bodies are base64.

What makes it a browser is what it keeps and where it goes. Cookies are the standard library's,
under its rules for domain, path and `Secure`, so the session reaches every page of the event and a
cookie of one host that host alone. A name of the event is the edge's address, which is what an
installation's wildcard DNS entry says, and nothing else is asked at all. No redirect is followed.
The certificate is not checked: the stack has no place yet for the operator's.

Standard library only: the machine has nothing else."""

import base64
import http.client
import http.cookiejar
import json
import socket
import ssl
import sys
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

TIMEOUT_SECONDS = 60


class Edge(http.client.HTTPSConnection):
    """A connection to the edge, for whichever name was asked for."""

    address = ""

    def connect(self) -> None:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        plain = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = context.wrap_socket(plain, server_hostname=self.host)


class ToTheEdge(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(Edge, req)


class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def ask(browser: urllib.request.OpenerDirector, domain: str, asked: dict[str, Any]) -> Any:
    url = urlsplit(asked["url"])
    if url.scheme != "https" or not (url.hostname or "").endswith(f".{domain}"):
        return {"error": "not a page of this event"}
    body = base64.b64decode(asked["body"]) if "body" in asked else None
    request = urllib.request.Request(
        asked["url"], data=body, headers=asked.get("headers", {}), method=asked["method"]
    )
    try:
        with browser.open(request, timeout=TIMEOUT_SECONDS) as answer:
            return said(answer.status, answer.headers, answer.read())
    except urllib.error.HTTPError as refusal:
        return said(refusal.code, refusal.headers, refusal.read())
    except (OSError, http.client.HTTPException) as error:
        return {"error": str(error) or type(error).__name__}


def said(status: int, headers: Any, body: bytes) -> dict[str, Any]:
    return {
        "status": status,
        "headers": [list(header) for header in headers.items()],
        "body": base64.b64encode(body).decode(),
    }


def main(domain: str, edge: str) -> None:
    Edge.address = edge
    browser = urllib.request.build_opener(
        ToTheEdge,
        Stay,
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )
    for line in sys.stdin:
        print(json.dumps(ask(browser, domain, json.loads(line))), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
