# Proposal Agent Demo

Turn a raw e-commerce client brief into a schema-validated proposal and quote grounded in similar past deals, check the math and scope with code quality gates, pause for human review, and create mocked Jira and CRM records idempotently. All data is synthetic.

![Golden path demo](docs/images/demo.gif)

![Completed run: timeline, retrieval and status](docs/images/golden-path.png)

## Quick start (one command, mock mode, no keys)

```sh
docker compose up --wait
```

Open `http://127.0.0.1:8080`, select a sample brief, click **Draft proposal**, edit a line item hour value inside its band, click **Approve with edits**, and follow the link to the filtered mock Jira and CRM payloads at `/mock/?run_id=<id>`.

No `.env` file and no API keys are required. Mock mode runs a deterministic composer and local embeddings at `$0.00` cost.

### What happens on first start

1. Compose pulls the pinned `v0.1.0` images from GHCR (`api`, `mock-integrations`, `web`) plus `pgvector/pgvector:pg17`.
2. `db` initializes PostgreSQL 17 with `scram-sha-256` authentication using the demo-only values in tracked `demo-credentials.conf`.
3. `api` acquires a lifetime advisory lock, runs append-only Alembic migrations (`0001` through `0003_trace_url`), sets up the LangGraph Postgres checkpointer, loads the baked-in local embedding model (`BAAI/bge-small-en-v1.5`, 384 dimensions, offline), seeds 25 synthetic past proposals, and reconciles any nonterminal runs before marking `/api/healthz` ready.
4. `mock-integrations` connects as the restricted `mock_svc` role to the `mock` schema, and `web` starts nginx on `127.0.0.1:8080`.

On `ubuntu-latest` CI, a fresh-volume cold start with prebuilt images is gated under `90 s` (`api` healthcheck `start_period: 45s`). In CI run `50623241983`, `compose-smoke.sh` (startup on cached layers plus full end-to-end smoke checks) finished in `57 s`.

### Source-build fallback (no GHCR pull)

To build all three application images locally from source without pulling from GHCR:

```sh
docker compose up --build --wait
```

### Screenshots

| Review (desktop, 1280 px) | Completed run (desktop, 1280 px) | Review (mobile, 390 px) |
|---|---|---|
| ![Review panel at 1280px](docs/images/review-1280.png) | ![Completed run at 1280px](docs/images/completed-1280.png) | ![Review panel at 390px](docs/images/review-390.png) |

## Architecture

See [docs/architecture.md](docs/architecture.md) for durability contracts, recovery rules, backup/restore commands, and upgrade procedures.

```mermaid
flowchart LR
  Browser["Browser (127.0.0.1:8080)"] --> Web["web (nginx + React/TS)"]
  Web -->|"/api/* (SSE buffering off)"| API["api (FastAPI + LangGraph)"]
  Web -->|"GET /mock/* (read-only)"| Mock["mock-integrations (FastAPI)"]
  API -->|"Bearer + Idempotency-Key"| Mock
  API --> DB["db (PostgreSQL 17 + pgvector)"]
  Mock -->|"mock_svc role (mock schema only)"| DB
```

```mermaid
flowchart LR
  Intake["intake"] --> Retrieve["retrieve (pgvector + FTS)"]
  Retrieve --> Draft["draft"]
  Draft --> Validate["validate (max 3 attempts)"]
  Validate -->|"retry on schema error"| Draft
  Validate -->|"valid"| Gates["gates (blocking + advisory)"]
  Gates --> Review["review (LangGraph interrupt)"]
  Review -->|"approve / edit"| ApplyEdits["apply_edits"]
  ApplyEdits --> PostGates["gates"]
  PostGates --> CreateTasks["create_tasks (Jira + CRM)"]
```

- `runs/transitions.py` is the single writer of `runs.status`, lifecycle events, and projections.
- Every graph segment executes with `durability="sync"` so checkpoints are durable before status projection.
- `review` contains only `interrupt()` so process-restart resumes have no side effects ([ADR-001](docs/decisions.md)).

## What this demonstrates

Mapping from the role requirements in [BRIEF.md](BRIEF.md) to concrete files and tests:

