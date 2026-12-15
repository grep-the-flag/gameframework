"""Everything of the isolation suites that knows Docker: how a probe gets into a container, what
the runtime shows of the containers and networks, and the places the controls stand in. The tests
and the derivation speak of games, members and kinds of network; M6 writes the Swarm driver's
version of this module beside it (orchestrator-agent-contract.md §10).

Nothing here ever joins a network of an instance. A control looks at one from the network namespace
of somebody who belongs there."""

import ipaddress
import json
import secrets
import subprocess
import threading
import time
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..harness import PYTHON_IMAGE, Stack, docker
from . import probes

PROGRAM = Path(probes.__file__).read_text()
START_SECONDS = 30


def network_name(instance: str, kind: str) -> str:
    """Contract §3.2."""
    return f"gf-{kind}-{instance.replace('-', '')}"


def _run(
    command: list[str], probe: str, arguments: tuple[Any, ...], timeout: float
) -> dict[str, Any]:
    done = subprocess.run(
        ["docker", *command, "python", "-", probe, json.dumps(arguments)],
        input=PROGRAM, capture_output=True, text=True, timeout=timeout,
    )  # fmt: skip
    assert done.returncode == 0, f"{probe} did not run: {done.stderr[-3000:]}"
    answer: dict[str, Any] = json.loads(done.stdout)
    return answer


def inside(container: str, probe: str, *arguments: Any, timeout: float = 180) -> Any:
    """A probe run in a container, as its root and with its own rights. A probe that had more than
    the game's first process would show nothing about the game, so the two are compared every
    time."""
    answer = _run(["exec", "--interactive", container], probe, arguments, timeout)
    assert answer["me"] == answer["first"], f"the probe is not held as the game is: {answer}"
    return answer["found"]


def on(network: str, probe: str, *arguments: Any, options: Iterable[str] = ()) -> Any:
    """A probe run in a container of its own on this network, which is no instance's: an ordinary
    one, the host's, or the namespace of another container."""
    command = ["run", "--rm", "--interactive", "--network", network, *options]
    entry = ["--entrypoint", "", PYTHON_IMAGE]
    return _run([*command, *entry], probe, arguments, 180)["found"]


def beside(container: str, probe: str, *arguments: Any) -> Any:
    """A probe run in the network namespace of a container, without being that container."""
    return on(f"container:{container}", probe, *arguments)


class Staying:
    """A probe that stays, and what it has said so far."""

    def __init__(self, container: str, process: subprocess.Popen[str]) -> None:
        self.container = container
        self.said: list[Any] = []
        self.times: list[float] = []  # when each was heard
        self._process = process
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self.times.append(time.monotonic())
            self.said.append(json.loads(line))

    def first(self) -> Any:
        """The first thing it says, which is when it is ready."""
        deadline = time.monotonic() + START_SECONDS
        while not self.said:
            assert self._process.poll() is None, f"{self.container} has ended before it was ready"
            assert time.monotonic() < deadline, f"{self.container} did not get ready"
            time.sleep(0.05)
        return self.said[0]


