"""The edge proxy's dynamic configuration (api-surface.md §2.3, ADR-0008), rendered on every poll of
`GET /internal/traefik-config` from the rows that are already the source of truth for every value
in it: `minigame_instance` and `minigame_port` (data-model.md §3.15/§3.16), the manifest in the
local store for the port a web surface listens on (§3.26), and five settings.

What it publishes, all of it on explicitly named entrypoints — a router naming none attaches to
every entrypoint, the ping's included:

- the framework's own routers on the host of `frontend_origin`: `/api/v1` to the API, everything
  else to the frontend, and `/internal/` to nothing at all;
- one HTTP router per instance of the current run whose `hostname` is non-null, to the container
  serving the web surface — the companion when the manifest declares `companion.http_port`, the
  main container otherwise (ADR-0022) — behind forward-auth (ADR-0008 rule 4), which a headers
  middleware hands the proxy secret and a second one takes it back from (Task 8);
- one TCP router per live port row of that run while it is `running`, none while it is `paused`
  (ADR-0008, "A paused run publishes no TCP routers"), to the container the row names — and no
  `tcp` section at all without one, because Traefik refuses an empty map;
- the catch-all for every other host under the event domain, behind the same forward-auth in front
  of `noop@internal`, so that an unknown host is answered by the very denial an unauthorized one
  gets (rule 8);
- the player-network allowlist on every one of them (rule 7);
- on every TCP router, after the allowlist, a cap on the connections one source holds at once
  (`GF_TCP_CONNECTIONS_PER_SOURCE`; M3 Task 20, item (i));
- on the framework's own routers, the two response headers that let no page frame them, which on
  the app's document carry its content security policy (M4 security gate, (n));
- the owned plugin (rules 2, 5 and 6, deploy/traefik-plugin/) on every HTTP router, as two
  instances: `game` mode — strip the framework's cookies, filter `Set-Cookie`, refuse `/internal/`
  — last on a game's router and the catch-all, after the forward-auth that reads the session
  cookie it strips; `framework` mode — the refusal of `/internal/` and of the solved-callback
  path — on the framework's own routers, whose login sets that cookie. Daniel's ruling on Task 7.

Only the run that is `running` or `paused` is rendered — the single-run rule makes it at most one.
A `created` run has instance rows and live ports but no entrypoints yet, and a `finished` run in its
grace period may share hostnames with the next one (unique per run only, §3.15).

The HTTP routers sit on `websecure` alone with `tls: {}`, and nothing sits on `web`: the session
cookie is `Secure`, so the HTTP tier can only ever authorize over TLS. These choices, the
framework's routers and the catch-all's mechanism are Daniel's rulings on Task 6 (M3-Task-Plan.md).
"""

import copy
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from gameframework.config import Settings
from gameframework.db.models.authoring import Challenge
from gameframework.db.models.runs import EventRun, RunStatus
from gameframework.db.models.runtime import MinigameInstance, MinigamePort
from gameframework.services.definitions import pinned_resolver

logger = logging.getLogger(__name__)

# The stack's own addresses on the edge network (compose.yaml): the API's service name at
# uvicorn's port, the frontend's at nginx-unprivileged's.
_API_URL = "http://backend:8000"
_FRONTEND_URL = "http://frontend:8080"
_FORWARD_AUTH_ADDRESS = f"{_API_URL}/internal/forward-auth"
# The identity headers forward-auth answers with (api-surface.md §2.3).
_IDENTITY_HEADERS = ["X-Team-Id", "X-User-Id"]
# The header carrying GF_PROXY_SECRET on both /internal/ routes (api-surface.md §2.3): sent by
# providers.http on the poll, and set here, around forwardAuth, on every forward-auth call.
PROXY_SECRET_HEADER = "X-Gameframework-Proxy-Secret"

_ENTRYPOINTS = ["websecure"]
_ALLOWLIST = "gf-player-network"

