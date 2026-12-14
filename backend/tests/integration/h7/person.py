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
POLL_SECONDS = 0.5


class NoAnswer(Exception):
    """Nobody was there to answer, as for a moment while `start` replaces the proxy."""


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


@dataclass(frozen=True)
class Answer:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def json(self) -> Any:
        return jsonlib.loads(self.body)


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


def until[T](what: str, look: Callable[[], T | None], seconds: float) -> T:
    """What `look` answers as soon as it answers something. Nobody there is an answer of not yet."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            if found := look():
                return found
        except NoAnswer:
            pass
        assert time.monotonic() < deadline, f"waited {seconds:g} s in vain for {what}"
        time.sleep(POLL_SECONDS)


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
        body = None if json is None else jsonlib.dumps(json).encode()
        return self._ask(method, url, {**ASKING, **kind, **(headers or {})}, body)

    def _ask(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Answer:
        asked: dict[str, object] = {"method": method, "url": url, "headers": headers}
        if body is not None:
            asked["body"] = base64.b64encode(body).decode()
        assert self._browser.stdin is not None and self._browser.stdout is not None
        self._browser.stdin.write(jsonlib.dumps(asked) + "\n")
        self._browser.stdin.flush()
        line = self._browser.stdout.readline()
        assert line, f"{self.name}'s browser has ended"
        answer = jsonlib.loads(line)
        if "error" in answer:
            raise NoAnswer(f"{self.name}: {method} {url}: {answer['error']}")
        headers_sent = [(name, value) for name, value in answer["headers"]]
        return Answer(answer["status"], headers_sent, base64.b64decode(answer["body"]))

    # ------------------------------------------------------------ the framework

    def api(
        self, method: str, path: str, *, json: object = None,
        upload: tuple[str, str] | None = None,
    ) -> Any:  # fmt: skip
        """A call that is expected to succeed."""
        answer = self._call(method, path, json, upload)
        assert 200 <= answer.status < 300, self._told(method, path, answer)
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

    def _call(self, method: str, path: str, json: object, upload: tuple[str, str] | None) -> Answer:
        base = f"{self._machine.app}/api/v1"
        headers: dict[str, str] = {}
        if method != "GET":
            token = self.fetch("GET", f"{base}/auth/csrf")
            assert token.status == 200, self._told("GET", "/auth/csrf", token)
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
        return self._ask(method, base + path, {**ASKING, **headers}, form.encode())

    def _told(self, method: str, path: str, answer: Answer) -> str:
        return f"{self.name}: {method} {path}: {answer.status} {answer.body[:500].decode()}"

    # ------------------------------------------------------------ logging in to a game

    def keep_key(self, key: str) -> None:
        home = f"{self._machine.homes}/{self.name}"
        subprocess.run(
            [*self._machine.run, "sh", "-c", KEEP, "sh", home],
            input=key, text=True, check=True, timeout=60,
        )  # fmt: skip

    def ssh(
        self, to: Connection, command: str, given: str = ""
    ) -> subprocess.CompletedProcess[str]:
        """One command at the other end, `given` on its standard input."""
        return subprocess.run(
            [*self._login(to), command], input=given, capture_output=True, text=True, timeout=60
        )

    def hold(self, to: Connection) -> "Held":
        """A session that stays open and says back what it is told."""
        return Held([*self._login(to), "cat"])

    def _login(self, to: Connection) -> list[str]:
        key = f"{self._machine.homes}/{self.name}/key"
        return [*self._machine.run, *SSH, "-i", key, "-p", to.port, f"{to.user}@{to.host}"]


class Held:
    def __init__(self, command: list[str]) -> None:
        self._process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self._heard: queue.SimpleQueue[str] = queue.SimpleQueue()
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._heard.put(line.rstrip("\n"))

    def says(self, line: str, seconds: float = 10) -> str:
        assert self._process.stdin is not None
        self._process.stdin.write(line + "\n")
        self._process.stdin.flush()
        try:
            return self._heard.get(timeout=seconds)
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
