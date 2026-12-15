"""The derivation against the table of contract §3.3 written out: five shapes of a game, and in a
small world of two games who stands beside whom and who is elsewhere."""

from typing import Any

import pytest

from .topology import Place, Topology, networks, serves

WEB = {"http": {"port": 8080, "player_facing": True}}
NONE = {"http": {"port": 8080, "player_facing": False}}
TCP = {"tcp_ports": [{"port": 2222, "protocol": "tcp"}]}

SHAPES: list[tuple[str, dict[str, Any], dict[str, set[str]], dict[str, set[int]]]] = [
    (
        "a web page that reports its solves",
        {**WEB, "solve_mode": "callback"},
        {
            "mgmt": {"main", "worker"},
            "callback": {"main", "callback-ingress"},
            "proxy-main": {"main", "traefik"},
        },
        {"main": {8080}},
    ),
    (
        "nothing to see and nothing to dial",
        {**NONE, "solve_mode": "flag"},
        {"mgmt": {"main", "worker"}},
        {"main": {8080}},
    ),
    (
        "a TCP game",
        {**NONE, **TCP, "solve_mode": "flag"},
        {"mgmt": {"main", "worker"}, "proxy-main": {"main", "traefik"}},
        {"main": {8080, 2222}},
    ),
    (
        "a companion with the page, a main container that reports",
        {**NONE, "solve_mode": "callback", "companion": {"http_port": 8081}},
        {
            "mgmt": {"main", "worker"},
            "callback": {"main", "callback-ingress"},
            "proxy-companion": {"companion", "traefik"},
            "game": {"main", "companion"},
        },
        {"main": {8080}, "companion": {8081}},
    ),
    (
        "a web page beside a companion to dial, and the defaults left out",
        {"http": {"port": 8080}, "companion": TCP},
        {
            "mgmt": {"main", "worker"},
            "proxy-main": {"main", "traefik"},
            "proxy-companion": {"companion", "traefik"},
            "game": {"main", "companion"},
        },
        {"main": {8080}, "companion": {2222}},
    ),
]


@pytest.mark.parametrize(
    ("manifest", "expected", "ports"),
    [shape[1:] for shape in SHAPES],
    ids=[shape[0] for shape in SHAPES],
)
def test_a_manifest_gives_the_networks_of_the_contract_and_who_is_on_them(
    manifest: dict[str, Any], expected: dict[str, set[str]], ports: dict[str, set[int]]
) -> None:
    assert networks(manifest) == expected
    assert serves(manifest) == ports


def test_a_companion_that_publishes_nothing_is_on_the_game_network_alone() -> None:
    found = networks({**NONE, "solve_mode": "flag", "companion": {"resources": {}}})
    assert [kind for kind, members in found.items() if "companion" in members] == ["game"]


# One pair and one TCP game. What the runtime shows has one mistake in it: the pair's companion is
# on the pair's management network, which the derivation knows nothing of.
PAIR = {**WEB, "solve_mode": "flag", "companion": {}}
SHOWN = {
    "pair/main": {"mgmt-1": "10.1.0.2", "proxy-main-1": "10.2.0.2", "game-1": "10.3.0.1"},
    "pair/companion": {"game-1": "10.3.0.2", "mgmt-1": "10.1.0.9"},
    "tcp/main": {"mgmt-2": "10.4.0.2", "proxy-main-2": "10.5.0.2"},
    "worker": {"mgmt-1": "10.1.0.1", "mgmt-2": "10.4.0.1", "control": "10.9.0.5"},
    "traefik": {"proxy-main-1": "10.2.0.1", "proxy-main-2": "10.5.0.1", "edge": "10.8.0.2"},
    "backend": {"edge": "10.8.0.3", "control": "10.9.0.6"},
}


@pytest.fixture
def small() -> Topology:
    return Topology(
        games={"pair": PAIR, "tcp": {**NONE, **TCP, "solve_mode": "flag"}},
        named=lambda game, kind: f"{kind}-{ {'pair': 1, 'tcp': 2}[game] }",
        shown=SHOWN,
    )


def test_the_derived_members_are_those_of_every_game_under_the_networks_names(
    small: Topology,
) -> None:
    assert small.derived() == {
        "mgmt-1": {"pair/main", "worker"},
        "proxy-main-1": {"pair/main", "traefik"},
        "game-1": {"pair/main", "pair/companion"},
        "mgmt-2": {"tcp/main", "worker"},
        "proxy-main-2": {"tcp/main", "traefik"},
    }


def test_the_neighbours_of_a_container_are_the_others_on_its_derived_networks(
    small: Topology,
) -> None:
    assert small.beside("tcp/main") == [
        Place("worker", "mgmt-2", "10.4.0.1"),
        Place("traefik", "proxy-main-2", "10.5.0.1"),
    ]
    # Not its sibling on `mgmt`, where the derivation does not put it.
    assert small.beside("pair/companion") == [Place("pair/main", "game-1", "10.3.0.1")]


def test_elsewhere_is_every_address_the_runtime_shows_outside_the_derived_networks(
    small: Topology,
) -> None:
    found = small.elsewhere("pair/companion")
    assert {place.address for place in found} == {
        "10.1.0.1", "10.1.0.2", "10.2.0.1", "10.2.0.2", "10.4.0.1", "10.4.0.2", "10.5.0.1",
        "10.5.0.2", "10.8.0.2", "10.8.0.3", "10.9.0.5", "10.9.0.6",
    }  # fmt: skip
    # The network it should not be on counts as elsewhere, its own address there does not.
    assert "10.1.0.9" not in {place.address for place in found}


def test_the_control_for_an_address_is_somebody_else_on_that_very_network(small: Topology) -> None:
    places = small.elsewhere("tcp/main")
    assert len(places) == 11
    for place in places:
        other = small.witness(place)
        assert other != place.member and place.network in SHOWN[other]