# Forward-auth (ADR-0008 rules 1 and 4). `trustForwardHeader: false` is Daniel's ruling (Task 8
# Step 2): authorization is decided for exactly the host Traefik routed on. With it, Traefik
# deletes every X-Forwarded-* the request carries from the auth request and sets X-Forwarded-Host
# from the request's own Host (pkg/middlewares/auth/forward.go, writeHeader) — the header
# /internal/forward-auth decides on. Left unset, Traefik takes its deprecated legacy path.
FORWARD_AUTH = "gf-forward-auth"
FORWARD_AUTH_MIDDLEWARE: dict[str, Any] = {
    "forwardAuth": {
        "address": _FORWARD_AUTH_ADDRESS,
        "trustForwardHeader": False,
        "authResponseHeaders": list(_IDENTITY_HEADERS),
    }
}
# forwardAuth sends no static header of its own, so the secret is a sandwich around it (Daniel's
# ruling): set before — forwardAuth copies every request header to the auth server — and set to ""
# after, which Traefik's headers middleware documents as removing it, so neither the plugin nor the
# game ever receives it. The value travels in this document alone.
PROXY_SECRET_SET = "gf-proxy-secret-set"
PROXY_SECRET_REMOVE = "gf-proxy-secret-remove"

# The owned plugin, by the name compose.yaml's --experimental.localplugins flag loads it under, and
# its two instances, one per mode. The plugin has no default mode: an instance naming none serves
# nothing.
TRAEFIK_PLUGIN = "gf-hygiene"
GAME_HYGIENE = "gf-hygiene-game"
FRAMEWORK_HYGIENE = "gf-hygiene-framework"
HYGIENE_MIDDLEWARES: dict[str, Any] = {
    GAME_HYGIENE: {"plugin": {TRAEFIK_PLUGIN: {"mode": "game"}}},
    FRAMEWORK_HYGIENE: {"plugin": {TRAEFIK_PLUGIN: {"mode": "framework"}}},
}

# M3 Task 20, E-a-1: a game's page is same-site with the framework's, so a frame of it would carry
# the player's session and take their clicks. Response headers alone: a request header set by a
# headers middleware here once cost the proxy its X-Forwarded-For (item (e)).
NO_FRAMING = "gf-no-framing"
NO_FRAMING_MIDDLEWARE: dict[str, Any] = {
    "headers": {
        "customResponseHeaders": {
            "Content-Security-Policy": "frame-ancestors 'none'",
            "X-Frame-Options": "DENY",
        }
    }
}
# M4 security gate, F-2: a browser may keep the app's document and show it again after the session
# has ended, with what it had rendered. The build's files under /assets/ are named after their
# content and stay cacheable; nginx answers no document under that path.
NO_STORE = "gf-no-store"
NO_STORE_MIDDLEWARE: dict[str, Any] = {
    "headers": {"customResponseHeaders": {"Cache-Control": "no-store"}}
}
# M4 security gate, (n): the policy the app's document runs under, framing refused in it as above.
# It loads from its own origin alone and runs no inline script or style. Not the API's answers,
# which are no documents, and no game's page, which is its author's.
APP_POLICY = "gf-app-policy"
APP_POLICY_MIDDLEWARE: dict[str, Any] = {
    "headers": {
        "customResponseHeaders": {
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'"
            ),
            "X-Frame-Options": "DENY",
        }
    }
}
# M3 Task 20, item (i): how many connections one source holds at once on one entrypoint. A game
# sees every player at the proxy's address and cannot tell them apart.
CONNECTION_CAP = "gf-connection-cap"

