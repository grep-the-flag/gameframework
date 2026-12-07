import sys

import docker
import uvicorn
from pydantic import ValidationError

from gfagent.config import Settings
from gfagent.driver_docker import DockerDriver, Peers, ProxySettings
from gfagent.main import create_app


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
    )
    uvicorn.run(create_app(settings, driver=driver), host=settings.listen_host, proxy_headers=False)
