"""H3 — the fake minigame app (M3-Task-Plan.md, "How each orchestration task is verified without a
live event"; Task 12 Step 2).

A contract-faithful ASGI app serving the four framework-facing endpoints of SDK contract §4.2–§4.5
under `/internal/`, on the contract's terms:

- `GET /internal/health` answers `200 {"status": "ok"}` and asks for no token (§4.2);
- the other three require `Authorization: Bearer <token>` and answer `401` with an empty body — no
  detail — when it is missing or wrong, comparing in constant time against the token with its
  trailing whitespace stripped, as the SDK template does (§4.1);
- `POST /internal/provision` answers `202 {"state": "provisioning"}`, is idempotent per team and
  converges on the payload in front of it — it creates the players and rewards the instance is
  missing and leaves the present ones alone (§4.3);
- `GET /internal/status` answers a team's `provisioning`/`ready`/`error`, `404` for a team it holds
  no state for, and the instance-level summary without a `team_id` (§4.4);
- `POST /internal/teardown` answers `200 {"state": "removed"}` whether or not the team was there
  (§4.5);
- identity headers (`X-Team-Id`, `X-User-Id`) are never read on these paths (§4.1).

What a test scripts is **how the minigame misbehaves**: `respond` makes the next calls to an
endpoint answer any status of §4.6 (`400`, `401`, `404`, `409`, `422`, any `5xx`),
`transport_fault` makes the next calls end in a timeout or a refused connection before they reach
the app, `queue_status` puts answers ahead of a team's own, `forget` is a container that was
recreated and lost its team, and `fail` is a team whose provisioning or resume failed: it answers
`error` on both status endpoints, whatever number of times it is asked, until it is provisioned
again.

This is a **unit** double for the framework's handler logic. It does not stand in for the real
container's controls — the network, the runtime profile, the token file's mode: the wire truth is
H4's fixtures, and a test that needs one of those does not belong here.
"""

import hmac
import json
import re
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

Endpoint = Literal["health", "provision", "status", "teardown"]
Fault = Literal["timeout", "refused"]

# SDK contract §4.3, as the contract states them.
_HANDLE = re.compile(r"^[a-z][a-z0-9-]{1,27}$")
_REWARD_TYPES = frozenset({"ssh_keypair", "password", "token", "ssl_cert"})
_DIRECTIONS = frozenset({"produces", "consumes"})


@dataclass(frozen=True)
class Call:
    """One request that reached the app, as the app saw it."""

    endpoint: Endpoint
    method: str
    host: str
    query: dict[str, str]
    headers: dict[str, str]
    body: Any
    status: int


@dataclass
class _Scripted:
    status: int
    body: Any = None


@dataclass
class _Team:
    handle: str
    polls: int = 0
    failed: bool = False
    # What provisioning created, in the order it was created: the convergence a test reads.
    players: dict[str, str] = field(default_factory=dict)
    rewards: set[str] = field(default_factory=set)
    created: list[str] = field(default_factory=list)


