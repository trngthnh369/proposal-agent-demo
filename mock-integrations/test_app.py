from __future__ import annotations

from fastapi.testclient import TestClient

from app import app

client = TestClient(app)


def test_healthz() -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


def test_payload_page_renders() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "Mock Jira and CRM payloads" in response.text


def test_fail_next_exists_on_the_internal_network() -> None:
    assert client.post("/_fail_next").status_code == 204
