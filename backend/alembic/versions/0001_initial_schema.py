"""P3 initial schema: library, runs, proposals, review_decisions, gate_results, llm_calls,
run_events, and the `mock` schema + `mock_svc` role used by `mock-integrations` (CC4).

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-15

Append-only from here on (plan rule); do not edit this revision after it ships.

Design notes:
- `library_chunks.embedding` type is `vector(dim)` where `dim` comes from the configured
  embedding model: the api startup loads the model first and passes its dimension in; it is
  also recorded on each chunk so model drift is detectable (ADR-003, Risk 3).
- `library_chunks.text_tsv` is a GENERATED tsvector column, so FTS stays in sync with `text`
  automatically. CC7: exact ranking, no ANN index on 25 proposals.
- `mock_svc` password is set from MOCK_DB_PASSWORD, passed as a bound value (never spliced
  into SQL); create-or-set is idempotent across two bootstraps on one cluster.
- `hours_ranges` holds the p10-p90 hours band per category, written by the seed from
  `compute_hours_ranges` (P2 obligation).
- `runs.active_elapsed_s` persists accrued active time every 5s (CC1), so a hard kill loses
  at most that many seconds.
"""

from __future__ import annotations

import os

from sqlalchemy import text

from alembic import context, op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def _required_input(attribute: str, env_var: str) -> str:
    """A migration input from `config.attributes` (api startup) or the environment (manual run).

    No default: a silent default would be a second source of truth next to `Settings`.
    """
    value = context.config.attributes.get(attribute) or os.environ.get(env_var)
    if not value:
        raise RuntimeError(f"{env_var} must be set to run migrations")
    return str(value)


def _vector_dimension() -> int:
    """The vector dimension for `library_chunks.embedding`, read from the loaded model.

    The api startup loads the embedder first and passes `embedder.dimension` here, so the
    column always matches the model that will fill it (ADR-003).
    """
    raw = _required_input("embedding_dimension", "EMBEDDING_DIMENSION")
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"EMBEDDING_DIMENSION is not an integer: {raw!r}") from exc
    if value < 1 or value > 8192:
        raise RuntimeError(f"EMBEDDING_DIMENSION out of range: {value}")
    return value


