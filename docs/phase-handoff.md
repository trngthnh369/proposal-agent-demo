# Phase handoff notes

Append-only running log of what each phase left in place, decisions taken and anything the
next phase has to watch out for. One section per phase; latest first.

## P4 - Graph on mock (2026-12-16)

What landed

- **Dependencies**: `langgraph` 1.3.3 and `langgraph-checkpoint-postgres` 3.3.0 (newer than the
  P0 record in decisions.md; the spike pins are lower bounds).
- **Provider protocol** (`llm/provider.py`): `generate_structured(schema, messages, max_tokens,
  ctx)` and `generate_text(messages, stop, max_tokens, ctx)`; results carry the raw text, the
  stop reason, `Usage` (input, output, cache read and write tokens, response model) and the
  ledger row id. `CallContext` holds the ledger identity (run, node), the validate attempt and
  the fault; `draft_inputs` is the structured prompt the mock reads (live adapters ignore it).
- **Ledger** (`llm/ledger.py`, `llm/prices.py`): `LedgeredProvider` wraps any provider. One
  `llm_calls` row per invocation, inserted and committed as `interrupted` before the call, then
  updated to `ok`, `error`, `timeout` or `cancelled` (the cancelled write is shielded). The
  ledger attempt is the next number per (run, node), independent of the validate attempt.
  `mark_unapplied(conn, run_id, node, applied_ids)` reclassifies `ok` rows of that node the
  checkpoint never applied; the checkpoint lists the draft node's applied row ids in
  `applied_llm_calls`. The `ok` update is shielded like the `cancelled` one. Cost is priced on the
  response model; an unknown model stores NULL; `mock-composer` is a known zero.
- **Mock provider** (`llm/mock_provider.py`): faults `invalid_json_first`,
  `invalid_json_always`, `hours_out_of_range` (the composer's `ValueError` without bands
  surfaces and fails the run), `empty_draft`. `Fault` now has these four values.
- **Prompt assembly** (`llm/prompts.py`, CC6): untrusted values are JSON in tagged blocks with
  `<`, `>` and `&` escaped, so a brief cannot close its block; validation errors are fed back
  bounded (20 errors, 300 characters each, no model input echoed).
