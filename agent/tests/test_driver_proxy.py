"""`apply_proxy_entrypoints` against a real Docker daemon and a real Traefik (M3 Task 5, Step 3).

Contract §5.6: the agent recreates the installation's edge proxy from the definition of the one it
replaces, with only its TCP entrypoints changed — one `gf-tcp-<port>` flag per requested port, each
port published — then waits for the proxy's ping and probes one TCP connect per port over the
network it and the proxy alone share, and reports what it observed.

The proxy here is the stack's: the pinned Traefik image, created the way Compose creates it — a
command line of flags, a healthcheck on its ping, labels, an environment, an edge network under an
alias and the probe network. The probes are the driver's own decisions over a real network; only
their vantage point is a stand-in. The test process may run where a container's address is not
reachable (Docker Desktop), so the ping and the connects are made from a small container on the
probe network, which is where the agent itself stands in the stack. The agent's own socket prober
is bound by test_probe.py, and inside the agent's container by the stack's test_edge_proxy.py.

Every test here is `integration`: a daemon that is absent fails them.
"""

import asyncio
import logging
import re
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import docker
import pytest
from docker import DockerClient
from docker.errors import APIError, NotFound
from docker.models.containers import Container
from docker.models.networks import Network
from fastapi.testclient import TestClient

from gfagent.api.errors import ProblemError
from gfagent.commands import COMMANDS
from gfagent.driver_docker import DockerDriver, Peers, ProxySettings
from gfagent.main import create_app
from gfagent.responses import ApplyProxyEntrypointsResponse

from .conftest import AUTH, PROXY_STATIC_PORTS, RUN_ID, ListAuditSink, make_settings

pytestmark = pytest.mark.integration

TRAEFIK_IMAGE = (
    "traefik:v3.8.0@sha256:00c9734983e74ae35a1fc18eaee9e9da13f3dde95c4e45b3b8c3b60e0dbd2d17"
)
# Carries busybox's nc and curl; runs as long as it is left alone.
PROBE_IMAGE = (
    "nginxinc/nginx-unprivileged@sha256:"
    "b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e"
)
PING_PORT = 8080
# The test runs never publish on every interface of the machine they run on.
BIND_ADDRESS = "127.0.0.1"
# What the stack's proxy carries in its environment, standing for whatever it is configured with:
# the agent copies it to the new container without reading it (contract §2.1).
ENV_SENTINEL = "GF_TEST_SENTINEL=copied-unread"
STATIC_FLAGS = [
    "--entrypoints.web.address=:80",
    "--entrypoints.traefik.address=:8080",
    "--ping=true",
    "--ping.entrypoint=traefik",
    "--global.checknewversion=false",
    "--global.sendanonymoususage=false",
]
HEALTHCHECK = {
    "Test": ["CMD", "traefik", "healthcheck", "--ping"],
    "Interval": 1_000_000_000,
    "Timeout": 2_000_000_000,
    "Retries": 3,
}
_GF_TCP_FLAG = re.compile(r"--entrypoints\.gf-tcp-(\d+)\.address=:(\d+)")


def _ensure(client: DockerClient, reference: str) -> None:
    try:
        client.images.get(reference)
    except NotFound:
        client.images.pull(reference)


def _free_ports(count: int) -> list[int]:
    """Ports nothing on this machine holds now: each asked of the kernel, then let go."""
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind((BIND_ADDRESS, 0))
        return sorted(sock.getsockname()[1] for sock in sockets)
    finally:
        for sock in sockets:
            sock.close()


class ExecProber:
    """The driver's probes, made from a container on the probe network."""

    def __init__(self, container: Container) -> None:
        self.container = container

    def ping(self, address: str, port: int) -> bool:
        url = f"http://{address}:{port}/ping"
        result = self.container.exec_run(["curl", "--silent", "--fail", "--max-time", "1", url])
        return result.exit_code == 0 and result.output == b"OK"

    def connect(self, address: str, port: int) -> bool:
        result = self.container.exec_run(["nc", "-z", "-w", "1", address, str(port)])
        return result.exit_code == 0


