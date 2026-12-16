"""Alembic environment: run the raw-SQL revisions against the application database.

The schema is managed with `op.execute` + raw SQL in each revision, so there is no
`MetaData` autogenerate target. This keeps the schema definition in one place per revision
and avoids a parallel SQLAlchemy model layer that would have to be kept in sync.

Inputs, read from `config.attributes` first (set by the api startup, see
`proposal_agent.api.lifespan`) and from the environment for a manual `alembic upgrade head`:

- `database_url`: a libpq URL; without the attribute the URL comes from `Settings` (built
  from `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `POSTGRES_PASSWORD`). The driver is
  forced to psycopg 3, the only Postgres driver the backend installs.
- `embedding_dimension` / `EMBEDDING_DIMENSION` and `mock_db_password` / `MOCK_DB_PASSWORD`
  are read by the revisions themselves (`_required_input()` in each revision).

Migrations are append-only from P3 (plan rule); do not edit a revision once it ships.
"""

from __future__ import annotations

from sqlalchemy import engine_from_config, make_url, pool

from alembic import context

config = context.config
# No model metadata: migrations are raw SQL.
target_metadata = None


def _database_url() -> str:
    raw = config.attributes.get("database_url")
    if not raw:
        from proposal_agent.config import Settings

        raw = Settings().database_url.get_secret_value()
    url = make_url(raw)
    # A bare `postgresql://` URL picks whatever default driver the SQLAlchemy version has;
    # pin psycopg 3 so an upgrade or downgrade of SQLAlchemy cannot swap it for psycopg2.
    return url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    cfg = config.get_section(config.config_ini_section, {}) or {}
    cfg["sqlalchemy.url"] = _database_url()
    connectable = engine_from_config(cfg, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
