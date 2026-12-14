"""Where people sit: the players' machine on the players' network, for as long as it is needed."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from ...stack.compose_cli import REQUIRED
from ..harness import EDGE_ADDRESS, Player, Stack, docker, ssh_client
from .person import Machine

PLAYERS_MACHINE = Path(__file__).parent


@contextmanager
def players_machine(stack: Stack, players: Player) -> Generator[Machine]:
    """A container with a browser's part and an `ssh`, under an image name of the stack's own."""
    image = name = f"{stack.project}-h7"
    docker("build", "--quiet", "--tag", image, str(PLAYERS_MACHINE))
    try:
        hosts = {REQUIRED["GF_PLAYER_TCP_HOST"]: EDGE_ADDRESS}
        with ssh_client(name, players.network, image, hosts):
            there = ("docker", "exec", "--interactive", name)
            browser = ("python", "-u", "/machine.py", REQUIRED["GF_EVENT_DOMAIN"], EDGE_ADDRESS)
            yield Machine(there, (*there, *browser), "/home", REQUIRED["GF_FRONTEND_ORIGIN"])
    finally:
        docker("image", "rm", "--force", image, check=False)
