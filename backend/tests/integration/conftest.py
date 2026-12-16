"""Fixtures for integration tests against a real pgvector Postgres (P3).

`INTEGRATION_DB_HOST` (and optionally `INTEGRATION_DB_PORT`, default 5432) point at a scratch
cluster whose `postgres` password is `POSTGRES_PASSWORD` from the repo's
`demo-credentials.conf` (start it with `--env-file demo-credentials.conf`). Every test gets its
own database, created and dropped here, so tests stay independent.

Without the host the tests skip, unless `REQUIRE_INTEGRATION=1` (set in CI), where a missing
database is a failure instead of a silent skip. The `model` tests also need the pinned
embedding model in `MODEL_CACHE_DIR`, with `REQUIRE_MODEL=1` playing the same role.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from support.pg import ScratchDb

from proposal_agent.config import get_settings
from proposal_agent.embeddings import EmbedderError, LocalEmbedder


def _required(env_var: str, flag: str, what: str) -> str:
    value = os.environ.get(env_var)
    if value:
        return value
    message = f"{what}: set {env_var}"
    if os.environ.get(flag) == "1":
        pytest.fail(f"{message} ({flag}=1 makes this a failure)")
    pytest.skip(message)


@pytest.fixture(scope="session")
def admin_db() -> ScratchDb:
    host = _required("INTEGRATION_DB_HOST", "REQUIRE_INTEGRATION", "no pgvector database")
    return ScratchDb(
        host=host, port=int(os.environ.get("INTEGRATION_DB_PORT", "5432")), name="postgres"
    )


@pytest.fixture(scope="session")
def admin_url(admin_db: ScratchDb) -> str:
    return admin_db.url


@pytest.fixture
def scratch_db(admin_db: ScratchDb, admin_url: str) -> Iterator[ScratchDb]:
    name = f"it_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield admin_db.sibling(name)
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
async def conn(scratch_db: ScratchDb) -> AsyncIterator[psycopg.AsyncConnection]:
    async with await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as c:
        yield c


@pytest.fixture(scope="session")
def local_embedder() -> LocalEmbedder:
    cache_dir = _required("MODEL_CACHE_DIR", "REQUIRE_MODEL", "no embedding model cache")
    if not Path(cache_dir).is_dir():
        if os.environ.get("REQUIRE_MODEL") == "1":
            pytest.fail(f"MODEL_CACHE_DIR {cache_dir} does not exist")
        pytest.skip(f"MODEL_CACHE_DIR {cache_dir} does not exist")
    settings = get_settings()
    try:
        return LocalEmbedder(
            settings.library_embedding_model,
            cache_dir=cache_dir,
            expected_revision=settings.library_embedding_revision,
        )
    except EmbedderError as exc:
        if os.environ.get("REQUIRE_MODEL") == "1":
            raise
        pytest.skip(f"pinned model not loadable from {cache_dir}: {exc}")
