# Design decisions

Architecture decision records for the proposal agent demo.
Evidence comes from the P0 spikes under `spikes/` (run `cd spikes && uv run pytest -v -rs`).
Status values: Accepted (evidence in hand), Accepted (offline) - provisional (decided on offline evidence, one live check still pending), Proposed (waiting for a live check).

## Recorded versions (P0, 2026-11-18)

| Package | Version | Note |
|---|---|---|
| Python | 3.13 | crewai requires `<3.14` |
| langgraph | 1.2.22 | |
| langgraph-checkpoint-postgres | 3.2.1 | |
| crewai | 1.15.41 | requires `openai>=2.30,<3` |
| anthropic | 2.10.0 | |
| openai | 2.54.0 | held below 3.x by crewai (3.54.0 is current) |
| psycopg | 3.3.9 | with `binary` and `pool` extras |
| fastapi | 0.163.2 | |

`spikes/test_spike1_dependencies.py` fails if an upgrade drops below these versions, or when crewai lifts its openai cap.

## ADR-001 LangGraph orchestrates; CrewAI alternative drafter (Deferred post-ship)

Status: Accepted for LangGraph. The CrewAI alternative drafter is **Deferred (post-ship)** by
owner decision 2026-12-15: the first public release ships the native drafter only. The
`Drafter` seam stays in the graph so a crew drafter can be added later without touching the
graph itself.

Context: the brief asks for LangGraph or CrewAI with a justification, a human approval step, and code quality gates around the model output.

Decision: LangGraph owns the run: intake, retrieval, drafting, validation with bounded retries, gates, the review interrupt, edits and delivery.
CrewAI was planned as a second implementation of the `draft` step, behind the same schema, gates and review (CrewAI parts of the plan are deferred: see above).

Why:
- The run needs explicit, testable control flow (retry limits, two gate tiers, a review loop); a state graph expresses that directly, while a crew's control flow lives inside the framework.
- Human review must survive a process restart.
  Spike 3 shows `interrupt()` plus `AsyncPostgresSaver` resumes a paused run through a new saver and a newly compiled graph.
- CrewAI's role-based agents are a fair alternative for the drafting step only, which is where the comparison is informative.

Consequences, from spike 3:
- On resume the interrupted node runs again from its top; nodes before it do not (`draft` 1 entry, `review` 2 entries).
  The `review` node must therefore contain nothing but `interrupt()`.
- The checkpoint exposes `next` (here `("review",)`), `interrupts` (value and id) and `tasks[].name` for a paused thread.
  An unknown thread id returns `next == ()` and empty values, so the reconciler selects candidate runs from the `runs` table and uses the checkpoint only to decide where each one resumes (CC1).

## ADR-002 Tracing is a local ledger, LangSmith is optional

Status: Accepted (decided in the brainstorm, D3).

Decision: every LLM and embedding call writes one row to a local `llm_calls` table (tokens, cost, latency, requested and response model).
When `APP_MODE=live`, `LANGSMITH_TRACING=true`, and `LANGSMITH_API_KEY` are all set, `obs/tracing.py` exports a sanitized trace summary to LangSmith (with `https://` `trace_url` stored in `runs.trace_url`, migration `0003_trace_url`).
By default (`LANGSMITH_CAPTURE_TEXT=false`), only allowlisted metadata is exported (run id, mode, provider, model, node names, timings, token counts, cost, status, error type); brief and proposal text are sent only when `LANGSMITH_CAPTURE_TEXT=true`.
Every graph segment runs inside `langsmith.tracing_context(enabled=False)` so LangGraph's bundled client never auto-exports outside this allowlist.
To turn tracing off, leave `LANGSMITH_TRACING` unset or set `LANGSMITH_TRACING=false`.

Why: the demo must start with one `docker compose up` and run free with no keys.
A self-hosted Langfuse v3 needs about six more services (web, worker, Postgres, Redis, ClickHouse, object storage).
The ledger is also the source of truth for the eval's cost and latency numbers, which must not depend on an external service.

