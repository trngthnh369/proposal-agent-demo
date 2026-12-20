# Phase handoff notes

Append-only running log of what each phase left in place, decisions taken and anything the
next phase has to watch out for. One section per phase; latest first.

## P11 - README, harness docs, prebuilt images, ship prep (2026-12-20, awaiting owner flip gate)

What landed

- **Visuals and eval evidence** (`docs/images/`, `eval/reports/`): generated `docs/images/demo.gif`
  (4.2 s, 3.86 MB, two-pass palette) from Playwright golden-path video artifact (run `50623241986`),
  copied `golden-path.png`, `review-1280.png`, `review-390.png`, and `completed-1280.png`, and
  committed the verified mock eval report (`20261220T121231Z-mock.{json,md}` from run `50623242019`).
- **Final README and docs** (`README.md`, `docs/harness.md`, `docs/architecture.md`,
  `docs/decisions.md`, `docs/codebase-summary.md`, `CLAUDE.md`): GIF first, one-command quick start
  plus source-build fallback, GitHub Mermaid diagrams, JD-to-file/test mapping covering every item in
  `BRIEF.md`, real mock eval tables, live-mode setup strictly reflecting P10 `offline-only` provider
  states with data-egress notes, simulated items list, CrewAI post-ship backlog note, security notes,
  and AI coding harness guide.
- **Prebuilt GHCR images and cold-start gate** (`docker-compose.yml`, `.github/workflows/ci.yml`,
  `.github/workflows/release.yml`, `.github/workflows/pull-acceptance.yml`): compose pins
  `ghcr.io/trngthnh369/proposal-agent-demo-<service>:${IMAGE_TAG:-v0.1.0}` with `build:` fallback
  and `api.healthcheck.start_period: 45s`; CI canary image scan discovers image names from
  `docker compose config --format json`; CI gates fresh-volume cold start under `90 s` (measured
  `42 s` in CI run `50634058388`); `release.yml`
  publishes multi-arch `linux/amd64,linux/arm64` images on `v*` tags (never `latest`);
  `pull-acceptance.yml` tests anonymous pulls on both architectures post-flip.
- **Fork-safe CI** (`.github/workflows/ci.yml`, CC5): split the secret-backed `denylist` check into
  its own job gated to trusted refs so fork PRs run every keyless job and report `denylist` skipped.

Pending owner gate (repo remains private)

- Confirm `plans/` stays untracked.
- Approve merge `herd/plan-plan-20261215T155842Z-4f8c9f` -> `main` and tag `v0.1.0` (triggers
  `release.yml` GHCR publish).
- Approve flipping `trngthnh369/proposal-agent-demo` and its three GHCR packages from `private` to
  `public`, then dispatch `pull-acceptance.yml` on `v0.1.0`.

## P10 - Live mode and LangSmith (2026-12-20, offline parts complete)

Provider states

| Provider | State | Default model | How to promote to `live-verified` |
|---|---|---|---|
| `anthropic` | `offline-only` | `claude-sonnet-5-5` | Set `ANTHROPIC_API_KEY` in `.env`, run `RUN_LIVE_TESTS=1 uv run pytest -m live tests/unit/test_live_providers_and_tracing.py`, close ADR-005 in `spikes/`, run `APP_MODE=live LLM_PROVIDER=anthropic` and `python -m proposal_agent.cli.eval` |
| `openai` | `offline-only` | `gpt-6-luna` | Set `OPENAI_API_KEY` in `.env`, run `RUN_LIVE_TESTS=1 uv run pytest -m live tests/unit/test_live_providers_and_tracing.py`, close ADR-005 in `spikes/`, run `APP_MODE=live LLM_PROVIDER=openai` and `python -m proposal_agent.cli.eval` |

What landed

- **Dependencies** (`backend/pyproject.toml`, `backend/uv.lock`): added `anthropic>=2.10.0` (installed
  `2.23.0`), `openai>=2.54.0` (installed `3.74.1`), and `httpx2>=2.16`. Both SDKs use
  `httpx2.AsyncClient` for custom HTTP clients and mock transports.
