"""Somebody who sits at the players' machine: reads, decides, and acts through their own browser and
their own `ssh` there. Nothing is sent from this process itself."""

import base64
import json as jsonlib
import queue
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .secret import Secret, opened

# What a browser says of a request: somebody went to this page, or a page of this host asks.
GOING = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none"}
ASKING = {"Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"}
# One key and nobody's agent or configuration; no question, and no host key to remember: the game
# makes a new one whenever its container is new.
SSH = [
    "ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
    "-o", "IdentityAgent=none", "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10",
]  # fmt: skip
# Writes a key where `ssh` takes it from: in a directory and a file nobody else may read.
KEEP = 'umask 077 && mkdir -p "$1" && cat > "$1/key"'
# Goes to a port, speaks first as `ssh` does, and tells what is there: the first words of whoever is
# behind it, that the port is shut, that it shuts again without a word, or that the proxy answered
# itself. A port it has no route for stays with it, and there it takes whoever speaks for a browser
# and answers `400`; before that it hears nothing and says nothing.
KNOCK = """\
import socket, sys
host, port, seconds = sys.argv[1:]
try:
    with socket.create_connection((host, int(port)), timeout=float(seconds)) as door:
        door.sendall(b"SSH-2.0-knock\\r\\n")
        said = door.recv(255).decode("ascii", "replace").strip()
    print("proxy" if said.startswith("HTTP/1.1 400 ") else said or "closed")
except ConnectionRefusedError:
    print("refused")
except (ConnectionResetError, BrokenPipeError):
    print("closed")
"""
POLL_SECONDS = 0.5
SSH_SECONDS = 60  # how long one command at the other end may take
# What the proxy answers for an address it has no route for.
NO_ROUTE_BODY = b"404 page not found"


class NoAnswer(Exception):
    """Nobody was there to answer, as for a moment while `start` replaces the proxy."""


class NoRoute(AssertionError):
    """The proxy answered itself, with the bare `404` it has for an address it has no route for. It
    is up before it has asked the framework for its routes."""


@dataclass(frozen=True)
class Machine:
    """Where people sit: what stands in front of a command to run it there, the command that is a
    browser there (`machine.py`), where each has a directory, and the framework's own address."""

    run: tuple[str, ...]
    browser: tuple[str, ...]
    homes: str
    app: str


@dataclass(frozen=True)
class Connection:
    user: str
    host: str
    port: str


@dataclass(frozen=True, repr=False)
class Answer:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def json(self) -> Any:
        try:
            return jsonlib.loads(self.body)
        except ValueError:
            # Not passed on: the parser's own trace shows the text it was given.
            raise AssertionError(f"not JSON: {self!r}") from None

    def __repr__(self) -> str:
        """The status, and the framework's own word for an error. Of anything else the size: it may
        be the loot, or echo what was sent."""
        if self.body.strip() == NO_ROUTE_BODY:
            return f"{self.status} {NO_ROUTE_BODY.decode()}"
        if code := _code(self.body):
            return f"{self.status} {code}"
        return f"{self.status} with {len(self.body)} bytes"


def _code(body: bytes) -> str | None:
    """The `code` of a problem answer, where it is a word of the framework's and nothing longer."""
    try:
        code = jsonlib.loads(body)["code"]
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code):
        return code
    return None


def captain(story: str) -> str:
    """The name on the captain's door, from a story that tells who he is and how doors are named."""
    found = re.search(r"\b(?:captain|Kapitän), (\w+)", story)
    assert found, f"the story names no captain: {story!r}"
    return found[1].lower()


def connection(text: str) -> Connection:
    """The line to type, from the text of the challenge."""
    found = re.search(r"^ssh -i <[^>]+> (\S+)@(\S+) -p (\d+)$", text, re.M)
    assert found, f"the text holds no ssh line: {text!r}"
    return Connection(found[1], found[2], found[3])


