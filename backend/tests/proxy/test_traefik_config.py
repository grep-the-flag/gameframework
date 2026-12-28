"""M3-Task-Plan.md Task 6: the proxy's dynamic configuration, rendered from `minigame_instance` and
`minigame_port` (api-surface.md §2.3; ADR-0008 rules 3, 4, 7, 8 and "A paused run publishes no
TCP routers"; data-model.md §3.15/§3.16; ADR-0022; orchestrator-agent-contract.md §3.2, §5.6).

Daniel's rulings (Task 6 Step 1 report) settle what the documents leave open:

- Q1: the catch-all carries the same `forwardAuth` middleware as a game router, in front of
  `noop@internal`, so its answer is the forward-auth denial by construction.
- Q2: a game router's chain is the player-network allowlist and `forwardAuth` to
  `http://backend:8000/internal/forward-auth` with `X-Team-Id`/`X-User-Id` as response headers.
- Q3: the framework's own routers are rendered here: the host of `GF_FRONTEND_ORIGIN`,
  `/api/v1` to the API, everything else to the frontend, `/internal/` never routed; the allowlist
  and no `forwardAuth`.
- Q4: every HTTP router on `websecure` alone, with `tls: {}`; nothing on `web`.
- Q5: only the run that is `running` or `paused` is rendered; its HTTP routers in both, its TCP
  routers only while `running`.

Daniel's ruling on Task 7 (Step 2 report) adds the owned plugin (ADR-0008 rules 2, 5 and 6) to
every HTTP router, as two instances of it: `game` mode, all three rules, on a game's router and the
catch-all, after forward-auth — which reads the session cookie the plugin strips; `framework` mode,
the `/internal/` refusal alone, on the framework's own routers, where the API's login sets the
session cookie. The frontend router keeps its `!PathPrefix(/internal/)` matcher beside it.

Daniel's rulings on Task 8 (Step 2) put forwardAuth inside a proxy-secret sandwich — a headers
middleware setting X-Gameframework-Proxy-Secret before it, one removing it after — and set its
`trustForwardHeader` to an explicit `false`.

Which router a request reaches is asserted through `_route`, a reading of the rule subset this
renderer emits under Traefik's selection (the highest priority wins, a router without one takes its
rule's length). It refuses any other matcher rather than guess at it. The live binding of this
document to a running Traefik is Task 8's integration suite, not this file's.
"""

import hmac
import ipaddress
import itertools
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy.orm import Session

from gameframework.api.middleware import REQUEST_ID_HEADER
from gameframework.config import Settings, get_settings
from gameframework.db.models.authoring import EventDefinition
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.models.runtime import MinigameInstance, PortContainer
from gameframework.main import app, create_app
from gameframework.services.proxy_config import render_traefik_config

from ..conftest import (
    make_challenge,
    make_companion_block,
    make_event_definition,
    make_event_run,
    make_installed_artifact,
    make_minigame_instance,
    make_minigame_manifest,
    make_minigame_port,
)

ALLOWLIST = "gf-player-network"
# challenge.order_num is unique per definition, and a run here may hold several games.
_ORDER = itertools.count(1)
FORWARD_AUTH = "gf-forward-auth"
# Task 8 Step 2: the two headers middlewares around forwardAuth.
PROXY_SECRET_SET = "gf-proxy-secret-set"
PROXY_SECRET_REMOVE = "gf-proxy-secret-remove"
# The owned plugin, by the name compose.yaml's --experimental.localplugins flag loads it under, and
# its two instances.
PLUGIN = "gf-hygiene"
GAME_HYGIENE = "gf-hygiene-game"
FRAMEWORK_HYGIENE = "gf-hygiene-framework"
# M3 Task 20: the cap on one source's TCP connections and the framework's refusal to be framed.
TCP_CAP = "gf-connection-cap"
NO_FRAMING = "gf-no-framing"
# M4 security gate, F-2: the app's document is stored by nobody.
NO_STORE = "gf-no-store"
# The routers of the framework's own host.
FRAMEWORK_ROUTERS = ("gf-api", "gf-frontend", "gf-frontend-assets")
# M4 security gate, (n): the approved policy of the app's document.
APP_POLICY = "gf-app-policy"
POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)


# --- fixtures ------------------------------------------------------------------------------------


def _settings(**update: Any) -> Settings:
    return get_settings().model_copy(update=update)


def _game(
    db_session: Session,
    run: EventRun,
    *,
    hostname: str | None,
    http: dict[str, Any] | None = None,
    companion: dict[str, Any] | None = None,
    in_store: bool = True,
    minigame_id: str | None = None,
) -> MinigameInstance:
    """One minigame of `run`: the challenge pinning it, the store row its pin resolves to (unless
    `in_store` is false) and its instance row, as the preflight leaves them (data-model.md
    §3.15). Given the `minigame_id` of a game already pinned by `run`'s definition, only the
    instance row is added — the same game in another run of that definition."""
    digest = "sha256:" + "a" * 64
    companion_digest = "sha256:" + "c" * 64 if companion is not None else None
    if minigame_id is not None:
        return make_minigame_instance(
            db_session, run, minigame_id=minigame_id, hostname=hostname, image_digest=digest
        )
    minigame_id = f"mini-{uuid.uuid4().hex[:8]}"
    definition = db_session.get(EventDefinition, run.event_definition_id)
    make_challenge(
        db_session,
        definition,
        order_num=next(_ORDER),
        minigame_id=minigame_id,
        minigame_version="1.0.0",
        minigame_image_digest=digest,
        minigame_companion_image_digest=companion_digest,
    )
    manifest_overrides: dict[str, Any] = {"http": http or {"port": 8000}}
    if companion is not None:
        manifest_overrides["companion"] = make_companion_block(
            minigame_id, companion_digest or "", **companion
        )
    if in_store:
        make_installed_artifact(
            db_session,
            artifact_id=minigame_id,
            version="1.0.0",
            manifest=make_minigame_manifest(minigame_id, "1.0.0", **manifest_overrides),
            image_digest=digest,
            companion_image_digest=companion_digest,
        )
    return make_minigame_instance(
        db_session,
        run,
        minigame_id=minigame_id,
        hostname=hostname,
        image_digest=digest,
        companion_image_ref=f"ghcr.io/org/{minigame_id}-companion" if companion else None,
        companion_image_digest=companion_digest,
    )


def _running(
    db_session: Session,
    status: RunStatus = RunStatus.running,
    definition: EventDefinition | None = None,
) -> EventRun:
    return make_event_run(db_session, definition, status=status)


def _name(instance: MinigameInstance) -> str:
    return f"gf-{instance.id.hex}"