@contextmanager
def staying(stack: Stack, network: str, probe: str, *arguments: Any) -> Generator[Staying]:
    """A probe that stays until the block ends, on this network or in this namespace."""
    name = f"{stack.project}-{probe}-{secrets.token_hex(3)}"
    command = ["docker", "run", "--rm", "--interactive", "--name", name, "--network", network]
    process = subprocess.Popen(
        [*command, "--entrypoint", "", PYTHON_IMAGE, "python", "-", probe, json.dumps(arguments)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert process.stdin is not None
        process.stdin.write(PROGRAM)
        process.stdin.close()
        here = Staying(name, process)
        here.first()
        yield here
    finally:
        docker("rm", "--force", name, check=False)
        process.wait(timeout=30)


@contextmanager
def ordinary(stack: Stack, *options: str) -> Generator[str]:
    """A network like any other on this daemon, with a way out: where a control stands."""
    name = f"{stack.project}-ordinary-{secrets.token_hex(3)}"
    docker("network", "create", *options, name)
    try:
        yield name
    finally:
        docker("network", "rm", name, check=False)


def subnets(network: str) -> list[str]:
    [found] = json.loads(docker("network", "inspect", network).stdout)
    return [entry["Subnet"] for entry in found["IPAM"]["Config"]]


def within(address: str, network: str) -> bool:
    return any(
        ipaddress.ip_address(address) in ipaddress.ip_network(subnet) for subnet in subnets(network)
    )


def members(network: str) -> dict[str, str]:
    """Who is on a network, by container name, each with its address."""
    [found] = json.loads(docker("network", "inspect", network).stdout)
    entries = (found["Containers"] or {}).values()
    return {entry["Name"]: entry["IPv4Address"].partition("/")[0] for entry in entries}


def attachments(stack: Stack, containers: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """Every address of each of these containers, by the network it has it on."""
    return {
        member: {
            network: entry["IPAddress"]
            for network, entry in stack.inspect(container)["NetworkSettings"]["Networks"].items()
        }
        for member, container in containers.items()
    }


def confinement(stack: Stack, container: str) -> dict[str, Any]:
    """What the daemon says it holds a container to: everything that could take it out of its box,
    and the paths of `/proc` and `/sys` it is kept from."""
    found = stack.inspect(container)
    host = found["HostConfig"]
    binds = [mount for mount in found["Mounts"] if mount["Type"] != "volume"]
    return {
        "privileged": host["Privileged"],
        "namespaces": {
            kind: host[f"{kind}Mode"] for kind in ("Pid", "Ipc", "UTS", "Userns", "Cgroupns")
        },
        "network": host["NetworkMode"],
        "devices": [
            host[kind] or [] for kind in ("Devices", "DeviceRequests", "DeviceCgroupRules")
        ],
        "added": sorted(name.removeprefix("CAP_") for name in host["CapAdd"] or []),
        "dropped": host["CapDrop"] or [],
        "options": host["SecurityOpt"] or [],
        "host_paths": [*binds, *(host["Binds"] or []), *(host["VolumesFrom"] or [])],
        "masked": sorted(host["MaskedPaths"] or []),
        "readonly": sorted(host["ReadonlyPaths"] or []),
        "environment": found["Config"]["Env"] or [],
    }


def command_in(container: str, *argv: str) -> list[str]:
    """What runs a program in a container, for one that is talked to as it goes."""
    return ["docker", "exec", "--interactive", container, *argv]


def run_in(container: str, *argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """A command in a container, as its root."""
    return docker("exec", container, *argv, check=check)


@contextmanager
def running(name: str, network: str, image: str) -> Generator[str]:
    """A game's image started on this network as anybody would start it, for a control."""
    docker("run", "--detach", "--name", name, "--network", network, image)
    try:
        yield name
    finally:
        docker("rm", "--force", name, check=False)


def stop(container: str) -> None:
    docker("stop", container)


def start(container: str, check: bool = True) -> None:
    docker("start", container, check=check)


def log_end(container: str) -> str:
    done = docker("logs", "--tail", "60", container, check=False)
    return done.stdout + done.stderr


def instance_networks(run: str) -> set[str]:
    """The networks the daemon holds for a run's instances."""
    listed = docker("network", "ls", "--filter", f"label=gf.run={run}", "--format", "{{.Name}}")
    return set(listed.stdout.split())


def declared(stack: Stack) -> dict[str, Any]:
    """The stack's services and networks as its own files declare them."""
    config: dict[str, Any] = json.loads(stack.compose("config", "--format", "json").stdout)
    return config


@contextmanager
def ordinary_container(stack: Stack) -> Generator[str]:
    """A container as anybody starts one, to compare with."""
    name = f"{stack.project}-plain-{secrets.token_hex(3)}"
    docker("run", "--detach", "--name", name, "--entrypoint", "sleep", PYTHON_IMAGE, "600")
    try:
        yield name
    finally:
        docker("rm", "--force", name, check=False)


def published(stack: Stack, container: str) -> set[int]:
    """The host ports of a container, those asked for and those in effect."""
    found = stack.inspect(container)
    assert not found["HostConfig"]["PublishAllPorts"], container
    maps = (found["HostConfig"]["PortBindings"], found["NetworkSettings"]["Ports"])
    return {
        int(binding["HostPort"] or 0)  # 0: whichever the daemon picks
        for bound in maps
        for bindings in (bound or {}).values()
        for binding in bindings or []
    }


def daemon_options() -> set[str]:
    """What this daemon confines containers with, by name: `seccomp`, `apparmor`, `userns`."""
    options = json.loads(docker("info", "--format", "{{json .SecurityOptions}}").stdout)
    return {option.partition(",")[0].removeprefix("name=") for option in options}