## ADR-003 Embedding model and dimension

Status: Accepted (local embedder, measured 2026-12-16), superseding the OpenRouter decision
(owner 2026-12-15).

Decision: embeddings are produced by one pinned local model in the `api` process, both in
mock and live mode: `BAAI/bge-small-en-v1.5` via `fastembed` 0.10, whose weights are the ONNX
export `Qdrant/bge-small-en-v1.5-onnx-Q` on Hugging Face.

| Field | Value |
|---|---|
| Model id | `BAAI/bge-small-en-v1.5` |
| Revision (HF snapshot) | `aa8f8b060edb00e03bfdd08813a2949946c8ba55` |
| Dimension | 384 (read from the loaded model) |
| Weights on disk | 65 MB in `/opt/models` |
| Image size delta | about 240 MB of a 910 MB image: weights 65 MB, onnxruntime 78 MB, numpy 66 MB, tokenizers, huggingface_hub and Pillow 27 MB (measured inside the built image, not against a pre-P3 build) |
| Load time | 9.3 s cold (download included), 3.4 s warm from the cache (dev laptop) |
| `retrieval_min_cosine` | 0.66 |

Pin and identity: `Settings.library_embedding_model` and `library_embedding_revision` are the
pin; `backend/Dockerfile` ENV carries the same pair (a unit test keeps them equal). The build
fetches the weights into `/opt/models` and fails unless the snapshot is the pinned revision;
`LocalEmbedder` reads the revision from the cache (`refs/main`) and refuses any other value,
with no "unknown" fallback. The runtime sets `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`
and loads with `local_files_only=True`, so the running container needs no network (CC5,
checked by `scripts/compose-offline-check.sh` on an internal-only network). The migration sizes
`library_chunks.embedding vector(dim)` from the loaded model. Vector cache identity is
`sha256(model_id + '@' + revision + '\n' + canonical_text(text))`, stored per chunk as
content hash + model id + revision, so a model or revision change recomputes every vector.

Threshold measurement (best cosine per brief over all library chunks, query chunks via
`query_embed`):

| Brief | Best cosine |
|---|---|
| samples 01-05 | 0.736 to 0.768 |
| probes 01-05 (in domain) | 0.740 to 0.797 |
| probe-08 (relevant paraphrase, no shared lexeme) | 0.690 |
| probe-06 (food truck business plan, adjacent off-domain) | 0.633 |
| probe-07 (recipe) | 0.441 |
| weather forecast sentence | 0.440 |

0.66 sits midway between the paraphrase (0.69) and the closest off-domain brief (0.63). The
margin is about 0.03 on both sides: a model swap must re-run this measurement, and P9 eval
should include short keyword-only briefs, which may fall under the threshold.

Known limit of the pin: the build downloads the model repo's current snapshot and then
verifies it, so an upstream re-publish fails the image build and the CI model tests loudly
instead of reproducing the old weights. Moving to a revision-pinned download (and serving
the weights from our own artifact) is a P11 decision.

Why local: the demo must run free with no keys (`docker compose up`). OpenRouter needed a
key even in mock mode and a rate-limited external round trip for every embedding call. A
small local model solves both problems and makes the compose stack reproducible on an
internal-only network.

Fallback: if the chosen model proves too small for a case P10 finds, swap to
`BAAI/bge-base-en-v1.5` (pin, dimension and threshold change, so a new migration revision and
a fresh seed are required). An API embedder can be revived behind the same `Embedder`
protocol if a live path is reinstated.

## ADR-004 CrewAI runs in-process behind a thread bridge (Deferred post-ship)

Status: **Deferred (post-ship)** by owner decision 2026-12-15. The record below stays as
the design for the post-ship increment; the first public release does not install crewai,
so the `openai<3` pin and the thread-bridge implementation are not part of the shipped
backend. Reach for this section when the crew drafter is revived.