| Requirement | Implementation | Verification |
|---|---|---|
| Python async with FastAPI | [app.py](backend/proposal_agent/api/app.py), [routes.py](backend/proposal_agent/api/routes.py), [guards.py](backend/proposal_agent/api/guards.py), [lifespan.py](backend/proposal_agent/api/lifespan.py) | [test_guards_and_openapi.py](backend/tests/api/test_guards_and_openapi.py), [test_api_runs.py](backend/tests/integration/test_api_runs.py) |
| LLM APIs (Anthropic, OpenAI, keyless mock) | [provider.py](backend/proposal_agent/llm/provider.py), [anthropic_provider.py](backend/proposal_agent/llm/anthropic_provider.py), [openai_provider.py](backend/proposal_agent/llm/openai_provider.py), [mock_provider.py](backend/proposal_agent/llm/mock_provider.py) | [test_live_providers_and_tracing.py](backend/tests/unit/test_live_providers_and_tracing.py), [test_mock_provider.py](backend/tests/unit/test_mock_provider.py) |
| Agent framework (LangGraph, CrewAI justified) | [build.py](backend/proposal_agent/graph/build.py), [state.py](backend/proposal_agent/graph/state.py), [native.py](backend/proposal_agent/graph/drafters/native.py), [ADR-001](docs/decisions.md) | [test_graph_build.py](backend/tests/unit/test_graph_build.py), [test_graph_runs.py](backend/tests/integration/test_graph_runs.py) |
| Structured outputs and schema validation | [schemas.py](backend/proposal_agent/domain/schemas.py), [llm_dto.py](backend/proposal_agent/domain/llm_dto.py), [totals.py](backend/proposal_agent/domain/totals.py), [ADR-005](docs/decisions.md) | [test_schemas.py](backend/tests/unit/test_schemas.py), [test_llm_dto.py](backend/tests/unit/test_llm_dto.py), [test_totals_and_ranges.py](backend/tests/unit/test_totals_and_ranges.py) |
| RAG with PostgreSQL + pgvector | [retrieval/__init__.py](backend/proposal_agent/retrieval/__init__.py), [pg_store.py](backend/proposal_agent/retrieval/pg_store.py), [embeddings/__init__.py](backend/proposal_agent/embeddings/__init__.py), [seed.py](backend/proposal_agent/cli/seed.py) | [test_retrieval.py](backend/tests/unit/test_retrieval.py), [test_model_retrieval.py](backend/tests/integration/test_model_retrieval.py), [test_seed_and_store_pg.py](backend/tests/integration/test_seed_and_store_pg.py) |
| Code quality gates (blocking and advisory) | [gates.py](backend/proposal_agent/domain/gates.py), [ranges.py](backend/proposal_agent/domain/ranges.py), [intake_rules.py](backend/proposal_agent/domain/intake_rules.py) | [test_gates.py](backend/tests/unit/test_gates.py), [test_intake_robustness.py](backend/tests/unit/test_intake_robustness.py) |
| Human-in-the-loop review and crash recovery | [review.py](backend/proposal_agent/runs/review.py), [reconciler.py](backend/proposal_agent/runs/reconciler.py), [service.py](backend/proposal_agent/runs/service.py), [driver.py](backend/proposal_agent/runs/driver.py), [transitions.py](backend/proposal_agent/runs/transitions.py) | [test_recovery.py](backend/tests/integration/test_recovery.py), [test_runtime.py](backend/tests/integration/test_runtime.py), [test_compose_hardening.py](backend/tests/hardening/test_compose_hardening.py) |
| Tracing, cost ledger and opt-in LangSmith | [ledger.py](backend/proposal_agent/llm/ledger.py), [prices.py](backend/proposal_agent/llm/prices.py), [tracing.py](backend/proposal_agent/obs/tracing.py), [ADR-002](docs/decisions.md) | [test_ledger.py](backend/tests/unit/test_ledger.py), [test_live_providers_and_tracing.py](backend/tests/unit/test_live_providers_and_tracing.py) |
| Jira and CRM integration (mocked, idempotent) | [jira.py](backend/proposal_agent/integrations/jira.py), [crm.py](backend/proposal_agent/integrations/crm.py), [http.py](backend/proposal_agent/integrations/http.py), [mock-integrations/app.py](mock-integrations/app.py) | [test_integrations.py](backend/tests/unit/test_integrations.py), [test_review_delivery.py](backend/tests/integration/test_review_delivery.py), [test_app.py](mock-integrations/test_app.py) |
| Frontend (React + TypeScript + OpenAPI types) | [ReviewPanel.tsx](frontend/src/components/ReviewPanel.tsx), [RunPage.tsx](frontend/src/components/RunPage.tsx), [sse.ts](frontend/src/api/sse.ts), [review.ts](frontend/src/api/review.ts), [money.ts](frontend/src/lib/money.ts) | [ReviewPanel.test.tsx](frontend/src/components/ReviewPanel.test.tsx), [sse.test.ts](frontend/src/api/sse.test.ts), [golden-path.spec.ts](frontend/e2e/golden-path.spec.ts), [reconnect.spec.ts](frontend/e2e/reconnect.spec.ts) |
| Docker and docker compose | [docker-compose.yml](docker-compose.yml), [backend/Dockerfile](backend/Dockerfile), [frontend/Dockerfile](frontend/Dockerfile), [mock-integrations/Dockerfile](mock-integrations/Dockerfile) | [compose-smoke.sh](scripts/compose-smoke.sh), [compose-offline-check.sh](scripts/compose-offline-check.sh), [verify-volume-upgrade.py](scripts/verify-volume-upgrade.py) |
| Automated tests and eval suite | [eval.py](backend/proposal_agent/cli/eval.py), [manifest.toml](eval/manifest.toml), [thresholds.toml](eval/thresholds.toml), [eval/README.md](eval/README.md) | [test_eval_metrics.py](backend/tests/unit/test_eval_metrics.py), [eval.yml](.github/workflows/eval.yml) |
| GitHub Actions CI and release automation | [ci.yml](.github/workflows/ci.yml), [e2e.yml](.github/workflows/e2e.yml), [hardening.yml](.github/workflows/hardening.yml), [eval.yml](.github/workflows/eval.yml), [release.yml](.github/workflows/release.yml) | [checks.test.cjs](scripts/tests/checks.test.cjs), [pull-acceptance.yml](.github/workflows/pull-acceptance.yml) |
| AI coding harness | [CLAUDE.md](CLAUDE.md), [docs/harness.md](docs/harness.md), [style-scan.cjs](.claude/hooks/style-scan.cjs), [add-gate/SKILL.md](.claude/skills/add-gate/SKILL.md), [pre-commit](scripts/hooks/pre-commit) | [style-check.cjs](scripts/style-check.cjs), [denylist-check.cjs](scripts/denylist-check.cjs) |

