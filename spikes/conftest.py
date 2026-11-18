"""Shared fixtures for the P0 spikes.

- Loads the repository-root `.env` (if any) so live spikes see the owner's keys.
- On Windows, runs async tests on a SelectorEventLoop: psycopg's async mode does not
  support the default ProactorEventLoop (see test_windows_loop.py and docs/decisions.md).
- Starts one throwaway pgvector container per session on a random localhost port.
"""

from __future__ import annotations

import asyncio
import errno
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_IMAGE = "pgvector/pgvector:pg17"
PG_READY_TIMEOUT_S = 90
PG_PULL_TIMEOUT_S = 900

load_dotenv(REPO_ROOT / ".env", override=False)

# CrewAI must never phone home from a spike.
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")


if sys.platform == "win32":

    def pytest_asyncio_loop_factories(config, item):  # noqa: ARG001 - hook signature
        return {"selector": asyncio.SelectorEventLoop}


def _docker(*args: str, timeout: float = 120) -> str:
    result = subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=timeout
    )
    return result.stdout.strip()


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    """A connection string for a fresh pgvector container, removed at session end."""
    try:
        _docker("info", "--format", "{{.ServerVersion}}")
    except (OSError, subprocess.SubprocessError):
        pytest.skip("Docker is not available; database spikes need a pgvector container")

    name = f"spike-pg-{secrets.token_hex(4)}"
    # Pull first with a long timeout: a cold pull can outlast the `docker run` timeout.
    _docker("pull", "-q", PG_IMAGE, timeout=PG_PULL_TIMEOUT_S)
    try:
        _docker(
            "run", "-d", "--rm", "--name", name, "--label", "proposal-agent-spike=1",
            # Trust auth: a throwaway container on a random 127.0.0.1 port, removed at session
            # end. No password exists, so none can leak into logs, docker inspect or the repo.
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "-p", "127.0.0.1::5432",
            PG_IMAGE,
        )
        port = _docker("port", name, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
        dsn = f"postgresql://postgres@127.0.0.1:{port}/postgres"
        _wait_until_ready(dsn)
        yield dsn
    finally:
        # rm -f also covers a container that started but never reached `yield`.
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


def _wait_until_ready(dsn: str) -> None:
    # Connect and query instead of pg_isready: the image's init phase runs a temporary
    # server and restarts it, and only a real query proves the final server is up.
    deadline = time.monotonic() + PG_READY_TIMEOUT_S
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn:
                conn.execute("SELECT 1")
            return
        except psycopg.OperationalError as exc:
            last_error = exc
            time.sleep(0.5)
    raise RuntimeError(f"pgvector container not ready in {PG_READY_TIMEOUT_S}s") from last_error


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record and refuse any Python-level socket connection that is not to localhost.

    Violations are collected and asserted at teardown, because an exception raised inside a
    library's background thread (telemetry, exporters) would be swallowed there.
    libpq (psycopg) connects from C and is not seen here; it only talks to the local container.
    """
    violations: list[str] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def check(address: object) -> bool:
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in _LOCAL_HOSTS:
            violations.append(host)
            return False
        return True

    def guarded_connect(self: socket.socket, address: object) -> None:
        if not check(address):
            raise ConnectionRefusedError(f"spike network guard: {address!r}")
        real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: object) -> int:
        if not check(address):
            return errno.ECONNREFUSED
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield violations
    assert violations == [], f"non-local connections attempted: {violations}"


def require_env(*names: str) -> None:
    """Skip a live test with a clear message when a key is not configured."""
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        pytest.skip(f"live call skipped: {', '.join(missing)} not set in .env")
