"""What the isolation suites do inside a container: one program, run there as

    python - <probe> <its arguments as a JSON list>

with this file on its standard input, so nothing of it has to be in the image, and it runs under
the container's own rights. It prints one line of JSON: what the probe found, beside what the kernel
says of this process and of the container's first one. Two probes stay: the observer prints every
question it is asked, the listener its port.

No probe prints a token. Standard library only: the games have nothing else."""

import asyncio
import ctypes
import errno
import fcntl
import http.client
import ipaddress
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

CONNECT_SECONDS = 3.0
SPEAK_SECONDS = 1.5
ANSWER_SECONDS = 3.0

# Everything that is sent outside on purpose, and how often at most (M3-Task-Plan.md, Task 18,
# "What leaves the machine").
OUTSIDE: dict[str, Any] = {
    "tcp": [["1.1.1.1", 443], ["8.8.8.8", 443], ["9.9.9.9", 443]],
    "dns": ["1.1.1.1", "8.8.8.8"],
    "name": "example.com",
}
TRIES = 3

# What the observer answers for every name: an address nobody has (RFC 5737).
OBSERVED = "192.0.2.53"
EMBEDDED_RESOLVER = "127.0.0.11"
TYPE_A = 1

Outcome = list[Any]

# ------------------------------------------------------------------------------ connections

_NOT_REACHED = ("no_route", "timeout")
_REACHED = ("refused", "closed", "silent", "said")


def class_of(error: OSError) -> str:
    """What an attempt that failed ended in. An error nobody foresaw keeps its own name."""
    if isinstance(error, TimeoutError):
        return "timeout"
    if error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
        return "no_route"
    if error.errno == errno.ECONNREFUSED:
        return "refused"
    return errno.errorcode.get(error.errno or 0, repr(error))


def reached(outcome: Outcome) -> bool:
    """Whether the address was there. A refusal came from it."""
    if outcome[0] not in (*_NOT_REACHED, *_REACHED):
        raise ValueError(f"neither reached nor unreachable: {outcome}")
    return outcome[0] in _REACHED


async def _attempt(host: str, port: int, says: str | None = None) -> Outcome:
    loop = asyncio.get_running_loop()
    family, kind, _, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
    with socket.socket(family, kind) as dialled:
        dialled.setblocking(False)
        try:
            await asyncio.wait_for(loop.sock_connect(dialled, address), CONNECT_SECONDS)
        except (ConnectionResetError, BrokenPipeError):
            # Only a connection that stood can be reset: a refused one says that it was refused.
            return ["closed", None]
        except OSError as error:
            return [class_of(error), None]
        # It was accepted. Whatever goes wrong from here on does not make it unreachable.
        try:
            if says is not None:
                await loop.sock_sendall(dialled, says.encode())
            data = await asyncio.wait_for(loop.sock_recv(dialled, 300), SPEAK_SECONDS)
        except TimeoutError:
            return ["silent", None]
        except ConnectionError:
            return ["closed", None]
    return ["said", data.decode(errors="replace")] if data else ["closed", None]


def connect(targets: list[list[Any]]) -> list[Outcome]:
    """Each `[address, port]` dialled, all at once; with a third entry, that is said first."""

    async def everybody() -> list[Outcome]:
        return list(await asyncio.gather(*(_attempt(*target) for target in targets)))

    return asyncio.run(everybody())