def upgrade() -> None:
    dim = _vector_dimension()

    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    op.execute("""
        CREATE TABLE library_proposals (
            id              TEXT PRIMARY KEY,
            client_name     TEXT NOT NULL,
            industry        TEXT NOT NULL,
            source_platform TEXT NOT NULL,
            target_platform TEXT NOT NULL,
            sku_count       INTEGER NOT NULL,
            payload         JSONB NOT NULL,
            payload_hash    TEXT NOT NULL,
            managed_by      TEXT NOT NULL DEFAULT 'library_seed',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)

    op.execute(f"""
        CREATE TABLE library_chunks (
            id             TEXT PRIMARY KEY,
            proposal_id    TEXT NOT NULL REFERENCES library_proposals(id) ON DELETE CASCADE,
            kind           TEXT NOT NULL,
            text           TEXT NOT NULL,
            content_hash   TEXT NOT NULL,
            embedding      vector({dim}),
            dimension      INTEGER NOT NULL,
            model_id       TEXT NOT NULL,
            model_revision TEXT NOT NULL,
            text_tsv       tsvector GENERATED ALWAYS AS (
                             to_tsvector('english', text)
                           ) STORED,
            managed_by     TEXT NOT NULL DEFAULT 'library_seed',
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    op.execute("CREATE INDEX library_chunks_text_tsv_idx ON library_chunks USING gin (text_tsv);")
    op.execute("CREATE INDEX library_chunks_proposal_idx ON library_chunks (proposal_id);")

    op.execute("""
        CREATE TABLE library_line_items (
            id             TEXT NOT NULL,
            proposal_id    TEXT NOT NULL REFERENCES library_proposals(id) ON DELETE CASCADE,
            scope_item_id  TEXT NOT NULL,
            capability     TEXT NOT NULL,
            category       TEXT NOT NULL,
            description    TEXT NOT NULL,
            hours          NUMERIC(10, 2) NOT NULL,
            rate           NUMERIC(10, 2) NOT NULL,
            managed_by     TEXT NOT NULL DEFAULT 'library_seed',
            PRIMARY KEY (proposal_id, id)
        );
    """)
    op.execute("CREATE INDEX library_line_items_capability_idx ON library_line_items (capability);")

    op.execute("""
        CREATE TABLE hours_ranges (
            category   TEXT PRIMARY KEY,
            p10        NUMERIC(14, 2) NOT NULL,
            p90        NUMERIC(14, 2) NOT NULL,
            managed_by TEXT NOT NULL DEFAULT 'library_seed',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)

    op.execute("""
        CREATE TABLE runs (
            id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            status              TEXT NOT NULL,
            brief               TEXT NOT NULL,
            fault               TEXT NULL,
            active_elapsed_s    DOUBLE PRECISION NOT NULL DEFAULT 0,
            segment_started_at  TIMESTAMPTZ NULL,
            retrieval_mode      TEXT NULL,
            current_version     INTEGER NOT NULL DEFAULT 0,
            delivery_attempt    INTEGER NOT NULL DEFAULT 0,
            failure_reason      TEXT NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    op.execute(
        "CREATE INDEX runs_status_idx ON runs (status) WHERE status NOT IN "
        "('completed', 'rejected', 'failed');"
    )

    op.execute("""
        CREATE TABLE proposals (
            id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id             UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            version            INTEGER NOT NULL,
            payload            JSONB NOT NULL,
            payload_hash       TEXT NOT NULL,
            total_hours        NUMERIC(14, 2) NOT NULL,
            total_usd          NUMERIC(14, 2) NOT NULL,
            advisory_override  BOOLEAN NOT NULL DEFAULT false,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (run_id, version)
        );
    """)

    op.execute("""
        CREATE TABLE review_decisions (
            id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id                 UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            submission_id          TEXT NOT NULL,
            decision               TEXT NOT NULL,
            edits                  JSONB NULL,
            advisory_override      BOOLEAN NOT NULL DEFAULT false,
            request_hash           TEXT NOT NULL,
            expected_version       INTEGER NOT NULL,
            candidate_version      INTEGER NULL,
            candidate_payload_hash TEXT NULL,
            response               JSONB NOT NULL,
            created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (run_id, submission_id)
        );
    """)

    op.execute("""
        CREATE TABLE gate_results (
            id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id        UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            proposal_id   UUID NULL REFERENCES proposals(id) ON DELETE CASCADE,
            gate          TEXT NOT NULL,
            tier          TEXT NOT NULL,
            passed        BOOLEAN NOT NULL,
            details       JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    op.execute("CREATE INDEX gate_results_run_idx ON gate_results (run_id);")

    op.execute("""
        CREATE TABLE llm_calls (
            id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id           UUID NULL REFERENCES runs(id) ON DELETE SET NULL,
            node             TEXT NOT NULL,
            kind             TEXT NOT NULL,
            provider         TEXT NOT NULL,
            requested_model  TEXT NOT NULL,
            response_model   TEXT NULL,
            input_tokens     INTEGER NULL,
            output_tokens    INTEGER NULL,
            cache_tokens     INTEGER NULL,
            cost_usd         NUMERIC(10, 6) NULL,
            simulated        BOOLEAN NOT NULL DEFAULT false,
            latency_ms       INTEGER NULL,
            attempt          INTEGER NOT NULL DEFAULT 1,
            status           TEXT NOT NULL,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    op.execute("CREATE INDEX llm_calls_run_idx ON llm_calls (run_id);")

    op.execute("""
        CREATE TABLE run_events (
            run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            seq         BIGINT NOT NULL,
            type        TEXT NOT NULL,
            payload     JSONB NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, seq)
        );
    """)

    # Mock schema + role (CC4): idempotent create of schema, role, and grants. The password
    # travels as a bound parameter into a transaction-local setting, and the DO block quotes
    # it with format('%L'), so no value is ever spliced into the SQL text.
    op.execute("CREATE SCHEMA IF NOT EXISTS mock;")
    op.get_bind().execute(
        text("SELECT set_config('proposal_agent.mock_db_password', :password, true)"),
        {"password": _required_input("mock_db_password", "MOCK_DB_PASSWORD")},
    )
    op.execute("""
        DO $$
        DECLARE
            pw text := current_setting('proposal_agent.mock_db_password');
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mock_svc') THEN
                EXECUTE format('CREATE ROLE mock_svc LOGIN PASSWORD %L', pw);
            ELSE
                EXECUTE format('ALTER ROLE mock_svc WITH LOGIN PASSWORD %L', pw);
            END IF;
        END
        $$;
    """)
    op.execute("SELECT set_config('proposal_agent.mock_db_password', '', true);")
    op.execute("GRANT USAGE ON SCHEMA mock TO mock_svc;")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA mock TO mock_svc;")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA mock "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mock_svc;"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA mock GRANT USAGE, SELECT ON SEQUENCES TO mock_svc;"
    )


def downgrade() -> None:
    """Drop everything this revision created. Append-only in production, but downgrade is
    kept for tests that re-create the schema on a throwaway container.
    """
    op.execute("DROP TABLE IF EXISTS run_events CASCADE;")
    op.execute("DROP TABLE IF EXISTS llm_calls CASCADE;")
    op.execute("DROP TABLE IF EXISTS gate_results CASCADE;")
    op.execute("DROP TABLE IF EXISTS review_decisions CASCADE;")
    op.execute("DROP TABLE IF EXISTS proposals CASCADE;")
    op.execute("DROP TABLE IF EXISTS runs CASCADE;")
    op.execute("DROP TABLE IF EXISTS hours_ranges CASCADE;")
    op.execute("DROP TABLE IF EXISTS library_line_items CASCADE;")
    op.execute("DROP INDEX IF EXISTS library_chunks_text_tsv_idx;")
    op.execute("DROP INDEX IF EXISTS library_chunks_proposal_idx;")
    op.execute("DROP TABLE IF EXISTS library_chunks CASCADE;")
    op.execute("DROP TABLE IF EXISTS library_proposals CASCADE;")
    op.execute("DROP SCHEMA IF EXISTS mock CASCADE;")
    op.execute("DROP ROLE IF EXISTS mock_svc;")
