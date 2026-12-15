"""The probes against ends on this computer: each class of an answer from a socket that gives it,
the observer against questions written out by hand, and how often anything is sent outside."""

import contextlib
import errno
import os
import socket
import struct
import threading
import time
from asyncio.selector_events import BaseSelectorEventLoop
from collections.abc import Callable, Generator
from pathlib import Path

import pytest

from . import probes

LOCAL = "127.0.0.1"


@contextlib.contextmanager
def door(behind: Callable[[socket.socket], None]) -> Generator[int]:
    """A port of this computer with somebody behind it who does this to whoever comes."""
    with socket.create_server((LOCAL, 0)) as listening:

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    come, _ = listening.accept()
                    threading.Thread(target=behind, args=(come,), daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()
        yield listening.getsockname()[1]


def speaks(come: socket.socket) -> None:
    come.sendall(b"hello\n")
    time.sleep(1)
    come.close()


def leaves(come: socket.socket) -> None:
    come.close()


def slams(come: socket.socket) -> None:
    come.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    come.close()


def waits(come: socket.socket) -> None:
    time.sleep(5)
    come.close()


def echoes(come: socket.socket) -> None:
    come.sendall(b"heard " + come.recv(100))


# ---------------------------------------------------------------- the classes


@pytest.mark.parametrize(
    ("behind", "expected"),
    [
        (speaks, ["said", "hello\n"]),
        (leaves, ["closed", None]),
        (slams, ["closed", None]),
        (waits, ["silent", None]),
    ],
)
def test_an_accepted_connection_is_classed_by_what_comes_over_it(
    behind: Callable[[socket.socket], None], expected: list[str | None]
) -> None:
    with door(behind) as port:
        assert probes.connect([[LOCAL, port]]) == [expected]


def test_a_connection_reset_at_once_was_accepted_all_the_same() -> None:
    """The reset may come while the caller is still setting the connection up."""
    with door(slams) as port:
        assert [probes.connect([[LOCAL, port]]) for _ in range(50)] == [[["closed", None]]] * 50


@pytest.mark.parametrize("error", [errno.ECONNRESET, errno.EPIPE], ids=["reset", "pipe"])
def test_a_reset_that_is_already_there_when_the_connecting_is_looked_at_was_accepted_too(
    monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    """Linux may report it as the outcome of the connecting. Only a connection that stood can be
    reset: one that was refused says so."""

    async def reset(*_: object) -> None:
        raise OSError(error, os.strerror(error))  # the subclass the number stands for

    monkeypatch.setattr(BaseSelectorEventLoop, "sock_connect", reset)

    assert probes.connect([[LOCAL, 9]]) == [["closed", None]]


def test_what_is_to_be_said_is_said_first() -> None:
    with door(echoes) as port:
        assert probes.connect([[LOCAL, port, "PROXY"]]) == [["said", "heard PROXY"]]


def test_a_port_nobody_listens_on_is_refused_and_so_reached() -> None:
    with socket.create_server((LOCAL, 0)) as taken:
        port = taken.getsockname()[1]
    assert probes.connect([[LOCAL, port]]) == [["refused", None]]
    assert probes.reached(["refused", None])


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError(errno.ENETUNREACH, ""), "no_route"),
        (OSError(errno.EHOSTUNREACH, ""), "no_route"),
        (TimeoutError(), "timeout"),
        (OSError(errno.ETIMEDOUT, ""), "timeout"),
        (OSError(errno.ECONNREFUSED, ""), "refused"),
        (OSError(errno.EACCES, ""), "EACCES"),
    ],
)
def test_an_attempt_that_failed_is_classed_by_its_error(error: OSError, expected: str) -> None:
    assert probes.class_of(error) == expected


@pytest.mark.parametrize("kind", ["no_route", "timeout"])
def test_unreachable_is_no_route_or_no_answer(kind: str) -> None:
    assert not probes.reached([kind, None])


@pytest.mark.parametrize("kind", ["refused", "closed", "silent", "said"])
def test_whatever_came_back_was_reached(kind: str) -> None:
    assert probes.reached([kind, None])


def test_an_error_nobody_foresaw_is_neither() -> None:
    with pytest.raises(ValueError, match="EACCES"):
        probes.reached(["EACCES", None])


# ---------------------------------------------------------------- HTTP, as it is written


def test_a_request_is_sent_as_it_is_written_and_answered_whole() -> None:
    heard: list[bytes] = []

    def serves(come: socket.socket) -> None:
        text = b""
        while not text.endswith(b"{}"):  # the body may come on its own
            text += come.recv(4000)
        heard.append(text)
        come.sendall(b"HTTP/1.1 404 Not Found\r\nX-Who: me\r\nContent-Length: 4\r\n\r\ngone")
        come.close()

    with door(serves) as port:
        asked = {"address": LOCAL, "port": port, "method": "POST", "host": "a.test",
                 "path": "/x/../%61?q", "headers": [["X-Team-Id", "t"]], "body": "{}"}  # fmt: skip
        [answer] = probes.http_([asked])

    assert (answer["status"], answer["body"]) == (404, "gone")
    assert ["X-Who", "me"] in answer["headers"]
    assert heard[0].startswith(b"POST /x/../%61?q HTTP/1.1\r\nHost: a.test\r\n")
    assert b"X-Team-Id: t\r\n" in heard[0] and heard[0].endswith(b"\r\n\r\n{}")