## Evaluation results

Measured in CI (run `50623242019`, app commit `60612bc`, corpus version `9b07fe46a069a25c`, embedding model `BAAI/bge-small-en-v1.5@aa8f8b060edb00e03bfdd08813a2949946c8ba55`). Full report: [eval/reports/20261220T121231Z-mock.md](eval/reports/20261220T121231Z-mock.md) ([JSON](eval/reports/20261220T121231Z-mock.json)).

### Mock mode (10 frozen clean briefs + 4 fault cases)

| Metric | Clean cases (10 planned, 10 completed, 0 timeouts) | Fault cases (4 planned, 4 completed, 0 timeouts) |
|---|---|---|
| `outcome_match` | 1.000 (10/10, planned 10) | 1.000 (4/4, planned 4) |
| `schema_valid_first_attempt` | 1.000 (10/10, planned 10) | 0.500 (2/4, planned 4) |
| `schema_valid_after_retries` | 1.000 (10/10, planned 10) | 0.750 (3/4, planned 4) |
| `blocking_gate_pass` | 1.000 (9/9, planned 10) | 1.000 (2/2, planned 4) |
| `advisory_flag_rate` | 0.300 (3/10, planned 10) | 0.333 (1/3, planned 4) |
| `retrieval_hit_rate` | 1.000 (9/9, planned 10) | 1.000 (4/4, planned 4) |
| `capability_coverage` | 1.000 (9/9, planned 10) | 1.000 (2/2, planned 4) |
| `retrieval_mode_match` | 1.000 (10/10, planned 10) | 1.000 (4/4, planned 4) |
| `mean_latency_ms` | 513.8 ms (over 10 completed) | 512.5 ms (over 4 completed) |
| `p95_latency_ms` | 517.0 ms (over 10 completed) | 514.0 ms (over 4 completed) |
| `mean_llm_cost_usd` | `$0.000000` | `$0.000000` |

CI also enforces two negative gates in [eval.yml](.github/workflows/eval.yml): `eval/thresholds.failing.toml` must exit non-zero, and forcing `RETRIEVAL_FORCE_MODE=catalog_baseline` must fail retrieval expectations.

### Live mode eval

| Provider | Verification state | Live eval report |
|---|---|---|
| `anthropic` (`claude-sonnet-5-5`) | `offline-only` | Live results pending owner API key run |
| `openai` (`gpt-6-luna`) | `offline-only` | Live results pending owner API key run |

## Live-mode setup

Both live adapters (`anthropic` and `openai`) are currently recorded as `offline-only` in [docs/phase-handoff.md](docs/phase-handoff.md): their wire contracts, schema transforms, error mapping, token accounting, and tracing redaction are covered by offline transport tests, while live API smoke tests and live eval reports wait on explicit API spend.

To run live mode locally:

