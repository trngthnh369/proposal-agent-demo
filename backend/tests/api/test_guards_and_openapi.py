"""HTTP guards (CC5) and the exported OpenAPI document, without a database (P6)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from proposal_agent.api.app import create_app
from proposal_agent.cli import export_openapi
from proposal_agent.config import get_settings


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("APP_MODE", "LLM_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()


def _client() -> httpx.AsyncClient:
    app = create_app(enable_lifespan=False)
    # A runtime stand-in: the requests below are refused before any handler runs.
    app.state.ready = True
    app.state.runtime = SimpleNamespace(settings=get_settings())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize(
    ("path", "headers", "content"),
    [
        ("/api/runs", {"content-type": "text/plain"}, b'{"brief": "x"}'),
        ("/api/runs", {"content-type": "application/x-www-form-urlencoded"}, b"brief=x"),
        ("/api/runs/00000000-0000-0000-0000-000000000000/retry-delivery", {}, b""),
    ],
)
async def test_post_without_json_content_type_is_415(
    path: str, headers: dict[str, str], content: bytes
) -> None:
    async with _client() as client:
        response = await client.post(path, headers=headers, content=content)
    assert response.status_code == 415
    assert response.json() == {"error": "unsupported_media_type"}


async def test_body_over_the_cap_is_413_by_declared_length() -> None:
    body = b'{"brief": "' + b"x" * 300_000 + b'"}'
    async with _client() as client:
        response = await client.post(
            "/api/runs", headers={"content-type": "application/json"}, content=body
        )
    assert response.status_code == 413
    assert response.json() == {"error": "request_body_too_large"}


async def test_body_over_the_cap_is_413_when_streamed_without_a_length() -> None:
    async def chunks():  # type: ignore[no-untyped-def]
        yield b'{"brief": "'
        for _ in range(40):
            yield b"x" * 10_000
        yield b'"}'

    async with _client() as client:
        response = await client.post(
            "/api/runs", headers={"content-type": "application/json"}, content=chunks()
        )
    assert response.status_code == 413


async def test_validation_errors_do_not_echo_the_input() -> None:
    secret_like = "y" * 5_000
    async with _client() as client:
        response = await client.post(
            "/api/runs", json={"brief": secret_like, "unexpected": secret_like}
        )
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "request_validation_failed"
    assert body["details"][0]["loc"] == ["body", "unexpected"]
    assert secret_like not in response.text


async def test_no_cors_headers_for_a_foreign_origin() -> None:
    async with _client() as client:
        response = await client.options(
            "/api/runs",
            headers={"origin": "http://evil.example", "access-control-request-method": "POST"},
        )
    assert "access-control-allow-origin" not in {k.lower() for k in response.headers}


async def test_routes_answer_503_before_the_runtime_is_ready() -> None:
    app = create_app(enable_lifespan=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/meta")
    assert response.status_code == 503
    assert response.json() == {"error": "not_ready"}


async def test_samples_are_served_from_the_committed_files() -> None:
    async with _client() as client:
        response = await client.get("/api/samples")
    assert response.status_code == 200
    ids = [sample["id"] for sample in response.json()]
    assert ids == sorted(ids) and ids[0] == "sample-01"
    assert all(len(sample["text"]) >= 20 for sample in response.json())


def test_committed_openapi_document_is_current() -> None:
    # Regenerate with: python -m proposal_agent.cli.export_openapi
    assert export_openapi.main(["--check"]) == 0


def test_openapi_documents_every_route_and_its_error_codes() -> None:
    paths = export_openapi.openapi_document()["paths"]
    assert {"/api/samples", "/api/meta", "/api/runs", "/api/runs/{run_id}"} <= set(paths)
    assert set(paths["/api/runs"]["post"]["responses"]) >= {"202", "415", "422", "429"}
    assert set(paths["/api/runs/{run_id}/review"]["post"]["responses"]) >= {"200", "409"}
    assert "/_test/pause" not in paths


async def test_pause_hook_routes_are_absent_by_default() -> None:
    async with _client() as client:
        get_res = await client.get("/_test/pause")
        post_res = await client.post("/_test/pause?point=before_project")
    assert get_res.status_code == 404
    assert post_res.status_code == 404


async def test_pause_hook_routes_work_when_testing_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TESTING_ENABLED", "1")
    get_settings.cache_clear()
    async with _client() as client:
        bad = await client.post("/_test/pause?point=not_a_real_point")
        assert bad.status_code == 422
        armed = await client.post("/_test/pause?point=before_project")
        assert armed.status_code == 204
        status = await client.get("/_test/pause")
        assert status.status_code == 200
        assert status.json() == {"point": "before_project", "reached": False, "run_id": None}
        disarmed = await client.delete("/_test/pause")
        assert disarmed.status_code == 204
        after = await client.get("/_test/pause")
        assert after.json()["point"] is None
