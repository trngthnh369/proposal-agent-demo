from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from proposal_agent.api.app import create_app, get_db_ping
from proposal_agent.config import Settings, get_settings


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("APP_MODE", "LLM_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()


def _mock_settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def _client(app_overrides: dict[object, object], *, ready: bool = True) -> httpx.AsyncClient:
    # Skip the lifespan: the full boot (advisory lock + alembic upgrade + seed + embedder
    # load) runs only in the compose stack; the unit test exercises the HTTP layer only.
    app = create_app(enable_lifespan=False)
    app.state.ready = ready
    app.dependency_overrides[get_settings] = lambda: _mock_settings()
    app.dependency_overrides.update(app_overrides)  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _ping_returning(value: bool) -> object:
    async def ping() -> bool:
        return value

    return lambda: ping


@pytest.mark.parametrize(
    ("db_ok", "ready", "status", "body"),
    [
        (True, True, 200, {"status": "ok", "mode": "mock", "db": "ok", "ready": True}),
        (False, True, 503, {"status": "degraded", "mode": "mock", "db": "error", "ready": True}),
        (True, False, 503, {"status": "degraded", "mode": "mock", "db": "ok", "ready": False}),
    ],
)
async def test_healthz_reports_db_and_readiness(
    db_ok: bool, ready: bool, status: int, body: dict[str, object]
) -> None:
    async with _client({get_db_ping: _ping_returning(db_ok)}, ready=ready) as client:
        response = await client.get("/api/healthz")
    assert response.status_code == status
    assert response.json() == body


async def test_the_real_db_ping_maps_a_connection_error_to_503() -> None:
    # Nothing listens on port 1: the connection is refused at once.
    settings = _mock_settings(db_host="127.0.0.1", db_port=1)
    app = create_app(enable_lifespan=False)
    app.state.ready = True
    app.dependency_overrides[get_settings] = lambda: settings
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/healthz")
    assert response.status_code == 503
    assert response.json()["db"] == "error"
    assert "127.0.0.1" not in response.text  # no connection details leak


def test_live_mode_without_a_key_stops_app_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MODE", "live")
    with pytest.raises(ValidationError, match="needs ANTHROPIC_API_KEY"):
        create_app(enable_lifespan=False)
