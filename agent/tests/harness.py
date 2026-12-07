"""The integration harness: a local registry, and fixture images built, pushed and pulled by digest.

The driver deploys only an image the daemon holds under a pulled digest (orchestrator agent
contract §3.5), so a fixture that was merely built would be refused. Each one is built from its
directory under `fixtures/minigames/`, pushed to a throwaway `registry:2`, dropped locally and
pulled back by the digest the registry reports: the way a catalog image arrives.

The registry is published on all interfaces on a fixed port, and the port is measured, not
chosen freely. Docker Desktop's daemon times out pushing to `localhost` on a port Docker picked
itself (the 49000s) and on a loopback-only binding (`127.0.0.1::5000`); a fixed low port works.
Port 5000, the obvious one, belongs to the AirPlay receiver on a Mac.
"""

import time
import urllib.request
from dataclasses import astuple, dataclass
from pathlib import Path

from docker import DockerClient
from docker.errors import APIError, NotFound
from docker.models.containers import Container

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "minigames"

REGISTRY_IMAGE = "registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
REGISTRY_PORT = 5001
# The base of the Python fixtures, also what the tests run as a one-shot client on a network.
PYTHON_IMAGE = "python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89"


@dataclass(frozen=True)
class FixtureImages:
    """Digest-pinned references to the fixtures, as the driver is asked to deploy them."""

    endpoint: str
    startup_fetcher: str
    pair_main: str
    pair_companion: str
    exits_at_start: str
    wont_start: str
    exits_late: str


def ensure_present(client: DockerClient, reference: str) -> None:
    try:
        client.images.get(reference)
    except NotFound:
        client.images.pull(reference)


def start_registry(client: DockerClient) -> tuple[Container, str]:
    ensure_present(client, REGISTRY_IMAGE)
    registry = client.containers.run(REGISTRY_IMAGE, detach=True, ports={"5000/tcp": REGISTRY_PORT})
    endpoint = f"localhost:{REGISTRY_PORT}"
    deadline = time.monotonic() + 30
    while True:
        try:
            with urllib.request.urlopen(f"http://{endpoint}/v2/", timeout=2):
                return registry, endpoint
        except OSError:
            if time.monotonic() > deadline:
                registry.remove(force=True)
                raise
            time.sleep(0.5)


def registry_digest(endpoint: str, name: str, tag: str) -> str:
    """The digest the registry itself gives a tag. The daemon's push stream is not a source: its
    shape differs between image stores."""
    accept = ", ".join(
        [
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ]
    )
    request = urllib.request.Request(
        f"http://{endpoint}/v2/{name}/manifests/{tag}", method="HEAD", headers={"Accept": accept}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.headers["Docker-Content-Digest"]


def build_pushed_and_pulled(client: DockerClient, endpoint: str, name: str, context: Path) -> str:
    repository = f"{endpoint}/{name}"
    client.images.build(path=str(context), tag=f"{repository}:fixture", rm=True)
    for event in client.images.push(repository, tag="fixture", stream=True, decode=True):
        if "error" in event:
            raise RuntimeError(f"pushing {repository}: {event['error']}")
    digest = registry_digest(endpoint, name, "fixture")
    # Dropped, and pulled back by digest: what the daemon then holds is what a pull by digest
    # leaves, and not a local build.
    client.images.remove(f"{repository}:fixture")
    reference = f"{repository}@{digest}"
    client.images.pull(reference)
    return reference


def build_fixtures(client: DockerClient, endpoint: str) -> FixtureImages:
    ensure_present(client, PYTHON_IMAGE)

    def built(name: str, directory: str) -> str:
        return build_pushed_and_pulled(client, endpoint, name, FIXTURES / directory)

    return FixtureImages(
        endpoint=endpoint,
        startup_fetcher=built("startup-fetcher", "startup-fetcher"),
        pair_main=built("pair-web-main", "pair-web/main"),
        pair_companion=built("pair-web-companion", "pair-web/companion"),
        exits_at_start=built("exits-at-start", "exits-at-start"),
        wont_start=built("wont-start", "wont-start"),
        exits_late=built("exits-late", "exits-late"),
    )


def remove_fixtures(client: DockerClient, images: FixtureImages) -> None:
    """Drop every fixture the harness pulled, so that nothing of a run stays on the daemon."""
    for reference in astuple(images)[1:]:  # the endpoint first, then the references
        try:
            client.images.remove(reference, force=True)
        except (NotFound, APIError):
            pass
