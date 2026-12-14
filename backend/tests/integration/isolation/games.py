"""The manifests of the games the isolation suites deploy, in the shape `prepare_run` takes them:
two of the hostile image and one of the image that reaches for the network at start-up. The limits
of a main container and its companion differ, so that a mix-up of the two shows."""

from typing import Any

HOSTILE, FETCHER = "hostile", "startup-fetcher"
MAIN = {"cpu": "0.5", "memory": "128M", "pids": 64}
COMPANION = {"cpu": "0.4", "memory": "96M", "pids": 48}


def _flag_game(name: str, reference: str, **more: Any) -> dict[str, Any]:
    flag = f"{name.replace('-', '_')}_flag"
    return {
        "id": name,
        "digest": reference.partition("@")[2],
        "flag": flag,
        "manifest": {
            "schema_version": 1,
            "contract": ">=0.1,<1.0",
            "id": name,
            "version": "1.0.0",
            "name": {"en": name},
            "description": {"en": name},
            "image": reference.partition("@")[0],
            "solve_mode": "flag",
            "rewards": {"produces": [{"name": flag, "type": "token"}]},
            "resources": MAIN,
            **more,
        },
    }


def hostile_pair(reference: str) -> dict[str, Any]:
    """A web surface on the main container and a TCP port on the companion."""
    companion = {
        "image": reference,
        "tcp_ports": [{"port": 9001, "protocol": "tcp"}],
        "resources": COMPANION,
    }
    http = {"port": 8080, "player_facing": True}
    game = _flag_game("h-pair", reference, http=http, companion=companion)
    return {**game, "companion_digest": game["digest"], "tcp_port": 9001}


def hostile_single(reference: str) -> dict[str, Any]:
    """One container, no web surface, a TCP port."""
    http = {"port": 8080, "player_facing": False}
    ports = [{"port": 9002, "protocol": "tcp"}]
    return {**_flag_game("h-single", reference, http=http, tcp_ports=ports), "tcp_port": 9002}


def two_fetchers(reference: str) -> dict[str, Any]:
    """Both containers reach for the network before they serve anything."""
    http = {"port": 8080, "player_facing": False}
    companion = {"image": reference, "http_port": 8080, "resources": COMPANION}
    game = _flag_game("s-fetchers", reference, http=http, companion=companion)
    return {**game, "companion_digest": game["digest"]}