def _upstream(instance: MinigameInstance, role: str) -> str:
    # orchestrator-agent-contract.md §3.2: a container's handle is its alias on its proxy network.
    return f"gf-{instance.id.hex}-{role}"


def _routers_of(config: dict[str, Any], instance: MinigameInstance) -> list[str]:
    """Every HTTP router whose service is one of `instance`'s — by what it targets, not by name."""
    services = config["http"]["services"]
    handle = instance.id.hex
    return [
        name
        for name, router in config["http"]["routers"].items()
        if handle in str(services.get(router["service"], {}))
    ]


def _http_url(config: dict[str, Any], router: str) -> str:
    service = config["http"]["routers"][router]["service"]
    servers = config["http"]["services"][service]["loadBalancer"]["servers"]
    assert len(servers) == 1
    return str(servers[0]["url"])


def _tcp_address(config: dict[str, Any], router: str) -> str:
    service = config["tcp"]["routers"][router]["service"]
    servers = config["tcp"]["services"][service]["loadBalancer"]["servers"]
    assert len(servers) == 1
    return str(servers[0]["address"])


_TERM = re.compile(r"^(!?)(Host|HostRegexp|PathPrefix)\(`([^`]*)`\)$")


def _canonical(host: str) -> str:
    """The host Traefik matches on: the port stripped (request_decorator.go:50-64), then
    trimmed and lowercased (request_decorator.go:39, types.CanonicalDomain in domains.go:56-57).
    A trailing dot is kept."""
    name, colon, _ = host.rpartition(":")
    if colon and ":" not in name:
        host = name
    return host.strip().lower()


def _matches(rule: str, host: str, path: str) -> bool:
    canonical = _canonical(host)
    for term in rule.split(" && "):
        found = _TERM.match(term)
        if found is None:
            raise AssertionError(f"_route does not read the matcher {term!r}")
        negated, matcher, value = found.groups()
        if matcher == "Host":
            # The canonical host, or it with one trailing dot (muxer.go:47).
            hit = canonical in (value.lower(), f"{value.lower()}.")
        elif matcher == "HostRegexp":
            # The regexp against the canonical host as it is, a trailing dot included
            # (matcher.go:146).
            hit = re.search(value, canonical) is not None
        else:
            hit = path.startswith(value)
        if hit == bool(negated):
            return False
    return True


def _route(config: dict[str, Any], host: str, path: str) -> str | None:
    """The HTTP router a request on `websecure` reaches, or None when no router matches."""
    candidates = [
        (router.get("priority") or len(router["rule"]), name)
        for name, router in config["http"]["routers"].items()
        if "websecure" in router["entryPoints"] and _matches(router["rule"], host, path)
    ]
    if not candidates:
        return None
    candidates.sort(reverse=True)
    if len(candidates) > 1:
        assert candidates[0][0] != candidates[1][0], f"tie between {candidates[:2]}"
    return candidates[0][1]


# --- the player-network CIDR setting -------------------------------------------------------------


@pytest.mark.parametrize("cidr", ["192.0.2.0/24", "2001:db8:5::/48"])
def test_the_player_network_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, cidr: str
) -> None:
    monkeypatch.setenv("GF_PLAYER_NETWORK_CIDR", cidr)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.player_network_cidr == ipaddress.ip_network(cidr)


def test_the_player_network_has_no_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Like frontend_origin: a value that looks right in tests and is wrong in production — every
    # published route would accept a network players are not on, or refuse the one they are.
    monkeypatch.delenv("GF_PLAYER_NETWORK_CIDR", raising=False)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("player_network_cidr",)]


@pytest.mark.parametrize(
    "value",
    ["", "   ", "192.0.2.1/24", "192.0.2.0/24,198.51.100.0/24", "players", "192.0.2.0/33"],
    ids=["blank", "spaces", "host-bits", "two-networks", "name", "bad-prefix"],
)
def test_a_player_network_that_is_not_one_cidr_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # data-model.md §3.16: "one CIDR". An empty variable is a value, not an absence.
    monkeypatch.setenv("GF_PLAYER_NETWORK_CIDR", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("player_network_cidr",)]


# --- M3 Task 20, item (n): the instance networks' pool -------------------------------------------
# M3 Task 20, item (n): every per-instance network is a /28 out of GF_INSTANCE_NETWORK_POOL, default
# 10.213.128.0/17, and the backend refuses to start with a player network that overlaps the pool,
# 0.0.0.0/0 included — with one, rule 7's allowlist would admit a game's own address.

RULED_POOL = "10.213.128.0/17"


def test_the_instance_network_pool_defaults_to_the_ruled_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GF_INSTANCE_NETWORK_POOL", raising=False)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.instance_network_pool == ipaddress.ip_network(RULED_POOL)


@pytest.mark.parametrize("pool", ["10.99.0.0/16", "172.30.4.0/28"])
def test_the_instance_network_pool_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, pool: str
) -> None:
    monkeypatch.setenv("GF_INSTANCE_NETWORK_POOL", pool)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.instance_network_pool == ipaddress.ip_network(pool)


@pytest.mark.parametrize(
    "value",
    ["", "10.213.128.1/17", "10.213.128.0/29", "10.213.128.0/32", "fd00:213::/48", "instances"],
    ids=["blank", "host-bits", "narrower-than-28", "one-address", "ipv6", "name"],
)
def test_an_instance_network_pool_that_holds_no_ipv4_28_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # Daniel's ruling (PR 2): a pool that is not IPv4, or is narrower than a /28, holds no network
    # of the ruled size, and is refused like a malformed one.
    monkeypatch.setenv("GF_INSTANCE_NETWORK_POOL", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("instance_network_pool",)]


@pytest.mark.parametrize(
    ("pool", "cidr"),
    [
        (None, "0.0.0.0/0"),
        (None, "10.0.0.0/8"),
        (None, RULED_POOL),
        (None, "10.213.200.0/24"),
        (None, "10.213.255.240/28"),
        ("172.30.0.0/16", "172.30.4.0/24"),
        ("172.30.0.0/16", "0.0.0.0/0"),
    ],
    ids=[
        "everything",
        "around-the-pool",
        "the-pool",
        "inside-the-pool",
        "the-pools-last-28",
        "inside-a-configured-pool",
        "everything-with-a-configured-pool",
    ],
)
def test_a_player_network_overlapping_the_instance_pool_is_refused(
    monkeypatch: pytest.MonkeyPatch, pool: str | None, cidr: str
) -> None:
    if pool is None:
        monkeypatch.delenv("GF_INSTANCE_NETWORK_POOL", raising=False)
    else:
        monkeypatch.setenv("GF_INSTANCE_NETWORK_POOL", pool)
    monkeypatch.setenv("GF_PLAYER_NETWORK_CIDR", cidr)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("player_network_cidr",)]


