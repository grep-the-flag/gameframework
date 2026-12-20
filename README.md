# gameframework
Core of the Gameframework: API, frontend, and orchestration for story-driven CTF and learning events

## Development

**Prerequisites:** Docker with Compose v2 (`docker compose version`).

Copy the example environment file, then bring up the stack with the
development overlay:

```sh
cp .env.example .env
docker compose -f compose.yaml -f compose.dev.yaml up --build
```

Set the required values `.env.example` marks before the first start;
the stack refuses to start without them and names the one missing.

`compose.yaml` is the production stack: the seven services of the
component ledger (ADR-0021), and a one-shot `migrate` that runs the
database migrations before the API and the worker start. Only Traefik
publishes a port. `compose.dev.yaml` adds the host ports a development
machine needs, and runs the API and the frontend as dev servers that
reload from the checkout's `src/`:

- `db` — Postgres 17, on `localhost:5432` (the backend test suite's)
- `backend` — FastAPI with `--reload`, on `localhost:8000` (health check: `GET /api/v1/health`)
- `frontend` — the Vite dev server, on `localhost:5173`
- `worker` — the job worker, from the production backend image (rebuild to pick up a change)
- `agent` — the orchestrator agent, the only service with Docker access
- `traefik` — the edge proxy, on ports 80 and 443
- `callback-ingress` — the minigames' one egress destination

For the test suite's database alone:
`docker compose -f compose.yaml -f compose.dev.yaml up -d db`.

Stop everything with `docker compose down`.

**Constraints of the stack, as it stands:**

- **One stack per Docker daemon.** The worker, the callback ingress and
  Traefik have fixed container names — the agent finds them by those
  names (`GF_AGENT_PEER_*`) — and so does the network the agent probes
  Traefik over (`gameframework-proxy-probe`, `GF_AGENT_PROXY_PROBE_NETWORK`),
  so a second stack on the same daemon collides with the first.
- **The control-plane subnet is fixed** at `10.213.0.0/24`, with the
  agent at `10.213.0.10`, in `compose.yaml`. If it overlaps a network the
  host already routes, change the subnet and the agent's address there,
  together.

### Host commands

The installation mints its own `admin` account at first start, with a
CSPRNG password written once to a `0600` file in the backend's data
volume. Read it with:

```sh
docker compose exec backend python -m gameframework.cli initial-admin-credentials
```

The file is removed the first time that account logs in. If an
installation locks itself out entirely — the admin password lost, or
every admin blocked by address — recover it with:

```sh
docker compose exec backend python -m gameframework.cli reset-admin <username>
```

This resets the named admin account to a fresh random password, rewrites
the credentials file, and clears all address blocks.

### Running tests

```sh
# backend (from backend/, requires uv: https://docs.astral.sh/uv/)
uv run pytest

# frontend: Node 26, which runs in the image frontend/Dockerfile pins and is never installed on
# the host; the commands are in frontend/README.md
```

## License and support

Gameframework is released under the [Apache License 2.0](LICENSE).

It is a community-maintained open-source project: support runs through
GitHub issues on a best-effort basis — no SLA, and no live operational
support during events; operators run and are responsible for their own
infrastructure. See the org-wide
[SUPPORT.md](https://github.com/grep-the-flag/.github/blob/main/SUPPORT.md).
Report security issues privately per
[SECURITY.md](https://github.com/grep-the-flag/.github/blob/main/SECURITY.md).
