# gameframework
Core of the Gameframework: API, frontend, and orchestration for story-driven CTF and learning events

## Development

**Prerequisites:** Docker with Compose v2 (`docker compose version`).

Copy the example environment file, then bring up the dev stack:

```sh
cp .env.example .env
docker compose up --build
```

Set the required values `.env.example` marks before the first start;
the stack refuses to start without them and names the one missing.

This starts the seven services of the component ledger (ADR-0021):

- `db` — Postgres 17, on `localhost:5432`
- `backend` — FastAPI, on `localhost:8000` (health check: `GET /api/v1/health`)
- `worker` — the job worker, from the backend image
- `agent` — the orchestrator agent, the only service with Docker access
- `frontend` — the built frontend served by nginx, on `localhost:5173`
- `traefik` — the edge proxy
- `callback-ingress` — the minigames' one egress destination

Stop everything with `docker compose down`.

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

# frontend (from frontend/, requires Node 22)
npm ci
npm run test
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
