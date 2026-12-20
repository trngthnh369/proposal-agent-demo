# Architecture

Proposal agent demo turns a pasted client brief into a validated proposal and quote, pauses for
human review, and creates mocked Jira and CRM records idempotently. All data is synthetic.

## Services

```mermaid
flowchart LR
  Browser["Browser (127.0.0.1:8080)"] --> Web["web (nginx + React/TS)"]
  Web -->|"/api/* (SSE buffering off)"| API["api (FastAPI + LangGraph)"]
  Web -->|"GET /mock/* (read-only)"| Mock["mock-integrations (FastAPI)"]
  API -->|"Bearer + Idempotency-Key"| Mock
  API --> DB["db (PostgreSQL 17 + pgvector)"]
  Mock -->|"mock_svc role (mock schema only)"| DB
```

| Service | Role | Network boundary |
|---|---|---|
| `db` | PostgreSQL 17 with `pgvector` and full-text search. Stores library vectors, runs, proposals, review decisions, ledger rows, run events, LangGraph checkpoints, and the isolated `mock` schema (`mock_svc` role). | Internal only (no published port). `scram-sha-256` TCP auth (CC4). |
| `api` | FastAPI + single-worker LangGraph executor. Holds a lifetime Postgres advisory lock, loads the pinned local embedding model (`BAAI/bge-small-en-v1.5`), runs Alembic migrations, seeds the library, reconciles nonterminal runs before readiness, and exposes `/api/*`. | Internal only (no published port). Only service receiving optional provider keys (CC5). |
| `mock-integrations` | FastAPI Jira-like REST and CRM webhook mock backed by the `mock` schema (`mock_svc` role). Enforces Bearer service token and `Idempotency-Key` with request fingerprints. | Internal only (no published port). Superuser password blanked in compose. |
| `web` | nginx serving the built React/TypeScript reviewer UI, proxying `/api/` (SSE buffering off) and read-only `GET /mock/` (fault switch denied with 403). | Published on `127.0.0.1:8080` only. |

## Graph flow

```mermaid
flowchart LR
  Intake["intake"] --> Retrieve["retrieve (pgvector + FTS)"]
  Retrieve --> Draft["draft"]
  Draft --> Validate["validate (max 3 attempts)"]
  Validate -->|"retry on schema error"| Draft
  Validate -->|"valid"| Gates["gates (blocking + advisory)"]
  Gates --> Review["review (interrupt)"]
  Review -->|"approve / edit"| ApplyEdits["apply_edits"]
  ApplyEdits --> PostGates["gates"]
  PostGates --> CreateTasks["create_tasks (Jira + CRM)"]
```

- `review` holds only `interrupt()` so a resume re-run has no side effects (ADR-001).
- Gates split into blocking (`totals_consistent`, `line_items_mapped`, `has_scope_items`, schema)
  and advisory (`hours_out_of_range`, `out_of_scope`). Reviewers fix blocking failures or override
  advisory flags explicitly.
- `runs/transitions.py` is the single writer of `runs.status`, lifecycle events, and projections.
- Every segment runs with `durability="sync"` so checkpoints are durable before status projection.

## Durability and recovery (CC1, CC2, CC4)

- Single executor with a lifetime advisory lock means startup proves any prior executor is gone.
- On startup, `Reconciler` inspects every nonterminal run against its LangGraph checkpoint:
  `queued`/`running` without checkpoint re-enqueues; mid-graph continues; pending review interrupt
  publishes `awaiting_review` without re-drafting; `resuming` resumes the stored decision;
  `delivering` waits for `mock-integrations` readiness and continues with the same idempotency keys;
  terminal checkpoints copy their outcome and repair missing terminal events.
- Active-time budgets persist every 5 s (`ACTIVE_TIME_PERSIST_S`), so downtime does not consume
  budget and hard kills stay bounded by the 5 s accrual tolerance.
- Review submission records the decision row and claims `resuming` in one transaction; replays of
  `(run_id, submission_id)` return the stored response even after a lost HTTP response.
- External writes use `proposal_id:version:target:item_id` idempotency keys and request
  fingerprints inside a single Postgres transaction in `mock.records` and `mock.idempotency_keys`.

## Upgrade, backup, and reset procedures (P8)

### Upgrading a populated volume

1. Stop the running stack while keeping the named Postgres volume:
   ```sh
   docker compose down
   ```
2. Start the new version so `api` acquires the advisory lock, runs append-only Alembic migrations,
   reconciles any nonterminal runs, and seeds changed library items (add `--build` when running from source):
   ```sh
   docker compose up --wait
   ```
3. Smoke-check `GET /api/healthz`, inspect pre-existing runs, and approve any pending review.

The automated P7-baseline upgrade check lives in `scripts/verify-volume-upgrade.py`.

### Backup and restore (rollback path)

Take a logical backup before upgrading (`scram-sha-256` requires `PGPASSWORD`):

```sh
docker compose exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump -U postgres -d proposal_agent --clean --if-exists' > backup.sql
```

Restore into a clean database container (ensure the cluster-level `mock_svc` role exists first
because `pg_dump` does not include cluster roles and the restored `alembic_version` is already
at head):

```sh
docker compose up -d --wait db
docker compose exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -U postgres -d proposal_agent -v ON_ERROR_STOP=1 -v mock_pw="$MOCK_DB_PASSWORD"' <<'SQL'
DO $r$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mock_svc') THEN
    CREATE ROLE mock_svc LOGIN;
  END IF;
END $r$;
ALTER ROLE mock_svc WITH PASSWORD :'mock_pw';
SQL
docker compose exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -U postgres -d proposal_agent -v ON_ERROR_STOP=1' < backup.sql
docker compose up -d --no-build --wait
```

### Clean reset (synthetic demo data)

Because all library data and sample briefs are synthetic and reseeded on startup, reset the local
volume at any time with:

```sh
docker compose down -v && docker compose up --build --wait
```
