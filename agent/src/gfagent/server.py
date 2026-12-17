import sys

import docker
import uvicorn
from docker.errors import APIError, DockerException
from pydantic import ValidationError
from requests.exceptions import ConnectionError as RuntimeConnectionError
from requests.exceptions import ReadTimeout

from gfagent.config import Settings
from gfagent.driver_docker import DockerDriver, Peers, ProxySettings, networks_outside_the_pool
from gfagent.main import create_app


def _refuse_networks_outside_the_pool(settings: Settings) -> None:
    """M3 Task 20, S5: no start while a network the agent manages lies outside the pool, each
    named. A daemon that cannot be reached is no reason not to start (contract §7), and then the
    check has not run, which is said (Daniel's ruling, PR 2): only a misconfiguration keeps the
    daemon away at start, and the restart that corrects it runs the check. A listing that times
    out is such a daemon. One that answers the listing with an error was reached: the check is
    owed, so that error ends the start."""
    try:
        client = docker.from_env()
        try:
            outside = networks_outside_the_pool(client, settings.instance_network_pool)
        finally:
            client.close()
    except APIError as error:
        # Before the clause below: an `APIError` is a `DockerException` too.
        print(
            "gfagent: refusing to start, the Docker daemon answered the check of its networks "
            f"against GF_AGENT_INSTANCE_NETWORK_POOL with an error: {error.status_code} "
            f"{error.explanation}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    except (DockerException, RuntimeConnectionError, ReadTimeout):
        print(
            "gfagent: the Docker daemon cannot be reached; the networks it manages were not "
            "checked against GF_AGENT_INSTANCE_NETWORK_POOL",
            file=sys.stderr,
        )
        return
    if outside:
        print(
            "gfagent: refusing to start, networks it manages lie outside "
            f"GF_AGENT_INSTANCE_NETWORK_POOL ({settings.instance_network_pool}):",
            file=sys.stderr,
        )
        for network in outside:
            print(f"  {network}", file=sys.stderr)
        raise SystemExit(1)


def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]  # pydantic-settings fills fields from GF_AGENT_* env
    except ValidationError as exc:
        # A refusal to start, never an open agent. Only the variable and the message are
        # printed, never the input: the offending value could be the secret.
        print("gfagent: refusing to start, invalid configuration:", file=sys.stderr)
        for error in exc.errors():
            print(f"  GF_AGENT_{str(error['loc'][0]).upper()}: {error['msg']}", file=sys.stderr)
        raise SystemExit(1) from None
    # `proxy_headers=False`: the audited peer is the socket peer, never a forwarded address.
    # The daemon is reached through the environment's `DOCKER_HOST`, or the default socket, and
    # not before a command needs it: the agent starts without it (contract §7).
    driver = DockerDriver(
        docker.from_env,
        peers=Peers(
            worker=settings.peer_worker,
            ingress=settings.peer_ingress,
            proxy=settings.peer_proxy,
        ),
        proxy=ProxySettings(
            network=settings.proxy_probe_network,
            ping_port=settings.proxy_ping_port,
            bind_address=settings.proxy_bind_address,
        ),
        settle_seconds=settings.settle_seconds,
        stop_grace_seconds=settings.stop_grace_seconds,
        proxy_deadline_seconds=settings.apply_proxy_entrypoints_deadline_seconds,
        instance_network_pool=settings.instance_network_pool,
    )
    _refuse_networks_outside_the_pool(settings)
    uvicorn.run(create_app(settings, driver=driver), host=settings.listen_host, proxy_headers=False)