- **Live adapters** (`llm/anthropic_provider.py`, `llm/openai_provider.py`, `llm/provider.py`):
  Anthropic uses `messages.create()` with `output_config.format` (via
  `anthropic.transform_schema()`, avoiding SDK post-parser crashes on `refusal` / `max_tokens`),
  `output_config.effort`, `extra_body.fallbacks="default"`, ephemeral prompt caching on the stable
  system + catalog prefix, and cache token mapping. OpenAI uses `chat.completions.parse()` with strict JSON schema and
  subtracts `prompt_tokens_details.cached_tokens` from `prompt_tokens` so cost is never
  double-counted. Both translate SDK errors into typed `ProviderError` subclasses without leaking
  keys or headers.
- **Live intake** (`domain/llm_dto.py`, `llm/prompts.py`, `graph/build.py`): structured `IntakeDto`
  extraction in live mode with automatic fallback to `extract_intake` rules on provider error,
  validation error, or non-`end_turn` stop reason.
- **Opt-in LangSmith tracing** (`obs/tracing.py`, `alembic/versions/0003_trace_url.py`,
  `runs/driver.py`, `runs/transitions.py`, `api/routes.py`): active only when `APP_MODE=live`,
  `LANGSMITH_TRACING=true`, and `LANGSMITH_API_KEY` is non-empty. Enforces a strict metadata
  allowlist unless `LANGSMITH_CAPTURE_TEXT=true`, stores validated `https://` `trace_url` on `runs`,
  and wraps every graph segment in `langsmith.tracing_context(enabled=False)` to block implicit
  auto-instrumentation.
- **Config and docs** (`config.py`, `.env.example`, `docs/decisions.md`): added `LLM_MODEL`,
  `ANTHROPIC_EFFORT`, `LANGSMITH_CAPTURE_TEXT`, `LANGSMITH_PROJECT`, `LANGSMITH_ENDPOINT`.
- **Tests** (`backend/tests/unit/test_live_providers_and_tracing.py`): offline wire-contract tests
  for both SDKs, live intake fallback tests, LangSmith outbound-capture canary tests (success and
  error paths), mock-mode no-egress test, and live-marked smoke tests skipped in CI.

Note on live spend: zero live API calls were executed in this phase. ADR-005 live calls and live
eval reports stay pending until the owner explicitly approves API spend.

## P9 - Eval (2026-12-20)

What landed

- **Manifest and thresholds** (`eval/manifest.toml`, `eval/thresholds.toml`,
  `eval/thresholds.failing.toml`): 10 frozen `clean` cases (`eval-01`..`eval-10`) plus 4
  mock-only `fault` cases (`invalid_json_first`, `invalid_json_always`, `hours_out_of_range`,
  `empty_draft`) with independently authored expectations (outcome, retrieval mode, deadline,
  required capabilities, relevant library ids, expected blocking gates).
- **HTTP eval runner** (`backend/proposal_agent/cli/eval.py`): drives runs through the HTTP API
  only (CC1 single executor), separates clean and fault tables, prints `observed/eligible, planned`
  denominators for every metric, tracks timeouts separately from mean/p95 latency, reports unknown
  LLM costs as `unknown` (never `0`), marks fault cases `not_applicable` in live mode, records
  provider/model/embedding/corpus/app metadata, and writes `<timestamp>-<mode>.{json,md}`.
- **Anti-tautology override and CI** (`scripts/compose.eval-baseline.yml`,
  `.github/workflows/eval.yml`): runs the mock eval with `--build`, uploads `eval-report`, asserts
  `eval/thresholds.failing.toml` exits non-zero, and asserts `RETRIEVAL_FORCE_MODE=catalog_baseline`
  exits non-zero on retrieval expectations.
- **Docs and unit tests** (`eval/README.md`, `backend/tests/unit/test_eval_metrics.py`): documents
  usage, denominators, and report comparison; covers manifest validation, metric math, timeouts,
  unknown cost, live-mode fault handling, and threshold failure exit codes.

Obligations for later phases

- **P10**: run one live eval per live-verified provider and commit the scrubbed report in
  `eval/reports/`.
- **Owner session**: add `.claude/skills/run-eval` after P9 (workers do not own `.claude/`).

## P8 - Hardening (2026-12-20)

What landed