Decision: CrewAI runs inside the `api` process.
A crew runs in a worker thread (`asyncio.to_thread`).
Its LLM is a `BaseLLM` subclass whose synchronous `call()` submits the request to the async provider on the main event loop with `asyncio.run_coroutine_threadsafe`, and polls the result so it can react to a cancel flag or a per-call timeout (default 120 s, configurable).
Crew calls therefore use the same async provider protocol as the native drafter, and in the backend the same ledger wrapper (the spike uses a fake provider that writes the ledger rows itself).
Agents are built with `max_retry_limit=0`, because retries belong to the graph's `validate` step.

Evidence (spike 2, `spikes/test_spike2_crew_bridge.py`, real Postgres ledger):
- One ledger row per LLM call; a concurrent coroutine keeps ticking while the crew runs, so the loop is not blocked.
- A cancel flag set between calls raises `CrewCancelledError` at the next `call()`, and it propagates out of `kickoff()`.
- A cancel flag set during a call abandons it within the poll interval: the provider coroutine is cancelled and `call()` raises only after that coroutine has finished, so once `call()` raises nothing from that call is still running and no row can arrive later.
  In the test the cancel lands before the provider's insert, so no row was written at all.
  The same holds for a per-call timeout, which raises `TimeoutError` out of `kickoff()`.
  Consequence for the backend: the ledger wrapper must record a cancelled or timed-out call itself (for example a row with status `cancelled` written in a `finally` block), because the provider never returns.
- With CrewAI's default `max_retry_limit=2`, an agent re-runs the whole task after any exception (a provider error was called 3 times); with `max_retry_limit=0` it is called once and the error propagates.
  CrewAI's separate rate-limit wrapper around `call()` retries only throttling errors.
- `max_iter` bounds a crew that never produces a usable answer: between 3 and `2 * (max_iter + 1)` calls for 2 tasks were asserted (8 observed with `max_iter=3`).
- An empty reply raises `EmptyLLMResponseError`.
- Telemetry is off with `CREWAI_DISABLE_TELEMETRY=true`, `OTEL_SDK_DISABLED=true` and `CREWAI_TRACING_ENABLED=false`.
  A guard on `socket.connect` and `connect_ex` records any non-local connection and fails the test at teardown; none was recorded (it covers Python sockets, not libpq).

Text format the crew parser needs (agents without tools; asserted in `test_prompt_format_and_stop_sequence_sent_by_crewai`):
- CrewAI sends a system message starting "You are <role>." and a user message ending with "Provide your complete response:".
- A plain text reply is accepted as the final answer; the ReAct `Thought/Action/Final Answer` format is not required when the agent has no tools.
- The stop sequence passed to the LLM is `["\nObservation:"]`.
- The mock composer for the crew drafter (P7) therefore returns plain text; the final crew output is then parsed into the LLM-facing DTO (ADR-005) and goes through the same `validate` node.

Dependency constraint: crewai 1.15.41 requires `openai<3`, while openai 3.54.0 is the latest release (PyPI, 2026-11-18).
The backend pins `openai>=2.54,<3`.
openai 2.54 provides `chat.completions.parse` with JSON-schema structured output, which is all the OpenAI adapter needs.

Fallback: if a needed feature exists only in openai 3.x, move the crew drafter into a `crew-drafter` sidecar behind HTTP, so the `api` image can upgrade openai independently.

## ADR-005 The LLM-facing schema is a separate DTO

Status: Accepted (offline) - provisional, pending one live call per provider.

Decision (P2, 2026-11-18): the model fills `ProposalDto` in `backend/proposal_agent/domain/llm_dto.py`, a DTO with plain JSON types (money and hours as numbers, no bounds, patterns or defaults, every field required).
`to_proposal()` builds the domain `Proposal` from it: money and hours become `Decimal` rounded half-up to two places, then the domain validators enforce bounds, the ID charset and unique IDs (CC3).
Completeness across objects (at least one scope item and one line item, references that resolve) is checked by the blocking gates, not by the model, so an empty or out-of-scope-only draft reaches review with an explanation instead of failing validation.

