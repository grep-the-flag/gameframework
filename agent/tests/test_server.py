import ipaddress
import json
import runpy
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import docker
import pytest
from fastapi import FastAPI

from gfagent.driver_docker import DockerDriver, Peers, ProxySettings

from .conftest import SECRET


class UvicornSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    def __call__(self, app: Any, **kwargs: Any) -> None:
        self.calls.append((app, kwargs))


@pytest.fixture
def uvicorn_run(monkeypatch: pytest.MonkeyPatch) -> UvicornSpy:
    spy = UvicornSpy()
    monkeypatch.setattr("uvicorn.run", spy)
    monkeypatch.delenv("GF_AGENT_SECRET", raising=False)
    monkeypatch.delenv("GF_AGENT_LISTEN_HOST", raising=False)
    monkeypatch.setenv("GF_AGENT_PROXY_STATIC_PORTS", "80,443")
    monkeypatch.setenv("GF_AGENT_PEER_WORKER", "gf-worker")
    monkeypatch.setenv("GF_AGENT_PEER_INGRESS", "gf-callback-ingress")
    monkeypatch.setenv("GF_AGENT_PEER_PROXY", "gf-proxy")
    monkeypatch.setenv("GF_AGENT_PROXY_PROBE_NETWORK", "gf-proxy-probe")
    monkeypatch.setenv("GF_AGENT_PROXY_PING_PORT", "8080")
    monkeypatch.delenv("GF_AGENT_PROXY_BIND_ADDRESS", raising=False)
    monkeypatch.delenv("GF_AGENT_SETTLE_SECONDS", raising=False)
    monkeypatch.delenv("GF_AGENT_INSTANCE_NETWORK_POOL", raising=False)
    monkeypatch.delenv("GF_AGENT_CONTAINER_DISK_LIMIT", raising=False)
    # No daemon: the start's network check (M3 Task 20, item (n)) and its disk probe (item (h)) are
    # test_driver_docker.py's, against a real one. Here neither may read whatever daemon the
    # environment names.
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/docker.sock")
    return spy


@pytest.mark.parametrize("blank", [None, ""])
def test_an_absent_secret_is_a_refusal_to_start(
    uvicorn_run: UvicornSpy,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    blank: str | None,
) -> None:
    from gfagent.server import main

    if blank is not None:
        monkeypatch.setenv("GF_AGENT_SECRET", blank)
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code not in (0, None)
    assert uvicorn_run.calls == []
    assert "GF_AGENT_SECRET" in capsys.readouterr().err