_GAME_CHAIN = [_ALLOWLIST, PROXY_SECRET_SET, FORWARD_AUTH, PROXY_SECRET_REMOVE, GAME_HYGIENE]
_FRAMEWORK_CHAIN = [_ALLOWLIST, NO_FRAMING, FRAMEWORK_HYGIENE]
_DOCUMENT_CHAIN = [_ALLOWLIST, NO_STORE, APP_POLICY, FRAMEWORK_HYGIENE]
# The development overlay's: the app's document under the framing header alone.
_RELAXED_DOCUMENT_CHAIN = [_ALLOWLIST, NO_STORE, NO_FRAMING, FRAMEWORK_HYGIENE]
_TCP_CHAIN = [_ALLOWLIST, CONNECTION_CAP]
_ACTIVE = (RunStatus.running, RunStatus.paused)


def _handle(instance: MinigameInstance, role: str) -> str:
    """A container's handle, which is also its alias on its proxy network
    (orchestrator-agent-contract.md §3.2): derived from the row, no call to the agent."""
    return f"gf-{instance.id.hex}-{role}"


def _http_router(rule: str, middlewares: list[str], service: str) -> dict[str, Any]:
    return {
        "rule": rule,
        "entryPoints": list(_ENTRYPOINTS),
        "tls": {},
        "middlewares": list(middlewares),
        "service": service,
    }


def _load_balancer(key: str, value: str) -> dict[str, Any]:
    return {"loadBalancer": {"servers": [{key: value}]}}


def _proxy_secret_header(value: str) -> dict[str, Any]:
    return {"headers": {"customRequestHeaders": {PROXY_SECRET_HEADER: value}}}


def _web_surface(manifest: dict[str, Any]) -> tuple[str, int]:
    """The container serving the web surface and its port (data-model.md §3.15): the companion
    when the manifest declares `companion.http_port`, the main container's `http.port` otherwise."""
    companion: dict[str, Any] = manifest.get("companion") or {}
    if "http_port" in companion:
        return "companion", int(companion["http_port"])
    return "main", int(manifest["http"]["port"])