- **Test-only pause hooks** (`backend/proposal_agent/api/test_hooks.py`): mounted under
  `/_test/pause` ONLY when `TESTING_ENABLED=1` and excluded from OpenAPI. Supports
  `before_start_segment`, `before_project`, `after_review_claim`, `after_retry_delivery_claim`,
  `after_begin_delivery`, `after_epic_delivery`, and `before_node:<node>` for every barrier node.
  Wired into `api/app.py`, `api/lifespan.py`, `graph/build.py`, `runs/driver.py`, and
  `runs/service.py`. `build_graph` refuses a pause hook when `testing_enabled=False`.
- **Mock test extensions** (`mock-integrations/app.py`): `FaultSwitch.arm(..., count=1)` and
  `POST /_fail_next?count=<1..20>` for deterministic retry-exhaustion tests, plus
  `MOCK_STARTUP_DELAY_S` (honored only when `MOCK_FAULTS_ENABLED=true`) to hold `/healthz` at 503
  during delayed-mock cold restart recovery tests.
- **Compose hardening override** (`scripts/compose.hardening.yml`): enables test hooks and
  mock faults without exposing extra host ports.
- **Hardening suite** (`backend/tests/hardening/test_compose_hardening.py`, marker `hardening`,
  gated by `RUN_HARDENING=1`): proxy isolation checks, full kill matrix with immediate restarts
  (`queued`, `running`, `awaiting_review`, between checkpoint and projection for draft and
  terminal, after review claim + lost-response replay, `resuming`, `delivering` after begin and
  after epic, after `retry-delivery` claim), delivery faults (`after_commit` epic/issue, `before`
  deal, exhausted retries + `retry-delivery`, `mock-integrations` restart mid-delivery, concurrent
  identical writes), delayed-mock cold restart, and budget outage/repeated-kill bounds. Verifies
  unique delivery and zero orphan ledger rows on every kill case.
- **Browser reconnect test** (`frontend/e2e/reconnect.spec.ts`, gated by `E2E_HARDENING=1`): kills
  and restarts `api` mid-run while `/runs/<id>` stays open, verifies reconnect, review approval,
  and completion.
- **Volume upgrade and restore** (`scripts/verify-volume-upgrade.py`): boots the P7 baseline
  commit (`c81c8b3`) in a temporary worktree, populates runs in three states, takes a `pg_dump`,
  upgrades the populated volume to the current tree, and restores the dump into a fresh stack.
- **Docs and CI**: added `docs/architecture.md` (with upgrade, `pg_dump`/restore, and
  `docker compose down -v` reset paths) and `.github/workflows/hardening.yml` (offline check,
  hardening matrix + browser reconnect, volume upgrade).

Verification

- Local backend: `ruff check`, `ruff format --check`, `mypy` (58 source files),
  `pytest -q tests/unit tests/api` (315 passed, 0 warnings).
- Local mock-integrations: `ruff check`, `pytest -q` (18 passed).
- Local frontend: `npm run lint`, `npm run typecheck`, `npm test` (32 passed).
- Compose-level hardening (`tests/hardening/test_compose_hardening.py`), browser reconnect
  (`e2e/reconnect.spec.ts`), offline check (`scripts/compose-offline-check.sh`), and P7 volume
  upgrade/restore (`scripts/verify-volume-upgrade.py`) execute in
  `.github/workflows/hardening.yml`.

## P7 - Frontend, E2E, draft quick start (2026-12-17)

Upgrade baseline for P8: the P8 volume upgrade check starts from the commit that introduced this
section. A file cannot name the SHA of the commit that contains it, so find it with
`git log -S "## P7" -- docs/phase-handoff.md` (the oldest commit listed).

What landed

- **Typed API** (`frontend/src/api/`): `generated/schema.ts` from `frontend/openapi.json` via
  `openapi-typescript` (`npm run gen:api`; CI runs `npm run gen:api:check` and fails on drift;
  the file is LF by `.gitattributes`). `openapi-typescript` 7 declares a TypeScript 5 peer; an npm
  `overrides` entry points it at the repo's TypeScript 6, which it runs fine with. `client.ts`
  sends `Content-Type: application/json` on every POST (`retry-delivery` sends `{}`).