@pytest.mark.parametrize(
    ("pool", "cidr"),
    [
        (None, "198.51.100.0/24"),
        (None, "10.213.0.0/17"),
        (None, "2001:db8:5::/48"),
        (None, "::/0"),
        ("172.30.0.0/16", "10.213.200.0/24"),
    ],
    ids=["elsewhere", "beside-the-pool", "ipv6", "every-ipv6", "the-default-pool-not-configured"],
)
def test_a_player_network_beside_the_instance_pool_is_accepted(
    monkeypatch: pytest.MonkeyPatch, pool: str | None, cidr: str
) -> None:
    # The comparison is with the configured pool, and only within one address family: the
    # instance networks are IPv4.
    if pool is None:
        monkeypatch.delenv("GF_INSTANCE_NETWORK_POOL", raising=False)
    else:
        monkeypatch.setenv("GF_INSTANCE_NETWORK_POOL", pool)
    monkeypatch.setenv("GF_PLAYER_NETWORK_CIDR", cidr)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.player_network_cidr == ipaddress.ip_network(cidr)


# --- HTTP routers per instance -------------------------------------------------------------------


@pytest.mark.parametrize(("label", "port"), [("ahab", 8000), ("moby", 3000)])
def test_a_player_facing_instance_gets_one_http_router_to_its_main_container(
    db_session: Session, label: str, port: int
) -> None:
    run = _running(db_session)
    hostname = f"{label}.event.example.com"
    instance = _game(db_session, run, hostname=hostname, http={"port": port})

    config = render_traefik_config(db_session, _settings())

    assert _routers_of(config, instance) == [_name(instance)]
    router = config["http"]["routers"][_name(instance)]
    assert router["rule"] == f"Host(`{hostname}`)"
    assert _http_url(config, _name(instance)) == f"http://{_upstream(instance, 'main')}:{port}"


def test_an_instance_without_a_hostname_gets_no_http_router(db_session: Session) -> None:
    # data-model.md §3.15: a null hostname is a game with no web surface; it publishes no HTTP
    # router at all (ADR-0008 rule 6, the structural form).
    run = _running(db_session)
    headless = _game(db_session, run, hostname=None, http={"port": 8000, "player_facing": False})
    published = _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings())

    assert _routers_of(config, headless) == []
    assert _routers_of(config, published) == [_name(published)]


@pytest.mark.parametrize("port", [3000, 4173])
def test_a_companion_serving_the_web_surface_gets_the_one_http_router(
    db_session: Session, port: int
) -> None:
    # data-model.md §3.15, ADR-0022: the companion when the manifest declares companion.http_port.
    run = _running(db_session)
    instance = _game(
        db_session,
        run,
        hostname="ahab.event.example.com",
        http={"port": 8000, "player_facing": False},
        companion={"http_port": port},
    )

    config = render_traefik_config(db_session, _settings())

    assert _routers_of(config, instance) == [_name(instance)]
    assert _http_url(config, _name(instance)) == f"http://{_upstream(instance, 'companion')}:{port}"


def test_an_instance_whose_pin_left_the_store_is_skipped_and_named(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    # Without the manifest there is no port to route to. The host then falls to the catch-all —
    # the denial for other teams, noop@internal's answer for the entitled one — and the rest of the
    # run stays routed: one bad instance beside a good one.
    run = _running(db_session)
    missing = _game(db_session, run, hostname="gone.event.example.com", in_store=False)
    present = _game(db_session, run, hostname="ahab.event.example.com")

    with caplog.at_level(logging.WARNING, logger="gameframework.services.proxy_config"):
        config = render_traefik_config(db_session, _settings())

    assert _routers_of(config, missing) == []
    assert _routers_of(config, present) == [_name(present)]
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert str(missing.id) in caplog.records[0].getMessage()


# --- TCP routers per live port row ---------------------------------------------------------------


def test_each_live_port_row_gets_one_tcp_router_to_the_container_it_names(
    db_session: Session,
) -> None:
    run = _running(db_session)
    instance = _game(
        db_session,
        run,
        hostname=None,
        http={"port": 8000, "player_facing": False},
        companion={"tcp_ports": [{"port": 2222, "protocol": "tcp"}]},
    )
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)
    make_minigame_port(
        db_session,
        instance,
        container_port=2222,
        host_port=20002,
        container=PortContainer.companion,
    )

    config = render_traefik_config(db_session, _settings())

    routers = config["tcp"]["routers"]
    assert set(routers) == {"gf-tcp-20001", "gf-tcp-20002"}
    for port in (20001, 20002):
        # orchestrator-agent-contract.md §5.6: the entrypoint the agent names gf-tcp-<port>.
        assert routers[f"gf-tcp-{port}"]["entryPoints"] == [f"gf-tcp-{port}"]
        assert routers[f"gf-tcp-{port}"]["rule"] == "HostSNI(`*`)"
    assert _tcp_address(config, "gf-tcp-20001") == f"{_upstream(instance, 'main')}:22"
    assert _tcp_address(config, "gf-tcp-20002") == f"{_upstream(instance, 'companion')}:2222"


def test_a_released_port_row_gets_no_tcp_router(db_session: Session) -> None:
    run = _running(db_session)
    instance = _game(db_session, run, hostname=None, http={"port": 8000, "player_facing": False})
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)
    make_minigame_port(
        db_session,
        instance,
        container_port=23,
        host_port=20002,
        released_at=run.created_at,
    )

    config = render_traefik_config(db_session, _settings())

    assert set(config["tcp"]["routers"]) == {"gf-tcp-20001"}


