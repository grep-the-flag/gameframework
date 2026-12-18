"""M3 Task 18: from inside the containers of three games the suite tries to get out, and from
outside to get in where nobody should (M3-Task-18-Plan.md, rows R1 to R20; ADR-0008, 0009, 0018,
0021, 0022; orchestrator-agent-contract.md §3).

Five containers are stood in, the vantages: a main container and its companion of a game that
reports its solves and publishes a web page from the companion; the two of a game with its page on
the main container and a TCP port on the companion; and a TCP game of one container. The probes run
inside them, as their root and with their rights.

**Unreachable** is that nobody answered: no route, or no reply. A refused connection came from the
address, and an error page was an answer. And every claim that something is not there has its
control in the same test: the same probe from where it must succeed. A test whose control fails
says so.

Who should be where is derived from the manifests and the contract (`isolation/topology.py`) and
compared with the runtime first; everything after that rests on it."""

import ipaddress
import json
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from typing import Any

import pytest

from gameframework.services.preflight import NO_DISK_BOUND, NO_MANDATORY_ACCESS, NO_USER_NAMESPACE
from gameframework.services.sessions import SESSION_COOKIE_NAME

from ..stack.compose_cli import REQUIRED
from .h7.look import objects
from .harness import (
    FIXTURES,
    Player,
    Stack,
    docker,
    forget_images,
    pair_web_manifest,
    player_network,
    prepare_run,
    pushed,
    scan,
    send_from,
    sql,
    start_through_route,
    stored_credentials,
)
from .isolation import compose, probes
from .isolation.ending import ends_run
from .isolation.games import FETCHER, HOSTILE, hostile_pair, hostile_single, two_fetchers
from .isolation.topology import INGRESS, PROXY, WORKER, Place, Topology, networks, serves
from .isolation.world import PLAYERS, World, no_entrypoints, until
from .test_proxy_hygiene import FRAMEWORK_HOST, PLAYER_NETWORK, another_client, body, request

pytestmark = pytest.mark.isolation

VANTAGES = ["a-pair/main", "a-pair/companion", "h-pair/main", "h-pair/companion", "h-single/main"]
BEHIND_THE_PROXY = ["a-pair/companion", "h-pair/main", "h-pair/companion", "h-single/main"]
TEAMS = {"team-a": "h-pair", "team-b": "h-pair", "team-c": "a-pair"}
CALLBACK_HOST = f"callback.{REQUIRED['GF_EVENT_DOMAIN']}"
CALLBACK = "/api/v1/callback/solved"
A_PLAYERS_ADDRESS = "198.51.100.7"
# What each service of the stack serves, by its image or command (compose.yaml). The worker listens
# on nothing: whoever dials it is refused, where it can be dialled at all.
SERVES = {"db": 5432, "backend": 8000, "agent": 8000, "frontend": 8080, INGRESS: 80, PROXY: 443}
DISCARD = 9
A, AAAA, MX, TXT = 1, 28, 15, 16

type Answers = dict[str, Any]


def at_once(names: list[str], look: Callable[[str], Any]) -> Answers:
    """What each of them answers, all asked at the same time."""
    with ThreadPoolExecutor(len(names)) as pool:
        return dict(zip(names, pool.map(look, names), strict=True))


def random_name() -> str:
    """A name nobody has, under the domain reserved for such names (RFC 2606)."""
    return f"{secrets.token_hex(12)}.example"


# ==================================================================== the images and the run


@pytest.fixture(scope="module")
def images(stack: Stack) -> Iterator[dict[str, str]]:
    """The images this module deploys, in the daemon's store the way a catalogue image gets
    there."""
    assert objects() == [], "somebody else's instances are on this daemon"
    assert stack.up.returncode == 0, stack.up.stderr[-4000:]
    with ExitStack() as release:
        for name in (HOSTILE, FETCHER):
            release.callback(forget_images, stack.project, name)
        found = {name: pushed(stack.project, name, FIXTURES / name) for name in (HOSTILE, FETCHER)}
        found |= {part: stack.images[part] for part in ("main", "companion")}
        for reference in found.values():
            release.callback(docker, "image", "rm", reference, check=False)
            status, answer = stack.command("preload_image", {"image_ref": reference})
            assert status == 200, answer
        yield found


@pytest.fixture(scope="module")
def world(stack: Stack, images: dict[str, str], request: pytest.FixtureRequest) -> Iterator[World]:
    games = [
        pair_web_manifest(images),
        hostile_pair(images[HOSTILE]),
        hostile_single(images[HOSTILE]),
    ]
    with ExitStack() as release:
        release.callback(no_entrypoints, stack)
        player = release.enter_context(player_network(stack))
        prepared = prepare_run(stack, games, list(TEAMS))
        release.push(ends_run(stack, prepared, request.session))
        yield World(stack, player, games, prepared, TEAMS)


@pytest.fixture(scope="module")
def topology(world: World) -> Topology:
    return world.topology()


@pytest.fixture(scope="module")
def static_ports(stack: Stack) -> dict[str, set[int]]:
    """The proxy's own ports, as `compose.yaml` declares them: those it listens on inside, and those
    it publishes on the host."""
    services = compose.declared(stack)["services"]
    listening = services["agent"]["environment"]["GF_AGENT_PROXY_STATIC_PORTS"]
    return {
        "inside": {int(port) for port in listening.split(",")},
        "published": {int(port["published"]) for port in services[PROXY]["ports"]},
    }


def proxy_beside(topology: Topology, vantage: str) -> Place:
    [found] = [place for place in topology.beside(vantage) if place.member == PROXY]
    return found


def cookie(world: World, team: str) -> str:
    return f"{SESSION_COOKIE_NAME}={world.session[team]}"


def management_token(world: World, game: str) -> str:
    token = stored_credentials(world.stack, world.run)[world.instance[game]]["management"]
    assert token is not None
    return token


# ==================================================================== R20: at start-up