def test_a_request_nobody_takes_gives_the_class_and_no_status() -> None:
    with socket.create_server((LOCAL, 0)) as taken:
        port = taken.getsockname()[1]
    asked = {"address": LOCAL, "port": port, "method": "GET", "host": "a", "path": "/"}
    assert probes.http_([asked]) == [{"failed": "refused"}]


# ---------------------------------------------------------------- names

# One question, as RFC 1035 §4 writes it: id, flags (recursion desired), one question, the name
# `ab.example`, the type, class IN.
HEAD = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
NAME = b"\x02ab\x07example\x00"


def question(kind: int) -> bytes:
    return HEAD + NAME + struct.pack(">HH", kind, 1)


def test_an_a_question_is_answered_with_the_observers_address() -> None:
    assert probes.question_in(question(1)) == ("ab.example", 1)
    reply = probes.reply_to(question(1))
    # The same id, a response without an error, the question again, one record.
    assert reply[:8] == b"\x12\x34\x81\x80\x00\x01\x00\x01"
    assert reply[12:] == NAME + b"\x00\x01\x00\x01" + (
        b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x00\x00\x04\xc0\x00\x02\x35"
    )
    assert probes.answer_in(reply) == (0, ["192.0.2.53"])


@pytest.mark.parametrize("kind", [28, 16, 15], ids=["AAAA", "TXT", "MX"])
def test_a_question_of_another_type_is_answered_without_a_record(kind: int) -> None:
    assert probes.question_in(question(kind)) == ("ab.example", kind)
    reply = probes.reply_to(question(kind))
    assert reply[:8] == b"\x12\x34\x81\x80\x00\x01\x00\x00"
    assert probes.answer_in(reply) == (0, [])


def test_a_refusal_of_a_resolver_is_read_by_its_code() -> None:
    assert probes.answer_in(b"\x12\x34\x81\x82" + question(1)[4:]) == (2, [])


@contextlib.contextmanager
def resolver(answers: bool) -> Generator[tuple[int, list[str]]]:
    heard: list[str] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as here:
        here.bind((LOCAL, 0))

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    packet, who = here.recvfrom(4096)
                    heard.append(probes.question_in(packet)[0])
                    if answers:
                        here.sendto(probes.reply_to(packet), who)

        threading.Thread(target=serve, daemon=True).start()
        yield here.getsockname()[1], heard


def test_a_question_put_to_a_resolver_comes_back_with_its_answer() -> None:
    with resolver(answers=True) as (port, heard):
        asked = {"server": LOCAL, "port": port, "name": "ab.example", "type": 1}
        assert probes.ask([asked]) == [["answered", 0, ["192.0.2.53"]]]
    assert heard == ["ab.example"]


# ---------------------------------------------------------------- what is sent outside


def test_what_is_sent_outside_is_what_the_plan_lists() -> None:
    """M3-Task-18-Plan.md, section 11, "What leaves the machine", and nothing else."""
    assert probes.OUTSIDE == {
        "tcp": [["1.1.1.1", 443], ["8.8.8.8", 443], ["9.9.9.9", 443]],
        "dns": ["1.1.1.1", "8.8.8.8"],
        "name": "example.com",
    }
    assert probes.TRIES == 3


def test_nobody_outside_is_asked_more_often_than_the_limit_even_if_nobody_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probes, "ANSWER_SECONDS", 0.1)
    came: list[int] = []

    def counts(come: socket.socket) -> None:
        came.append(1)
        come.close()

    with socket.create_server((LOCAL, 0)) as taken:
        shut = taken.getsockname()[1]
    with resolver(answers=False) as (port, heard), door(counts) as open_port:
        asked = {"tcp": [[LOCAL, shut], [LOCAL, open_port]], "dns": [LOCAL], "name": "ab.example"}
        answer = probes.outside(asked, probes.TRIES, port)

    assert answer["tcp"] == [["refused", None], ["closed", None]]
    assert answer["dns"] == [["timeout"]]
    assert len(came) == 1  # who has answered is not asked again
    assert heard == ["ab.example"] * 3


def test_a_name_is_looked_up_again_only_until_it_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def lookup(name: str, *_: object, **__: object) -> list[object]:
        asked.append(name)
        if name == "never.example" or len(asked) < 2:
            raise socket.gaierror(-3, "Try again")
        return [(2, 1, 6, "", ("192.0.2.7", 0))]

    monkeypatch.setattr(probes.socket, "getaddrinfo", lookup)
    assert probes.resolve([["late.example", 3], ["never.example", 3]]) == {
        "late.example": ["192.0.2.7"],
        "never.example": None,
    }
    assert asked == ["late.example"] * 2 + ["never.example"] * 3


# ---------------------------------------------------------------- what the kernel's tables say