@pytest.mark.parametrize(
    ("status", "tcp_routers"),
    [(RunStatus.running, {"gf-tcp-20001"}), (RunStatus.paused, set())],
)
def test_a_paused_run_renders_no_tcp_router_and_keeps_its_http_routers(
    db_session: Session, status: RunStatus, tcp_routers: set[str]
) -> None:
    # ADR-0008, "A paused run publishes no TCP routers"; the HTTP tier's pause is forward-auth's
    # (api-surface.md §2.6), so its routers stay.
    run = _running(db_session, status)
    instance = _game(db_session, run, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    config = render_traefik_config(db_session, _settings())

    # No TCP router, no tcp section at all (Traefik refuses an empty map, below).
    assert (set(config["tcp"]["routers"]) if "tcp" in config else set()) == tcp_routers
    assert ("tcp" in config) is bool(tcp_routers)
    assert _routers_of(config, instance) == [_name(instance)]


# --- which run ------------------------------------------------------------------------------------


def test_only_the_running_or_paused_run_is_rendered(db_session: Session) -> None:
    # The wrong answers are rows of their own, inserted first and under the same hostname
    # (unique per run only, data-model.md §3.15), so an unfiltered read routes to them. All three
    # runs are of one definition and the same game, so the pins resolve for every one of them and
    # only the run filter can keep the other two out.
    hostname = "ahab.event.example.com"
    definition = make_event_definition(db_session)
    finished = _running(db_session, RunStatus.finished, definition)
    old = _game(db_session, finished, hostname=hostname)
    make_minigame_port(db_session, old, container_port=22, host_port=20009)
    created = _running(db_session, RunStatus.created, definition)
    next_up = _game(db_session, created, hostname=hostname, minigame_id=old.minigame_id)
    make_minigame_port(db_session, next_up, container_port=22, host_port=20008)
    run = _running(db_session, RunStatus.running, definition)
    current = _game(db_session, run, hostname=hostname, minigame_id=old.minigame_id)
    make_minigame_port(db_session, current, container_port=22, host_port=20001)

    config = render_traefik_config(db_session, _settings())

    assert _routers_of(config, old) == []
    assert _routers_of(config, next_up) == []
    assert _routers_of(config, current) == [_name(current)]
    assert set(config["tcp"]["routers"]) == {"gf-tcp-20001"}


def test_without_a_running_or_paused_run_no_game_is_routed(db_session: Session) -> None:
    created = _running(db_session, RunStatus.created)
    instance = _game(db_session, created, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    config = render_traefik_config(db_session, _settings())

    assert _routers_of(config, instance) == []
    assert "tcp" not in config
    assert set(config["http"]["routers"]) == {*FRAMEWORK_ROUTERS, "gf-catch-all"}


def _no_run(db_session: Session) -> None:
    pass


def _run_with(status: RunStatus, *, tcp: bool) -> Callable[[Session], None]:
    def build(db_session: Session) -> None:
        instance = _game(
            db_session, _running(db_session, status), hostname="ahab.event.example.com"
        )
        if tcp:
            make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    return build


_SCENARIOS: dict[str, Callable[[Session], None]] = {
    "no-run": _no_run,
    "created": _run_with(RunStatus.created, tcp=True),
    "running-without-tcp": _run_with(RunStatus.running, tcp=False),
    "running-with-tcp": _run_with(RunStatus.running, tcp=True),
    "paused": _run_with(RunStatus.paused, tcp=True),
    "finished": _run_with(RunStatus.finished, tcp=True),
}


def _empty_maps(value: Any, at: str = "") -> list[str]:
    if isinstance(value, dict):
        found = [at or "/"] if not value else []
        for key, item in cast(dict[str, Any], value).items():
            found += _empty_maps(item, f"{at}/{key}")
        return found
    if isinstance(value, list):
        return [
            p
            for i, item in enumerate(cast(list[Any], value))
            for p in _empty_maps(item, f"{at}/{i}")
        ]
    return []


@pytest.mark.parametrize("scenario", list(_SCENARIOS))
def test_no_rendered_document_contains_an_empty_map(db_session: Session, scenario: str) -> None:
    # Traefik refuses the whole document over one empty map — "routers cannot be a standalone
    # element (type map[string]*dynamic.TCPRouter)" — and then serves no route at all, the
    # catch-all's included (found live, Task 8 Step 3). An empty `tls: {}` is the one exception
    # Traefik reads as "TLS with the defaults", and it is a router's option, not a map of elements.
    _SCENARIOS[scenario](db_session)

    config = render_traefik_config(db_session, _settings())

    empty = [at for at in _empty_maps(config) if not at.endswith("/tls")]
    assert empty == []
    assert ("tcp" in config) is (scenario == "running-with-tcp")


# --- rule 7: the player network on every published router ----------------------------------------


@pytest.mark.parametrize("cidr", ["192.0.2.0/24", "2001:db8:5::/48"])
def test_every_router_carries_the_configured_player_network(db_session: Session, cidr: str) -> None:
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    config = render_traefik_config(
        db_session, _settings(player_network_cidr=ipaddress.ip_network(cidr))
    )

    http_routers = config["http"]["routers"]
    assert set(http_routers) == {*FRAMEWORK_ROUTERS, "gf-catch-all", _name(instance)}
    for name, router in http_routers.items():
        assert router["middlewares"][0] == ALLOWLIST, name
    assert config["http"]["middlewares"][ALLOWLIST] == {"ipAllowList": {"sourceRange": [cidr]}}
    assert set(config["tcp"]["routers"]) == {"gf-tcp-20001"}
    for name, router in config["tcp"]["routers"].items():
        assert router["middlewares"] == [ALLOWLIST, TCP_CAP], name
    assert config["tcp"]["middlewares"][ALLOWLIST] == {"ipAllowList": {"sourceRange": [cidr]}}


# --- M3 Task 20, item (i): one source holds a bounded number of connections per entrypoint -------


def test_the_tcp_connections_per_source_default_to_16(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GF_TCP_CONNECTIONS_PER_SOURCE", raising=False)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.tcp_connections_per_source == 16


# The largest amount the pinned Traefik decodes for `inFlightConn` (an int64): one more and it
# refuses the whole document, `value out of range`, and serves no route at all.
LARGEST_CAP = 2**63 - 1


@pytest.mark.parametrize("value", ["1", "40", str(LARGEST_CAP)])
def test_the_tcp_connections_per_source_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GF_TCP_CONNECTIONS_PER_SOURCE", value)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.tcp_connections_per_source == int(value)


@pytest.mark.parametrize("value", ["", "0", "-1", "16.5", "many", str(LARGEST_CAP + 1)])
def test_a_tcp_connection_cap_the_proxy_cannot_take_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GF_TCP_CONNECTIONS_PER_SOURCE", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("tcp_connections_per_source",)]


@pytest.mark.parametrize("amount", [16, 3])
def test_every_tcp_router_caps_one_sources_connections_after_the_allowlist(
    db_session: Session, amount: int
) -> None:
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)
    make_minigame_port(db_session, instance, container_port=23, host_port=20002)

    config = render_traefik_config(db_session, _settings(tcp_connections_per_source=amount))

    routers = config["tcp"]["routers"]
    assert set(routers) == {"gf-tcp-20001", "gf-tcp-20002"}
    for name, router in routers.items():
        assert router["middlewares"] == [ALLOWLIST, TCP_CAP], name
    assert config["tcp"]["middlewares"][TCP_CAP] == {"inFlightConn": {"amount": amount}}
    for name, router in config["http"]["routers"].items():
        assert TCP_CAP not in router["middlewares"], name


# --- M3 Task 20, E-a-1: no page frames the framework's pages -------------------------------------


def test_the_framework_routers_refuse_framing_by_response_headers_alone(
    db_session: Session,
) -> None:
    # Response headers alone: a request header set by this middleware is what once cost the proxy
    # its X-Forwarded-For (item (e), below).
    run = _running(db_session)
    _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings())

    assert config["http"]["middlewares"][NO_FRAMING] == {
        "headers": {
            "customResponseHeaders": {
                "Content-Security-Policy": "frame-ancestors 'none'",
                "X-Frame-Options": "DENY",
            }
        }
    }
    # The API answers by that middleware, the app's document by the one that holds its policy.
    carrying = {
        name: sorted({NO_FRAMING, APP_POLICY} & set(router["middlewares"]))
        for name, router in config["http"]["routers"].items()
        if {NO_FRAMING, APP_POLICY} & set(router["middlewares"])
    }
    assert carrying == {
        "gf-api": [NO_FRAMING],
        "gf-frontend": [APP_POLICY],
        "gf-frontend-assets": [NO_FRAMING],
    }


def test_the_document_router_alone_sends_no_store(db_session: Session) -> None:
    # The app's document is what a browser would keep and show again (M4 security gate, F-2); the
    # build's files are named after their content, and the API sets its own header.
    run = _running(db_session)
    _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings())

    assert config["http"]["middlewares"][NO_STORE] == {
        "headers": {"customResponseHeaders": {"Cache-Control": "no-store"}}
    }
    carrying = {
        name
        for name, router in config["http"]["routers"].items()
        if NO_STORE in router["middlewares"]
    }
    assert carrying == {"gf-frontend"}