def until[T](
    what: str,
    look: Callable[[], T | None],
    seconds: float,
    not_yet: tuple[type[Exception], ...] = (),
) -> T:
    """What `look` answers as soon as it answers something, if that is within the time: an answer
    that comes later does not count. It is asked again after an exception only where that is one of
    `not_yet`."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            found = look()
        except not_yet:
            found = None
        if time.monotonic() > deadline:
            break
        if found:
            return found
        time.sleep(POLL_SECONDS)
        if time.monotonic() > deadline:
            break
    raise AssertionError(f"waited {seconds:g} s in vain for {what}")


def error_class(said: str) -> str:
    """The class of an error that is told as `Class: words`. The words are those of whatever failed,
    and a failure of a test is public (PLAN-033)."""
    name = said.partition(":")[0]
    return name if all(part.isidentifier() for part in name.split(".")) else "no error class"


ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ADDRESS = re.compile(r"\S*/\S*")  # a word with a slash in it, as an address or a path has


def _route(address: str) -> str:
    """What was asked for, as a public log may name it: the path, without its ids and query."""
    return ID.sub("{id}", urlsplit(address).path.removeprefix("/api/v1"))


def _run(
    what: str, command: list[str], seconds: float, given: str | None = None
) -> subprocess.CompletedProcess[str]:
    """`command`, run to its end. Where it does not come to one, or says what cannot be read, what
    was tried is told and nothing else: Python's own trace is handed what had come until then."""
    try:
        return subprocess.run(command, input=given, capture_output=True, text=True, timeout=seconds)
    except (subprocess.TimeoutExpired, UnicodeDecodeError) as error:
        raise AssertionError(f"{what}: {type(error).__name__}") from None