- **Meta**: `GET /api/meta` gained `brief_min_chars` and `brief_max_chars` (from `Settings`), so
  the brief page shows the limits the API enforces.
- **Event stream** (`api/sse.ts`): a fetch-based reader, not `EventSource`: a reconnect sends
  `Last-Event-ID` also after an HTTP error such as a 502 while the api restarts (EventSource gives
  up there, and a new one would replay from seq 0), events are de-duplicated by seq, the stream
  is closed after `completed`, `rejected` or `failed`, backoff is capped at 5 s. The run page
  treats `GET /api/runs/{id}` as the source of truth and refetches it (and the ledger, settled
  independently) on every event and after each reconnect; older answers are dropped, and a failed
  load retries every 3 s (no event may follow a terminal one).
- **Review** (`components/ReviewPanel.tsx`, `lib/edits.ts`, `api/review.ts`): editable scope items,
  line items (scope mapping, category, description, hours, rate), assumptions, risks and
  exclusions, with add and remove; the edit is built field by field (no `stated_totals`, no
  totals), hours and rates are sent as the typed strings; nothing changed -> an approve without
  `edits`. One `submission_id` (`crypto.randomUUID()`) per click, reused for network errors and
  502/503/504 retries. 409 handling: `blocking_gates_failed` / `advisory_override_required` show
  the returned results and keep the edits; a stale version reloads the run with a notice and
  drops the edits. A totals preview (`lib/money.ts`, BigInt hundredths, half-up per line like
  `domain/totals.py`) is labelled as a preview.
- **Other panels**: timeline from the event stream; retrieval mode badge and similar proposals;
  delivery state with "Retry delivery" in `delivery_failed`; task references and the link to
  `/mock/?run_id=<id>` once completed; cost panel per node (LLM rows "simulated" in mock, the
  embedding row "local, no cost"), LangSmith link only for an `https://` `trace_url` when enabled.
- **Routing**: History API with two routes (`/`, `/runs/<id>`); nginx already serves index.html.
- **Tests**: Vitest 32 cases (`src/**/*.test.ts(x)`): review table edit, add and remove, gate
  colours, override, the three 409 shapes, submission-id reuse and a new id per click, reject
  without edits, escaped hostile text, retry-delivery, SSE parser and reconnect after a dropped
  connection and after a 502, money rounding, run page dropping a late older answer and retrying
  a failed load after the terminal event. Playwright (`frontend/e2e/`, one worker): golden
  path (sample, `vector`, edit one hour value inside its library band, approve, exact task refs
  and per-target counts on the filtered `/mock/` page, terminal event in the timeline, no
  console errors, no horizontal overflow at 390 px), `empty_draft` repaired and approved, a
  blocked draft rejected. The in-band hour value comes from the API: a `hours_out_of_range`
  run's advisory detail names the band, then that run is rejected.
- **CI**: `.github/workflows/e2e.yml` (every push and pull request, like `ci.yml`, plus manual) builds the stack
  with `--build`, runs Playwright and uploads videos, screenshots and the report as the
  `playwright-results` artifact; the CI frontend job runs `npm run gen:api:check`.
- **Dependencies**: `npm audit fix` updated `cross-spawn` and `minimatch` (dev only, both flagged
  before P7); `npm audit` reports 0.

Obligations P7 leaves for later phases

- **P8**: the browser test that restarts the api mid-run (the reader already reconnects; Vitest
  covers it in isolation). The run page refetches the run on every event, a few dozen small
  requests per run; with a stream cap or LISTEN/NOTIFY in P8 this stays fine.
- **P8/P9**: the warm-run timing. On the development machine (Docker VM with 1.4 GiB RAM, shared
  with other stacks) a mock run took 9-16 s to `awaiting_review`, and under memory pressure even
  exceeded the 30 s mock budget, so the local E2E runs used a 120 s budget from a scratch compose
  override (`RUN_DEADLINE_MOCK_S`, not committed). CI runners have more memory; re-measure there.
- **P11**: the README screenshot `docs/images/golden-path.png` comes from the golden path
  (`E2E_SCREENSHOT_DIR`); the GIF is cut from the Playwright video artifact.
- The compose images have fixed names (`proposal-agent/*:local`), so building another compose
  project (`-p`) retags them; the volume and network stay per project.