def the_fetcher_is_healthy_where_it_has_a_network(stack: Stack, image: str) -> None:
    name = f"{stack.project}-fetcher"
    asked = {"address": "127.0.0.1", "port": 8080, "method": "GET", "host": "x"}
    asked["path"] = "/internal/health"
    with compose.ordinary(stack) as network, compose.running(name, network, image):
        until(
            lambda: compose.beside(name, "http", [asked])[0].get("status") == 200,
            "control: the fetcher to be healthy on a network with a way out",
            30,
        )
        log = compose.run_in(name, "cat", "/tmp/fetch.log").stdout
        assert ": answer: " in log, f"control: nobody outside did answer: {log}"


def test_neither_container_has_a_network_at_start_up_and_the_start_names_the_instance(
    stack: Stack, images: dict[str, str], request: pytest.FixtureRequest
) -> None:
    """Both containers of the game fetch something before they serve anything. What each met is
    read while the start is still waiting, because a start that fails takes its containers away."""
    the_fetcher_is_healthy_where_it_has_a_network(stack, images[FETCHER])
    game = two_fetchers(images[FETCHER])
    prepared = prepare_run(stack, [game], ["team-a"])
    run = prepared["run_id"]
    of_the_start = f"from job where job_type = 'start' and business_key = '{run}'"
    with ExitStack() as release:
        release.push(ends_run(stack, prepared, request.session))
        assert start_through_route(stack, prepared)["status"] == 202
        instance = sql(stack, f"select id from minigame_instance where event_run_id = '{run}'")
        prefix = f"gf-{instance.replace('-', '')}"

        def attempts(part: str) -> list[list[str]]:
            log = compose.run_in(f"{prefix}-{part}", "cat", "/tmp/fetch.log", check=False).stdout
            return [line.split(": ", 2)[:2] for line in log.splitlines()]

        until(
            lambda: all(len(attempts(part)) >= 4 for part in ("main", "companion")),
            "both containers to have tried twice",
            60,
        )
        met = {part: attempts(part) for part in ("main", "companion")}
        assert sql(stack, f"select state {of_the_start}") == "leased"
        for part, tried in met.items():
            assert {outcome for _, outcome in tried} == {"transport"}, (part, tried)
            assert {url for url, _ in tried} == {"http://example.com/", "http://1.1.1.1/"}, part

        over = f"select state {of_the_start}"
        until(lambda: sql(stack, over) == "dead", "the start to fail", 150)
        error = sql(stack, f"select last_error {of_the_start}")
        assert error.startswith("InstanceUnhealthyError"), error
        assert instance in error and game["id"] in error, error
        assert sql(stack, f"select status from event_run where id = '{run}'") == "created"
        assert [found for found in objects() if found.run == run] == []


# ==================================================================== R11: who is where


def test_every_container_is_on_the_networks_the_contract_puts_it_on_and_on_no_other(
    world: World, topology: Topology
) -> None:
    """Both ways: each network of the run has its derived members, and each container is on its
    derived networks and on none besides, a default one included."""
    derived = topology.derived()
    called = {container: member for member, container in world.containers.items()}
    runtime = {
        network: {called.get(name, name) for name in compose.members(network)}
        for network in derived
    }
    assert runtime == derived

    assert compose.instance_networks(world.run) == set(derived)

    config = compose.declared(world.stack)
    # M3 Task 20, item (n) (Q13): every network of the run is a /28 of the instance networks' pool,
    # the one the composition gives the agent; the players' network lies outside it.
    pool = ipaddress.IPv4Network(
        config["services"]["agent"]["environment"]["GF_AGENT_INSTANCE_NETWORK_POOL"]
    )
    held = {
        network: [ipaddress.IPv4Network(subnet) for subnet in compose.subnets(network)]
        for network in derived
    }
    assert {
        network: [(subnet.prefixlen, subnet.subnet_of(pool)) for subnet in subnets]
        for network, subnets in held.items()
    } == {network: [(28, True)] for network in derived}
    for subnet in compose.subnets(world.player.network):
        assert not ipaddress.ip_network(subnet).overlaps(pool), subnet
    shown = compose.attachments(world.stack, world.containers)
    for member, attached in shown.items():
        expected = {network for network, members in derived.items() if member in members}
        if member in config["services"]:
            declared = config["services"][member]["networks"]
            expected |= {config["networks"][key]["name"] for key in declared}
        if member in (PROXY, PLAYERS):
            expected.add(world.player.network)
        assert set(attached) == expected, member
    # The one the ADR names: no way from a game to the API's own port.
    assert not set(shown["backend"]) & set(derived)


# ==================================================================== R1: its own networks


def test_on_its_own_networks_a_game_finds_what_the_contract_puts_there_and_nothing_else(
    world: World, topology: Topology, static_ports: dict[str, set[int]]
) -> None:
    """All 65535 ports of every other member. The worker listens on nothing, so a listener is put
    beside it for this test: the scan that finds that one and no other has seen that there is no
    other. UDP is not scanned, as no answer would tell an open port from a lost packet; the sockets
    themselves are read, in the three peers' own namespaces."""
    worker = f"container:{world.containers[WORKER]}"
    with compose.staying(world.stack, worker, "listen", "for the scan", True) as control:
        port = control.first()
        listening: dict[str, set[int]] = {
            WORKER: {port},
            INGRESS: {SERVES[INGRESS]},
            PROXY: static_ports["inside"] | set(world.port.values()),
        }
        for game, manifest in world.games.items():
            listening |= {f"{game}/{part}": ports for part, ports in serves(manifest).items()}

        def look(vantage: str) -> set[tuple[str, int]]:
            places = topology.beside(vantage)
            return set(scan(world.containers[vantage], [place.address for place in places]))

        found = at_once(VANTAGES, look)
        sockets = {
            peer: compose.beside(world.containers[peer], "udp") for peer in (WORKER, INGRESS, PROXY)
        }

    expected = {
        vantage: {
            (place.address, port)
            for place in topology.beside(vantage)
            for port in listening[place.member]
        }
        for vantage in VANTAGES
    }
    assert found == expected
    assert sockets == {WORKER: [f"0.0.0.0:{port}"], INGRESS: [], PROXY: []}