Why offline evidence is enough to decide provisionally: the two facts below (a `Decimal` field becomes a number-or-string union; Anthropic demotes bounds to descriptions) come from the SDKs' own request building and do not depend on a server response.

Keeping the flip small:
- The DTO mirrors the domain field names and nesting one to one (`test_dto_field_names_mirror_the_domain`).
- Callers use only `LLM_PROPOSAL_SCHEMA`, `parse_llm_proposal` and `to_dto`; nothing else imports the DTO classes.
- `test_llm_schema_is_plain_every_field_required_and_closed` asserts the DTO schema has no constraint keywords, no unions, and every object closed with all properties required.
- If the live calls show the domain schema can be sent as is, point `LLM_PROPOSAL_SCHEMA` at `Proposal` and delete the DTO classes; if a provider rejects something in the DTO, the change stays inside `llm_dto.py`.

What the live call must confirm beyond the spike stub: the real DTO adds a `category` enum on line items, nested `stated_totals`, and `risks` / `exclusions` string lists; every object has `additionalProperties: false` (`extra="forbid"`).

Evidence (offline, `spikes/test_spike5_structured_output.py`; the request body each SDK puts on the wire is captured with a mock HTTP transport):
- A Pydantic `Decimal` field becomes `anyOf: [number, string with pattern]` in the schema both SDKs send, so the model may answer with either type.
- The Anthropic SDK (`messages.parse` with `output_format`, merged into `output_config.format`) moves `minimum`, `maximum`, `pattern` and `minItems` above 1 into the field description, so those constraints are hints, not guarantees.
- The OpenAI SDK's strict schema marks every property required, represents optional fields as `anyOf [type, null]`, and keeps bounds and patterns in the schema.
- With the DTO, both SDKs send single-typed numeric fields, and the domain validation rejects an out-of-range value (5,000 hours) that the Anthropic schema would not have enforced.

- anthropic 2.x sends requests through `httpx2`, not `httpx`: a custom `http_client` or a mock transport for the Anthropic SDK must be an `httpx2` object (relevant for contract fixtures and LangSmith client wrapping in P8).

OpenAI model choice (owner rule: the cheapest small model that supports Structured Outputs): `gpt-6-luna`.
- Source: OpenAI's model and pricing pages, read on 2026-11-18 (https://developers.openai.com/api/docs/models/gpt-6-luna, https://developers.openai.com/api/docs/pricing, https://developers.openai.com/api/docs/deprecations; the platform.openai.com URLs redirect there).
- `gpt-6-luna` lists `structured_outputs` and `v1/chat/completions` as supported, at $0.10 input and $0.50 output per 1M tokens (Standard tier).
- `gpt-5-nano` is cheaper ($0.05 / $0.40) but deprecated, with shutdown on 2026-12-11 and `gpt-6-luna` named as its replacement; `gpt-5-mini` and `gpt-4.1-mini` are deprecated too.
- The model page says Chat Completions supports function calling with this model only when `reasoning_effort` is `none`; it does not say whether that applies to `response_format: json_schema`, so the live spike checks it.
- To re-check once a key exists: list `GET /v1/models` and confirm `gpt-6-luna` is present.

To close: the live-call confirmation moves to P10 (owner decision 2026-12-15, replacing the
P8 live step). Put `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` in `.env`, run
`uv run pytest -v -s -m live` in `spikes/`, and record here whether both providers accept
the DTO with `claude-sonnet-5-5` and `gpt-6-luna`, and whether OpenAI's server accepts the
domain schema's bounds. The spike sends the stub DTO; before closing, point the live tests
at `proposal_agent.domain.llm_dto.ProposalDto` (or copy its fields) so the confirmed schema
is the one the backend sends.