## P6 - API runtime (2026-12-16)

What landed

- **Routes** (`api/routes.py`, models in `api/schemas.py`): `GET /api/samples`, `GET /api/meta`,
  `POST /api/runs` (202; 422 `brief_too_short` / `brief_too_long` on the canonical text, 422
  `fault_not_allowed_in_live_mode`, 429 `run_queue_full`), `GET /api/runs/{id}`,
  `GET /api/runs/{id}/events` (SSE), `POST /api/runs/{id}/review` (the P5 `ReviewResult` as is),
  `POST /api/runs/{id}/retry-delivery` (202 with the new `delivery_attempt`, 409
  `run_not_delivery_failed`), `GET /api/runs/{id}/ledger` (LLM and embedding rows apart, per-node
  totals). Errors are `{"error": <code>, ...}`; unknown or malformed run ids are 404
  `run_not_found`. `GET /api/runs/{id}` reads status, proposal (with stored totals) and gates
  from the projections and the similar proposals, per-attempt validation and task references
  from the checkpoint; `trace_url` is always null until LangSmith export exists (P10). The run
  row, its `current_version` proposal and that version's gates come from one REPEATABLE READ
  snapshot, and the checkpoint is read after it, so it is never behind the status.
- **Guards** (`api/guards.py`): every `POST /api/*` must be `application/json` (415, also the
  bodyless `retry-delivery`, so no cross-site simple request reaches it); a body cap on the bytes
  actually read (413, `REQUEST_BODY_MAX_BYTES`, 256 KiB like nginx); 422s list locations and
  messages but never echo the input. No CORS middleware.
