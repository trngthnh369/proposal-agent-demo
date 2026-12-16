# Phase handoff notes

Append-only running log of what each phase left in place, decisions taken and anything the
next phase has to watch out for. One section per phase; latest first.

## P3 - Data and retrieval (2026-12-16)

What landed

- **Alembic migrations (append-only from here)** under `backend/alembic/` with `0001_initial`:
  `library_proposals`, `library_chunks` (`vector(dim)` sized from the loaded model, generated
  `tsvector`, exact ranking), `library_line_items` (with the capability of each line, P2
  obligation), `hours_ranges`, `runs`, `proposals`, `review_decisions`, `gate_results`,
  `llm_calls`, `run_events`, and the `mock` schema + `mock_svc` role per CC4 (idempotent; the
  password travels as a bound value). Inputs come from Alembic attributes set by the api
  startup, or from `Settings` (DB parts), `EMBEDDING_DIMENSION` and `MOCK_DB_PASSWORD` for a manual
  `alembic upgrade head`; there are no silent defaults. The driver is pinned to psycopg 3.
- **CC4 scram-sha-256** with demo-only passwords kept in ONE tracked file, `demo-credentials.conf` (owner
  decision 2026-12-15): compose loads it via `env_file`, tests (`tests/conftest.py`) and CI
  load it into the environment, and `Settings` builds the connection URL from `DB_HOST`,
  `DB_PORT`, `DB_NAME`, `DB_USER` and `POSTGRES_PASSWORD` (required, no default). **A pre-P3 volume must
  be recreated once**: `docker compose down -v`. The owner's dev volume holds only synthetic
  data and is reseeded on the next `docker compose up`. CI runs the same auth mode.
- **Frozen library prose**: `data/library/prose/L001.md` to `L025.md`; `gen_library` merges
  them into `data/library/L###.json` with `prose_status = "frozen"`; a missing prose file fails
  generation loudly.
- **Local embedder** (`backend/proposal_agent/embeddings/`): `Embedder` protocol,
  `LocalEmbedder` (fastembed, `BAAI/bge-small-en-v1.5`, 384 dimensions) and `StubEmbedder`.
  The identity is model id + Hugging Face snapshot revision; `LocalEmbedder` refuses any
  revision other than the pin in `Settings` (mirrored by `backend/Dockerfile` ENV, guarded by
  a unit test), and the image build fails on drift. Values in ADR-003.
- **Retrieval** (`backend/proposal_agent/retrieval/`): acceptance before reciprocal rank
  fusion; measured `retrieval_min_cosine = 0.66`; long briefs split on paragraphs, then into
  windows; lexical search is an OR over the brief's words (operator characters stripped,
  bound parameter). Mode rule: healthy embedder -> `vector` when a vector candidate clears the
  threshold, else `catalog_baseline`; embedder failure -> `lexical_fallback` when a lexeme
  matches, else `catalog_baseline`.
- **Seed** (`cli/seed.py` + `cli/pg_seed_backend.py`): upsert by stable id and content hash,
  vectors recomputed only for changed text or a changed model identity, managed rows no longer
  in the source removed, `compute_hours_ranges` written to `hours_ranges`. The startup runs it
  in one transaction.
- **Startup** (`api/lifespan.py`): advisory lock for the process lifetime (second instance
  fails fast), load and verify the embedder, `alembic upgrade head` in a thread, seed, ready.
  Compose restarts `api` on failure, at most 5 times.
- **Tests**: `tests/integration/` runs against a real pgvector (one scratch database per test)
  and the real model (`-m model`); CI sets `REQUIRE_INTEGRATION=1` and `REQUIRE_MODEL=1` so a
  missing database or model fails instead of skipping. `scripts/compose-offline-check.sh` runs
  the built image on an internal-only compose network.
- **Probe briefs** `data/briefs/probes/probe-01..08.json` (07: recipe, 08: relevant paraphrase
  sharing no lexeme with the library); eval briefs stay held out for P9.

Running the integration tests locally

```bash
docker run -d --name pa-it -p 127.0.0.1:25432:5432 --env-file demo-credentials.conf \
  -e POSTGRES_HOST_AUTH_METHOD=scram-sha-256 \
  -e POSTGRES_INITDB_ARGS="--auth=scram-sha-256 --auth-host=scram-sha-256" \
  pgvector/pgvector:pg17
cd backend
INTEGRATION_DB_HOST=127.0.0.1 INTEGRATION_DB_PORT=25432 \
MODEL_CACHE_DIR=/path/to/fastembed-cache uv run pytest -q tests/integration
```

Obligations P3 leaves for later phases

- **P4**: add the LangGraph checkpointer `setup()` to the startup, between `alembic upgrade`
  and the seed (P3 has no langgraph dependency yet); store `retrieval_mode` on the run when
  the graph creates runs; build the `CatalogBaseline` used for `catalog_baseline` drafts.
- **P8/P11**: CI has no image build job, so "CI caches the weights layer" applies once images
  are built in CI; until then the backend job fetches the pinned model for the `model` tests.
- A brief whose last requirement is not separated by a blank line is chunked by windows only;
  P9 eval briefs should include such a case if it matters.
- `mock_svc` gets its password from revision 0001, which runs once per database: changing
  `MOCK_DB_PASSWORD` in `demo-credentials.conf` later on a persistent volume needs `docker compose down -v` (like
  `POSTGRES_PASSWORD`) or a startup step that re-applies it; P5 decides when the mock service
  starts using the database; it then gets `DB_*` parts and `MOCK_DB_PASSWORD` (compose no
  longer passes it a connection string). Note that `env_file: demo-credentials.conf` would also hand it
  the superuser password, so P5 should pass only `MOCK_DB_PASSWORD`.
- The startup lock and the seed share one connection that stays open; if it drops, the lock
  is gone while `/api/healthz` (separate ping) still reports the db as ok. P6 owns liveness.
- Security review notes for later phases: `RetrievalResult.reason` carries raw driver and
  embedder error text, so P4/P6 must not show it in the UI or API; the api runs as the
  `postgres` superuser and the demo superuser password is public, so `mock_svc` limits hold
  only against an honest mock service (P8 may split a runtime role); `/opt/models` is owned
  by the runtime user; `scripts/compose-offline-check.sh` is not in CI yet (P8).
- Startup refuses a cluster whose pg_hba still trusts TCP connections (`InsecureDatabaseAuth`),
  so a forgotten pre-P3 volume fails loudly instead of silently voiding CC4. Loopback `trust`
  rules (the image default without initdb args) are exempt: only the db container reaches them.
- `python -m proposal_agent.cli.seed` supports `--dry-run` only; the real seed runs inside the
  api startup so the lock, migration and seed share one connection.

## Earlier phases

(Create and backfill as past phases are reviewed.)