## P6 note: runtime decisions

- Admission: one semaphore (`RUN_CONCURRENCY`) shared by new, resumed, retried and recovered
  segments; the 429 bound (`RUN_QUEUE_MAX`) counts only new runs not yet past their first
  segment. Recovered work is handed to the executor before readiness, so it queues first.
- Budgets measure active time: the clock starts once a slot is held, continues from the
  persisted `active_elapsed_s`, is persisted every 5 s, and is reset by the claim statements
  themselves (`claim_for_resume`, `claim_retry_delivery`), so a crash right after a claim never
  inherits the previous segment's time. `segment_started_at` is not read.
- The deadline wraps `ainvoke` only; the projection is never cancelled half way.
- Errors outside the graph are settled checkpoint-first: the checkpoint is the truth (CC1), so
  a durable draft or terminal outcome is projected rather than overwritten with `failed`.
  Transient database errors are retried for as long as the process runs (owner decision
  2026-12-16): a status guessed during an outage is wrong, and a run left active after a retry
  window has no executor until a restart. Shutdown cancels the retry and writes nothing.
- The reconciler ends a run it cannot place (unknown cell, projection conflict) with reason
  `recovery_unknown`: `delivery_failed` when it was delivering (CC1, owner decision
  2026-12-16), `failed` otherwise. Other errors leave the row untouched: they say nothing about
  the run, and a terminal or schema-mismatched checkpoint must survive for a rollback.
- A database failure during retrieval (any `OperationalError`: no or a lost connection, a pool
  timeout, a statement timeout) fails the run (`ChunkStoreUnavailable`) instead of degrading to a lexical or catalog draft that would
  look like a real answer; the retriever falls back only on its two documented errors.
- A late error write is bound to the statuses its segment owned, the same rule as the clock
  writes, so a settle retry never ends a run another segment took over.
- Active-time writes are bound to their segment (status for drafting, delivery attempt after
  a claim), so the reset in a claim statement cannot be undone by a late tick.
- Pool sizing is a setting checked against concurrency; the retrieve node no longer holds a
  pooled connection while the embedding is ledgered (that nested two acquisitions per segment).
- Delivery attempts: outcomes that end a delivery are written only for the attempt they
  started at; a superseded one is dropped and logged, never turned into an error.
- SSE reads `run_events` by polling (no LISTEN/NOTIFY, no in-process bus): the table is the one
  source, so replay and live delivery cannot diverge. sse-starlette provides the response and
  pings.
- Same origin only: no CORS middleware, JSON content type required on every POST (a cross-site
  page cannot send a simple request), body cap on the bytes read, 422s without input echo.
- Live mode fails at startup (`LiveModeUnavailable`) until the P10 adapters exist, rather than
  silently running the mock composer under `APP_MODE=live`.

## P4 note: graph durability and write order

- Durability mode: every graph segment runs with `durability="sync"`; LangGraph persists each
  step's checkpoint before the next step starts, so the checkpoint is durable when `ainvoke`
  returns. The installed versions are `langgraph` 1.3.3 and `langgraph-checkpoint-postgres` 3.3.0.
- Write order (CC1): the driver writes `awaiting_review`, `completed`, `rejected`, `failed` and
  `delivery_failed` only after the segment returned. The one in-node transition is
  `begin_delivery` at the top of `create_tasks`: it persists the approved version and enters
  `delivering`, which reflects the durable checkpoint taken before that node, and is
  idempotent on re-run.
- The checkpointer uses its own connection pool (dict rows, autocommit, `prepare_threshold=0`);
  application code uses a tuple-row pool. Graph state is JSON-only so checkpoints never depend
  on the serializer's handling of Pydantic or Decimal values.
- The ledger attempt (`llm_calls.attempt`) is call identity allocated per (run, node); the
  validate attempt lives in graph state. Mock calls are priced at a known zero; an unknown
  response model stores a NULL cost.
