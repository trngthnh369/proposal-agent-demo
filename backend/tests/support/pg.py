"""Scratch-database helpers shared by the integration tests (P3).

Connection URLs are always assembled from parts by `Settings`; the passwords come from the
environment (`POSTGRES_PASSWORD`, `MOCK_DB_PASSWORD`), which tests/conftest.py fills from
the repo's `demo-credentials.conf`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from sqlalchemy import make_url

from proposal_agent.api.lifespan import run_migrations
from proposal_agent.config import Settings


def mock_password() -> str:
    return os.environ["MOCK_DB_PASSWORD"]


def url_with(url: str, **parts: str) -> str:
    """Return `url` with some of database / username / password replaced, still a URL."""
    return make_url(url).set(**parts).render_as_string(hide_password=False)


@dataclass(frozen=True)
class ScratchDb:
    host: str
    port: int
    name: str

    def settings(self) -> Settings:
        return Settings(db_host=self.host, db_port=self.port, db_name=self.name)

    @property
    def url(self) -> str:
        return self.settings().database_url.get_secret_value()

    def sibling(self, name: str) -> ScratchDb:
        return ScratchDb(host=self.host, port=self.port, name=name)

    def migrate(self, dimension: int) -> None:
        run_migrations(self.settings(), dimension)
