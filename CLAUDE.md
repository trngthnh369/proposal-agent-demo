# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Spec: `BRIEF.md`. Plan: `plans/261117-k7q2-proposal-agent-demo/plan.md` (phases P0-P11, contracts CC1-CC7). Decisions: `docs/decisions.md`.
Work goes phase by phase; the owner reviews each phase before the next starts.

Phase list (as of P11): P0 harness, P1 CI + private remote, P2 domain core, P3 data + retrieval, P4 graph, P5 review + delivery, P6 API runtime, P7 frontend, P8 hardening, P9 eval (crew drafter deferred post-ship), P10 live-mode adapters (offline-only), P11 ship prep.

<!-- docs-layer begin (managed by /docs-init - edit outside markers only) -->
## Docs (cohesion layer)
Before a multi-file task: Read docs/codebase-summary.md.
Docs stale relative to code: say so clearly, suggest /docs-update.
<!-- docs-layer end -->

## Rules for shipped files

- 100% synthetic data: no real company, client or person names, no employer code or data.
- Keys only in the gitignored `.env`; commit `.env.example` only.
- Demo-only database passwords live in the tracked `demo-credentials.conf` and nowhere else: compose reads it via `env_file`, tests and CI load it into the environment, code builds connection URLs from parts. Docs show `<password>` placeholders, never a value.
- English only. Plain hyphen, never an em dash. No emoji. No hype words (list in `.claude/hooks/style-scan.cjs`).
- A backslash-u escape typed into a tool parameter is decoded into the literal character; when source must mention an em dash or emoji, build it at runtime (`chr(0x2014)`) or fix the file afterwards.
- Mock mode stays free and keyless: `docker compose up` plus one click must work on a clean clone with no `.env`.

## Commands

```bash
sh scripts/setup-hooks.sh                 # once per clone: gitleaks pre-commit shim in .git/hooks
docker compose up --wait                  # full stack, mock mode, http://127.0.0.1:8080
sh scripts/compose-smoke.sh --down        # stack + health + proxy allow/deny checks (~3 min cold)
cd backend && uv run pytest -q tests/unit/test_config.py   # one file; also ruff check, ruff format --check, mypy
cd backend && INTEGRATION_DB_HOST=127.0.0.1 INTEGRATION_DB_PORT=<port> MODEL_CACHE_DIR=<fastembed cache> uv run pytest -q tests/integration   # pgvector started with --env-file demo-credentials.conf + real model (docs/phase-handoff.md P3)
sh scripts/compose-offline-check.sh       # built api image on an internal-only network: seeds, serves vector retrieval
cd frontend && npm run lint && npm run typecheck && npm test
cd frontend && npm run gen:api            # regenerate src/api/generated from openapi.json (CI: gen:api:check)
cd frontend && npm run e2e                # Playwright against a running stack (E2E_BASE_URL, default http://127.0.0.1:8080)
cd backend && set -a && . ../demo-credentials.conf && set +a && uv run python -m proposal_agent.cli.export_openapi   # regenerate frontend/openapi.json (`--check` to verify; a unit test fails when stale)
cd mock-integrations && uv run pytest -q    # mock service unit tests (no database); its Postgres store is tested in backend tests/integration
node --test scripts/tests/checks.test.cjs # style and denylist checks on seeded input
node scripts/style-check.cjs && node scripts/denylist-check.cjs   # what CI runs over tracked files
cd spikes && uv run pytest -v -rs         # P0 spikes (Docker); -m live needs keys in ../.env
```
The style and denylist checks read `git ls-files`, so stage new files before running them.

## Architecture

Compose services: `db` (pgvector Postgres), `api` (FastAPI, the only process that executes graph runs), `web` (nginx + React UI), `mock-integrations` (Jira-like REST + CRM webhook).
Graph: `intake -> retrieve -> draft -> validate (max 3) -> gates -> review (interrupt) -> apply_edits -> gates -> create_tasks`.

Easy to break:
- Gates have two tiers: blocking must be fixed by the reviewer; advisory can be approved over only with `advisory_override`.
- Totals are recomputed server-side in `Decimal`, half-up to 2 places; the reviewer edit model has no totals (CC3).
- The `review` node holds only `interrupt()`: LangGraph re-runs the interrupted node from its top on resume (ADR-001).
- `runs/transitions.py` is the only writer of `runs.status`, run events and the proposal/gate projections; the driver writes a status only after a `durability="sync"` segment returned (CC1, decisions.md P4 note).
- Runtime (P6): `runs/service.py` runs every segment under one semaphore with an active-time budget around `ainvoke` only; claims reset `active_elapsed_s` in their own statement; `runs/reconciler.py` classifies every nonterminal run before readiness, recovered segments run after it. Shutdown writes no status. A crash outside the graph is settled checkpoint-first (`RunDriver.settle`), retrying transient DB errors for the process lifetime; late writes are bound to the crashed segment's statuses.
- Frontend (P7): run view is the source of truth, refetched on every SSE event; the SSE reader is fetch-based (Last-Event-ID on reconnect, closes on terminal events); review edits are built field by field and never carry totals; one `submission_id` per click.
- Every `POST /api/*` needs `Content-Type: application/json` (415 otherwise, also `retry-delivery`); there is no CORS middleware on purpose.
- Review submissions (CC2, `runs/review.py`): replay first, decision table on the checkpoint state, then ONE transaction that inserts the decision row BEFORE `claim_for_resume`; resume only after commit, never on a replay.
- Delivery (CC4): one idempotency key per external call; the mock stores record and key in one transaction in the `mock` schema as `mock_svc`; client retries cover only 5xx and transport errors. The mock service never gets the superuser password (blanked in compose).
- The model fills a plain-typed DTO; the domain model converts and validates it (ADR-005).
- Embeddings are produced by a local fastembed model baked into the api image at build time; runtime is offline (CC5, ADR-003). Vector cache key is `sha256(model_id@revision\ncanonical_text)`.
- Retrieval modes (CC7): `vector`, `lexical_fallback`, `catalog_baseline`. Candidate acceptance happens BEFORE reciprocal rank fusion (min cosine 0.66, measured in ADR-003). FTS decides the mode only when the embedder failed; with a healthy embedder no vector candidate means `catalog_baseline`.
- The embedding model is pinned by id + Hugging Face snapshot revision in `Settings` and `backend/Dockerfile` ENV (kept equal by a unit test); changing it means re-measuring the threshold and a new migration revision.
- The Anthropic SDK uses `httpx2`, not `httpx`, for custom clients and mock transports.
- Async psycopg needs a `SelectorEventLoop` on a Windows host (decisions.md, Windows note).
- CC4 Postgres auth: `scram-sha-256` since P3; a pre-P3 volume needs `docker compose down -v` once (owner volume holds only synthetic data).
- CrewAI drafter is deferred to a post-ship increment (owner decision 2026-12-15, replacing D1/D2 for the first public release). The `Drafter` seam stays so it can be added later; the `openai<3` pin and ADR-004 CrewAI parts are marked Deferred.

## Harness

- `.claude/hooks/style-scan.cjs` (PostToolUse on Write/Edit) flags secrets, em dashes, emoji and hype words; the git pre-commit hook (`scripts/hooks/pre-commit`, gitleaks with `.gitleaks.toml`) is the real secret gate.
- `setup-hooks.sh` never changes `core.hooksPath`; a machine-wide hooks dir must delegate to `.git/hooks/pre-commit`.
- The employer and real-name denylist is a gitignored `.denylist` locally and the `DENYLIST` Actions secret in CI.