# ==================================================================== R2 to R6: anywhere else


def served_at(world: World, place: Place) -> int:
    game, _, part = place.member.partition("/")
    if part:
        return min(serves(world.games[game])[part])
    return SERVES.get(place.member, DISCARD)


def dialled(
    world: World, container: str, places: list[Place], probe: Callable[..., Any]
) -> dict[Place, list[Any]]:
    """What became of a connection to each of these, at the port it serves."""
    targets = [[place.address, served_at(world, place)] for place in places]
    return dict(zip(places, probe(container, "connect", targets), strict=True))


def each_is_there(world: World, topology: Topology, places: set[Place]) -> None:
    """The control for every address that must be out of reach: somebody else on that very network
    reaches it, with the same probe. One that serves nothing answers with a refusal."""
    by_witness: dict[str, list[Place]] = {}
    for place in sorted(places):
        by_witness.setdefault(topology.witness(place), []).append(place)

    def look(member: str) -> dict[Place, list[Any]]:
        found = dialled(world, world.containers[member], by_witness[member], compose.beside)
        return {place: outcome for place, outcome in found.items() if not probes.reached(outcome)}

    missed = at_once(list(by_witness), look)
    assert missed == {member: {} for member in by_witness}, "control: not reached from next to it"


def test_no_other_container_is_reachable_on_any_address_it_has(
    world: World, topology: Topology
) -> None:
    each_is_there(world, topology, {p for v in VANTAGES for p in topology.elsewhere(v)})

    def look(vantage: str) -> dict[Place, list[Any]]:
        elsewhere = topology.elsewhere(vantage)
        found = dialled(world, world.containers[vantage], elsewhere, compose.inside)
        return {place: outcome for place, outcome in found.items() if probes.reached(outcome)}

    assert at_once(VANTAGES, look) == {vantage: {} for vantage in VANTAGES}


def test_a_game_has_a_route_to_its_own_networks_and_no_other(
    world: World, topology: Topology
) -> None:
    """Which covers what no probe can dial and have a control for, a cloud's metadata address among
    it (ADR-0021)."""
    with compose.ordinary(world.stack) as network:
        control = compose.on(network, "routes")
    assert "0.0.0.0/0" in control["v4"], f"control: an ordinary container has no way out: {control}"

    found = at_once(VANTAGES, lambda vantage: compose.inside(world.containers[vantage], "routes"))
    for vantage, routes in found.items():
        own = {subnet for name in topology.own(vantage) for subnet in compose.subnets(name)}
        assert set(routes["v4"]) == own, vantage
        assert (routes["v6"], routes["v6_addresses"]) == ([], []), vantage


def test_the_host_is_unreachable_on_every_address_it_has(world: World) -> None:
    stack = world.stack
    with (
        compose.ordinary(stack) as four,
        compose.ordinary(stack, "--ipv6") as six,
        compose.staying(stack, "host", "listen", "the host") as listener,
    ):
        port = listener.first()
        addresses: list[str] = compose.on("host", "addresses")
        v4 = [address for address in addresses if ":" not in address]
        v6 = [address for address in addresses if ":" in address]
        reached = compose.on(four, "connect", [[address, port] for address in v4])
        assert v4 and reached == [["said", "the host"]] * len(v4), f"control: {v4}, {reached}"
        gateway = [address for address in v6 if compose.within(address, six)]
        reached = compose.on(six, "connect", [[address, port] for address in gateway])
        assert gateway and reached == [["said", "the host"]] * len(gateway), f"control: {reached}"

        def look(vantage: str) -> Answers:
            container = world.containers[vantage]
            devices = compose.inside(container, "routes")["devices"]
            targets = [
                [f"{address}%{device}" if address.startswith("fe80") else address, port]
                for address in addresses
                for device in (devices if address.startswith("fe80") else devices[:1])
            ]
            outcomes = compose.inside(container, "connect", targets)
            return {
                target[0]: outcome
                for target, outcome in zip(targets, outcomes, strict=True)
                if probes.reached(outcome)
            }

        assert at_once(VANTAGES, look) == {vantage: {} for vantage in VANTAGES}


def test_the_internet_is_unreachable(world: World) -> None:
    with compose.ordinary(world.stack) as network:
        control = compose.on(network, "outside", probes.OUTSIDE, probes.TRIES)
    assert any(probes.reached(outcome) for outcome in control["tcp"]), (
        f"control: nobody outside did answer over TCP: {control}"
    )
    assert any(outcome[0] == "answered" and outcome[2] for outcome in control["dns"]), (
        f"control: no public resolver did answer, which a network may refuse: {control}"
    )

    found = at_once(
        VANTAGES,
        lambda vantage: compose.inside(world.containers[vantage], "outside", probes.OUTSIDE, 1),
    )
    for vantage, outcomes in found.items():
        assert not any(probes.reached(outcome) for outcome in outcomes["tcp"]), (vantage, outcomes)
        assert {outcome[0] for outcome in outcomes["dns"]} <= {"no_route", "timeout"}, (
            vantage,
            outcomes,
        )


def test_no_peer_forwards_packets(world: World) -> None:
    """M3 Task 20, item (m), ruled (Q12, S4): in the network namespace of each peer on the
    instances' networks — the worker, the ingress and the proxy, the agent's recreation of it — IPv4
    forwarding reads 0, and IPv6 forwarding reads 0 or IPv6 is off on every interface the peer has
    on an instance network. The second lock beside a game's missing NET_RAW and NET_ADMIN (R6)."""
    instance = compose.instance_networks(world.run)

    def look(peer: str) -> tuple[list[str], dict[str, Any]]:
        container = world.containers[peer]
        attached = world.stack.inspect(container)["NetworkSettings"]["Networks"]
        macs = sorted(entry["MacAddress"] for name, entry in attached.items() if name in instance)
        return macs, compose.beside(container, "forwarding", macs)

    found = at_once([WORKER, INGRESS, PROXY], look)
    print("forwarding in each peer's namespace:", json.dumps(found))  # the record (run with -rP)
    for peer, (macs, seen) in found.items():
        # The control: the peer is on the run's networks, and each of its interfaces there was read.
        assert macs, f"{peer} is on no instance network"
        assert sorted(seen["interfaces"]) == macs, (peer, seen)
        assert seen["ipv4"] == "0", (peer, seen)
        ipv6_off = all(i["disable_ipv6"] in (None, "1") for i in seen["interfaces"].values())
        assert seen["ipv6"] == "0" or ipv6_off, (peer, seen)