@dataclass
class Rig:
    client: DockerClient
    suffix: str
    edge: Network
    probe: Network
    prober: ExecProber
    peers: Peers

    @property
    def proxy_name(self) -> str:
        return self.peers.proxy

    def proxy(self) -> Container:
        return self.client.containers.get(self.proxy_name)

    def driver(self, *, deadline: float = 60.0, margin: float = 5.0) -> DockerDriver:
        return DockerDriver(
            lambda: self.client,
            peers=self.peers,
            proxy=ProxySettings(
                network=str(self.probe.name), ping_port=PING_PORT, bind_address=BIND_ADDRESS
            ),
            prober=self.prober,
            proxy_deadline_seconds=deadline,
            probe_margin_seconds=margin,
        )

    def create_proxy(self, command: list[str], image: str = TRAEFIK_IMAGE) -> Container:
        """The proxy as Compose creates it: flags, healthcheck, labels, environment, the edge
        network under an alias, the probe network, the web entrypoint published."""
        api: Any = self.client.api
        created = api.create_container(
            image,
            command=command,
            name=self.proxy_name,
            environment=[ENV_SENTINEL],
            labels={"com.docker.compose.service": "traefik", "gf.test": self.suffix},
            healthcheck=HEALTHCHECK,
            ports=[80],
            host_config=api.create_host_config(
                port_bindings={80: (BIND_ADDRESS, None)},
                restart_policy={"Name": "unless-stopped"},
                network_mode=self.edge.name,
            ),
            networking_config=api.create_networking_config(
                {
                    self.edge.name: api.create_endpoint_config(aliases=["traefik"]),
                    self.probe.name: api.create_endpoint_config(),
                }
            ),
        )
        container = self.client.containers.get(created["Id"])
        container.start()
        return container


@pytest.fixture(scope="module")
def docker_client() -> DockerClient:
    client = docker.from_env()
    client.ping()
    for image in (TRAEFIK_IMAGE, PROBE_IMAGE):
        _ensure(client, image)
    return client


@pytest.fixture
def rig(docker_client: DockerClient) -> Iterator[Rig]:
    suffix = uuid.uuid4().hex[:8]
    edge = docker_client.networks.create(f"gf-test-edge-{suffix}")
    probe = docker_client.networks.create(f"gf-test-probe-{suffix}", internal=True)
    prober_container = docker_client.containers.run(
        PROBE_IMAGE, ["sleep", "3600"], name=f"gf-test-prober-{suffix}", detach=True,
        network=probe.name,
    )  # fmt: skip
    peers = Peers(
        worker=f"gf-test-worker-{suffix}",
        ingress=f"gf-test-ingress-{suffix}",
        proxy=f"gf-test-proxy-{suffix}",
    )
    try:
        yield Rig(docker_client, suffix, edge, probe, ExecProber(prober_container), peers)
    finally:
        held = docker_client.containers.list(all=True, filters={"label": f"gf.test={suffix}"})
        for container in [*held, prober_container]:
            container.remove(force=True, v=True)
        for network in docker_client.networks.list(filters={"label": f"gf.test={suffix}"}):
            network.remove()
        edge.remove()
        probe.remove()


def _apply(driver: DockerDriver, ports: list[int]) -> ApplyProxyEntrypointsResponse:
    request = COMMANDS["apply_proxy_entrypoints"].request_model.model_validate(
        {"run_id": RUN_ID, "ports": ports},
        context={"reserved_ports": frozenset(PROXY_STATIC_PORTS)},
    )
    result = asyncio.run(driver.execute("apply_proxy_entrypoints", request))
    assert isinstance(result, ApplyProxyEntrypointsResponse)
    return result


def _refused(driver: DockerDriver, ports: list[int]) -> ProblemError:
    with pytest.raises(ProblemError) as excinfo:
        _apply(driver, ports)
    return excinfo.value


def _gf_tcp_flags(container: Container) -> list[str]:
    return [word for word in container.attrs["Config"]["Cmd"] if _GF_TCP_FLAG.fullmatch(word)]


def _bindings(container: Container) -> dict[str, list[dict[str, str]]]:
    return container.attrs["HostConfig"]["PortBindings"]


