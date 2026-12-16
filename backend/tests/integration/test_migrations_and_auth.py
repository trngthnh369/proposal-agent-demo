"""Migration 0001, the CC4 database boundary and the startup lock, on a real pgvector."""

from __future__ import annotations

import psycopg
import pytest
from support.pg import ScratchDb, mock_password, url_with

from proposal_agent.api.lifespan import (
    InsecureDatabaseAuth,
    StartupLockHeld,
    _acquire_startup_lock,
    _refuse_trust_auth,
)

APP_TABLES = {
    "gate_results",
    "hours_ranges",
    "library_chunks",
    "library_line_items",
    "library_proposals",
    "llm_calls",
    "proposals",
    "review_decisions",
    "run_events",
    "runs",
}


def _mock_svc_url(db: ScratchDb, password: str | None = None) -> str:
    return url_with(db.url, username="mock_svc", password=password or mock_password())


def test_upgrade_creates_the_schema_and_is_a_no_op_when_repeated(scratch_db: ScratchDb) -> None:
    scratch_db.migrate(16)
    scratch_db.migrate(16)

    with psycopg.connect(scratch_db.url) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        dims = conn.execute(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = 'library_chunks'::regclass AND attname = 'embedding'"
        ).fetchone()
        version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    assert APP_TABLES <= tables
    assert dims == (16,)  # the column follows the dimension handed over by the startup
    assert version == [("0002_mock_records",)]


def test_role_creation_is_idempotent_across_two_bootstraps_on_one_cluster(
    scratch_db: ScratchDb, admin_url: str
) -> None:
    # A second database on the same cluster replays the role DO block on an existing role.
    scratch_db.migrate(16)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS it_second_bootstrap WITH (FORCE)")
        admin.execute("CREATE DATABASE it_second_bootstrap")
    try:
        second = scratch_db.sibling("it_second_bootstrap")
        second.migrate(16)
        with psycopg.connect(_mock_svc_url(second)) as conn:
            assert conn.execute("SELECT current_user").fetchone() == ("mock_svc",)
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute("DROP DATABASE IF EXISTS it_second_bootstrap WITH (FORCE)")


def test_mock_svc_works_in_the_mock_schema_only(scratch_db: ScratchDb) -> None:
    scratch_db.migrate(16)
    with psycopg.connect(scratch_db.url, autocommit=True) as owner:
        owner.execute("CREATE TABLE mock.scratch (id TEXT PRIMARY KEY)")
        owner.execute("CREATE TABLE public.checkpoints (thread_id TEXT)")

    with psycopg.connect(_mock_svc_url(scratch_db), autocommit=True) as conn:
        conn.execute("INSERT INTO mock.scratch VALUES ('r1')")
        assert conn.execute("SELECT count(*) FROM mock.scratch").fetchone() == (1,)
        denied = [
            "SELECT * FROM public.library_chunks",
            "SELECT * FROM public.runs",
            "INSERT INTO public.runs (status, brief) VALUES ('queued', 'x')",
            "SELECT * FROM public.checkpoints",
            "CREATE TABLE public.sneaky (id int)",
        ]
        for statement in denied:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_postgres_without_or_with_a_wrong_password_is_refused(scratch_db: ScratchDb) -> None:
    for password in ("", "not-the-password"):
        url = url_with(scratch_db.url, password=password)
        with pytest.raises(psycopg.OperationalError, match="password"):
            psycopg.connect(url, connect_timeout=5)


def test_mock_svc_with_a_wrong_password_is_refused(scratch_db: ScratchDb) -> None:
    scratch_db.migrate(16)
    with pytest.raises(psycopg.OperationalError, match="password"):
        psycopg.connect(_mock_svc_url(scratch_db, "wrong"), connect_timeout=5)


async def test_a_second_instance_fails_fast_on_the_startup_lock(scratch_db: ScratchDb) -> None:
    async with (
        await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as first,
        await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as second,
    ):
        await _acquire_startup_lock(first)
        with pytest.raises(StartupLockHeld):
            await _acquire_startup_lock(second)


async def test_startup_accepts_a_scram_cluster_and_refuses_trust(
    scratch_db: ScratchDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as conn:
        await _refuse_trust_auth(conn)  # the scratch cluster is scram-sha-256 only

        # Shadow the catalog view: loopback trust (the image default) passes, a trust rule
        # for other hosts (a pre-P3 volume) is refused.
        await conn.execute(
            "CREATE TEMP VIEW pg_hba_file_rules AS "
            "SELECT 'host'::text AS type, 'trust'::text AS auth_method, a AS address "
            "FROM (VALUES ('127.0.0.1'), ('::1')) AS v(a)"
        )
        await _refuse_trust_auth(conn)
        await conn.execute(
            "CREATE OR REPLACE TEMP VIEW pg_hba_file_rules AS "
            "SELECT 'host'::text AS type, 'trust'::text AS auth_method, 'all'::text AS address"
        )
        with pytest.raises(InsecureDatabaseAuth, match="down -v"):
            await _refuse_trust_auth(conn)
