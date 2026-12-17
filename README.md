# Proposal agent demo

Writing a proposal and quote for an e-commerce project means rereading similar past deals, estimating hours line by line, and checking that the numbers add up before anyone sees them.
This demo drafts that first version from a pasted client brief: a LangGraph agent retrieves similar synthetic past proposals with local embeddings, drafts a structured proposal and quote, checks it with code gates (totals, scope mapping, library hour ranges, out-of-scope requests), and pauses for a human reviewer, who edits the numbers and approves or rejects.
On approval it creates mocked Jira and CRM records, idempotently; every model call is recorded with tokens, cost and latency.
All data is synthetic.

Status: in progress.
The reviewer UI and the end-to-end tests work; hardening, evaluation and live-model mode are still being built.
The final README with the demo GIF, architecture diagram and requirement mapping comes at the end of the build.

![Completed run: timeline, retrieval, created records and costs](docs/images/golden-path.png)

## Run it

```bash
docker compose up --build --wait
```

Then open http://127.0.0.1:8080, pick a sample brief, click "Draft proposal", review the draft and approve.
The approved run links to the mock Jira and CRM payloads it created.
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
- Frontend: `cd frontend && npm ci && npm test` (API types: `npm run gen:api` after the backend exports `openapi.json`)
- End-to-end: with the stack up, `cd frontend && npx playwright install chromium && npm run e2e`
- Secret gate for commits: `sh scripts/setup-hooks.sh`
- Design decisions: [docs/decisions.md](docs/decisions.md)