def render_traefik_config(db: Session, settings: Settings) -> dict[str, Any]:
    framework_host = urlsplit(settings.frontend_origin).hostname
    # Settings refuses an origin without a host at startup (`_frontend_origin_is_an_origin`).
    assert framework_host is not None
    allowlist = {"ipAllowList": {"sourceRange": [str(settings.player_network_cidr)]}}
    # One label under the event domain, in every spelling a game's Host router matches (rule 8):
    # HostRegexp sees the canonical host — port stripped, lowercased — with a trailing dot kept
    # (Traefik, matcher.go:146), where Host accepts one (muxer.go:47).
    unknown_host = rf"(?i)^[^.]+\.{re.escape(settings.event_domain)}\.?$"

    # The app's document under its policy, but for the development overlay's dev server.
    relaxed = settings.development_only_relaxed_csp
    document_chain = _RELAXED_DOCUMENT_CHAIN if relaxed else _DOCUMENT_CHAIN
    http_routers: dict[str, Any] = {
        "gf-api": _http_router(
            f"Host(`{framework_host}`) && PathPrefix(`/api/v1`)", _FRAMEWORK_CHAIN, "gf-api"
        ),
        # The app's document, whatever the path: every other path of the host answers it.
        "gf-frontend": _http_router(
            f"Host(`{framework_host}`) && !PathPrefix(`/api/v1`) && !PathPrefix(`/internal/`)"
            " && !PathPrefix(`/assets/`)",
            document_chain,
            "gf-frontend",
        ),
        "gf-frontend-assets": _http_router(
            f"Host(`{framework_host}`) && PathPrefix(`/assets/`)",
            _FRAMEWORK_CHAIN,
            "gf-frontend",
        ),
        "gf-catch-all": {
            **_http_router(
                f"HostRegexp(`{unknown_host}`) && !Host(`{framework_host}`)",
                _GAME_CHAIN,
                "noop@internal",
            ),
            # Below every other router: it answers only what nothing else matched.
            "priority": 1,
        },
    }
    http_services: dict[str, Any] = {
        "gf-api": _load_balancer("url", _API_URL),
        "gf-frontend": _load_balancer("url", _FRONTEND_URL),
    }
    tcp_routers: dict[str, Any] = {}
    tcp_services: dict[str, Any] = {}

    run = db.execute(select(EventRun).where(EventRun.status.in_(_ACTIVE))).scalar_one_or_none()
    if run is not None:
        instances = (
            db.execute(
                select(MinigameInstance)
                .where(MinigameInstance.event_run_id == run.id)
                .order_by(MinigameInstance.minigame_id)
            )
            .scalars()
            .all()
        )
        challenges = (
            db.execute(
                select(Challenge).where(Challenge.event_definition_id == run.event_definition_id)
            )
            .scalars()
            .all()
        )
        resolver = pinned_resolver(db, list(challenges))
        for instance in instances:
            if instance.hostname is None:
                continue
            manifest = resolver.resolve(instance.minigame_id, "")
            if manifest is None:
                # No manifest, no port to route to: the host falls to the catch-all, where other
                # teams get the denial and the team entitled to it gets noop@internal's answer; the
                # rest of the run stays routed.
                logger.warning(
                    "minigame instance %s (%s): its pinned artifact is not in the local store; "
                    "no HTTP router rendered",
                    instance.id,
                    instance.minigame_id,
                )
                continue
            role, port = _web_surface(manifest)
            name = f"gf-{instance.id.hex}"
            http_routers[name] = _http_router(f"Host(`{instance.hostname}`)", _GAME_CHAIN, name)
            http_services[name] = _load_balancer("url", f"http://{_handle(instance, role)}:{port}")

        if run.status is RunStatus.running:
            rows = db.execute(
                select(MinigamePort, MinigameInstance)
                .join(MinigameInstance, MinigamePort.minigame_instance_id == MinigameInstance.id)
                .where(MinigameInstance.event_run_id == run.id, MinigamePort.released_at.is_(None))
                .order_by(MinigamePort.host_port)
            ).all()
            for port_row, instance in rows:
                # orchestrator-agent-contract.md §5.6: the agent names the entrypoint gf-tcp-<port>,
                # the name this renderer gives the router.
                name = f"gf-tcp-{port_row.host_port}"
                tcp_routers[name] = {
                    "rule": "HostSNI(`*`)",
                    "entryPoints": [name],
                    "middlewares": list(_TCP_CHAIN),
                    "service": name,
                }
                address = f"{_handle(instance, port_row.container.value)}:{port_row.container_port}"
                tcp_services[name] = _load_balancer("address", address)

    config: dict[str, Any] = {
        "http": {
            "routers": http_routers,
            "middlewares": {
                _ALLOWLIST: allowlist,
                PROXY_SECRET_SET: _proxy_secret_header(settings.proxy_secret.get_secret_value()),
                FORWARD_AUTH: copy.deepcopy(FORWARD_AUTH_MIDDLEWARE),
                PROXY_SECRET_REMOVE: _proxy_secret_header(""),
                NO_FRAMING: copy.deepcopy(NO_FRAMING_MIDDLEWARE),
                NO_STORE: copy.deepcopy(NO_STORE_MIDDLEWARE),
                APP_POLICY: copy.deepcopy(APP_POLICY_MIDDLEWARE),
                **copy.deepcopy(HYGIENE_MIDDLEWARES),
            },
            "services": http_services,
        },
    }
    # Traefik refuses the whole document over an empty map ("routers cannot be a standalone
    # element") and then serves no route at all, so without a TCP router there is no tcp section:
    # its middlewares exist for TCP routers alone (Daniel's ruling, Task 8 Step 3).
    if tcp_routers:
        config["tcp"] = {
            "routers": tcp_routers,
            "middlewares": {
                _ALLOWLIST: allowlist,
                CONNECTION_CAP: {"inFlightConn": {"amount": settings.tcp_connections_per_source}},
            },
            "services": tcp_services,
        }
    return config