def _uuid_or_none(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


class FakeMinigame:
    def __init__(
        self,
        token: str,
        *,
        solve_mode: Literal["flag", "callback"] = "flag",
    ) -> None:
        self.token = token
        self.solve_mode = solve_mode
        self.teams: dict[str, _Team] = {}
        self.calls: list[Call] = []
        # How many status polls of a team answer `provisioning` before it answers `ready`.
        self.polls_before_ready = 0
        # Called with the endpoint just before each request is served, whatever the outcome.
        self.on_request: Any = None
        self._scripted: dict[Endpoint, deque[_Scripted]] = {}
        self._faults: dict[Endpoint, deque[Fault]] = {}
        self._queued_status: deque[tuple[str, dict[str, Any] | None]] = deque()
        self.faults_raised = 0
        self.app = Starlette(
            routes=[
                Route("/internal/health", self._health, methods=["GET"]),
                Route("/internal/provision", self._provision, methods=["POST"]),
                Route("/internal/status", self._status, methods=["GET"]),
                Route("/internal/teardown", self._teardown, methods=["POST"]),
            ]
        )

    # ------------------------------------------------------------------ the knobs

    def respond(self, endpoint: Endpoint, status: int, *, times: int = 1, body: Any = None) -> None:
        """The next `times` calls to `endpoint` answer `status`, before the app does anything else —
        the minigame misbehaving, not the token check (a wrong token is a wrong token)."""
        queue = self._scripted.setdefault(endpoint, deque())
        queue.extend(_Scripted(status, body) for _ in range(times))

    def transport_fault(self, endpoint: Endpoint, kind: Fault, *, times: int = 1) -> None:
        """The next `times` calls to `endpoint` end in a timeout or a refused connection and never
        reach the app."""
        queue = self._faults.setdefault(endpoint, deque())
        for _ in range(times):
            queue.append(kind)

    def queue_status(self, state: str, detail: dict[str, Any] | None = None) -> None:
        """The next status poll of a known team answers `state`, ahead of the team's own."""
        self._queued_status.append((state, detail))

    def forget(self, team_id: str) -> None:
        """A container recreated with its volume but not its accounts: the team is unknown."""
        self.teams.pop(team_id, None)

    def fail(self, team_id: str) -> None:
        """A team the instance holds whose provisioning (or resume) failed: `error` on every status
        until a provision converges on it again. `KeyError` for a team it does not hold."""
        self.teams[team_id].failed = True

    # ------------------------------------------------------------------ the client

    def client(self) -> httpx.Client:
        """What the framework's worker talks to the instance with: a real `httpx` client whose
        transport is this app, with the scripted transport faults in front of it."""
        return _Client(self)

    def calls_to(self, endpoint: Endpoint) -> list[Call]:
        return [call for call in self.calls if call.endpoint == endpoint]

    def next_fault(self, endpoint: Endpoint) -> Fault | None:
        queue = self._faults.get(endpoint)
        return queue.popleft() if queue else None

    # ------------------------------------------------------------------ the app

    async def _serve(self, request: Request, endpoint: Endpoint) -> Response:
        if self.on_request is not None:
            self.on_request(endpoint)
        body: Any = None
        if request.method == "POST":
            raw = await request.body()
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
        response = self._answer(request, endpoint, body)
        self.calls.append(
            Call(
                endpoint=endpoint,
                method=request.method,
                host=request.headers.get("host", ""),
                query=dict(request.query_params),
                headers={name.lower(): value for name, value in request.headers.items()},
                body=body,
                status=response.status_code,
            )
        )
        return response

    def _answer(self, request: Request, endpoint: Endpoint, body: Any) -> Response:
        scripted = self._scripted.get(endpoint)
        if scripted:
            step = scripted.popleft()
            if step.status == 401 or step.body is None:
                return Response(status_code=step.status)
            return JSONResponse(step.body, status_code=step.status)
        if endpoint != "health" and not self._authorized(request):
            return Response(status_code=401)  # no detail, §4.6
        match endpoint:
            case "health":
                return JSONResponse({"status": "ok"})
            case "provision":
                return self._provision_answer(body)
            case "status":
                return self._status_answer(request)
            case "teardown":
                return self._teardown_answer(body)

    def _authorized(self, request: Request) -> bool:
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme != "Bearer" or not presented:
            return False
        expected = self.token.rstrip().encode()
        return hmac.compare_digest(presented.encode(), expected)

    async def _health(self, request: Request) -> Response:
        return await self._serve(request, "health")

    async def _provision(self, request: Request) -> Response:
        return await self._serve(request, "provision")

    async def _status(self, request: Request) -> Response:
        return await self._serve(request, "status")

    async def _teardown(self, request: Request) -> Response:
        return await self._serve(request, "teardown")

    # §4.3 -------------------------------------------------------------------

    def _provision_answer(self, body: Any) -> Response:
        problem = self._payload_problem(body)
        if problem is not None:
            return JSONResponse({"error": problem}, status_code=400)
        team = self.teams.setdefault(body["team_id"], _Team(handle=body["team_handle"]))
        team.failed = False
        for player in body["players"]:
            if player["user_id"] not in team.players:
                team.players[player["user_id"]] = player["handle"]
                team.created.append(f"player:{player['user_id']}")
        for name in body["rewards"]:
            if name not in team.rewards:
                team.rewards.add(name)
                team.created.append(f"reward:{name}")
        return JSONResponse({"state": "provisioning"}, status_code=202)

    def _payload_problem(self, body: Any) -> str | None:
        if not isinstance(body, dict):
            return "the body is not a JSON object"
        if _uuid_or_none(body.get("team_id")) is None:
            return "team_id is not a UUID"
        if not isinstance(body.get("team_handle"), str) or not body["team_handle"]:
            return "team_handle is missing"
        players = body.get("players")
        if not isinstance(players, list):
            return "players is not an array"
        for player in players:
            if not isinstance(player, dict) or _uuid_or_none(player.get("user_id")) is None:
                return "a player has no UUID user_id"
            handle = player.get("handle")
            if not isinstance(handle, str) or not _HANDLE.match(handle):
                return "a player handle is not a handle"
        rewards = body.get("rewards")
        if not isinstance(rewards, dict):
            return "rewards is not an object"
        for entry in rewards.values():
            if not isinstance(entry, dict):
                return "a reward entry is not an object"
            if entry.get("type") not in _REWARD_TYPES:
                return "a reward has an unknown type"
            if entry.get("direction") not in _DIRECTIONS:
                return "a reward has an unknown direction"
            if "value" not in entry:
                return "a reward has no value"
        if self.solve_mode == "callback":
            callback = body.get("callback")
            if (
                not isinstance(callback, dict)
                or not callback.get("url")
                or not callback.get("token")
            ):
                return "a callback game was handed no callback"
        return None

    # §4.4 -------------------------------------------------------------------

    def _status_answer(self, request: Request) -> Response:
        raw = request.query_params.get("team_id")
        if raw is None:
            return JSONResponse(
                {
                    "state": "ok",
                    "teams": [
                        {"team_id": team_id, "state": self._peek(team)}
                        for team_id, team in self.teams.items()
                    ],
                }
            )
        if _uuid_or_none(raw) is None:
            return JSONResponse({"error": "team_id is not a UUID"}, status_code=400)
        team = self.teams.get(raw)
        if team is None:
            return Response(status_code=404)
        state: str
        detail: dict[str, Any] | None = None
        if self._queued_status:
            state, detail = self._queued_status.popleft()
        elif team.failed:
            state = "error"
        elif team.polls < self.polls_before_ready:
            team.polls += 1
            state = "provisioning"
        else:
            state = "ready"
        answer: dict[str, Any] = {"team_id": raw, "state": state}
        if detail is not None:
            answer["detail"] = detail
        return JSONResponse(answer)

    def _peek(self, team: _Team) -> str:
        if team.failed:
            return "error"
        return "provisioning" if team.polls < self.polls_before_ready else "ready"

    # §4.5 -------------------------------------------------------------------

    def _teardown_answer(self, body: Any) -> Response:
        if not isinstance(body, dict) or _uuid_or_none(body.get("team_id")) is None:
            return JSONResponse({"error": "team_id is not a UUID"}, status_code=400)
        self.teams.pop(body["team_id"], None)
        return JSONResponse({"state": "removed"})


class _Client(TestClient):
    """The app behind a real `httpx` client, with the scripted transport faults in front of it."""

    def __init__(self, minigame: FakeMinigame) -> None:
        super().__init__(minigame.app, base_url="http://testserver")
        self._minigame = minigame

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        endpoint: Endpoint = request.url.path.rsplit("/", 1)[-1]  # type: ignore[assignment]
        fault = self._minigame.next_fault(endpoint)
        if fault is not None:
            self._minigame.faults_raised += 1
            if fault == "timeout":
                raise httpx.ReadTimeout("the minigame did not answer in time", request=request)
            raise httpx.ConnectError("connection refused", request=request)
        return super().send(request, **kwargs)
