**Last Updated:** 2026-12-20
**Source commit:** 60612bc (P11 ship prep in working tree)
**approx_tokens:** 650

# Codebase summary

## Current state

P0 through P10 are complete and green in CI; P11 ship prep (README, demo GIF, harness docs, prebuilt GHCR workflow, fork-safe CI, cold-start gate) is ready for owner review before merging to `main` and publishing.

- `backend/`: FastAPI async API, single-worker LangGraph executor with `AsyncPostgresSaver`, local `fastembed` (`BAAI/bge-small-en-v1.5`, 384 dim, offline), pgvector + FTS hybrid retrieval, deterministic mock composer, Anthropic and OpenAI live adapters (`offline-only`), opt-in metadata-only LangSmith tracing, Alembic migrations (`0001` to `0003_trace_url`), and HTTP eval runner.
- `mock-integrations/`: FastAPI Jira-like REST and CRM webhook mock backed by the isolated `mock` schema (`mock_svc` role) with Bearer auth and transactional idempotency keys.
- `frontend/`: React + TypeScript reviewer UI (Vite) with OpenAPI-generated types, fetch-based SSE reader, Vitest unit tests, and Playwright E2E/reconnect tests.
- `eval/`: 10 frozen synthetic clean briefs, 4 mock-only fault cases, manifest, thresholds, anti-tautology failing fixture, and committed mock report (`eval/reports/20261220T121231Z-mock.{json,md}`).
- `scripts/` and `.claude/`: style/secret/denylist hooks, compose smoke/offline/upgrade checks, and `add-gate` project skill.
- `docs/`: `decisions.md` (ADR-001 to ADR-005, CrewAI deferred post-ship), `architecture.md`, `harness.md`, `phase-handoff.md`, and `images/` (demo GIF + screenshots).

## Tech stack

- Backend: Python 3.13, uv, FastAPI async, SQLAlchemy 2 async + psycopg 3, Alembic.
- Orchestration: LangGraph with `interrupt()` and Postgres checkpointer (`durability="sync"`); CrewAI drafter deferred post-ship.
- Data and retrieval: PostgreSQL 17 with `pgvector` and full-text search; local `fastembed` (`BAAI/bge-small-en-v1.5`) baked into the `api` image (ADR-003).
- LLM: deterministic mock composer (default, keyless); Anthropic (`claude-sonnet-5-5`) and OpenAI (`gpt-6-luna`) adapters (`offline-only`, ADR-005).
- Tracing: local `llm_calls` ledger table; opt-in LangSmith export with metadata allowlist (ADR-002).
- Frontend: React + TypeScript (Vite), nginx reverse proxy (`127.0.0.1:8080`), Vitest, Playwright.
- Ops: docker compose (pinned GHCR release images with `build:` fallback), GitHub Actions (`ci`, `e2e`, `hardening`, `eval`, `release`, `pull-acceptance`), gitleaks pre-commit.

## Module map

| Path | Role |
|---|---|
| `backend/proposal_agent/domain/` | schemas, DTO, totals, hour ranges, quality gates, intake rules, catalog baseline |
| `backend/proposal_agent/llm/` | provider protocol, Anthropic, OpenAI, mock composer/provider, ledger, prices, prompt escaping |
| `backend/proposal_agent/embeddings/`, `retrieval/` | local `fastembed` embedder, `PooledChunkStore`, hybrid vector + FTS retrieval |
| `backend/proposal_agent/graph/` | LangGraph state, nodes, checkpointer, test barrier, native drafter seam |
| `backend/proposal_agent/runs/` | transitions (single writer), driver, executor service, reconciler, review service, SSE events |
| `backend/proposal_agent/integrations/`, `obs/` | Jira/CRM clients, retrying HTTP helper, opt-in LangSmith tracer |
| `backend/proposal_agent/api/`, `cli/` | FastAPI app/routes/guards/lifespan, seed, library generator, OpenAPI exporter, eval runner |
| `mock-integrations/` | Jira-like REST and CRM webhook mock |
| `frontend/` | reviewer UI, typed API client, SSE reader, Vitest and Playwright suites |
| `data/`, `eval/` | synthetic library (25 proposals), sample/probe briefs, eval manifest, thresholds and reports |
| `spikes/` | P0 spike tests kept as regression guards |

## Data flow

Brief -> `intake` -> `retrieve` (`vector`, `lexical_fallback` or `catalog_baseline`) -> `draft` -> `validate` (up to 3 attempts) -> `gates` -> `review` (`interrupt()`) -> `apply_edits` -> `gates` -> `create_tasks` (mock Jira + CRM, idempotent).
Contracts CC1-CC7 define run lifecycle, review claims, quote invariants, delivery idempotency, security boundary, untrusted text, and retrieval.

## sensitive_sources_excluded

- `.env*`, `.denylist`, `*.key`, `*.pem`, `*secret*`, `*token*`: not read.