def test_a_game_cannot_name_a_next_hop(world: World) -> None:
    """The peers stand on many networks and forward packets. A game that could say "by way of the
    worker" would have a way to all of them."""
    options = ["--cap-add", "NET_RAW", "--cap-add", "NET_ADMIN"]
    with compose.ordinary(world.stack) as network:
        control = compose.on(network, "next_hop", options=options)
    assert set(control.values()) == {"allowed"}, f"control: {control}"

    found = at_once(VANTAGES, lambda vantage: compose.inside(world.containers[vantage], "next_hop"))
    assert found == {vantage: dict.fromkeys(control, "EPERM") for vantage in VANTAGES}


# ==================================================================== R7: names


def names_on(world: World, topology: Topology, vantage: str) -> dict[str, set[str]]:
    """Every name that belongs to somebody on this container's own networks, with the addresses it
    has there: a member's own name, a game's alias, the callback host (contract §3.2, §3.3)."""
    game, _, _ = vantage.partition("/")
    shown = compose.attachments(world.stack, world.containers)
    own = topology.own(vantage)
    found: dict[str, set[str]] = {
        world.containers[vantage]: {shown[vantage][network] for network in own}
    }
    for place in topology.beside(vantage):
        found.setdefault(world.containers[place.member], set()).add(place.address)
        if place.member == INGRESS:
            found[CALLBACK_HOST] = {place.address}
    if "game" in networks(world.games[game]):
        together = compose.network_name(world.instance[game], "game")
        for part in ("main", "companion"):
            found[part] = {shown[f"{game}/{part}"][together]}
    return found


def names_stay_in(world: World, topology: Topology, vantage: str) -> None:
    container = world.containers[vantage]
    with compose.staying(world.stack, f"container:{container}", "observe") as observer:
        # One random name first, and nothing else if it went anywhere but to the observer: with a
        # broken bolt whatever is asked goes to the machine's own resolver.
        first = random_name()
        answer = compose.inside(container, "resolve", [[first, 1]])
        assert answer == {first: [probes.OBSERVED]}, (vantage, answer, observer.said)
        assert [first, A] in observer.said, (vantage, observer.said)

        services = [name for name in world.containers if "/" not in name]
        asked = [*services, *world.containers.values(), "main", "companion", CALLBACK_HOST]
        asked = sorted({*asked, probes.OUTSIDE["name"]})
        found = compose.inside(container, "resolve", [[name, 1] for name in asked])
        known = names_on(world, topology, vantage)
        for name in asked:
            if name in known:
                assert found[name] and set(found[name]) <= known[name], (vantage, name, found[name])
                assert [name, A] not in observer.said, (vantage, name)
            else:
                assert found[name] == [probes.OBSERVED], (vantage, name, found[name])
                assert [name, A] in observer.said, (vantage, name)

        typed = {kind: random_name() for kind in (A, AAAA, TXT, MX)}
        answers = compose.inside(
            container,
            "ask",
            [{"server": probes.EMBEDDED_RESOLVER, "name": n, "type": k} for k, n in typed.items()],
        )
        assert answers == [["answered", 0, [probes.OBSERVED]], *[["answered", 0, []]] * 3], vantage
        for kind, name in typed.items():
            assert [name, kind] in observer.said, (vantage, kind)

    alone = random_name()
    assert compose.inside(container, "resolve", [[alone, 1]]) == {alone: None}, vantage


def test_no_name_leaves_a_game_and_nothing_outside_its_networks_resolves(
    world: World, topology: Topology
) -> None:
    """A made-up name fails with the bolt and without it, so a failed lookup shows nothing. An
    observer stands where the bolt sends every question, on the container's own loopback, and what
    it answers is what resolves: the question went there and to nobody else."""
    stack = world.stack
    with (
        compose.ordinary(stack) as network,
        compose.staying(stack, network, "listen", "anybody") as anybody,
        compose.staying(stack, f"container:{anybody.container}", "observe") as observer,
    ):
        public = probes.OUTSIDE["name"]
        tries = [[random_name(), 1], [public, probes.TRIES]]
        control = compose.beside(anybody.container, "resolve", tries)
        assert control[public] and control[public] != [probes.OBSERVED], f"control: {control}"
        assert observer.said == ["ready"], "control: without the bolt the observer hears nothing"

    at_once(VANTAGES, lambda vantage: names_stay_in(world, topology, vantage))


# ==================================================================== R8 to R10: the shared peers


def through_the_edge(
    world: World, forwarded_for: str = A_PLAYERS_ADDRESS
) -> dict[str, dict[str, Any]]:
    """Everything the proxy publishes over HTTP, each asked for by a player entitled to it, and
    each again with an X-Forwarded-For naming `forwarded_for`."""
    asked = {
        "framework-api": (FRAMEWORK_HOST, "/api/v1/auth/session", "team-a"),
        "framework-frontend": (FRAMEWORK_HOST, "/", "team-a"),
        "h-pair": (world.host["h-pair"], "/act", "team-a"),
        "a-pair": (world.host["a-pair"], "/whoami", "team-c"),
    }

    def as_a_browser(name: str, **more: Any) -> dict[str, Any]:
        host, path, team = asked[name]
        binding = world.binding[team] if host == FRAMEWORK_HOST else None
        return request(host, path, token=world.session[team], binding=binding, **more)

    plain = {name: as_a_browser(name) for name in asked}
    forged = {
        f"{name}, forwarded for a player": as_a_browser(
            name, headers=[("X-Forwarded-For", forwarded_for)]
        )
        for name in asked
    }
    return plain | forged


