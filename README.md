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

## Development

- Backend: `cd backend && uv sync && uv run pytest`
- Frontend: `cd frontend && npm ci && npm test`
- Secret gate for commits: `sh scripts/setup-hooks.sh`
- Design decisions: [docs/decisions.md](docs/decisions.md)
