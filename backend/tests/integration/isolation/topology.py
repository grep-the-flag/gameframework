"""Who is where, and who may therefore reach whom: derived from a game's manifest and
orchestrator-agent-contract.md §3.3, and from nothing else. It imports neither the product nor the
agent on purpose: a rule taken over from either would agree with its mistake.

A member is named by what it is: `<game>/main`, `<game>/companion`, or the service of `compose.yaml`
it runs as. The runtime is asked elsewhere and handed in as `shown`."""

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

WORKER, INGRESS, PROXY = "worker", "callback-ingress", "traefik"
PARTS = ("main", "companion")

Shown = Mapping[str, Mapping[str, str]]  # member -> network -> its address there


class Place(NamedTuple):
    """Somebody's address on a network."""

    member: str
    network: str
    address: str


def networks(manifest: Mapping[str, Any]) -> dict[str, set[str]]:
    """The kinds of network an instance of this game has, and who is on each (contract §3.3): `main`
    and `companion` for its own containers, the service's name for a peer."""
    companion = manifest.get("companion")
    found = {"mgmt": {"main", WORKER}}
    if manifest.get("solve_mode", "flag") == "callback":
        found["callback"] = {"main", INGRESS}
    if manifest["http"].get("player_facing", True) or manifest.get("tcp_ports"):
        found["proxy-main"] = {"main", PROXY}
    if companion is not None:
        if companion.get("http_port") or companion.get("tcp_ports"):
            found["proxy-companion"] = {"companion", PROXY}
        found["game"] = {"main", "companion"}
    return found


def serves(manifest: Mapping[str, Any]) -> dict[str, set[int]]:
    """The TCP ports each container of this game listens on, by its manifest."""

    def declared(block: Mapping[str, Any]) -> set[int]:
        return {port["port"] for port in block.get("tcp_ports", [])}

    found = {"main": {manifest["http"]["port"]} | declared(manifest)}
    companion = manifest.get("companion")
    if companion is not None:
        web = {companion["http_port"]} if "http_port" in companion else set[int]()
        found["companion"] = web | declared(companion)
    return found


class Topology:
    """The games of one run. `named` gives the name of a game's network of a kind; `shown` is what
    the runtime has: every address of every container of the run and of the stack."""

    def __init__(
        self, games: Mapping[str, Mapping[str, Any]], named: Callable[[str, str], str], shown: Shown
    ) -> None:
        self._games = games
        self._named = named
        self._shown = shown

    def derived(self) -> dict[str, set[str]]:
        """Every network of the run by its name, and who the contract puts on it."""
        return {
            self._named(game, kind): {f"{game}/{m}" if m in PARTS else m for m in members}
            for game, manifest in self._games.items()
            for kind, members in networks(manifest).items()
        }

    def own(self, vantage: str) -> set[str]:
        """The networks the contract puts this container on."""
        return {network for network, members in self.derived().items() if vantage in members}

    def beside(self, vantage: str) -> list[Place]:
        """The others on this container's derived networks, each at its address there."""
        derived = self.derived()
        return [
            Place(member, network, self._shown[member][network])
            for network in sorted(self.own(vantage))
            for member in sorted(derived[network] - {vantage})
        ]

    def elsewhere(self, vantage: str) -> list[Place]:
        """Every address the runtime shows for anybody else, outside this container's derived
        networks. One it should not be on counts as elsewhere, so a way opened by a wrong attachment
        is a way this finds."""
        own = self.own(vantage)
        return [
            Place(member, network, address)
            for member, attachments in sorted(self._shown.items())
            for network, address in sorted(attachments.items())
            if member != vantage and network not in own
        ]

    def witness(self, place: Place) -> str:
        """Somebody else on that very network, from whom the address can be reached."""
        return next(
            member
            for member, attachments in sorted(self._shown.items())
            if member != place.member and place.network in attachments
        )