# --- M4 security gate, (n): the policy the app's document runs under ------------------------------


def test_the_apps_document_is_served_under_its_policy(db_session: Session) -> None:
    config = render_traefik_config(db_session, _settings())

    assert config["http"]["middlewares"][APP_POLICY] == {
        "headers": {
            "customResponseHeaders": {
                "Content-Security-Policy": POLICY,
                "X-Frame-Options": "DENY",
            }
        }
    }


def test_development_keeps_the_framing_header_alone_on_the_apps_document(
    db_session: Session,
) -> None:
    # The development overlay's frontend is Vite's dev server, whose inline script and injected
    # styles the policy refuses.
    config = render_traefik_config(db_session, _settings(development_only_relaxed_csp=True))

    document = config["http"]["routers"]["gf-frontend"]["middlewares"]
    assert document == [ALLOWLIST, NO_STORE, NO_FRAMING, FRAMEWORK_HYGIENE]


def test_the_policy_is_relaxed_only_where_the_setting_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings().development_only_relaxed_csp is False  # type: ignore[call-arg]
    monkeypatch.setenv("GF_DEVELOPMENT_ONLY_RELAXED_CSP", "true")
    assert Settings().development_only_relaxed_csp is True  # type: ignore[call-arg]


# --- M3 Task 20, item (e): what reaches a backend as the client's address -------------------------


def test_no_middleware_touches_x_forwarded_for(db_session: Session) -> None:
    # Daniel's ruling (PR 2): a client's X-Forwarded-For is removed by the entrypoints, which trust
    # no forwarded header (test_compose.py), and the proxy then writes the one entry the API reads:
    # the client's socket address. A headers middleware that sets the header to "" — the form
    # first ruled — makes the proxy write no entry at all, measured on H4, and every login then
    # counts against the proxy's own address (ADR-0007).
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    config = render_traefik_config(db_session, _settings())

    assert set(config["http"]["routers"]) == {
        *FRAMEWORK_ROUTERS,
        "gf-catch-all",
        _name(instance),
    }
    named = [
        name
        for section in ("http", "tcp")
        for name, middleware in config[section]["middlewares"].items()
        if "x-forwarded-for" in json.dumps(middleware).lower()
    ]
    assert named == []


# --- entrypoints ----------------------------------------------------------------------------------


def test_every_http_router_names_websecure_alone_with_tls(db_session: Session) -> None:
    # A router naming no entrypoint attaches to every one, the ping's included (Task 6 Step 2).
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings())

    # The set first: a loop over no routers holds for any renderer.
    routers = config["http"]["routers"]
    assert set(routers) == {*FRAMEWORK_ROUTERS, "gf-catch-all", _name(instance)}
    for name, router in routers.items():
        assert router["entryPoints"] == ["websecure"], name
        assert router["tls"] == {}, name


# --- the framework's own routers ------------------------------------------------------------------


@pytest.mark.parametrize(
    "origin", ["https://app.event.example.com", "https://play.other.test:8443"]
)
def test_the_framework_host_routes_the_api_and_the_frontend_and_never_internal(
    db_session: Session, origin: str
) -> None:
    host = urlsplit(origin).hostname
    assert host is not None
    config = render_traefik_config(db_session, _settings(frontend_origin=origin))

    assert _route(config, host, "/api/v1/auth/session") == "gf-api"
    assert _route(config, host, "/api/v1") == "gf-api"
    assert _route(config, host, "/") == "gf-frontend"
    assert _route(config, host, "/challenges") == "gf-frontend"
    assert _route(config, host, "/index.html") == "gf-frontend"
    assert _route(config, host, "/assets/index-C0ntent1.js") == "gf-frontend-assets"
    assert _route(config, host, "/internal/traefik-config") is None
    assert _route(config, host, "/internal/forward-auth") is None
    assert _http_url(config, "gf-api") == "http://backend:8000"
    assert _http_url(config, "gf-frontend") == "http://frontend:8080"
    assert _http_url(config, "gf-frontend-assets") == "http://frontend:8080"


def test_the_framework_routers_carry_the_allowlist_and_the_internal_refusal_and_no_forward_auth(
    db_session: Session,
) -> None:
    config = render_traefik_config(db_session, _settings())

    headers = {
        "gf-api": [NO_FRAMING],
        "gf-frontend": [NO_STORE, APP_POLICY],
        "gf-frontend-assets": [NO_FRAMING],
    }
    for name in FRAMEWORK_ROUTERS:
        assert config["http"]["routers"][name]["middlewares"] == [
            ALLOWLIST,
            *headers[name],
            FRAMEWORK_HYGIENE,
        ], name


# --- rule 8: the catch-all ------------------------------------------------------------------------


