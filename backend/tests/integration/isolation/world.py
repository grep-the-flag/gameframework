"""A run of the isolation suites' games on the stack, its teams in their challenges, and the
members of the derivation under the names the runtime gives them."""

import json
import time
import uuid
from collections.abc import Callable
from typing import Any

from ...stack.compose_cli import REQUIRED
from ..harness import (
    LOGIN,
    Player,
    Stack,
    await_poll,
    in_backend,
    polls,
    sql,
    start_through_route,
)
from ..test_provisioning_lifecycle import START_AND_WAIT
from . import compose
from .topology import PARTS, Topology

START_SECONDS = 180
PROVISION_SECONDS = 90
PROXY_SECONDS = 60
PLAYERS = "player"


def until(done: Callable[[], bool], what: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, f"waited {seconds:g} s in vain for {what}"
        time.sleep(0.25)


def ends_with(stream: Any, act: Callable[[], None], seconds: float) -> None:
    """The stream is going on, `act` is done, and only then does it end: what ended before says
    nothing of what was done."""
    so_far = len(stream.said)
    until(lambda: len(stream.said) > so_far + 2, "the stream to be going on before", seconds)
    asked = time.monotonic()
    act()
    until(lambda: stream.said[-1] == "ended", "the stream to end", seconds)
    assert stream.times[-1] > asked, "the stream had ended before anything was done to it"


def no_entrypoints(stack: Stack) -> None:
    """The proxy as the next suite expects it: without a run's entrypoints, and healthy."""
    body = {"run_id": str(uuid.uuid4()), "ports": []}
    status, report = stack.command("apply_proxy_entrypoints", body)
    carried = (report.get("configured"), report.get("missing"))
    assert status == 200 and carried == ([], []), f"the proxy was not put back: {status} {report}"
    proxy = stack.container("traefik")
    until(
        lambda: stack.inspect(proxy)["State"].get("Health", {}).get("Status") == "healthy",
        "the proxy to be healthy again",
        PROXY_SECONDS,
    )


class World:
    """One run, started, with each team in the challenge of the game it is given."""

    def __init__(
        self, stack: Stack, player: Player, games: list[dict[str, Any]], prepared: dict[str, Any],
        playing: dict[str, str],
    ) -> None:  # fmt: skip
        self.stack = stack
        self.player = player
        self.run: str = prepared["run_id"]
        self.games: dict[str, dict[str, Any]] = {game["id"]: game["manifest"] for game in games}
        self.team: dict[str, str] = {p["team"]: p["team_id"] for p in prepared["players"]}
        self.prepared = prepared
        started = start_through_route(stack, prepared)
        assert started["status"] == 202, started
        until(self._running, "the run to be running", START_SECONDS)
        rows = sql(
            stack,
            "select minigame_id, id, coalesce(hostname, '') from minigame_instance "
            f"where event_run_id = '{self.run}'",
        )
        parts = [line.split("|") for line in rows.splitlines()]
        self.instance = {game: instance for game, instance, _ in parts}
        self.host = {game: host for game, _, host in parts if host}
        self.port = self._ports()
        self.containers = self._containers()
        logins = {team: self._play(team, game) for team, game in playing.items()}
        self.session = {team: login["cookie"] for team, login in logins.items()}
        # Host-only at the framework's host: a browser sends it there and to no game.
        self.binding = {team: login["binding"] for team, login in logins.items()}
        await_poll(stack, polls(stack))  # the proxy has fetched the run's routers

    def _running(self) -> bool:
        status, job = sql(
            self.stack,
            "select r.status || '|' || coalesce((select state::text from job where job_type = "
            "'start' and business_key = r.id::text order by created_at desc limit 1), '') "
            f"from event_run r where r.id = '{self.run}'",
        ).split("|")
        assert job != "dead", sql(
            self.stack, f"select last_error from job where business_key = '{self.run}'"
        )
        return status == "running"

    def _ports(self) -> dict[str, int]:
        """The host port of each game that has one."""
        rows = sql(
            self.stack,
            "select i.minigame_id, p.host_port from minigame_port p join minigame_instance i "
            f"on i.id = p.minigame_instance_id where i.event_run_id = '{self.run}'",
        )
        return {game: int(port) for game, port in (row.split("|") for row in rows.splitlines())}

    def _containers(self) -> dict[str, str]:
        """Every member by its name in the derivation: the games' containers, the stack's services
        that run, and the players' machine."""
        found = {
            service: row["Name"]
            for service, row in self.stack.services().items()
            if row["State"] == "running"
        }
        found[PLAYERS] = self.player.container
        for game in self.games:
            for part in PARTS if "companion" in self.games[game] else PARTS[:1]:
                found[f"{game}/{part}"] = f"gf-{self.instance[game].replace('-', '')}-{part}"
        return found

    def _play(self, team: str, game: str) -> dict[str, str]:
        """The team's player logs in and starts the game's challenge. Answers the session's two
        cookies, `cookie` and `binding`."""
        username = next(p["username"] for p in self.prepared["players"] if p["team"] == team)
        challenge = sql(
            self.stack,
            "select c.id from challenge c join event_run r on r.event_definition_id = "
            f"c.event_definition_id where r.id = '{self.run}' and c.minigame_id = '{game}'",
        )
        config = {
            "origin": REQUIRED["GF_FRONTEND_ORIGIN"], "username": username,
            "password": self.prepared["password"], "team_id": self.team[team],
            "challenge_id": challenge, "until": ["active", "provision_failed"],
            "timeout": PROVISION_SECONDS,
        }  # fmt: skip
        answer = json.loads(in_backend(self.stack, START_AND_WAIT, json.dumps(config)))
        assert answer["state"] == "active", (team, game, answer)
        login: dict[str, str] = json.loads(in_backend(self.stack, LOGIN, json.dumps(config)))
        return login

    def topology(self) -> Topology:
        """The derivation beside what the runtime shows at this moment."""
        return Topology(
            games=self.games,
            named=lambda game, kind: compose.network_name(self.instance[game], kind),
            shown=compose.attachments(self.stack, self.containers),
        )

    def log(self, member: str) -> str:
        return compose.log_end(self.containers[member])