def _healthy(rig: Rig) -> None:
    deadline = time.monotonic() + 30
    while rig.proxy().attrs["State"].get("Health", {}).get("Status") != "healthy":
        assert time.monotonic() < deadline, "the proxy never became healthy"
        time.sleep(0.25)


# --- the recreate ------------------------------------------------------------------------------


def test_the_proxy_comes_back_with_one_gf_tcp_flag_per_port_and_nothing_else_changed(
    rig: Rig,
) -> None:
    before = rig.create_proxy(STATIC_FLAGS)
    ports = _free_ports(2)
    _apply(rig.driver(), ports)
    after = rig.proxy()
    assert after.id != before.id
    # The static flags in their order, then one flag per port: the name the renderer gives its
    # TCP routers, bound on the port itself.
    assert after.attrs["Config"]["Cmd"] == [
        *STATIC_FLAGS,
        *(f"--entrypoints.gf-tcp-{port}.address=:{port}" for port in ports),
    ]


def test_each_port_is_published_on_the_configured_address_beside_the_proxys_own(
    rig: Rig,
) -> None:
    before = rig.create_proxy(STATIC_FLAGS)
    ports = _free_ports(2)
    _apply(rig.driver(), ports)
    assert _bindings(rig.proxy()) == {
        **_bindings(before),
        **{f"{port}/tcp": [{"HostIp": BIND_ADDRESS, "HostPort": str(port)}] for port in ports},
    }


def test_everything_else_the_proxy_was_created_with_is_carried_over(rig: Rig) -> None:
    before = rig.create_proxy(STATIC_FLAGS)
    _apply(rig.driver(), _free_ports(1))
    after = rig.proxy()
    old, new = before.attrs, after.attrs
    for key in ("Image", "Entrypoint", "Env", "Labels", "Healthcheck", "User", "WorkingDir"):
        assert new["Config"][key] == old["Config"][key], key
    assert ENV_SENTINEL in new["Config"]["Env"]
    assert new["HostConfig"]["RestartPolicy"] == old["HostConfig"]["RestartPolicy"]
    assert new["Name"] == old["Name"]

    def aliases(attrs: dict[str, Any]) -> dict[str, Any]:
        return {name: e["Aliases"] for name, e in attrs["NetworkSettings"]["Networks"].items()}

    assert aliases(new) == aliases(old)


def test_the_proxy_it_replaced_is_gone(rig: Rig) -> None:
    before = rig.create_proxy(STATIC_FLAGS)
    _apply(rig.driver(), _free_ports(1))
    with pytest.raises(NotFound):
        rig.client.containers.get(str(before.id))
    named = rig.client.containers.list(all=True, filters={"name": rig.proxy_name})
    assert [str(container.name) for container in named] == [rig.proxy_name]