@pytest.mark.parametrize("domain", ["event.example.com", "ctf.example.org"])
def test_an_unmatched_host_under_the_event_domain_reaches_the_catch_all(
    db_session: Session, domain: str
) -> None:
    run = _running(db_session)
    game_host = f"ahab.{domain}"
    instance = _game(db_session, run, hostname=game_host)
    framework_host = f"app.{domain}"

    config = render_traefik_config(
        db_session, _settings(event_domain=domain, frontend_origin=f"https://{framework_host}")
    )

    assert _route(config, f"nosuch.{domain}", "/") == "gf-catch-all"
    assert _route(config, f"NOSUCH.{domain.upper()}", "/") == "gf-catch-all"
    assert _route(config, game_host, "/") == _name(instance)
    assert _route(config, framework_host, "/internal/traefik-config") is None
    assert _route(config, "nosuch.elsewhere.test", "/") is None


# Each spelling of a host a client can send, and whether a game's Host router matches it.
_SPELLINGS: dict[str, tuple[Callable[[str], str], bool]] = {
    "plain": (lambda host: host, True),
    "uppercase": (str.upper, True),
    "port": (lambda host: f"{host}:443", True),
    "trailing-dot": (lambda host: f"{host}.", True),
    "all-three": (lambda host: f"{host.upper()}.:8443", True),
    "two-trailing-dots": (lambda host: f"{host}..", False),
}


@pytest.mark.parametrize("spelling", list(_SPELLINGS))
def test_the_catch_all_matches_every_spelling_a_game_router_matches(
    db_session: Session, spelling: str
) -> None:
    # Rule 8 across spellings: where a real game's host reaches its router — and answers 403 — an
    # unknown one-label host spelled the same way must reach the catch-all, not Traefik's own 404.
    # The model above is Traefik's Host and HostRegexp; this binds the catch-all's pattern to it.
    spell, game_matches = _SPELLINGS[spelling]
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings())

    known = _route(config, spell("ahab.event.example.com"), "/")
    unknown = _route(config, spell("nosuch.event.example.com"), "/")
    assert (known == _name(instance)) is game_matches
    assert (unknown == "gf-catch-all") is game_matches


def test_the_catch_all_answers_through_the_game_routers_own_chain(db_session: Session) -> None:
    # Ruling Q1: the same forwardAuth, in front of noop@internal — the denial by construction.
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings())

    catch_all = config["http"]["routers"]["gf-catch-all"]
    game = config["http"]["routers"][_name(instance)]
    # Task 8 Step 2: forwardAuth sits inside the proxy-secret sandwich (tested below).
    assert game["middlewares"] == [
        ALLOWLIST,
        PROXY_SECRET_SET,
        FORWARD_AUTH,
        PROXY_SECRET_REMOVE,
        GAME_HYGIENE,
    ]
    assert catch_all["middlewares"] == game["middlewares"]
    assert catch_all["service"] == "noop@internal"
    assert config["http"]["middlewares"][FORWARD_AUTH] == {
        "forwardAuth": {
            "address": "http://backend:8000/internal/forward-auth",
            "trustForwardHeader": False,
            "authResponseHeaders": ["X-Team-Id", "X-User-Id"],
        }
    }


# --- ADR-0008 rules 2, 5 and 6: the owned plugin on every HTTP router ----------------------------


def test_the_owned_plugin_is_rendered_once_per_mode(db_session: Session) -> None:
    # The mode has no default in the plugin: an instance that names none serves nothing.
    config = render_traefik_config(db_session, _settings())

    middlewares = config["http"]["middlewares"]
    assert middlewares[GAME_HYGIENE] == {"plugin": {PLUGIN: {"mode": "game"}}}
    assert middlewares[FRAMEWORK_HYGIENE] == {"plugin": {PLUGIN: {"mode": "framework"}}}


def test_every_http_router_carries_the_owned_plugin_in_the_mode_its_route_needs(
    db_session: Session,
) -> None:
    # A game's router and the catch-all strip and filter, and last: forward-auth before the plugin
    # reads the session cookie the plugin then strips. The framework's routers refuse /internal/
    # and leave its own cookies alone. A TCP router has no HTTP to carry it.
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    config = render_traefik_config(db_session, _settings())

    routers = config["http"]["routers"]
    assert set(routers) == {*FRAMEWORK_ROUTERS, "gf-catch-all", _name(instance)}
    for name in ("gf-catch-all", _name(instance)):
        assert routers[name]["middlewares"][-1] == GAME_HYGIENE, name
        assert FRAMEWORK_HYGIENE not in routers[name]["middlewares"], name
    for name in FRAMEWORK_ROUTERS:
        assert routers[name]["middlewares"][-1] == FRAMEWORK_HYGIENE, name
        assert GAME_HYGIENE not in routers[name]["middlewares"], name
    for name, router in config["tcp"]["routers"].items():
        assert router["middlewares"] == [ALLOWLIST, TCP_CAP], name
    assert set(config["tcp"]["middlewares"]) == {ALLOWLIST, TCP_CAP}


# --- Step 3: GF_PROXY_SECRET ---------------------------------------------------------------------

SECRET = "proxy-secret-0123456789-abcdefghij"
OTHER_SECRET = "another-proxy-secret-9876543210-zyx"
SECRET_HEADER = "X-Gameframework-Proxy-Secret"
CONFIG_PATH = "/internal/traefik-config"


@pytest.mark.parametrize("secret", [SECRET, OTHER_SECRET])
def test_the_proxy_secret_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("GF_PROXY_SECRET", secret)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.proxy_secret.get_secret_value() == secret


def test_the_proxy_secret_has_no_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GF_PROXY_SECRET", raising=False)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("proxy_secret",)]


def test_a_proxy_secret_of_exactly_32_printable_characters_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "a b~" + "x" * 28
    monkeypatch.setenv("GF_PROXY_SECRET", secret)
    assert Settings().proxy_secret.get_secret_value() == secret  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "secret",
    [
        "x" * 31,
        " " + "x" * 40,
        "x" * 40 + " ",
        "\t" + "x" * 40,
        "x" * 40 + "\n",
        " " * 40,
        "x" * 20 + "é" + "x" * 20,
        "x" * 20 + "\x01" + "x" * 20,
    ],
    ids=[
        "31",
        "leading",
        "trailing",
        "leading-tab",
        "trailing-newline",
        "blank",
        "non-ascii",
        "ctl",
    ],
)
def test_a_proxy_secret_outside_the_agent_secrets_form_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    # Ruling Q6: the agent secret's form (orchestrator-agent-contract.md §2.1) — printable ASCII,
    # at least 32 characters, no leading or trailing whitespace. The rule, never the value.
    monkeypatch.setenv("GF_PROXY_SECRET", secret)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("proxy_secret",)]
    assert secret not in str(excinfo.value)


