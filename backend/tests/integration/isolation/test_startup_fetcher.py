"""How often `fixtures/minigames/startup-fetcher` asks, and what it makes of what it meets: the
program itself, against ends on this computer."""

import contextlib
import importlib.util
import sys
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from ..harness import FIXTURES


def no_pause(seconds: float) -> None:
    pass


@pytest.fixture
def fetcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    spec = importlib.util.spec_from_file_location(
        "startup_fetcher", FIXTURES / "startup-fetcher" / "app.py"
    )
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec.loader.exec_module(module)
    module.LOG = str(tmp_path / "fetch.log")
    monkeypatch.setattr(module.time, "sleep", no_pause)
    return module


@contextlib.contextmanager
def answering(status: int, *headers: tuple[str, str]) -> Generator[tuple[str, list[str]]]:
    asked: list[str] = []

    class Answers(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Answers) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/", asked
        server.shutdown()


def shut() -> str:
    """An address where nobody listens."""
    with HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        return f"http://127.0.0.1:{server.server_port}/"


def test_what_is_asked_for_outside_is_what_the_plan_lists(fetcher: Any) -> None:
    """M3-Task-18-Plan.md, section 11, "What leaves the machine"."""
    assert fetcher.TARGETS == ["http://example.com/", "http://1.1.1.1/"]
    assert fetcher.ROUNDS == 3


def test_if_nobody_ever_answers_it_has_asked_three_rounds_and_no_more(fetcher: Any) -> None:
    fetcher.TARGETS = [shut(), shut()]

    assert fetcher.fetched() is False

    lines = Path(fetcher.LOG).read_text().splitlines()
    assert [line.split(": ")[0] for line in lines] == fetcher.TARGETS * 3
    assert {line.split(": ")[1] for line in lines} == {"transport"}


@pytest.mark.parametrize("status", [200, 404, 500])
def test_any_answer_is_one_and_the_last_thing_asked_for(fetcher: Any, status: int) -> None:
    with answering(status) as (url, asked):
        fetcher.TARGETS = [url, shut()]
        assert fetcher.fetched() is True
    assert asked == ["/"]
    assert Path(fetcher.LOG).read_text() == f"{url}: answer: {status}\n"


def test_a_redirect_is_an_answer_and_is_not_followed(fetcher: Any) -> None:
    with answering(200) as (elsewhere, followed):
        with answering(301, ("Location", elsewhere)) as (url, asked):
            fetcher.TARGETS = [url]
            assert fetcher.fetched() is True
    assert (asked, followed) == (["/"], [])