def test_the_report_is_what_the_new_proxy_came_up_with(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    ports = _free_ports(2)
    response = _apply(rig.driver(), ports)
    assert response.model_dump() == {
        "run_id": RUN_ID,
        "recreated": True,
        "proxy": {"handle": rig.proxy_name, "state": "running", "healthy": True},
        "configured": ports,
        "bound": ports,
        "missing": [],
    }


def test_the_observed_state_reads_the_entrypoints_the_proxy_was_recreated_with(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    ports = _free_ports(2)
    driver = rig.driver()
    _apply(driver, ports)
    request = COMMANDS["query_observed_state"].request_model.model_validate(
        {"instance_ids": [], "image_refs": []}
    )
    observed: Any = asyncio.run(driver.execute("query_observed_state", request))
    assert observed.services.proxy.configured_entrypoints == ports


# --- the set is replaced, never amended ---------------------------------------------------------


def test_the_same_set_recreates_nothing_and_is_still_verified(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    ports = _free_ports(2)
    driver = rig.driver()
    _apply(driver, ports)
    first = rig.proxy().id
    response = _apply(driver, list(reversed(ports)))
    assert rig.proxy().id == first
    assert (response.recreated, response.proxy.healthy) == (False, True)
    assert (response.configured, response.bound, response.missing) == (ports, ports, [])


def test_a_changed_set_replaces_the_previous_one(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    first, second = _free_ports(2), _free_ports(1)
    driver = rig.driver()
    _apply(driver, first)
    response = _apply(driver, second)
    after = rig.proxy()
    assert _gf_tcp_flags(after) == [f"--entrypoints.gf-tcp-{second[0]}.address=:{second[0]}"]
    published = {int(key.split("/")[0]) for key in _bindings(after)}
    assert published == {80, *second}
    assert (response.recreated, response.configured, response.bound) == (True, second, second)


def test_an_empty_set_takes_every_run_entrypoint_away(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    driver = rig.driver()
    _apply(driver, _free_ports(2))
    response = _apply(driver, [])
    after = rig.proxy()
    assert after.attrs["Config"]["Cmd"] == STATIC_FLAGS
    assert set(_bindings(after)) == {"80/tcp"}
    assert response.model_dump() == {
        "run_id": RUN_ID,
        "recreated": True,
        "proxy": {"handle": rig.proxy_name, "state": "running", "healthy": True},
        "configured": [],
        "bound": [],
        "missing": [],
    }


# --- refusals --------------------------------------------------------------------------------


def _an_instance(rig: Rig) -> Network:
    """What the agent holds of an instance: here, one of its networks."""
    return rig.client.networks.create(
        f"gf-test-mgmt-{rig.suffix}",
        internal=True,
        labels={"gf.managed": "1", "gf.instance": str(uuid.uuid4()), "gf.test": rig.suffix},
    )


def test_a_changed_set_while_an_instance_exists_is_refused_and_changes_nothing(rig: Rig) -> None:
    # Contract §5.6: a recreate would drop the proxy's attachments to the instances.
    before = rig.create_proxy(STATIC_FLAGS)
    _an_instance(rig)
    problem = _refused(rig.driver(), _free_ports(1))
    assert (problem.status, problem.code) == (409, "instances_present")
    assert rig.proxy().id == before.id
    assert _gf_tcp_flags(rig.proxy()) == []


def test_the_same_set_while_an_instance_exists_is_a_verifying_no_op(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    ports = _free_ports(1)
    driver = rig.driver()
    _apply(driver, ports)
    first = rig.proxy().id
    _an_instance(rig)
    response = _apply(driver, ports)
    assert rig.proxy().id == first
    assert (response.recreated, response.bound) == (False, ports)


def test_a_proxy_that_does_not_exist_is_peer_unavailable(rig: Rig) -> None:
    problem = _refused(rig.driver(), _free_ports(1))
    assert (problem.status, problem.code) == (503, "peer_unavailable")


def test_a_second_apply_while_one_is_running_is_busy(rig: Rig) -> None:
    rig.create_proxy(STATIC_FLAGS)
    entered, release = threading.Event(), threading.Event()
    ping = rig.prober.ping

    def held_ping(address: str, port: int) -> bool:
        entered.set()
        release.wait(30)
        return ping(address, port)

    rig.prober.ping = held_ping  # type: ignore[method-assign]
    driver = rig.driver()
    first = threading.Thread(target=lambda: _apply(driver, []))
    first.start()
    try:
        assert entered.wait(30), "the first apply never reached its ping"
        problem = _refused(driver, [])
        assert (problem.status, problem.code) == (503, "instance_busy")
        assert problem.headers == {"Retry-After": "1"}
    finally:
        release.set()
        first.join()


# --- what the report says when the proxy does not come up as asked ----------------------------


def test_a_proxy_that_answers_no_ping_is_reported_unhealthy_with_every_port_missing_in_time(
    rig: Rig,
) -> None:
    # A proxy that already carries the set, but is no Traefik: verified, not recreated. The wait
    # for its ping ends before the command's deadline, so the report reaches the caller instead
    # of a 504.
    ports = _free_ports(2)
    flags = [f"--entrypoints.gf-tcp-{port}.address=:{port}" for port in ports]
    rig.create_proxy(["sh", "-c", "sleep 3600", *flags], image=PROBE_IMAGE)
    started = time.monotonic()
    response = _apply(rig.driver(deadline=8.0, margin=5.0), ports)
    elapsed = time.monotonic() - started
    assert response.model_dump() == {
        "run_id": RUN_ID,
        "recreated": False,
        "proxy": {"handle": rig.proxy_name, "state": "running", "healthy": False},
        "configured": ports,
        "bound": [],
        "missing": ports,
    }
    assert 3.0 <= elapsed < 8.0, elapsed


def test_a_start_the_runtime_refuses_puts_the_previous_proxy_back(rig: Rig) -> None:
    # A host port another container already publishes: the new proxy cannot start, and the one
    # it was to replace is renamed back and started again — the edge stays up, and the report
    # says it came back with the old set, which the caller judges as a failure.
    before = rig.create_proxy(STATIC_FLAGS)
    _healthy(rig)
    (port,) = _free_ports(1)
    holder = rig.client.containers.run(
        PROBE_IMAGE, ["sleep", "3600"], name=f"gf-test-holder-{rig.suffix}", detach=True,
        ports={"8080/tcp": (BIND_ADDRESS, port)}, labels={"gf.test": rig.suffix},
    )  # fmt: skip
    assert holder.status in ("created", "running")
    response = _apply(rig.driver(), [port])
    after = rig.proxy()
    assert after.id == before.id
    assert after.status == "running"
    assert response.model_dump() == {
        "run_id": RUN_ID,
        "recreated": False,
        "proxy": {"handle": rig.proxy_name, "state": "running", "healthy": True},
        "configured": [],
        "bound": [],
        "missing": [port],
    }
    named = rig.client.containers.list(all=True, filters={"name": rig.proxy_name})
    assert [str(container.name) for container in named] == [rig.proxy_name]


def test_a_create_the_runtime_refuses_leaves_the_proxy_as_it_was(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The old proxy holds the definition until a new one exists: a refused create gives it its
    # name back, untouched and running, and the refusal is the command's error.
    before = rig.create_proxy(STATIC_FLAGS)

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise APIError("the runtime refused the create")

    monkeypatch.setattr(rig.client.api, "create_container_from_config", refused)
    with pytest.raises(APIError):
        _apply(rig.driver(), _free_ports(1))
    after = rig.proxy()
    assert (after.id, after.status) == (before.id, "running")
    assert after.attrs["Config"]["Cmd"] == STATIC_FLAGS
    named = rig.client.containers.list(all=True, filters={"name": rig.proxy_name})
    assert [str(container.name) for container in named] == [rig.proxy_name]


# --- the proxy's secret (Daniel's ruling; contract §2.1 as amended) -----------------------------

SECRET_VALUE = "proxy-secret-sentinel-0123456789abcdefghij"
SECRET_FLAG = f"--providers.http.headers.X-Gameframework-Proxy-Secret={SECRET_VALUE}"


def test_the_proxys_secret_flag_survives_a_recreate_and_is_never_logged_or_audited(
    rig: Rig, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    # The command line is carried over unchanged except the entrypoint flags; the secret on it is
    # in no audit record, no log line and no answer — through the agent's own route, as the
    # backend calls it.
    rig.create_proxy([*STATIC_FLAGS, SECRET_FLAG])
    ports = _free_ports(1)
    audit = ListAuditSink()
    app = create_app(make_settings(), driver=rig.driver(), audit=audit)
    with caplog.at_level(logging.DEBUG):
        response = TestClient(app).post(
            "/v1/commands/apply_proxy_entrypoints",
            json={"run_id": RUN_ID, "ports": ports},
            headers=AUTH,
        )
    assert response.status_code == 200
    assert response.json()["recreated"] is True
    assert rig.proxy().attrs["Config"]["Cmd"] == [
        *STATIC_FLAGS,
        SECRET_FLAG,
        f"--entrypoints.gf-tcp-{ports[0]}.address=:{ports[0]}",
    ]
    assert [record.phase for record in audit.records] == ["accepted", "finished"]
    captured = capsys.readouterr()
    for where, text in {
        "audit": audit.dumped(),
        "log": caplog.text,
        "stdout": captured.out,
        "stderr": captured.err,
        "answer": response.text,
    }.items():
        assert SECRET_VALUE not in text, where