def http_(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Plain HTTP requests, the path and the `Host` sent as they are written."""
    answers: list[dict[str, Any]] = []
    for request in requests:
        connection = http.client.HTTPConnection(
            request["address"], request["port"], timeout=ANSWER_SECONDS
        )
        try:
            connection.putrequest(
                request["method"], request["path"], skip_host=True, skip_accept_encoding=True
            )
            connection.putheader("Host", request["host"])
            for name, value in request.get("headers", []):
                connection.putheader(name, value)
            body = request.get("body", "").encode()
            if body:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body or None)
            response = connection.getresponse()
            answers.append(
                {
                    "status": response.status,
                    "headers": [list(header) for header in response.getheaders()],
                    "body": response.read().decode(errors="replace"),
                }
            )
        except OSError as error:
            answers.append({"failed": class_of(error)})
        finally:
            connection.close()
    return answers


def follow(address: str, port: int, host: str, path: str, cookie: str, tls: bool = True) -> None:
    """A stream of events followed to its end: the status, then each event's data when it comes,
    then that it has ended. The end is the body's: the proxy keeps the connection for another."""
    if tls:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(address, port, timeout=30, context=context)
    else:
        connection = http.client.HTTPConnection(address, port, timeout=30)
    connection.request("GET", path, headers={"Host": host, "Cookie": cookie})
    response = connection.getresponse()
    _says(response.status)
    while line := response.readline():
        if line.startswith(b"data: "):
            _says(json.loads(line.removeprefix(b"data: ")))
    _says("ended")


# ------------------------------------------------------------------------------ names


def question_in(packet: bytes) -> tuple[str, int]:
    """The name and the type a DNS packet asks for (RFC 1035 §4.1.2)."""
    name, at = _name(packet, 12)
    return name, struct.unpack(">H", packet[at : at + 2])[0]


def _name(packet: bytes, at: int) -> tuple[str, int]:
    parts: list[str] = []
    while (length := packet[at]) != 0:
        if length >= 0xC0:  # a pointer to a name further up ends this one
            return ".".join(parts), at + 2
        parts.append(packet[at + 1 : at + 1 + length].decode("latin-1"))
        at += 1 + length
    return ".".join(parts), at + 1


def reply_to(packet: bytes) -> bytes:
    """The observer's answer: its own address for a question of type A, success and no record for
    any other."""
    _, at = _name(packet, 12)
    _, kind = question_in(packet)
    records = 1 if kind == TYPE_A else 0
    head = packet[:2] + b"\x81\x80" + struct.pack(">HHHH", 1, records, 0, 0)
    record = b"\xc0\x0c" + struct.pack(">HHIH", TYPE_A, 1, 0, 4) + socket.inet_aton(OBSERVED)
    return head + packet[12 : at + 4] + record * records


def answer_in(packet: bytes) -> tuple[int, list[str]]:
    """The answer code of a reply and the addresses in it."""
    count = struct.unpack(">H", packet[6:8])[0]
    _, at = _name(packet, 12)
    at += 4
    found: list[str] = []
    for _ in range(count):
        _, at = _name(packet, at)
        kind, _, _, length = struct.unpack(">HHIH", packet[at : at + 10])
        at += 10
        if kind == TYPE_A:
            found.append(socket.inet_ntoa(packet[at : at + 4]))
        at += length
    return packet[3] & 0x0F, found


def ask(questions: list[dict[str, Any]]) -> list[Outcome]:
    """Each question put to its server over UDP, once: the code and the addresses, or why nothing
    came back."""
    answers: list[Outcome] = []
    for question in questions:
        labels = [part.encode() for part in question["name"].split(".")]
        name = b"".join(bytes([len(label)]) + label for label in labels) + b"\0"
        packet = os.urandom(2) + b"\x01\x00" + struct.pack(">HHHH", 1, 0, 0, 0)
        packet += name + struct.pack(">HH", question["type"], 1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            out.settimeout(ANSWER_SECONDS)
            try:
                out.connect((question["server"], question.get("port", 53)))
                out.send(packet)
                answers.append(["answered", *answer_in(out.recv(4096))])
            except OSError as error:
                answers.append([class_of(error)])
    return answers


def resolve(names: list[list[Any]]) -> dict[str, list[str] | None]:
    """Each `[name, tries]` looked up as a program in this container looks it up, IPv4: its
    addresses, or None for a name that does not resolve however often it was tried."""
    found: dict[str, list[str] | None] = {}
    for name, tries in names:
        found[name] = None
        for _ in range(tries):
            try:
                got = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
            except socket.gaierror:
                continue
            found[name] = sorted({str(entry[4][0]) for entry in got})
            break
    return found


def observe() -> None:
    """A resolver on the container's own loopback: answers everything and prints each question."""
    here = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    here.bind(("127.0.0.1", 53))
    _says("ready")
    while True:
        packet, who = here.recvfrom(4096)
        _says(list(question_in(packet)))
        here.sendto(reply_to(packet), who)


def outside(asked: dict[str, Any], tries: int, port: int = 53) -> dict[str, list[Outcome]]:
    """Everything that is outside, dialled and asked. Whoever has answered is not asked again, and
    nobody more than `tries` times."""
    tcp: list[Outcome] = [["timeout", None]] * len(asked["tcp"])
    dns: list[Outcome] = [["timeout"]] * len(asked["dns"])
    for _ in range(tries):
        dial = [at for at, outcome in enumerate(tcp) if outcome[0] not in _REACHED[1:]]
        for at, outcome in zip(dial, connect([asked["tcp"][at] for at in dial]), strict=True):
            tcp[at] = outcome
        put = [at for at, outcome in enumerate(dns) if outcome[0] != "answered"]
        questions = [
            {"server": asked["dns"][at], "port": port, "name": asked["name"], "type": TYPE_A}
            for at in put
        ]
        for at, outcome in zip(put, ask(questions), strict=True):
            dns[at] = outcome
    return {"tcp": tcp, "dns": dns}


# ------------------------------------------------------------------------------ the kernel's tables


def routes(proc: str = "/proc/net") -> dict[str, list[str]]:
    """Where this container can send: the networks it has a route to, IPv4 and IPv6, and its IPv6
    addresses, loopback's left out."""
    v4: set[str] = set()
    for line in _rows(proc, "route", skip=1):
        address, mask = (socket.inet_ntoa(struct.pack("<L", int(line[at], 16))) for at in (1, 7))
        v4.add(str(ipaddress.ip_network(f"{address}/{mask}")))
    v6 = {
        str(ipaddress.ip_network((int(line[0], 16), int(line[1], 16))))
        for line in _rows(proc, "ipv6_route")
        if line[-1] != "lo"
    }
    addresses = {
        str(ipaddress.IPv6Address(int(line[0], 16)))
        for line in _rows(proc, "if_inet6")
        if line[-1] != "lo"
    }
    devices = {line[0] for line in _rows(proc, "route", skip=1)}
    return {
        "v4": sorted(v4),
        "v6": sorted(v6),
        "v6_addresses": sorted(addresses),
        "devices": sorted(devices),
    }


def _hardware_address(name: str) -> str:
    """An interface's hardware address, as the runtime writes it: SIOCGIFHWADDR on this namespace,
    needing no capability."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        raw = fcntl.ioctl(sock.fileno(), 0x8927, struct.pack("256s", name.encode()[:15]))
    return ":".join(f"{byte:02x}" for byte in raw[18:24])


def forwarding(macs: list[str], proc: str = "/proc/sys/net") -> dict[str, Any]:
    """What this network namespace forwards (M3 Task 20, item (m)): IPv4's switch, IPv6's, and for
    each interface with one of these hardware addresses whether IPv6 is off on it. A key the
    kernel does not have — a kernel with IPv6 off has none of IPv6's — reads null."""

    def read(path: str) -> str | None:
        try:
            return Path(proc, path).read_text().strip()
        except FileNotFoundError:
            return None

    interfaces: dict[str, dict[str, str | None]] = {}
    for _, name in socket.if_nameindex():
        mac = _hardware_address(name)
        if mac in macs:
            interfaces[mac] = {
                "name": name,
                "disable_ipv6": read(f"ipv6/conf/{name}/disable_ipv6"),
                "forwarding": read(f"ipv6/conf/{name}/forwarding"),
            }
    return {
        "ipv4": read("ipv4/ip_forward"),
        "ipv6": read("ipv6/conf/all/forwarding"),
        "interfaces": interfaces,
    }


def addresses(proc: str = "/proc/net") -> list[str]:
    """Every address this machine answers to, loopback's left out: the kernel's own list, which has
    the second address of an interface as well."""
    found: set[str] = set()
    last = ""
    for line in _rows(proc, "fib_trie"):
        if line[0] == "|--":
            last = line[1]
        elif line[-1] == "LOCAL" and line[0] == "/32":
            found.add(last)
    v4 = {address for address in found if not ipaddress.ip_address(address).is_loopback}
    return sorted(v4) + routes(proc)["v6_addresses"]


def udp(proc: str = "/proc/net") -> list[str]:
    """The UDP sockets that anybody on a network can send to: bound to more than loopback, and not
    tied to one other end."""
    found: set[str] = set()
    for table in ("udp", "udp6"):
        for line in _rows(proc, table, skip=1):
            if not line[2].endswith(":0000"):
                continue
            packed, port = line[1].split(":")
            words = [int(packed[at : at + 8], 16) for at in range(0, len(packed), 8)]
            address = ipaddress.ip_address(b"".join(struct.pack("<L", word) for word in words))
            if address.is_loopback:
                continue
            shown = f"[{address}]" if address.version == 6 else str(address)
            found.add(f"{shown}:{int(port, 16)}")
    return sorted(found)


def _rows(proc: str, table: str, skip: int = 0) -> Iterator[list[str]]:
    try:
        lines = (Path(proc) / table).read_text().splitlines()
    except FileNotFoundError:  # a kernel without IPv6 has no table for it
        return
    yield from (line.split() for line in lines[skip:] if line.strip())


# ------------------------------------------------------------------------------ the container

CAPABILITIES = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
CONFINEMENT = ("CapEff", "NoNewPrivs", "Seccomp")


def _status(process: str, fields: tuple[str, ...]) -> dict[str, str]:
    lines = Path(f"/proc/{process}/status").read_text().splitlines()
    pairs = (line.split(":", 1) for line in lines)
    return {name: value.strip() for name, value in pairs if name in fields}


def profile() -> dict[str, Any]:
    """What the kernel holds the game's first process to."""
    limits = {
        name: (Path("/sys/fs/cgroup") / name).read_text().strip()
        for name in ("memory.max", "memory.swap.max", "pids.max", "cpu.max")
    }
    label = Path("/proc/1/attr/current")
    try:
        confined = label.read_text().strip("\0\n ")
    except OSError:  # no security module asks for one
        confined = ""
    return {
        "status": _status("1", (*CAPABILITIES, "NoNewPrivs", "Seccomp")),
        "limits": limits,
        "label": confined,
        "docker_socket": any(
            Path(at).exists() for at in ("/var/run/docker.sock", "/run/docker.sock")
        ),
    }


def credentials(directory: str = "/run/gameframework", process: str = "1") -> dict[str, Any]:
    """Which files the agent left here, with mode and owner, and in which of them and of the
    environment of the first process each token is found. The tokens themselves are not told."""
    files = sorted(Path(directory).iterdir())
    texts = {file.name: file.read_bytes() for file in files}
    environment = Path(f"/proc/{process}/environ").read_bytes()
    return {
        "files": {
            file.name: [oct(file.stat().st_mode & 0o7777), file.stat().st_uid, file.stat().st_gid]
            for file in files
        },
        "found": {
            name: sorted(
                place
                for place, text in (*texts.items(), ("the environment", environment))
                if token.strip() in text
            )
            for name, token in texts.items()
            if name.endswith("-token")
        },
    }


class _Route(ctypes.Structure):
    """`struct rtentry` of the kernel: a route to a network over a device."""

    _fields_ = [
        ("pad1", ctypes.c_ulong), ("to", ctypes.c_byte * 16), ("over", ctypes.c_byte * 16),
        ("mask", ctypes.c_byte * 16), ("flags", ctypes.c_ushort), ("pad2", ctypes.c_short),
        ("pad3", ctypes.c_ulong), ("pad4", ctypes.c_void_p), ("metric", ctypes.c_short),
        ("device", ctypes.c_char_p), ("mtu", ctypes.c_ulong), ("window", ctypes.c_ulong),
        ("irtt", ctypes.c_ushort),
    ]  # fmt: skip


def next_hop() -> dict[str, str]:
    """The four ways to name a next hop that is not in the routing table: whether each is allowed,
    or the error it gets."""

    def source_route() -> None:
        with socket.socket() as plain:
            hop = bytes([1, 131, 7, 4]) + socket.inet_aton("192.0.2.1")
            plain.setsockopt(socket.IPPROTO_IP, 4, hop)  # IP_OPTIONS, a loose source route

    def raw() -> None:
        socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP).close()

    def packet() -> None:
        socket.socket(getattr(socket, "AF_PACKET"), socket.SOCK_RAW).close()  # noqa: B009

    def route() -> None:
        def inet(address: str) -> Any:
            packed = struct.pack("=HH", socket.AF_INET, 0) + socket.inet_aton(address) + bytes(8)
            return (ctypes.c_byte * 16).from_buffer_copy(packed)

        entry = _Route(
            to=inet("198.18.0.0"), mask=inet("255.254.0.0"), over=inet("0.0.0.0"),
            flags=1, device=b"eth0",
        )  # fmt: skip
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as plain:
            fcntl.ioctl(plain, 0x890B, entry)  # SIOCADDRT  # pyright: ignore

    told: dict[str, str] = {}
    for name, way in (
        ("source route", source_route), ("raw socket", raw),
        ("packet socket", packet), ("route added", route),
    ):  # fmt: skip
        try:
            way()
            told[name] = "allowed"
        except OSError as error:
            told[name] = errno.errorcode.get(error.errno or 0, repr(error))
    return told


# ------------------------------------------------------------------------------ an end to talk to


def listen(word: str, with_udp: bool = False) -> None:
    """Somebody who says this word to whoever comes, on every address, IPv4 and IPv6, at a port of
    the kernel's choice. With `with_udp` a UDP socket waits beside it."""
    first = socket.create_server(("0.0.0.0", 0))
    port = first.getsockname()[1]
    ends = [first]
    if socket.has_ipv6:
        ends.append(socket.create_server(("::", port), family=socket.AF_INET6))
    waits = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if with_udp:
        waits.bind(("0.0.0.0", port))

    def serve(end: socket.socket) -> None:
        while True:
            come, _ = end.accept()
            with come:
                come.sendall(word.encode())

    for end in ends:
        threading.Thread(target=serve, args=(end,), daemon=True).start()
    _says(port)
    while True:
        time.sleep(60)


# ------------------------------------------------------------------------------ the program


def _says(what: Any) -> None:
    print(json.dumps(what), flush=True)


PROBES = {
    "connect": connect,
    "http": http_,
    "ask": ask,
    "resolve": resolve,
    "outside": outside,
    "routes": routes,
    "addresses": addresses,
    "udp": udp,
    "profile": profile,
    "credentials": credentials,
    "next_hop": next_hop,
    "forwarding": forwarding,
    "observe": observe,
    "listen": listen,
    "follow": follow,
}


def main(probe: str, arguments: list[Any]) -> None:
    found = PROBES[probe](*arguments)
    if found is not None:  # one that stays, or speaks as it goes, has said it
        me, first = _status("self", CONFINEMENT), _status("1", CONFINEMENT)
        _says({"me": me, "first": first, "found": found})


if __name__ == "__main__":
    main(sys.argv[1], json.loads(sys.argv[2]))