def test_a_refusal_to_start_does_not_print_the_secret(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_LISTEN_HOST", "0.0.0.0")
    with pytest.raises(SystemExit):
        main()
    captured = capsys.readouterr()
    assert "GF_AGENT_LISTEN_HOST" in captured.err
    assert SECRET not in captured.out + captured.err
    assert uvicorn_run.calls == []


@pytest.mark.parametrize("host", ["10.0.0.5", "gf-agent"])
def test_the_server_listens_on_the_configured_host(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_LISTEN_HOST", host)
    main()
    [(app, kwargs)] = uvicorn_run.calls
    assert isinstance(app, FastAPI)
    # Exactly these: the host, and no forwarded-address trust, so that the audited peer is the
    # socket peer (contract §8).
    assert kwargs == {"host": host, "proxy_headers": False}


def test_python_dash_m_starts_the_server_and_refuses_without_a_secret(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The image's command is `python -m gfagent`.
    with pytest.raises(SystemExit):
        runpy.run_module("gfagent", run_name="__main__")
    assert uvicorn_run.calls == []
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    runpy.run_module("gfagent", run_name="__main__")
    assert len(uvicorn_run.calls) == 1


def test_a_refused_secret_is_not_printed_by_the_refusal(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The failing input is the secret itself: this is what the refusal must not print.
    short = "short-secret-in-the-refusal-xyz"
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", short)
    with pytest.raises(SystemExit):
        main()
    captured = capsys.readouterr()
    assert "GF_AGENT_SECRET" in captured.err
    assert short not in captured.out + captured.err
    assert uvicorn_run.calls == []


def test_absent_proxy_static_ports_are_a_refusal_to_start(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.delenv("GF_AGENT_PROXY_STATIC_PORTS")
    with pytest.raises(SystemExit):
        main()
    assert "GF_AGENT_PROXY_STATIC_PORTS" in capsys.readouterr().err
    assert uvicorn_run.calls == []


def test_the_server_runs_the_docker_driver_and_starts_without_a_daemon(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    # A daemon that is not there: the agent still starts, and a command says so (§7).
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/docker.sock")
    main()
    [(app, _)] = uvicorn_run.calls
    assert isinstance(app.state.driver, DockerDriver)


@pytest.mark.parametrize(
    ("worker", "ingress", "proxy", "settle"),
    [("w-1", "i-1", "p-1", "7.5"), ("worker-two", "ingress-two", "proxy-two", "0.25")],
)
def test_the_server_hands_the_driver_its_peers_and_its_settle_period(
    uvicorn_run: UvicornSpy,
    monkeypatch: pytest.MonkeyPatch,
    worker: str,
    ingress: str,
    proxy: str,
    settle: str,
) -> None:
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PEER_WORKER", worker)
    monkeypatch.setenv("GF_AGENT_PEER_INGRESS", ingress)
    monkeypatch.setenv("GF_AGENT_PEER_PROXY", proxy)
    monkeypatch.setenv("GF_AGENT_SETTLE_SECONDS", settle)
    monkeypatch.setenv("GF_AGENT_STOP_GRACE_SECONDS", settle)
    main()
    [(app, _)] = uvicorn_run.calls
    assert app.state.driver.peers == Peers(worker=worker, ingress=ingress, proxy=proxy)
    assert app.state.driver.settle_seconds == float(settle)
    assert app.state.driver.stop_grace_seconds == float(settle)


@pytest.mark.parametrize(
    ("network", "ping", "bind", "deadline"),
    [("probe-1", "8080", "127.0.0.1", "30"), ("probe-two", "18082", "", "75.5")],
)
def test_the_server_hands_the_driver_its_proxy_settings_and_the_applys_deadline(
    uvicorn_run: UvicornSpy,
    monkeypatch: pytest.MonkeyPatch,
    network: str,
    ping: str,
    bind: str,
    deadline: str,
) -> None:
    # Contract §5.6 and §11: the probe network, the ping's port and the bind address reach the
    # driver, and so does the command's deadline, which bounds the driver's wait for the ping.
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_PROBE_NETWORK", network)
    monkeypatch.setenv("GF_AGENT_PROXY_PING_PORT", ping)
    monkeypatch.setenv("GF_AGENT_PROXY_BIND_ADDRESS", bind)
    monkeypatch.setenv("GF_AGENT_APPLY_PROXY_ENTRYPOINTS_DEADLINE_SECONDS", deadline)
    main()
    [(app, _)] = uvicorn_run.calls
    driver = app.state.driver
    assert driver.proxy == ProxySettings(network=network, ping_port=int(ping), bind_address=bind)
    assert driver.proxy_deadline_seconds == float(deadline)


@pytest.mark.parametrize("pool", ["10.99.0.0/16", "172.30.4.0/28"])
def test_the_server_hands_the_driver_its_instance_network_pool(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, pool: str
) -> None:
    # M3 Task 20, item (n): the networks the driver creates are /28s of the configured pool.
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_INSTANCE_NETWORK_POOL", pool)
    main()
    [(app, _)] = uvicorn_run.calls
    assert app.state.driver.instance_network_pool == ipaddress.IPv4Network(pool)


@pytest.mark.parametrize(("value", "size"), [(None, 1024**3), ("64m", 64 * 1024**2), ("", None)])
def test_the_server_hands_the_driver_its_disk_bound(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, value: str | None, size: int | None
) -> None:
    # M3 Task 20, item (h): the size every game container may write, or none.
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    if value is not None:
        monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", value)
    main()
    [(app, _)] = uvicorn_run.calls
    assert app.state.driver.container_disk_limit == size


def test_without_a_daemon_the_agent_starts_and_says_the_disk_bound_is_not_enforced(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Ruled in PR 5: a probe that cannot run leaves the bound not enforced, so no game container is
    # given it; the agent starts, says why, and probes again at its next start.
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    main()
    [(app, _)] = uvicorn_run.calls
    assert (app.state.driver.container_disk_limit, app.state.driver.disk_limit_enforced) == (
        1024**3,
        False,
    )
    said = capsys.readouterr().err
    assert "disk bound of 1073741824 bytes (GF_AGENT_CONTAINER_DISK_LIMIT) is not enforced" in said
    assert "cannot be reached" in said, said


def test_with_the_bound_switched_off_the_agent_probes_nothing_and_says_so(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", "")
    main()
    assert len(uvicorn_run.calls) == 1
    said = capsys.readouterr().err
    assert "GF_AGENT_CONTAINER_DISK_LIMIT is empty" in said, said
    # No probe was tried: nothing is said of one, though no daemon would have answered it.
    assert "enforced" not in said, said


class StandInDaemon(BaseHTTPRequestHandler):
    """A daemon over TCP that answers the SDK's version question and then, to the listing of the
    networks, either an error or nothing for longer than the client waits. The SDK is the real
    one, so what reaches the agent is what it raises of a daemon that does this."""

    listing: ClassVar[str]

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def answer(self, status: int, body: dict[str, str]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path.endswith("/version"):
            self.answer(200, {"ApiVersion": "1.45"})
        elif self.listing == "silence":
            time.sleep(2 * CLIENT_TIMEOUT_SECONDS)
        else:
            self.answer(500, {"message": DAEMONS_WORDS})


CLIENT_TIMEOUT_SECONDS = 1
DAEMONS_WORDS = "the network store is corrupt"


@pytest.fixture
def stand_in_daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[StandInDaemon]]:
    handler = type("Daemon", (StandInDaemon,), {"listing": "error"})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{server.server_address[1]}")
    # The SDK waits 60 s by default; the test does not.
    real = docker.from_env
    monkeypatch.setattr("docker.from_env", lambda: real(timeout=CLIENT_TIMEOUT_SECONDS))
    try:
        yield handler
    finally:
        server.shutdown()
        server.server_close()


def test_a_daemon_that_does_not_answer_the_listing_in_time_is_one_that_cannot_be_reached(
    uvicorn_run: UvicornSpy,
    stand_in_daemon: type[StandInDaemon],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # M3 Task 20, item (n): a read timeout is no answer. The agent starts and says the check did not
    # run, as with a daemon that is not there at all (contract §7).
    from gfagent.server import main

    stand_in_daemon.listing = "silence"
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    main()
    assert len(uvicorn_run.calls) == 1
    said = capsys.readouterr().err
    assert "not checked against GF_AGENT_INSTANCE_NETWORK_POOL" in said, said


def test_an_error_the_daemon_answers_to_the_listing_ends_the_start_and_is_named(
    uvicorn_run: UvicornSpy,
    stand_in_daemon: type[StandInDaemon],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # M3 Task 20, item (n): the daemon answered, so the check is owed and cannot be skipped.
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code not in (0, None)
    assert uvicorn_run.calls == []
    said = capsys.readouterr().err
    assert "refusing to start" in said and DAEMONS_WORDS in said, said


def test_without_a_daemon_the_agent_starts_and_says_its_networks_were_not_checked(
    uvicorn_run: UvicornSpy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Daniel's ruling (PR 2): the agent's rule of starting without its daemon (contract §7) holds
    # for the start's network check (M3 Task 20, item (n)), which then says it has not run.
    from gfagent.server import main

    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    main()
    assert len(uvicorn_run.calls) == 1
    said = capsys.readouterr().err
    assert "not checked against GF_AGENT_INSTANCE_NETWORK_POOL" in said, said