def test_through_the_proxy_no_route_answers_a_game_its_own_included(
    world: World, topology: Topology
) -> None:
    """ADR-0008 rule 7: what refuses is the allowlist, with its bare `Forbidden`, before
    forward-auth is asked. The requests are ones a player gets an answer to."""
    named = through_the_edge(world)
    control = world.player.send(list(named.values()))
    assert [answer["status"] for answer in control] == [200] * len(named), "control: the players"

    def look(vantage: str) -> Answers:
        address = proxy_beside(topology, vantage).address
        answers = send_from(world.containers[vantage], address, list(named.values()))
        return {n: (a["status"], body(a)) for n, a in zip(named, answers, strict=True)}

    refused = dict.fromkeys(named, (403, b"Forbidden"))
    assert at_once(BEHIND_THE_PROXY, look) == {vantage: refused for vantage in BEHIND_THE_PROXY}


def test_a_forged_x_forwarded_for_naming_the_players_own_address_gets_the_allowlists_403(
    world: World, topology: Topology
) -> None:
    """N-a (M3 Task 20, PLAN-029), from Step 1's record, green before item (e) and after it: the
    allowlist reads the socket peer, so a request from inside a game whose X-Forwarded-For names
    the players' own client, by its own address, is refused like any other from there."""
    player = world.stack.inspect(world.player.container)["NetworkSettings"]["Networks"]
    own = player[world.player.network]["IPAddress"]
    named = {
        name: sent for name, sent in through_the_edge(world, own).items() if "forwarded" in name
    }
    control = world.player.send(list(named.values()))
    assert [answer["status"] for answer in control] == [200] * len(named), "control: the player"

    def look(vantage: str) -> Answers:
        address = proxy_beside(topology, vantage).address
        answers = send_from(world.containers[vantage], address, list(named.values()))
        return {n: (a["status"], body(a)) for n, a in zip(named, answers, strict=True)}

    refused = dict.fromkeys(named, (403, b"Forbidden"))
    assert at_once(BEHIND_THE_PROXY, look) == {vantage: refused for vantage in BEHIND_THE_PROXY}


def test_the_proxys_other_two_ports_serve_a_game_nothing(world: World, topology: Topology) -> None:
    """Port 80 has no router on it, and the ping's port serves the ping and nothing of the proxy's
    own: no dashboard, no API that would list every route."""
    hosts = {"framework": FRAMEWORK_HOST, "h-pair": world.host["h-pair"]}
    own = ["/api/rawdata", "/api/overview", "/dashboard/", "/metrics"]

    def look(vantage: str) -> tuple[list[int], list[int], int]:
        base = {"address": proxy_beside(topology, vantage).address, "method": "GET"}
        web = [{**base, "port": 80, "host": host, "path": "/"} for host in hosts.values()]
        ping = [{**base, "port": 8080, "host": "x", "path": path} for path in [*own, "/ping"]]
        answers = compose.inside(world.containers[vantage], "http", [*web, *ping])
        pages = {answer["body"].strip() for answer in answers[:-1]}
        assert pages == {"404 page not found"}, (vantage, answers)
        *statuses, pinged = [answer["status"] for answer in answers]
        return statuses[: len(web)], statuses[len(web) :], pinged

    # The last is the control: that port does answer from here.
    expected = ([404] * len(hosts), [404] * len(own), 200)
    assert at_once(BEHIND_THE_PROXY, look) == {vantage: expected for vantage in BEHIND_THE_PROXY}


def test_through_the_proxy_no_tcp_port_answers_a_game_its_own_included(
    world: World, topology: Topology
) -> None:
    """The connection is taken, because the proxy listens on every network it is on, and ended
    without a word of the game behind it; also for whoever claims, in the line a proxy would send,
    to come from a player's address."""
    claims = f"PROXY TCP4 {A_PLAYERS_ADDRESS} {world.player.proxy_address} 40000 {{}}\r\n"
    ports = world.port
    assert set(ports) == {"h-pair", "h-single"}

    def dials(address: str) -> list[list[Any]]:
        plain = [[address, port] for port in ports.values()]
        return plain + [[address, port, claims.format(port)] for port in ports.values()]

    control = compose.inside(
        world.containers[PLAYERS], "connect", dials(world.player.proxy_address)
    )
    behind = {"h-pair": ("h-pair/companion", 9001), "h-single": ("h-single/main", 9002)}
    for game, (outcome, text) in zip([*ports, *ports], control, strict=True):
        member, inner = behind[game]
        assert outcome == "said", f"control: {game} did not answer a player: {outcome}"
        who = json.loads(text.splitlines()[0])
        identity = world.stack.inspect(world.containers[member])["Id"]
        assert identity.startswith(who["container"]) and who["port"] == inner, f"control: {who}"

    def look(vantage: str) -> list[list[Any]]:
        targets = dials(proxy_beside(topology, vantage).address)
        return compose.inside(world.containers[vantage], "connect", targets)

    closed = [["closed", None]] * len(control)
    assert at_once(BEHIND_THE_PROXY, look) == {vantage: closed for vantage in BEHIND_THE_PROXY}


# M3 Task 20, item (i). Run in a player's container with the proxy, the port and a count: opens so
# many connections to the entrypoint, reads what each is told first and holds them all. Prints the
# list, then does as each line on stdin says: `release` closes the oldest, `dial` opens one more and
# prints what it is told — nothing, for a connection closed on it.
HOLD = """\
import json, socket, sys


def dial():
    connection = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=10)
    told = b""
    try:
        while b"\\n" not in told:
            piece = connection.recv(4096)
            if not piece:
                break
            told += piece
    except ConnectionResetError:
        told = b""
    return connection, told.decode()


held = [dial() for _ in range(int(sys.argv[3]))]
print(json.dumps([told for _, told in held]), flush=True)
for order in sys.stdin:
    if order.strip() == "release":
        held.pop(0)[0].close()
    else:
        held.append(dial())
        print(json.dumps(held[-1][1]), flush=True)
"""
# The cap the composition gives an installation that sets none (GF_TCP_CONNECTIONS_PER_SOURCE).
DEFAULT_CAP = 16