- `has_scope_items` gained the CC3 draft-only rule; P2's library consistency test now passes
  each entry's own capabilities as its intake.

## P3 note: data and retrieval decisions

- Postgres auth is `scram-sha-256` from P3 (CC4). A pre-P3 volume needs `docker compose down -v` once.
- Alembic migrations are append-only from P3 (plan rule).
- The frozen library prose lives under `data/library/prose/L###.md` and is required input to `gen_library`; a missing prose file fails generation loudly.
- Retrieval modes (CC7): `vector`, `lexical_fallback`, `catalog_baseline`. Candidate acceptance (min cosine for vectors, at least one matching lexeme for FTS) happens before reciprocal rank fusion. Long briefs are chunked within the model's token limit (`QUERY_CHUNK_CHAR_LIMIT`); the test-only `RETRIEVAL_FORCE_MODE` setting requires `TESTING_ENABLED=1`.
- The api startup sequence: advisory lock on a long-lived connection, `alembic upgrade head`, embedder load, seed, then readiness. The LangGraph checkpointer `setup()` runs between the migration and the seed since P4.

## P2 note: hour bands and the library

- The p10-p90 band per category is defined once, in `backend/proposal_agent/domain/ranges.py` (linear interpolation, the `percentile_cont` method, rounded to 2 places).
  The P3 seed must call `compute_hours_ranges` rather than re-derive the band in SQL, so the composer clamp and the advisory gate cannot disagree at the edges.
- The library is generated by `python -m proposal_agent.cli.gen_library` (seed 20261117, 25 proposals); `--check` exits 1 when `data/library/` is stale, and a unit test runs the same comparison.
- Intake rules are English-only by design; the Spanish eval brief still yields its platforms and the ERP integration.
- Intake rules are heuristics with known limits pinned in `backend/tests/unit/test_intake_robustness.py`: "phase 2 400 SKUs" reads as 2,400 (same shape as "3 000 SKUs"), and "we want a store on X" reads X as the current platform.
- Obligations this phase leaves for later phases:
  - P3: `library_line_items` must keep the capability of each line (from `capability_by_scope_item`); `RetrievedLineItem.capability` is required and the composer groups by it.
  - P4: `validate` may treat a `line_items_mapped` failure on a draft as retryable; the mock provider must surface the composer's `ValueError` when `hours_out_of_range` meets lines with no hour band.
  - P5: the 20-character brief minimum (CC5) is enforced by the API from settings; the domain `Brief` only rejects blank text.

## P11 note: prebuilt images, fork-safe CI, and cold-start budget

- `docker-compose.yml` pins `ghcr.io/trngthnh369/proposal-agent-demo-<service>:${IMAGE_TAG:-v0.1.0}`
  (never `latest`) and retains `build:` as the source-build fallback.
- `.github/workflows/release.yml` builds multi-arch (`linux/amd64,linux/arm64`) images on `v*` tag
  pushes and optional manual dispatch; `.github/workflows/pull-acceptance.yml` tests anonymous
  `docker compose pull --policy always` and the quick-start flow on both architectures.
- `api.healthcheck.start_period` is set to `45s`, and the `compose` job in `.github/workflows/ci.yml`
  discovers built image names from `docker compose config --format json` and gates fresh-volume
  cold start under `90 s`.
- The secret-backed `denylist` check runs in its own CI job gated to trusted refs so fork pull
  requests run every keyless job and report `denylist` as skipped rather than failed (CC5).

## Windows host note

On Windows the default asyncio loop is the `ProactorEventLoop`, which psycopg's async mode rejects (`spikes/test_windows_loop.py`).
Running the backend directly on a Windows host needs a `SelectorEventLoop` (for example `asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)` or the matching uvicorn loop setting).
Inside Docker (Linux) this does not apply.
The spikes select the loop through the `pytest_asyncio_loop_factories` hook in `spikes/conftest.py`.