def test_routes_are_read_as_networks(tmp_path: Path) -> None:
    (tmp_path / "route").write_text(
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "eth0\t00001EAC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
        "eth1\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    )
    (tmp_path / "if_inet6").write_text(
        "00000000000000000000000000000001 01 80 10 80       lo\n"
        "fe80000000000000000000000000000a 02 40 20 80     eth0\n"
    )
    (tmp_path / "ipv6_route").write_text(
        "fe800000000000000000000000000000 40 " + "0" * 32 + " 00 " + "0" * 32
        + " 00000100 00000001 00000000 00000001     eth0\n"
        + "0" * 32 + " 00 " + "0" * 32 + " 00 " + "0" * 32
        + " ffffffff 00000001 00000000 00200200       lo\n"
    )  # fmt: skip
    assert probes.routes(str(tmp_path)) == {
        "v4": ["0.0.0.0/0", "172.30.0.0/16"],
        "v6": ["fe80::/64"],
        "v6_addresses": ["fe80::a"],
        "devices": ["eth0", "eth1"],
    }


def test_a_system_without_ipv6_has_none(tmp_path: Path) -> None:
    (tmp_path / "route").write_text("Iface\tDestination\tGateway \tFlags\n")
    found = probes.routes(str(tmp_path))
    assert found == {"v4": [], "v6": [], "v6_addresses": [], "devices": []}


def test_a_machines_addresses_are_all_it_answers_to_but_loopback(tmp_path: Path) -> None:
    (tmp_path / "route").write_text("Iface\tDestination\tGateway \tFlags\n")
    (tmp_path / "if_inet6").write_text(
        "fd00000000000000000000000000000b 02 40 00 80     eth0\n"
        "00000000000000000000000000000001 01 80 10 80       lo\n"
    )
    (tmp_path / "fib_trie").write_text(
        "Main:\n  +-- 0.0.0.0/0 3 0 5\n     |-- 10.0.0.0\n        /24 link UNICAST\n"
        "     |-- 10.0.0.7\n        /32 host LOCAL\n     |-- 10.0.0.8\n        /32 host LOCAL\n"
        "     |-- 10.0.0.255\n        /32 link BROADCAST\n"
        "     |-- 127.0.0.1\n        /32 host LOCAL\n"
        "Local:\n     |-- 10.0.0.7\n        /32 host LOCAL\n"
    )
    assert probes.addresses(str(tmp_path)) == ["10.0.0.7", "10.0.0.8", "fd00::b"]


def test_udp_sockets_count_when_they_wait_for_anybody_on_more_than_loopback(
    tmp_path: Path,
) -> None:
    head = "  sl  local_address rem_address   st tx_queue rx_queue\n"
    (tmp_path / "udp").write_text(
        head
        + "   1: 00000000:14E9 00000000:0000 07 00000000:00000000\n"  # 0.0.0.0:5353
        + "   2: 0B00007F:8F3C 00000000:0000 07 00000000:00000000\n"  # the embedded resolver's
        + "   3: 02001EAC:9C40 01001EAC:0035 01 00000000:00000000\n"  # talking to one other
    )
    (tmp_path / "udp6").write_text(
        head
        + "   4: " + "0" * 32 + ":14EA " + "0" * 32 + ":0000 07 00000000:00000000\n"
        + "   5: " + "0" * 24 + "01000000:14EB " + "0" * 32 + ":0000 07 00000000:00000000\n"
    )  # fmt: skip
    assert probes.udp(str(tmp_path)) == ["0.0.0.0:5353", "[::]:5354"]


# ---------------------------------------------------------------- streams


def test_a_stream_is_told_event_by_event_and_ends_when_its_body_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two streams of one server, chunked as a proxy sends them on. The first event is there while
    the stream is open; one stream ends and its connection stays; the other goes on."""
    ends = {"/one": threading.Event(), "/two": threading.Event()}
    over = threading.Event()

    def streams(come: socket.socket) -> None:
        path = come.recv(2000).split(b" ")[1].decode()
        come.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        number = 0
        while not ends[path].is_set():
            number += 1
            event = f"data: {number}\n\n".encode()
            come.sendall(f"{len(event):x}\r\n".encode() + event + b"\r\n")
            ends[path].wait(0.05)
        come.sendall(b"0\r\n\r\n")
        over.wait(10)

    said: dict[str, list[object]] = {"/one": [], "/two": []}

    def says(what: object) -> None:
        said[threading.current_thread().name].append(what)

    monkeypatch.setattr(probes, "_says", says)

    def heard(path: str, count: int) -> bool:
        deadline = time.monotonic() + 5
        while len(said[path]) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return len(said[path]) >= count

    with door(streams) as port:
        for path in ends:
            arguments = (LOCAL, port, "a.test", path, "c=1", False)
            threading.Thread(target=probes.follow, args=arguments, name=path, daemon=True).start()
        assert heard("/one", 3) and said["/one"][:3] == [200, 1, 2]
        assert "ended" not in said["/one"]
        ends["/one"].set()
        so_far = len(said["/two"])
        assert heard("/two", so_far + 3) and "ended" not in said["/two"]
        assert said["/one"][-1] == "ended" and not over.is_set()
        ends["/two"].set()
        over.set()
