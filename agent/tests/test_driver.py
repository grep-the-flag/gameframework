import asyncio
from collections.abc import Callable

import docker
import pytest
from docker import DockerClient
from docker.errors import APIError, NotFound
from fastapi.testclient import TestClient

from gfagent.api.errors import ProblemError
from gfagent.commands import COMMANDS, DeployInstanceRequest
from gfagent.driver import DryDriver
from gfagent.driver_docker import DockerDriver, Peers, _pull_problem  # pyright: ignore[reportPrivateUsage]
from gfagent.main import create_app

from .conftest import (
    AUTH,
    BODIES,
    CONTRACT_COMMANDS,
    PROXY_STATIC_PORTS,
    ListAuditSink,
    make_settings,
)


@pytest.mark.parametrize("command", CONTRACT_COMMANDS)
def test_the_dry_driver_records_the_intent_and_changes_nothing_by_failing_closed(
    command: str,
) -> None:
    driver = DryDriver()
    request = COMMANDS[command].request_model.model_validate(
        BODIES[command], context={"reserved_ports": frozenset(PROXY_STATIC_PORTS)}
    )
    with pytest.raises(ProblemError) as excinfo:
        asyncio.run(driver.execute(command, request))
    # A dry driver cannot deploy, so it never answers as if it had: 503, transient.
    assert (excinfo.value.status, excinfo.value.code) == (503, "runtime_unavailable")
    assert driver.intents == [(command, request)]


def test_the_default_app_runs_the_dry_driver_and_its_answer_is_audited(
    audit: ListAuditSink,
) -> None:
    app = create_app(make_settings(), audit=audit)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        "/v1/commands/deploy_instance", headers=AUTH, json=BODIES["deploy_instance"]
    )
    assert response.status_code == 503
    assert response.json()["code"] == "runtime_unavailable"
    assert [(r.phase, r.outcome, r.status, r.code) for r in audit.records] == [
        ("accepted", "ok", None, None),
        ("finished", "error", 503, "runtime_unavailable"),
    ]


# The commands the Docker driver builds in later steps of Task 4, and the four that no task of
# Part A names yet. Until a command is built its answer is the dry driver's: never a success.
PEERS = Peers(worker="gf-worker", ingress="gf-callback-ingress", proxy="gf-proxy")
# `apply_proxy_entrypoints` moved to Task 5 Step 3; the other six are built.
NOT_BUILT_YET = ["apply_proxy_entrypoints"]


def _no_daemon_at_construction() -> DockerClient:
    # With the API version left to negotiation the client asks the daemon at construction.
    return docker.DockerClient(base_url="unix:///nonexistent/docker.sock")


def _no_daemon_at_the_first_request() -> DockerClient:
    # With the version pinned it connects only when it is first used.
    return docker.DockerClient(base_url="unix:///nonexistent/docker.sock", version="1.43")


@pytest.mark.parametrize("command", NOT_BUILT_YET)
def test_a_command_the_docker_driver_does_not_build_yet_is_503_and_asks_no_daemon(
    command: str,
) -> None:
    def never_asked() -> DockerClient:
        raise AssertionError("the daemon was asked about a command that is not built")

    request = COMMANDS[command].request_model.model_validate(
        BODIES[command], context={"reserved_ports": frozenset(PROXY_STATIC_PORTS)}
    )
    with pytest.raises(ProblemError) as excinfo:
        asyncio.run(DockerDriver(never_asked, peers=PEERS).execute(command, request))
    assert (excinfo.value.status, excinfo.value.code) == (503, "runtime_unavailable")


@pytest.mark.parametrize(
    "factory",
    [_no_daemon_at_construction, _no_daemon_at_the_first_request],
    ids=["at-start", "at-use"],
)
def test_an_absent_daemon_is_runtime_unavailable_not_a_crash(
    factory: Callable[[], DockerClient],
) -> None:
    # Transient (§7): the agent can be up before its daemon, and a daemon that goes away is
    # one that comes back.
    driver = DockerDriver(factory, peers=PEERS)
    request = DeployInstanceRequest.model_validate(
        BODIES["deploy_instance"], context={"reserved_ports": frozenset(PROXY_STATIC_PORTS)}
    )
    with pytest.raises(ProblemError) as excinfo:
        asyncio.run(driver.execute("deploy_instance", request))
    assert (excinfo.value.status, excinfo.value.code) == (503, "runtime_unavailable")


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (NotFound("manifest unknown"), 404, "image_not_found"),
        (NotFound("pull access denied for x, repository does not exist"), 403, "registry_refused"),
        (APIError("unauthorized: authentication required"), 403, "registry_refused"),
        (
            APIError("failed to do request: Head https://r: dial tcp: i/o timeout"),
            502,
            "registry_unreachable",
        ),
        (APIError("lookup r: no such host"), 502, "registry_unreachable"),
        (APIError("something the agent has never seen"), 500, "internal_error"),
    ],
)
def test_a_failed_pull_is_classed_by_what_the_daemon_says_and_never_left_unclassed(
    error: APIError, status: int, code: str
) -> None:
    # The classes the live tests could not all provoke, and the fallback: anything unrecognised is
    # `internal_error`, the contract's class for what the agent did not classify (§7).
    problem = _pull_problem("r/x@sha256:" + "a" * 64, error)
    assert (problem.status, problem.code) == (status, code)
    assert "r/x@sha256:" in (problem.detail or "")
