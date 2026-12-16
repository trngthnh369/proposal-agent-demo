# Proposal agent demo

A salesperson pastes a client brief; the system drafts a structured proposal and quote, checks it with code gates, waits for human approval, then creates mocked Jira and CRM records.
All data is synthetic.

Status: early skeleton (four services and CI).
The full README with the demo GIF, architecture diagram and requirement mapping comes at the end of the build.

## Run it

```bash
docker compose up --build --wait
```

Then open http://127.0.0.1:8080.
No keys are needed: mock mode is the default and costs nothing.
For live mode, copy `.env.example` to `.env` and fill in the keys it lists.
The demo-only database passwords are in the tracked `demo-credentials.conf` (not secrets: the database
never publishes a port); there is nothing to configure for them.

### Upgrading from a pre-P3 clone

P3 (2026-12-15) flipped Postgres from `trust` to `scram-sha-256` auth (CC4).
`POSTGRES_HOST_AUTH_METHOD` is read by the postgres image only when a volume is first
initialised, so an old volume keeps the old auth.
Recreate the volume once: `docker compose down -v && docker compose up --build --wait`.
The data in the volume is synthetic and is reseeded automatically on the next startup.

## Development

- Backend: `cd backend && uv sync && uv run pytest`
- Frontend: `cd frontend && npm ci && npm test`
- Secret gate for commits: `sh scripts/setup-hooks.sh`
- Design decisions: [docs/decisions.md](docs/decisions.md)