1. Copy `.env.example` to `.env` (gitignored, loaded by `api` only).
2. Set `APP_MODE=live`, choose `LLM_PROVIDER=anthropic` or `LLM_PROVIDER=openai`, and set the matching key (`ANTHROPIC_API_KEY` or `OPENAI_API_KEY`). Optionally override `LLM_MODEL`, `ANTHROPIC_MODEL`, `ANTHROPIC_EFFORT`, or `OPENAI_MODEL`.
3. Recreate `api`: `docker compose up --wait api`.
4. To promote a provider to `live-verified`, run `RUN_LIVE_TESTS=1 uv run pytest -m live tests/unit/test_live_providers_and_tracing.py` in `backend/` and run `uv run --project backend python -m proposal_agent.cli.eval`.

**What text leaves your machine:**
- **Embeddings:** never leave the container. `BAAI/bge-small-en-v1.5` runs locally with `HF_HUB_OFFLINE=1`.
- **LLM provider (live mode only):** receives the pasted client brief, retrieved synthetic library snippets, the system prompt, and the JSON schema DTO.
- **LangSmith (optional, live mode only):** disabled unless `APP_MODE=live`, `LANGSMITH_TRACING=true`, and `LANGSMITH_API_KEY` are all set. By default (`LANGSMITH_CAPTURE_TEXT=false`), only allowlisted metadata is sent (run id, mode, provider, model, node names, timings, token counts, cost, status, error type). Brief and proposal text are exported only when `LANGSMITH_CAPTURE_TEXT=true`. Leave `LANGSMITH_TRACING` unset or set it to `false` to disable tracing completely. Every graph segment runs inside `langsmith.tracing_context(enabled=False)` so LangGraph never auto-exports outside this allowlist.

## What is simulated

- **Library and briefs:** all 25 past proposals (`data/library/`), sample briefs, probe briefs, and 10 eval briefs (`eval/briefs/`) are 100% synthetic.
- **Mock LLM composer:** in default `mock` mode, `llm/mock_composer.py` deterministically builds proposals from retrieved lines and records `$0.0000` simulated cost in `llm_calls`.
- **Jira and CRM endpoints:** `mock-integrations` implements Jira-like `POST /rest/api/3/issue` and CRM `POST /webhooks/deal` backed by the `mock` schema in Postgres with Bearer auth and transactional idempotency keys.

## Design decisions and trade-offs

- **Architecture Decision Records:** [docs/decisions.md](docs/decisions.md) covers LangGraph vs CrewAI (`ADR-001`), local ledger vs self-hosted Langfuse (`ADR-002`), local embeddings pinned by Hugging Face snapshot revision (`ADR-003`), deferred CrewAI thread bridge (`ADR-004`), and separate plain-typed LLM DTO (`ADR-005`).
- **System architecture and ops:** [docs/architecture.md](docs/architecture.md).
- **AI coding harness:** [docs/harness.md](docs/harness.md).
- **Post-ship backlog:** adding a CrewAI-based alternative drafter behind the existing `Drafter` seam (keeping the same schema, gates, review interrupt, and ledger) is intentionally deferred to a post-ship increment so the first release stays free of the `openai<3` dependency cap.

## Security notes

- **Loopback-only exposure:** `docker-compose.yml` publishes `web` on `127.0.0.1:8080` only. `db`, `api`, and `mock-integrations` publish no host ports.
- **No user authentication by design:** this is a single-reviewer local demo. Do not bind port 8080 to a LAN or public interface without placing authentication and TLS in front of it.
- **Internal boundaries:** nginx exposes read-only `GET /mock/` and denies writes and `/mock/_fail_next` with `403`, enforces DNS rebinding host checks (`421` for unknown `Host` headers), and `api` rejects non-JSON POSTs (`415`) with no CORS middleware.
- **Credentials separation:** `demo-credentials.conf` holds demo-only database passwords for the unpublished `db` container (`scram-sha-256`). `mock-integrations` blanks `POSTGRES_PASSWORD` and connects as `mock_svc` to the `mock` schema only. Optional live API keys in `.env` are mounted into `api` only.

## Development

- Backend checks: `cd backend && uv sync && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q tests/unit tests/api`
- Mock service tests: `cd mock-integrations && uv sync && uv run pytest -q`
- Frontend checks: `cd frontend && npm ci && npm run gen:api:check && npm run lint && npm run typecheck && npm test`
- End-to-end (with stack running): `cd frontend && npx playwright install chromium && npm run e2e`
- Pre-commit secret gate: `sh scripts/setup-hooks.sh`
- Style and denylist gates: `node --test scripts/tests/checks.test.cjs && node scripts/style-check.cjs && node scripts/denylist-check.cjs`