- **Transitions** (`runs/transitions.py`): the only writer of `runs.status`, `run_events` and
  the `proposals` / `gate_results` projections. `create_run`, `mark_running`, `append_event`
  (progress events only), `publish_draft`, `claim_for_resume` (CC2 conditional update, works
  inside the caller's transaction), `begin_delivery` (idempotent, payload hash checked),
  `finish` (completed with `tasks_created`, rejected, failed, delivery_failed),
  `status_for_outcome`. Event `seq` is allocated under the run row lock.
- **Driver** (`runs/driver.py`): runs one segment (`start` or `resume` with a decision id) with
  `durability="sync"`, then projects the outcome from the durable checkpoint (`project`, for
  P6 recovery too); `continue_from_checkpoint` re-runs from the latest checkpoint with no new
  input; `start` refuses a thread that already has a checkpoint. Errors once `delivering` map
  to `delivery_failed`, `CandidateMismatch` to
  `failed` (`candidate_mismatch`), other errors to `failed` with the exception class name only.
- **Graph** (`graph/build.py`, `graph/state.py`): JSON-only state; nodes as planned. `validate`
  allows 3 attempts, records each attempt's validity in `attempt_results` (P9 source) and ends
  in a terminal checkpoint with `outcome = failed`. `gates` is reused after an edit with
  `is_draft = False`; there a blocking failure, or an advisory flag without the stored override,
  fails the run (P5 must have caught it before claiming); an approve without edits is checked
  against the draft's stored gate results the same way. `review` holds only `interrupt()`;
  the resume value is `{"decision_id": ...}` and `apply_edits` loads the stored decision row.
- **CC3 gate rule**: `has_scope_items` blocks a draft listing scope items when intake found no
  offered service (drafts only).
- **Catalog baseline** (`domain/catalog.py`): `CatalogBaselineEstimates` implements the P3
  `CatalogBaseline` seam with labelled catalog lines.
- **Delivery seam** (`integrations/delivery.py`): `DeliveryClient.create(DeliveryCall)` per
  record (epic, one issue per scope item, deal), key `proposal_id:version:target:item_id`.
- **Barrier** (`graph/barrier.py`): `Settings.graph_barrier_node` (needs `TESTING_ENABLED=1`),
  `NodeBarrier.reached` / `release()`; `build_graph` refuses a barrier outside test config.
- **Startup**: the checkpointer `setup()` runs between `alembic upgrade` and the seed, on its
  own pool (dict rows, autocommit, no prepared statements); `app.state.checkpointer` and
  `app.state.db_pool` (tuple rows) are ready for P6.
- **Tests**: `tests/integration/test_graph_runs.py` (21 cases on a scratch database with the
  stub embedder: happy path, retry, failed, out-of-scope with the mock and with a scripted
  provider that invents scope, edited totals, hash mismatch, reject, delivery failure, composer
  error, barrier, unapplied rows, refused transition, blocked approve and blocked edit, refusal
  as an invalid attempt, `empty_draft`, delivery retry with the same keys, `begin_delivery`
  conflict, ledger attempt after a lost call); unit tests for ledger, prices, prompts,
  candidate, mock provider, graph guards.

Obligations P4 leaves for later phases

- **P5**: insert the decision row and call `claim_for_resume` in one transaction, binding
  `candidate_version = current_version + 1` and `candidate_payload_hash` from
  `domain/candidate.py`; then resume through `RunDriver.resume`. Real Jira/CRM clients implement
  `DeliveryClient` and raise `DeliveryError` after their retries. Issue and deal payloads are
  minimal (title, description, hours, totals); P5 maps them onto its endpoints.
- **P6**: no transition for `running -> queued` (re-enqueue) or `delivery_failed -> delivering`
  (retry-delivery, with `delivery_attempt`) exists yet; add them in `transitions.py`. Call
  `mark_unapplied` during recovery with the checkpoint's `applied_llm_calls`. Progress events
  can repeat when a node re-runs after a crash. Deadlines, cancellation and the active-time
  clock are not wired; a cancelled segment leaves the status untouched. A call cancelled by a
  deadline is recorded `cancelled`; classify deadline overruns as `timeout` there if the
  ledger should show them so. `project` on a thread with no checkpoint fails the run; the CC1
  table wants a re-enqueue there, so check `has_checkpoint` first.
- **P9**: per-attempt validity (`attempt_results`) lives in the checkpoint state only; read it
  with `aget_state` (only failed attempts emit an event).
- **P9**: `runs.retrieval_mode` is written by `publish_draft` only, so a run that fails before
  review (for example `invalid_json_always`) keeps NULL there; the mode is in the checkpoint
  state (`retrieval_mode`) for those cases.
- **P2 obligation, decided**: `validate` does not retry a `line_items_mapped` failure; such a
  draft reaches review with that blocking gate failed.
- **P8/P10 (CC5)**: langgraph (and the langsmith client it pulls in) is now installed. Confirm
  that mock mode never exports traces even when `LANGSMITH_TRACING=true` and a key are in the
  process environment (the SDK reads those variables itself [speculation:prior]); gate tracing
  on `APP_MODE=live` explicitly and cover it with the offline outbound-request test.
- **P6/P9**: `runs.failure_reason` holds short codes (`validation_failed: ...`,
  `candidate_mismatch`, `delivery_error`, `internal_error (<Type>)`); details are only logged.
- **P10**: `intake` uses the keyword rules in live mode too; LLM extraction replaces it there.
  Live adapters must fill `StructuredResult.raw_text` and map refusals and max-tokens stops to
  `StopReason` (both count as invalid attempts). Map usage so `input_tokens` excludes cached
  tokens (OpenAI's `prompt_tokens` includes them), or `cost_usd` double counts. Record applied
  ledger ids for any new LLM node (for example live intake) before using `mark_unapplied` on it.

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