- **Executor** (`runs/service.py`, implements P5's `RunScheduler`): one `asyncio.Semaphore`
  (`RUN_CONCURRENCY`, default 2) for new, resumed, retried and recovered segments; the queue
  bound (`RUN_QUEUE_MAX`) counts only new runs admitted by `POST /api/runs` and not yet past their
  first segment. The budget clock starts after the slot is acquired, continues from the
  persisted `runs.active_elapsed_s`, and is persisted every `ACTIVE_TIME_PERSIST_S` (5 s);
  `claim_for_resume` and the retry-delivery claim reset it in the claim's own statement. Shutdown
  cancels and awaits the tasks and writes no status. A segment that crashes outside the graph
  (a database error while projecting, for example) is settled after its slot is released,
  checkpoint-first (`RunDriver.settle`): a terminal checkpoint, or a review interrupt on a
  `running` run, is projected, never overwritten with `failed` (a `resuming` run's interrupt is
  the review its resume never got past, so that run gets the error). Transient database errors
  (`OperationalError`, which includes `PoolTimeout`) are retried with capped backoff for as long
  as the process runs; shutdown cancels the retry and writes nothing (one traceback, then one
  log line with the SQLSTATE per retry). A late error write is bound to the statuses the crashed
  segment owned (`transitions.DRAFTING_STATUSES` / `DECISION_STATUSES`, `finish(only_from=)`),
  so a settle that outlived a review claim or a retry-delivery claim writes nothing. A segment
  whose own outcome write was interrupted keeps its reason (`deadline`, for example). A new run
  frees its queue place when its segment ends, before any settle retry; a clock tick waits at
  most `ACTIVE_TIME_PERSIST_S` for a connection. Accepted gaps (P8 hardening candidates): a
  transient error before or inside the graph still fails the run, also an approved run before
  delivery (only the settle is retried); a persistent `OperationalError` that is not an outage
  (refused credentials, a full disk) keeps a settle retrying, and its run active, until a
  restart, visible only as one log line per retry; a reconciler row left untouched after an
  unexpected error (`report.errored`) stays active until a later start; a claim whose
  acknowledgement is lost (`retry-delivery`) has no executor until a restart.
- **Driver**: the budget bounds `ainvoke` only (never the projection); an overrun is reason
  `deadline`, `failed` before delivery and `delivery_failed` once `delivering`; a `TimeoutError`
  raised inside a node is an internal error, not a deadline. Outcomes that end a delivery carry
  the attempt they started at; a superseded attempt is dropped (`StaleDeliveryAttempt`, logged).
- **Transitions**: `requeue` (running -> queued), `claim_retry_delivery` (delivery_failed ->
  delivering, `delivery_attempt + 1`, fresh budget, `delivering` event with the attempt),
  `record_active_time` (bound to its segment: a drafting tick lands only while `running`, a
  decision or delivery tick only at the attempt it started with, so a late tick never undoes a
  claim's reset), `finish(..., delivery_attempt=, repair=)`, `repair_terminal_event`.
- **Reconciler** (`runs/reconciler.py`): status x checkpoint shape (no checkpoint, mid-graph,
  pending interrupt, terminal), the table in its docstring; publishes, copies terminal outcomes
  and repairs missing terminal events before readiness; returns START / CONTINUE / RESUME work
  that the executor runs after readiness. `resuming` and `delivering` recoveries first wait
  (bounded by `DELIVERY_READY_TIMEOUT_S`, outside the slot and the budget) for the mock's
  `/healthz`, because compose starts the mock only once the api is healthy. A run the table
  cannot place (an unknown cell, or a projection conflict) ends with reason `recovery_unknown`
  and its event: `delivery_failed` if it was delivering (CC1), `failed` otherwise, and a run
  already in `delivery_failed` is left. Any other error while reconciling a row (an unreadable
  or schema-mismatched checkpoint, a closed connection) leaves the row untouched and logged
  (`report.errored`), so a terminal checkpoint is never ended as `recovery_unknown`; a transient
  database error fails startup. `mark_unapplied` runs before a recovery that may re-run `draft`.
- **Events** (`runs/events.py`): the SSE stream polls `run_events` for `seq > Last-Event-ID`
  (`SSE_POLL_S`), so live and replay are one query; it ends after `completed`, `rejected` or
  `failed`, or when the run is terminal and drained; keepalive pings every `SSE_PING_S`.
- **Ledger**: the brief embedding is a `kind = 'embedding'` row (node `retrieve`, provider
  `local`, known zero cost, NULL tokens) via `LedgeredEmbedder`; the run and node come from the
  `ledger_scope` context variable the graph's node wrapper sets. The seed is not ledgered.
- **Graph state** gained `similar` (retrieved parent id, title = synthetic client name,
  industry, fused score). `GraphDeps.retriever` replaces `retriever_factory(conn)`: the retriever
  uses `PooledChunkStore`, which borrows a connection per query (pgvector registered once per
  connection), so the retrieve node holds none while the embedding call (and its ledger row)
  takes one. Any `OperationalError` under the store (no or a lost connection, a pool timeout, a
  statement timeout) raises `ChunkStoreUnavailable`, which the retriever never turns into a fallback mode; only
  `EmbedderError` and `ChunkStoreError` (a query error) fall back, and any other error fails the
  run instead of drafting from a lexical or catalog baseline during a database blip.
- **Pools**: both Postgres pools are sized by `DB_POOL_MAX_SIZE` (default 8); settings refuse a
  value under `2 * RUN_CONCURRENCY + 4` (two connections per running segment, plus requests, SSE
  and reviews).
- **Lifespan**: builds provider (mock only; live raises `LiveModeUnavailable` until P10), the
  integrations HTTP client, graph, driver, executor, review service, reconciler; readiness
  turns green after classification. `/api/healthz` readiness also checks the advisory-lock
  connection (P3 liveness note). `RuntimeOverrides` is the test seam (settings, embedder,
  provider, delivery HTTP client, barrier).
- **OpenAPI**: `python -m proposal_agent.cli.export_openapi` writes `frontend/openapi.json`;
  `--check` (and a unit test) fails when it is stale.
- **Build**: `APP_GIT_SHA` build arg (compose passes `${APP_GIT_SHA:-dev}`) for `GET /api/meta`.
- **Tests**: `tests/integration/test_api_runs.py` (every route, 409 / 422 / 404, concurrent
  approves, replay; `-m model`: a sample brief as the UI sends it is `vector`, warm POST to
  `awaiting_review` under 5 s), `test_recovery.py` (each CC1 row with an in-process restart),
  `test_runtime.py` (budgets; admission with a recovered run executing while new runs fill the
  queue and a review is still accepted; SSE reconnect over a real uvicorn socket; stale attempt;
  late clock ticks; a transient or permanent projection error; a database outage settled once the
  database is back; shutdown during an outage left to recovery; a failed resume never
  republished; a deadline keeping its reason), `test_recovery.py` (also unknown cells ended and
  unexpected errors left untouched), `tests/api/test_guards_and_openapi.py`. `scripts/compose-smoke.sh` now drives one run
  through nginx (create, SSE, approve, mock page, ledger).

Obligations P6 leaves for later phases

- **P7**: generate types from `frontend/openapi.json`; send `Content-Type: application/json` on
  every POST (also `retry-delivery`, body `{}`); keep one `submission_id` per click across
  retries; reconnect SSE with `Last-Event-ID` (EventSource does it itself); a stream stays open
  in `awaiting_review` and `delivery_failed`.
- **P8**: process-kill tests can reuse the barrier and `tests/support/runtime_app.py`; the
  executor writes nothing on cancel, so a SIGKILL and a clean stop leave the same state.
- **P10**: live adapters (`build_provider` raises for live mode today); classify a deadline
  cancellation as `timeout` in the ledger if wanted (it is `cancelled` now); `trace_url`.
- Integration tests that migrate scratch databases concurrently on one cluster can race on
  `ALTER ROLE mock_svc` ("tuple concurrently updated"); run the files sequentially (CI does).
- Admission is per process: the queue bound and semaphore assume the single api worker (CC1).
- Known small gaps (review, LOW): a re-run of `retrieve` after recovery records a second
  embedding row (only `draft` rows are reclassified `unapplied`); SSE streams are not capped per client (each polls the pool 4 times a
  second); the api trusts nginx for the Host check (no `TrustedHostMiddleware`, port 8000 is
  never published); `/api/docs` loads Swagger from a CDN that the nginx CSP blocks.
- **P8**: these are candidates for hardening (stream cap or LISTEN/NOTIFY, TrustedHost).

## P5 - Review service and idempotent delivery (2026-12-16)

What landed

- **Review service** (`runs/review.py`, CC2): `ReviewService.submit(run_id, ReviewRequest)`
  returns a `ReviewResult(status_code, body, decision_id, replayed)` that P6 serves as is.
  Order: `reject` with edits -> 422; replay of `(run_id, submission_id)` (same request hash
  -> 200 with the stored response whatever the run status; other hash -> 409); run must be
  `awaiting_review` at `expected_version` with the checkpoint at the review interrupt -> else
  409; decision table on the checkpoint state (`CheckpointReviewSource`: the intake, hours
  ranges and stored gate results the graph re-checks after resume) -> 409 with
  `gate_results` (blocking) or `advisory_results` (flags without `advisory_override`); then
  ONE transaction inserts the decision row and THEN calls `transitions.claim_for_resume`.
  A unique-key conflict re-reads the winner's row; a 0-row claim rolls the decision row back
  and re-checks replay before the 409. `RunScheduler.resume(run_id, decision_id)` runs only
  after commit and never on a replay. The request hash covers the validated canonical
  request without the submission id. The stored response holds `status: resuming` and the
  candidate version, never the outcome.
- **Delivery clients** (`integrations/`): `http.post_json` retries 5xx and
  `httpx.TransportError` with capped exponential backoff and an injectable sleep; any other
  non-2xx raises `DeliveryError` at once (no response body in messages). `jira.JiraClient`
  (epic, then a `Task` per scope item with `parent` = the epic key, entity property naming run,
  proposal, version, item) and `crm.CrmClient` (deal webhook naming the epic).
  `client.build_delivery(settings, http)` / `open_delivery(settings)` build
  `IntegrationDelivery`; destinations come from `Settings.integrations_base_url` (redirects
  off), the credential from `MOCK_SERVICE_TOKEN` (missing -> `ValueError`, not a silent default).
- **`create_tasks`** now passes `proposal_id` and `version` on every `DeliveryCall`, puts the
  epic's external id into issue and deal payloads after the epic call (an epic replay returns
  the same id, so retries send identical payloads), and adds a 500-character excerpt of the
  stored brief to the epic payload.
- **Mock service** (`mock-integrations/app.py`, run with `uvicorn app:create_app --factory`):
  Jira-like `POST /rest/api/3/issue` and `POST /webhooks/deal` behind
  `Authorization: Bearer <MOCK_SERVICE_TOKEN>` (checked before the body) and a required
  `Idempotency-Key`; strict request models; record + idempotency entry in one transaction in
  `mock.records` / `mock.idempotency_keys`; fingerprint = sha256 over route and canonical
  validated body; same key and fingerprint -> stored response with `Idempotent-Replayed: true`
  (also for a racing duplicate), other fingerprint -> 422. `GET /?run_id=` renders through
  Jinja2 with autoescape. `/_fail_next?mode=before|after_commit&target=epic|issue|deal` exists
  only with `MOCK_FAULTS_ENABLED=true`, needs the credential, and arms one fault per target;
  `after_commit` answers 502 after the commit (an ASGI app cannot drop the socket; the client
  retry is the same). `/healthz` is 503 until the `mock` tables are reachable.
- **Migration `0002_mock_records`**: the two `mock` tables and `mock.record_seq`; `mock_svc`
  gets DML through the 0001 default privileges. The P3 test table is renamed `mock.scratch`.
- **Compose**: `mock-integrations` reads `demo-credentials.conf` but `POSTGRES_PASSWORD` is
  blanked for it, connects as `mock_svc` from `DB_*` parts (not a `DATABASE_URL`: compose cannot
  interpolate env_file values), depends on a healthy `api`. The demo service credential is one
  YAML anchor in `docker-compose.yml` shared by `api` and the mock. `compose-smoke.sh` asserts
  403 for browser POSTs to `/mock/rest/api/3/issue` and `/mock/webhooks/deal`.
- **Tests**: `tests/integration/test_review_delivery.py` (20 cases: real clients against the
  mock app in process over `httpx.ASGITransport`, connected as `mock_svc`; every CC2 row,
  concurrency including a unique-conflict race proven by a lock wait in `pg_stat_activity`, `before` / `after_commit` faults,
  a `delivery_failed` run retried with identical fingerprints, racing duplicate keys, escaped
  `<script>`, missing credential); `tests/unit/test_integrations.py`; the mock's own unit tests
  (`mock-integrations/test_app.py`, in-memory store, no database) stay in its CI job. The
  backend dev group gained `jinja2` so the suite can import the mock app
  (`tests/support/mock_app.py`).

Obligations P5 leaves for later phases

- **P6**: serve `POST /api/runs/{id}/review` by validating `ReviewRequest` (FastAPI's 422 for a
  malformed body) and returning `ReviewResult.status_code` / `body`; implement `RunScheduler`
  with the executor (enqueue, do not await the segment in the request). Build the delivery
  client with `open_delivery(settings)` in the lifespan. Recovery of a `resuming` run uses the
  stored decision id; this is also the only re-drive when `RunScheduler.resume` fails after
  the commit (the run stays `resuming`, and a client retry only replays). Before recovered
  delivery, poll the mock's `/healthz` (bounded, CC1).
  Add the `delivery_failed -> delivering` transition (tests set the status directly today).
- **P6/P7**: 409 bodies carry `error` codes (`run_not_awaiting_review_at_expected_version`,
  `submission_id_reused_with_a_different_request`, `blocking_gates_failed`,
  `advisory_override_required`), 422 `edits_not_allowed_on_reject` /
  `edits_do_not_form_a_valid_proposal`, 404 `run_not_found` (run ids are canonicalised, so
  the checkpoint thread id always matches), plus `gate_results`, `advisory_results` or `status` /
  `current_version`; the UI maps them.
- **P10**: the delivery clients fail at once on any 4xx, including 408 and 429; a real
  rate-limited integration would want those retried with backoff (CC4 asks only for 5xx and
  connection loss).
- **P8**: the api still connects as the postgres superuser (P3 note), so the `mock_svc`
  boundary holds against an honest mock only. `MOCK_DB_PASSWORD` rotation on a persistent
  volume still needs `docker compose down -v`.
- **P9**: faults are reachable only with `MOCK_FAULTS_ENABLED=true` and the credential; eval
  runs that need them must start the mock with that setting (compose keeps it off).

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
