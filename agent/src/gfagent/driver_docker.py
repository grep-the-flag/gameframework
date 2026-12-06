from collections.abc import Callable

from docker import DockerClient
from pydantic import BaseModel

from gfagent.commands import CommandRequest, DeployInstanceRequest
from gfagent.responses import DeployedContainer, DeployInstanceResponse


class DockerDriver:
    """RED STUB, replaced in the next commit: it answers a success and creates nothing, so that
    each test of the driver fails on its own claim rather than at the import."""

    def __init__(self, client_factory: Callable[[], DockerClient]) -> None:
        self._client_factory = client_factory

    async def execute(self, command: str, request: CommandRequest) -> BaseModel:
        assert isinstance(request, DeployInstanceRequest)
        prefix = "gf-" + request.instance_id.replace("-", "") + "-"
        return DeployInstanceResponse(
            instance_id=request.instance_id,
            already_deployed=False,
            containers=[
                DeployedContainer(
                    role="main",
                    handle=prefix + "main",
                    image_digest="sha256:" + request.main.image.split("@sha256:")[1],
                    state="running",
                )
            ],
            networks=[],
        )
