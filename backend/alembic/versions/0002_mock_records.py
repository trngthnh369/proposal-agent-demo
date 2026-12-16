"""P5 mock integration tables: records and idempotency entries in the `mock` schema (CC4).

Revision ID: 0002_mock_records
Revises: 0001_initial
Create Date: 2026-12-16

Append-only from here on (plan rule); do not edit this revision after it ships.

Design notes:
- The `mock-integrations` service connects as `mock_svc`, which cannot create tables, so the
  api migrations own this DDL. The default privileges set in 0001 (by the same migrating
  role) grant `mock_svc` DML on these tables and USAGE on the sequence; nothing is granted on
  any other schema.
- A record and its idempotency entry are written in one transaction by the mock service.
  `idempotency_keys.key` is the primary key, so a racing duplicate fails on the unique index,
  re-reads the committed entry and returns its stored response (CC4).
- `fingerprint` is the sha256 the mock computes over route and canonical request body; the
  same key with another fingerprint is refused with 422.
- External ids come from an explicit sequence so the id is known inside the INSERT.
"""

from __future__ import annotations

from alembic import op

revision = "0002_mock_records"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE mock.record_seq;")
    op.execute("""
        CREATE TABLE mock.records (
            id           BIGINT PRIMARY KEY DEFAULT nextval('mock.record_seq'),
            external_id  TEXT NOT NULL UNIQUE,
            target       TEXT NOT NULL,
            run_id       TEXT NOT NULL,
            payload      JSONB NOT NULL,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    op.execute("ALTER SEQUENCE mock.record_seq OWNED BY mock.records.id;")
    op.execute("CREATE INDEX records_run_idx ON mock.records (run_id, id);")
    op.execute("""
        CREATE TABLE mock.idempotency_keys (
            key          TEXT PRIMARY KEY,
            fingerprint  TEXT NOT NULL,
            record_id    BIGINT NOT NULL REFERENCES mock.records(id) ON DELETE CASCADE,
            status_code  INTEGER NOT NULL,
            response     JSONB NOT NULL,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS mock.idempotency_keys;")
    op.execute("DROP TABLE IF EXISTS mock.records;")
    op.execute("DROP SEQUENCE IF EXISTS mock.record_seq;")
