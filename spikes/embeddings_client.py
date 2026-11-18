"""Spike 4: minimal OpenRouter embeddings client (POST /api/v1/embeddings)."""

from __future__ import annotations

import httpx

OPENROUTER_EMBEDDINGS_URL = "https://openrouter.ai/api/v1/embeddings"


class EmbeddingError(RuntimeError):
    """Raised on a non-2xx response; the message never contains the key."""


async def embed(
    texts: list[str], *, model: str, api_key: str, client: httpx.AsyncClient
) -> list[list[float]]:
    response = await client.post(
        OPENROUTER_EMBEDDINGS_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": model, "input": texts},
        timeout=30.0,
    )
    if response.status_code in (401, 403):
        # No body at all: some providers echo a masked or partial key in auth errors.
        raise EmbeddingError(f"embeddings request rejected: HTTP {response.status_code}")
    if response.status_code >= 400:
        # Status and a short body excerpt only, never the request headers.
        raise EmbeddingError(f"embeddings request failed: HTTP {response.status_code}: {response.text[:200]}")
    payload = response.json()
    rows = sorted(payload["data"], key=lambda row: row["index"])
    return [row["embedding"] for row in rows]