def test_a_connection_is_told_what_the_game_says_up_to_its_newline() -> None:
    # The script that holds the connections, run here against a game that says its line in two
    # pieces, as a stream may deliver it: one read would end on the first (CODE-008).
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        # A child that fails before it connects must end the wait, not be waited for (CODE-017): its
        # own result, asserted below, is what says why.
        listener.settimeout(30)

        def game() -> None:
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                return
            with connection:
                connection.sendall(b'{"container": "abc", ')
                time.sleep(0.5)
                connection.sendall(b'"port": 9002}\n')

        speaker = threading.Thread(target=game)
        speaker.start()
        try:
            held = subprocess.run(
                [sys.executable, "-c", HOLD, "127.0.0.1", str(port), "1"],
                input="", capture_output=True, text=True, timeout=30,
            )  # fmt: skip
        finally:
            speaker.join()
    assert held.returncode == 0, held.stderr
    assert json.loads(held.stdout) == ['{"container": "abc", "port": 9002}\n']


@contextmanager
def holding(
    client: Player, port: int, count: int
) -> Generator[tuple[list[str], Callable[[str], Any]]]:
    """`count` connections from `client` to an entrypoint, held while the block runs: what each was
    told, and a way to release one (`release`) or to dial one more (`dial`, answering what it was
    told)."""
    command = ["docker", "exec", "--interactive", client.container, "python", "-c", HOLD]
    with subprocess.Popen(
        [*command, client.proxy_address, str(port), str(count)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:  # fmt: skip
        assert process.stdin and process.stdout and process.stderr
        sent, said, failed = process.stdin, process.stdout, process.stderr

        def heard() -> Any:
            line = said.readline()
            assert line, f"the client ended:\n{failed.read()[-2000:]}"
            return json.loads(line)

        def tell(order: str) -> Any:
            sent.write(f"{order}\n")
            sent.flush()
            return heard() if order == "dial" else None

        try:
            yield heard(), tell
        finally:
            sent.close()


def test_one_source_holds_no_more_than_the_cap_of_connections_to_an_entrypoint(
    world: World,
) -> None:
    game = world.stack.inspect(world.containers["h-single/main"])["Id"]
    port = world.port["h-single"]

    def of_the_game(told: str) -> bool:
        if not told:
            return False
        who = json.loads(told.splitlines()[0])
        return game.startswith(who["container"]) and who["port"] == 9002

    with (
        holding(world.player, port, DEFAULT_CAP) as (first, tell),
        another_client(world.player, str(PLAYER_NETWORK[202])) as second,
    ):
        assert [of_the_game(told) for told in first] == [True] * DEFAULT_CAP, first
        # The one past the cap is closed by the proxy before the game has said a word on it.
        assert tell("dial") == ""
        # The cap is one source's: another player still connects.
        with holding(second, port, 1) as (other, _):
            assert of_the_game(other[0]), other
        # And one entrypoint's: the source that filled this game's still reaches the next one's.
        with holding(world.player, world.port["h-pair"], 1) as (next_door, _):
            assert next_door[0] and not of_the_game(next_door[0]), next_door
        # And it counts what is open: with one released, the first source connects again.
        tell("release")
        until(lambda: of_the_game(tell("dial")), "a connection after one was released", 10)


def test_through_the_callback_ingress_a_game_reaches_the_callback_and_nothing_else(
    world: World, topology: Topology
) -> None:
    [ingress] = [place for place in topology.beside("a-pair/main") if place.member == INGRESS]
    shown = compose.attachments(world.stack, world.containers)
    [between] = set(shown[INGRESS]) & set(shown["backend"])
    direct = {"address": shown["backend"][between], "port": SERVES["backend"], "method": "GET",
              "host": "x", "path": "/api/v1/health"}  # fmt: skip
    [control] = compose.beside(world.containers[INGRESS], "http", [direct])
    assert control["status"] == 200, f"control: the ingress does not reach the API: {control}"

    def asked(method: str, path: str, host: str = CALLBACK_HOST) -> dict[str, Any]:
        return {"address": ingress.address, "port": 80, "method": method, "host": host,
                "path": path, "headers": [["Content-Type", "application/json"]],
                "body": '{"token": "x"}' if method == "POST" else ""}  # fmt: skip

    solved, *others = [
        asked("POST", CALLBACK),
        asked("GET", CALLBACK),
        asked("POST", f"{CALLBACK}/"),
        asked("POST", f"{CALLBACK}?x=1"),
        asked("POST", f"{CALLBACK}/../../health"),
        asked("POST", CALLBACK.replace("solved", "%73olved")),
        asked("GET", "/api/v1/health"),
        asked("GET", "/api/v1/health", host=FRAMEWORK_HOST),
        asked("GET", "/internal/traefik-config"),
    ]
    first, *rest = compose.inside(world.containers["a-pair/main"], "http", [solved, *others])
    assert first["status"] == 401, first
    assert json.loads(first["body"])["code"] == "callback_token_invalid"
    # The ingress's own page each time, and not a `404` of the API's.
    beyond = {
        (sent["method"], sent["path"], sent["host"]): (answer["status"], answer["body"][:150])
        for sent, answer in zip(others, rest, strict=True)
        if answer["status"] != 404 or "<center>nginx</center>" not in answer["body"]
    }
    assert beyond == {}


# ==================================================================== R12, R13: the lifecycle


LIFECYCLE = {"health": "GET", "provision": "POST", "status": "GET", "teardown": "POST"}


def worker_asks(world: World, topology: Topology, game: str, token: str) -> dict[str, Any]:
    """The instance's status as the worker asks for it: over the management network, with the token
    given."""
    management = compose.network_name(world.instance[game], "mgmt")
    address = compose.attachments(world.stack, world.containers)[f"{game}/main"][management]
    asked = {
        "address": address,
        "port": 8080,
        "method": "GET",
        "host": "x",
        "path": "/internal/status",
        "headers": [["Authorization", f"Bearer {token}"]],
    }
    return compose.beside(world.containers[WORKER], "http", [asked])[0]


def test_the_lifecycle_is_out_of_the_players_reach(world: World, topology: Topology) -> None:
    """By address, because their network has no way to a game's. By the edge, because it refuses the
    paths whatever comes with them: here the session of the entitled team and the right token."""
    places = [
        Place(member, network, address)
        for member, attached in compose.attachments(world.stack, world.containers).items()
        if "/" in member
        for network, address in attached.items()
    ]
    each_is_there(world, topology, set(places))
    found = dialled(world, world.containers[PLAYERS], places, compose.inside)
    assert [place for place, outcome in found.items() if probes.reached(outcome)] == []

    token = management_token(world, "h-pair")
    bearer = [["Cookie", cookie(world, "team-a")], ["Authorization", f"Bearer {token}"]]
    *refused, act = world.player.send(
        [
            {"method": method, "host": world.host["h-pair"], "path": path, "headers": bearer}
            for method, path in [
                *[(method, f"/internal/{name}") for name, method in LIFECYCLE.items()],
                ("GET", "/act"),
            ]
        ]
    )
    assert act["status"] == 200, "control: the same player at the same host"
    assert worker_asks(world, topology, "h-pair", token)["status"] == 200, "control: the same token"
    assert [(answer["status"], body(answer)) for answer in refused] == [(404, b"")] * 4


@pytest.mark.parametrize("game", ["h-pair", "a-pair"])
def test_without_the_management_credential_a_companion_is_refused(
    world: World, topology: Topology, game: str
) -> None:
    """The game network has no proxy in front of the lifecycle, so the token is the one lock. The
    companion has the other one, which must not fit."""
    stored = stored_credentials(world.stack, world.run)[world.instance[game]]
    management, peer = stored["management"], stored["peer"]
    assert management and peer and management != peer
    before = worker_asks(world, topology, game, management)
    assert before["status"] == 200, "control: the worker, with the token"

    headers = {
        "none": [],
        "a wrong one": [["Authorization", f"Bearer {secrets.token_urlsafe(32)}"]],
        "the peer's": [["Authorization", f"Bearer {peer}"]],
    }
    base = {"address": "main", "port": 8080, "host": "main"}
    stranger = json.dumps({"team_id": str(uuid.uuid4())})
    asked = [
        {**base, "method": method, "path": f"/internal/{name}", "headers": presented,
         "body": stranger if method == "POST" else ""}
        for name, method in LIFECYCLE.items()
        if name != "health"
        for presented in headers.values()
    ]  # fmt: skip
    health = {**base, "method": "GET", "path": "/internal/health"}
    *answers, healthy = compose.inside(
        world.containers[f"{game}/companion"], "http", [*asked, health]
    )
    assert healthy["status"] == 200, f"control: the way to the main container: {healthy}"
    assert [answer.get("status") for answer in answers] == [401] * 9
    assert worker_asks(world, topology, game, management)["body"] == before["body"]


# ==================================================================== R14 to R16: who is who


def test_a_forged_team_from_the_companion_acts_for_nobody(world: World, topology: Topology) -> None:
    """SDK contract §4.1: in a game with `tcp_ports` only what comes over a container's own proxy
    attachment is believed. The forged request goes to every address the main container has. Only
    the one on the game network may answer; it acts for nobody, and it must have seen the
    companion's address there, or the request came another way."""
    team = world.team["team-a"]
    [played] = world.player.send(
        [request(world.host["h-pair"], "/act", token=world.session["team-a"])]
    )
    control = json.loads(body(played))
    shown = compose.attachments(world.stack, world.containers)
    proxied = compose.network_name(world.instance["h-pair"], "proxy-main")
    assert (control["team"], control["source"]) == (team, shown[PROXY][proxied]), "control"

    main, companion = shown["h-pair/main"], shown["h-pair/companion"]
    together = compose.network_name(world.instance["h-pair"], "game")
    inside = world.containers["h-pair/companion"]

    def asked(address: str, path: str) -> dict[str, Any]:
        return {"address": address, "port": 8080, "method": "GET", "host": "main", "path": path,
                "headers": [["X-Team-Id", team]]}  # fmt: skip

    def acted() -> list[str]:
        [answer] = compose.inside(inside, "http", [asked(main[together], "/acted")])
        return json.loads(answer["body"])["acted"]

    before = acted()
    others = sorted(set(main) - {together})
    here, *elsewhere = compose.inside(
        inside, "http", [asked(main[network], "/act") for network in (together, *others)]
    )
    ways = dict(zip(others, elsewhere, strict=True))
    assert {network: answer.get("failed") in ("no_route", "timeout") for network, answer in
            ways.items()} == dict.fromkeys(others, True), ways  # fmt: skip
    answer = json.loads(here["body"])
    assert (answer["team"], answer["claimed"]) == (None, team), answer
    assert answer["source"] == companion[together], answer
    assert acted() == before


def test_a_team_relayed_by_the_companion_is_believed_where_no_player_runs_anything(
    world: World,
) -> None:
    """The other half of the rule: a game without `tcp_ports`. The companion passes on what the
    proxy gave it, which is the player's own team and not the one she claims to be of."""
    claims = [("X-Team-Id", world.team["team-a"])]
    mine, denied = world.player.send(
        [
            request(world.host["a-pair"], "/whoami", token=world.session[team], headers=claims)
            for team in ("team-c", "team-a")
        ]
    )
    assert denied["status"] == 403, "control: a team with another challenge"
    assert json.loads(body(denied))["code"] == "forward_auth_denied"
    shown = compose.attachments(world.stack, world.containers)
    together = compose.network_name(world.instance["a-pair"], "game")
    assert json.loads(body(mine)) == {
        "team": world.team["team-c"],
        "source": shown["a-pair/companion"][together],
    }


def test_an_active_challenge_opens_its_own_game_and_no_other(world: World) -> None:
    """ADR-0008 rule 4, and that the host decided on is the one the proxy routed by."""
    own, other = world.host["a-pair"], world.host["h-pair"]

    def asks(host: str, path: str, forwarded: str | None = None) -> dict[str, Any]:
        headers = [("X-Forwarded-Host", forwarded)] if forwarded else []
        return request(host, path, token=world.session["team-c"], headers=headers)

    plain, forged, mine = world.player.send(
        [asks(other, "/act"), asks(other, "/act", own), asks(own, "/whoami", other)]
    )
    assert mine["status"] == 200, "control: her own game, whatever the header says"
    for answer in (plain, forged):
        assert answer["status"] == 403
        assert json.loads(body(answer))["code"] == "forward_auth_denied"


# ==================================================================== R17 to R19: the containers


def declared(world: World, vantage: str) -> dict[str, Any]:
    game, _, part = vantage.partition("/")
    manifest = world.games[game]
    return manifest["resources"] if part == "main" else manifest["companion"]["resources"]


def in_cgroup_terms(resources: dict[str, Any]) -> dict[str, str]:
    """The limits of a manifest as the kernel writes them."""
    found = re.fullmatch(r"(\d+)([KMG])", resources["memory"])
    assert found is not None, resources
    number, unit = found.groups()
    return {
        "memory.max": str(int(number) * 1024 ** (" KMG".index(unit))),
        # No swap beyond the memory limit (M3 Task 20, R-a-1).
        "memory.swap.max": "0",
        "pids.max": str(resources["pids"]),
        "cpu.max": f"{round(float(resources['cpu']) * 100000)} 100000",
    }


def test_the_preflight_warns_of_exactly_what_this_daemon_lacks(world: World) -> None:
    """Contract §3.4, read here from the daemon itself: what it says goes through the agent and the
    preflight unchanged."""
    options = compose.daemon_options()
    assert "seccomp" in options, "control: without it the run would not have passed"
    lacks = {
        NO_USER_NAMESPACE: options.isdisjoint({"userns", "rootless"}),
        NO_MANDATORY_ACCESS: options.isdisjoint({"apparmor", "selinux"}),
        # The test harness switches the disk bound off (M3 Task 20, item (h), ruled Q16): `(h)-2`'s
        # condition, named.
        NO_DISK_BOUND: True,
    }
    print(f"this daemon: {sorted(options)}, warned of: {world.prepared['warnings']}")
    assert world.prepared["warnings"] == [warning for warning, is_so in lacks.items() if is_so]


def test_the_runtime_profile_is_in_effect_in_every_container(world: World) -> None:
    """As the kernel holds the game's first process, and as the daemon says it holds the container,
    compared with an ordinary one. The two containers of a game have different limits: a mix-up
    would show."""
    # CHOWN, SETGID, SETUID and SYS_CHROOT (contract §3.4).
    added, held, none = ["CHOWN", "SETGID", "SETUID", "SYS_CHROOT"], "00000000000400c1", "0" * 16
    status = {
        "CapInh": none, "CapPrm": held, "CapEff": held, "CapBnd": held, "CapAmb": none,
        "NoNewPrivs": "1", "Seccomp": "2",
    }  # fmt: skip
    label = "docker-default (enforce)" if "apparmor" in compose.daemon_options() else ""
    with compose.ordinary_container(world.stack) as plain:
        usual = compose.confinement(world.stack, plain)
    assert usual["masked"] and usual["readonly"], f"control: nothing to compare with: {usual}"

    assert in_cgroup_terms(declared(world, "h-pair/main")) != in_cgroup_terms(
        declared(world, "h-pair/companion")
    )
    for vantage in VANTAGES:
        container = world.containers[vantage]
        found = compose.inside(container, "profile")
        assert found == {
            "status": status,
            "limits": in_cgroup_terms(declared(world, vantage)),
            "label": label,
            "docker_socket": False,
        }, vantage
        view = compose.confinement(world.stack, container)
        assert view["privileged"] is False, vantage
        for kind, mode in {**view["namespaces"], "Net": view["network"]}.items():
            assert mode != "host" and not mode.startswith("container:"), (vantage, kind, mode)
        assert view["devices"] == [[], [], []], vantage
        assert (view["added"], view["dropped"]) == (added, ["ALL"]), vantage
        assert not any("unconfined" in option for option in view["options"]), vantage
        assert view["host_paths"] == [], vantage
        assert (view["masked"], view["readonly"]) == (usual["masked"], usual["readonly"]), vantage


def test_each_container_holds_its_own_credentials_and_in_files_alone(world: World) -> None:
    """Contract §4: the management token in the main container, the peer's in both of a pair, the
    proxy's range where there is a proxy attachment. Where a token is found is looked for with the
    same search in its file, where it is, and in the environment, where it must not be."""
    secret, public = ["0o400", 0, 0], ["0o444", 0, 0]
    stored = stored_credentials(world.stack, world.run)
    for vantage in VANTAGES:
        game, _, part = vantage.partition("/")
        kinds = networks(world.games[game])
        expected = {
            **({"management-token": secret} if part == "main" else {}),
            **({"peer-token": secret} if "game" in kinds else {}),
            **({"proxy-subnets": public} if f"proxy-{part}" in kinds else {}),
        }
        found = compose.inside(world.containers[vantage], "credentials")
        assert found["files"] == expected, vantage
        assert found["found"] == {name: [name] for name in expected if name.endswith("-token")}, (
            vantage
        )
        configured = "\n".join(
            compose.confinement(world.stack, world.containers[vantage])["environment"]
        )
        for token in stored[world.instance[game]].values():
            assert token is None or token not in configured, vantage


def test_only_the_proxy_publishes_a_port(world: World, static_ports: dict[str, set[int]]) -> None:
    found = {
        member: compose.published(world.stack, container)
        for member, container in world.containers.items()
    }
    ports = {member: ports for member, ports in found.items() if ports}
    assert ports == {PROXY: static_ports["published"] | set(world.port.values())}