class Person:
    def __init__(self, machine: Machine, name: str) -> None:
        self.name = name
        self._machine = machine
        self._browser = subprocess.Popen(
            machine.browser, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )

    def leave(self) -> None:
        self._browser.kill()
        self._browser.communicate()

    # ------------------------------------------------------------ the browser

    def open(self, url: str) -> Answer:
        """Go to a page, by its address."""
        return self._ask("GET", url, GOING, None)

    def fetch(
        self, method: str, url: str, *, json: object = None, headers: dict[str, str] | None = None
    ) -> Answer:
        """What a page asks of the host it came from."""
        kind = {} if json is None else {"Content-Type": "application/json"}
        body = None if json is None else Secret(jsonlib.dumps(json, default=opened))
        return self._ask(method, url, {**ASKING, **kind, **(headers or {})}, body)

    def _ask(
        self, method: str, url: str, headers: dict[str, str], body: Secret[str] | None
    ) -> Answer:
        asked: dict[str, object] = {"method": method, "url": url, "headers": headers}
        if body is not None:
            asked["body"] = base64.b64encode(body.value.encode()).decode()
        assert self._browser.stdin is not None and self._browser.stdout is not None
        self._browser.stdin.write(jsonlib.dumps(asked) + "\n")
        self._browser.stdin.flush()
        line = self._browser.stdout.readline()
        assert line, f"{self.name}'s browser has ended"
        answer = jsonlib.loads(line)
        if "error" in answer:
            why = ADDRESS.sub("...", answer["error"])
            raise NoAnswer(f"{self.name}: {method} {_route(url)}: {why}")
        headers_sent = [(name, value) for name, value in answer["headers"]]
        return Answer(answer["status"], headers_sent, base64.b64decode(answer["body"]))

    # ------------------------------------------------------------ the framework

    def api(
        self, method: str, path: str, *, json: object = None,
        upload: tuple[str, str] | None = None, headers: dict[str, str] | None = None,
    ) -> Any:  # fmt: skip
        """A call that is expected to succeed, with any header the route asks for beside those
        every call carries."""
        answer = self._call(method, path, json, upload, headers)
        self._succeeded(method, path, answer)
        return answer.json()

    def serves(self, path: str) -> bool:
        """Whether the framework answers there, to whoever this is."""
        return self._call("GET", path, None, None).status == 200

    def refused(
        self, method: str, path: str, status: int, code: str, *, json: object = None
    ) -> dict[str, Any]:
        """A call that is expected to be refused, and how."""
        answer = self._call(method, path, json, None)
        told = self._told(method, path, answer)
        assert answer.status == status, told
        assert answer.json()["code"] == code, told
        return answer.json()

    def _call(
        self, method: str, path: str, json: object, upload: tuple[str, str] | None,
        also: dict[str, str] | None = None,
    ) -> Answer:  # fmt: skip
        base = f"{self._machine.app}/api/v1"
        headers: dict[str, str] = dict(also or {})
        if method != "GET":
            token = self.fetch("GET", f"{base}/auth/csrf")
            self._succeeded("GET", "/auth/csrf", token)
            headers["X-CSRF-Token"] = token.json()["csrf_token"]
        if upload is None:
            return self.fetch(method, base + path, json=json, headers=headers)
        name, content = upload
        mark = uuid.uuid4().hex
        form = (
            f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n\r\n'
            f"{content}\r\n--{mark}--\r\n"
        )
        headers["Content-Type"] = f"multipart/form-data; boundary={mark}"
        return self._ask(method, base + path, {**ASKING, **headers}, Secret(form))

    def _succeeded(self, method: str, path: str, answer: Answer) -> None:
        told = self._told(method, path, answer)
        if answer.status == 404 and answer.body.strip() == NO_ROUTE_BODY:
            raise NoRoute(told)
        assert 200 <= answer.status < 300, told

    def _told(self, method: str, path: str, answer: Answer) -> str:
        return f"{self.name}: {method} {_route(path)}: {answer}"

    # ------------------------------------------------------------ logging in to a game

    def keep_key(self, key: Secret[str]) -> None:
        home = f"{self._machine.homes}/{self.name}"
        keep = [*self._machine.run, "sh", "-c", KEEP, "sh", home]
        try:
            subprocess.run(keep, input=key.value, text=True, check=True, timeout=60)
        except subprocess.SubprocessError as error:
            # Not passed on: its own trace shows what was to be kept.
            raise AssertionError(f"{self.name} could not keep the key: {error}") from None

    def ssh(
        self, to: Connection, command: str, given: str = ""
    ) -> subprocess.CompletedProcess[str]:
        """One command at the other end, `given` on its standard input."""
        words = [*self._login(to), command]
        return _run(f"{self.name}: ssh", words, SSH_SECONDS, given)

    def knock(self, at: Connection, seconds: float = 10) -> str:
        """What is behind the port the game was at. `ssh` does not tell a server that is gone from
        one that ends every session. Not getting there at all is neither, and a failure."""
        words = ["python", "-c", KNOCK, at.host, at.port, str(seconds)]
        knocked = _run(f"{self.name}: a knock", [*self._machine.run, *words], seconds + 30)
        why = error_class(knocked.stderr.strip().rpartition("\n")[2])
        failed = f"{self.name} could not knock at {at.host}: status {knocked.returncode}, {why}"
        assert knocked.returncode == 0, failed
        return knocked.stdout.strip()

    def hold(self, to: Connection) -> "Held":
        """A session that stays open and says back what it is told."""
        return Held([*self._login(to), "cat"])

    def _login(self, to: Connection) -> list[str]:
        key = f"{self._machine.homes}/{self.name}/key"
        return [*self._machine.run, *SSH, "-i", key, "-p", to.port, f"{to.user}@{to.host}"]


class Held:
    def __init__(self, command: list[str]) -> None:
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # inherited, it would reach the log of a failed run
            text=True,
        )
        self._heard: queue.SimpleQueue[str] = queue.SimpleQueue()
        # When its output ended, which is when the session did.
        self.ended_at: float | None = None
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._heard.put(line.rstrip("\n"))
        self.ended_at = time.monotonic()

    def says(self, line: str, seconds: float = 10) -> Secret[str]:
        """The line sent, and what comes back, closed: the other end may answer anything."""
        assert self._process.stdin is not None
        self._process.stdin.write(line + "\n")
        self._process.stdin.flush()
        try:
            return Secret(self._heard.get(timeout=seconds))
        except queue.Empty:
            raise AssertionError(f"the session did not answer within {seconds:g} s") from None

    def ended(self, seconds: float) -> bool:
        """Whether it is over, or is within that time."""
        try:
            self._process.wait(seconds)
        except subprocess.TimeoutExpired:
            return False
        return True

    def end(self) -> None:
        self._process.kill()