def test_the_proxy_secret_is_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GF_PROXY_SECRET", SECRET)
    settings = Settings()  # type: ignore[call-arg]
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)


# --- Task 8 Step 2: forward-auth carries the proxy secret, and nothing after it does -------------
#
# Daniel's ruling: Traefik's forwardAuth sends no static header, so every chain carrying it is a
# headers middleware setting X-Gameframework-Proxy-Secret, forwardAuth (which copies every request
# header to the auth server), and a headers middleware setting it to "" — which Traefik's headers
# documentation gives as removing it ("Adding and Removing Headers") — before the plugin and the
# service. The secret travels in this document only.


@pytest.mark.parametrize("secret", [SECRET, OTHER_SECRET])
def test_every_chain_carrying_forward_auth_sets_the_secret_before_it_and_removes_it_after(
    db_session: Session, secret: str
) -> None:
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings(proxy_secret=SecretStr(secret)))

    middlewares = config["http"]["middlewares"]
    # Two values: the header carries GF_PROXY_SECRET, not a constant that equals it.
    assert middlewares[PROXY_SECRET_SET] == {
        "headers": {"customRequestHeaders": {SECRET_HEADER: secret}}
    }
    assert middlewares[PROXY_SECRET_REMOVE] == {
        "headers": {"customRequestHeaders": {SECRET_HEADER: ""}}
    }
    chains = {
        name: router["middlewares"]
        for name, router in config["http"]["routers"].items()
        if FORWARD_AUTH in router["middlewares"]
    }
    assert set(chains) == {"gf-catch-all", _name(instance)}
    for name, chain in chains.items():
        assert chain.count(FORWARD_AUTH) == 1, name
        at = chain.index(FORWARD_AUTH)
        assert chain[at - 1 : at + 2] == [PROXY_SECRET_SET, FORWARD_AUTH, PROXY_SECRET_REMOVE], name
        # Removed before the plugin and the service — the plugin is the chain's last member.
        assert chain.count(PROXY_SECRET_SET) == chain.count(PROXY_SECRET_REMOVE) == 1, name
        assert chain[-1] == GAME_HYGIENE, name


def test_no_router_without_forward_auth_carries_the_proxy_secret(db_session: Session) -> None:
    # The framework's routers reach the API and the frontend: setting the header there would hand
    # the secret to every /api/v1 request and to nginx.
    run = _running(db_session)
    instance = _game(db_session, run, hostname="ahab.event.example.com")
    make_minigame_port(db_session, instance, container_port=22, host_port=20001)

    config = render_traefik_config(db_session, _settings())

    for name, router in config["http"]["routers"].items():
        if FORWARD_AUTH not in router["middlewares"]:
            assert PROXY_SECRET_SET not in router["middlewares"], name
    assert set(FRAMEWORK_ROUTERS) <= {
        name
        for name, router in config["http"]["routers"].items()
        if FORWARD_AUTH not in router["middlewares"]
    }
    assert PROXY_SECRET_SET not in config["tcp"]["middlewares"]


@pytest.mark.parametrize("secret", [SECRET, OTHER_SECRET])
def test_the_proxy_secret_appears_in_the_document_once(db_session: Session, secret: str) -> None:
    # In the one headers middleware that sets it — not in an address, a router or a service.
    run = _running(db_session)
    _game(db_session, run, hostname="ahab.event.example.com")

    config = render_traefik_config(db_session, _settings(proxy_secret=SecretStr(secret)))

    assert json.dumps(config).count(secret) == 1


def test_forward_auth_is_told_explicitly_to_trust_no_forwarded_header(db_session: Session) -> None:
    # Daniel's ruling: authorization is decided for exactly the host Traefik routed on. With
    # `false`, Traefik's forwardAuth deletes every inbound X-Forwarded-* from the auth
    # request and sets X-Forwarded-Host from the request's Host (pkg/middlewares/auth/forward.go,
    # writeHeader); unset takes the deprecated legacy path and logs a warning at every start. `is`,
    # not `==`: 0 is not the documented value.
    config = render_traefik_config(db_session, _settings())

    assert config["http"]["middlewares"][FORWARD_AUTH]["forwardAuth"]["trustForwardHeader"] is False


# --- Step 3: frontend_origin is an origin --------------------------------------------------------


@pytest.mark.parametrize(
    "origin", ["https://app.event.example.com", "http://localhost:5173", "https://[2001:db8::1]"]
)
def test_an_origin_is_accepted(monkeypatch: pytest.MonkeyPatch, origin: str) -> None:
    monkeypatch.setenv("GF_FRONTEND_ORIGIN", origin)
    assert Settings().frontend_origin == origin  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "app.event.example.com",
        "https://",
        "https://app.event.example.com/",
        "https://app.event.example.com/app",
        "https://app.event.example.com?next=1",
        "https://app.event.example.com#top",
        "https://app.event.example.com?",
        "https://app.event.example.com#",
        "https://user@app.event.example.com",
        "https://user:pass@app.event.example.com",
    ],
    ids=[
        "blank",
        "no-scheme",
        "no-host",
        "root-path",
        "path",
        "query",
        "fragment",
        "empty-query",
        "empty-fragment",
        "user",
        "user-password",
    ],
)
def test_a_frontend_origin_that_is_not_an_origin_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    # Daniel's Step 3 ruling: scheme and host, no path, query or fragment. Each refusal its own
    # case. The renderer publishes the framework under this host, and CORS compares the request's
    # Origin header against the whole value, which never carries a path.
    monkeypatch.setenv("GF_FRONTEND_ORIGIN", origin)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("frontend_origin",)]


# --- event_domain is a lowercase DNS name (Task 8) --------------------------------------------


@pytest.mark.parametrize("domain", ["event.example.com", "ctf-2026.example.org", "a1.b-2.c3"])
def test_a_lowercase_dns_name_is_accepted_as_the_event_domain(
    monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    monkeypatch.setenv("GF_EVENT_DOMAIN", domain)
    assert Settings().event_domain == domain  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "domain",
    [
        "",
        "Event.example.com",
        "EVENT.EXAMPLE.COM",
        ".event.example.com",
        "event.example.com.",
        "event..example.com",
        "ev_ent.example.com",
        " event.example.com",
        "event.example.com:443",
        "*.event.example.com",
        "événement.example.com",
    ],
    ids=[
        "blank",
        "uppercase-label",
        "all-uppercase",
        "leading-dot",
        "trailing-dot",
        "empty-label",
        "underscore",
        "whitespace",
        "port",
        "wildcard",
        "non-ascii",
    ],
)
def test_an_event_domain_that_is_not_a_lowercase_dns_name_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    # Daniel's ruling (Task 8): instance hostnames are `<label>.<event_domain>` as stored, and
    # forward-auth compares the lowercased host Traefik routed — a mixed-case domain would deny
    # every team. Labels of [a-z0-9-], no leading or trailing dot; each refusal its own case.
    monkeypatch.setenv("GF_EVENT_DOMAIN", domain)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("event_domain",)]


# --- Step 3: GET /internal/traefik-config --------------------------------------------------------


@pytest.fixture
def configured(db_session: Session) -> Iterator[list[Settings]]:
    """The app's settings with a proxy secret this file chooses; a test may swap the value."""
    holder = [_settings(proxy_secret=SecretStr(SECRET))]
    app.dependency_overrides[get_settings] = lambda: holder[0]
    try:
        yield holder
    finally:
        app.dependency_overrides.pop(get_settings, None)


def _poll(client: TestClient, secret: str | None, request_id: str, method: str = "GET") -> Any:
    headers = {REQUEST_ID_HEADER: request_id}
    if secret is not None:
        headers[SECRET_HEADER] = secret
    return client.request(method, CONFIG_PATH, headers=headers)


@pytest.mark.parametrize("secret", [SECRET, OTHER_SECRET])
def test_a_poll_with_the_configured_secret_answers_the_rendered_configuration(
    raw_client: TestClient, db_session: Session, configured: list[Settings], secret: str
) -> None:
    configured[0] = _settings(proxy_secret=SecretStr(secret))
    run = _running(db_session)
    _game(db_session, run, hostname="ahab.event.example.com")

    response = _poll(raw_client, secret, "poll-ok")

    assert response.status_code == 200
    assert response.json() == render_traefik_config(db_session, configured[0])


_REFUSED_GET = [
    ("GET", None),
    ("GET", ""),
    ("GET", OTHER_SECRET),
    ("GET", SECRET[:-1]),
    ("GET", SECRET + "x"),
    ("GET", SECRET.upper()),
]
# Daniel's Step 3 fold: any other method answers the same 404, with the secret or without it —
# every method, not a list of them: three routing alone would answer 405 for, which would tell a
# caller the route exists (Task 8, as forward-auth).
_METHODS = ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "PROPFIND", "FOO")
_OTHER_METHODS = [
    (method, presented) for method in _METHODS for presented in (None, OTHER_SECRET, SECRET)
]


@pytest.mark.parametrize(
    ("method", "presented"),
    _REFUSED_GET + _OTHER_METHODS,
    ids=[
        "GET-missing",
        "GET-empty",
        "GET-other",
        "GET-prefix",
        "GET-extended",
        "GET-case",
        *(f"{method}-{label}" for method in _METHODS for label in ("missing", "wrong", "right")),
    ],
)
def test_a_poll_without_the_secret_is_answered_as_an_unserved_path(
    raw_client: TestClient, configured: list[Settings], method: str, presented: str | None
) -> None:
    # Daniel's Step 3 ruling: `404 route_not_found`, byte-identical to a path no route serves,
    # missing and wrong alike — and for every method but GET whatever is presented. One request id
    # for both, the only value that would otherwise differ. Against a route that does not exist the
    # GET cases pass too — absence is what they imitate; the 200 above and the log line below are
    # what bind the route.
    refused = _poll(raw_client, presented, "poll-refused", method)
    unserved = raw_client.request(
        method, "/internal/no-such-route", headers={REQUEST_ID_HEADER: "poll-refused"}
    )

    assert refused.status_code == 404
    if method != "HEAD":  # a HEAD response carries no body; its headers are compared below
        assert refused.json()["code"] == "route_not_found"
    assert refused.content == unserved.content
    assert dict(refused.headers) == dict(unserved.headers)


@pytest.mark.parametrize("presented", [None, OTHER_SECRET], ids=["missing", "wrong"])
def test_a_refused_poll_is_logged_without_any_value(
    raw_client: TestClient,
    configured: list[Settings],
    caplog: pytest.LogCaptureFixture,
    presented: str | None,
) -> None:
    # Daniel's Step 3 ruling: a misconfigured Traefik shows up in the backend's log — the fact
    # alone, never the configured secret or what was presented.
    with caplog.at_level(logging.DEBUG):
        _poll(raw_client, presented, "poll-logged")

    refusals = [r for r in caplog.records if r.getMessage() == "traefik-config poll refused"]
    assert [(r.name, r.levelno) for r in refusals] == [("gameframework.api.proxy", logging.WARNING)]
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert OTHER_SECRET not in record.getMessage()


def test_an_accepted_poll_logs_no_refusal(
    raw_client: TestClient, configured: list[Settings], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        response = _poll(raw_client, SECRET, "poll-quiet")
    assert response.status_code == 200
    assert not [r for r in caplog.records if "poll refused" in r.getMessage()]


@pytest.mark.parametrize("presented", [SECRET, OTHER_SECRET, None], ids=["right", "wrong", "none"])
def test_the_secret_is_compared_in_constant_time(
    raw_client: TestClient,
    configured: list[Settings],
    monkeypatch: pytest.MonkeyPatch,
    presented: str | None,
) -> None:
    # A timing difference is not observable from a unit test; what is, is that the comparison is
    # hmac.compare_digest over the bytes of both values and nothing else decides — one call per
    # poll, whatever was presented.
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    _poll(raw_client, presented, "poll-timed")

    assert calls == [((presented or "").encode(), SECRET.encode())]


def test_the_route_is_kept_out_of_the_published_schema() -> None:
    # Global Constraints: a proxy-internal route is excluded by include_in_schema=False, reported.
    assert CONFIG_PATH not in create_app().openapi()["paths"]


def test_the_configuration_is_reachable_through_no_router(db_session: Session) -> None:
    # The document lists every hostname (ADR-0008): whatever host a request names, a request for
    # the route reaches no router that forwards to the API. A game router forwards to the game, the
    # catch-all to forward-auth's denial, and the framework host to nothing.
    run = _running(db_session)
    _game(db_session, run, hostname="ahab.event.example.com")
    config = render_traefik_config(db_session, _settings())
    services = config["http"]["services"]

    to_api = {
        name
        for name, router in config["http"]["routers"].items()
        if "backend:" in str(services.get(router["service"], {}))
    }
    assert to_api == {"gf-api"}
    for host in ("app.event.example.com", "ahab.event.example.com", "nosuch.event.example.com"):
        for path in (CONFIG_PATH, "/internal/forward-auth", "/internal/"):
            assert _route(config, host, path) not in to_api, (host, path)
    assert _route(config, "app.event.example.com", CONFIG_PATH) is None
