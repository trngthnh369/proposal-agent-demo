"""Spike 4: OpenRouter embeddings, model id and vector dimension.

The live test records the dimension of the candidate model; it skips without a key.
"""

from __future__ import annotations

import json
import os
import secrets

import httpx
import pytest

from conftest import require_env
from embeddings_client import EmbeddingError, embed

CANDIDATE_MODEL = os.environ.get("SPIKE_EMBEDDING_MODEL", "openai/text-embedding-3-small")


async def test_request_shape_and_errors_never_echo_the_key() -> None:
    fake_key = "test-" + secrets.token_hex(16)
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(401, json={"error": {"message": "No auth credentials found"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(EmbeddingError) as excinfo:
            await embed(["hello"], model=CANDIDATE_MODEL, api_key=fake_key, client=client)

    assert seen["auth"] == f"Bearer {fake_key}"
    assert seen["body"] == {"model": CANDIDATE_MODEL, "input": ["hello"]}
    assert fake_key not in str(excinfo.value)


async def test_rows_are_returned_in_input_order() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [
            {"index": 1, "embedding": [0.2]}, {"index": 0, "embedding": [0.1]},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        vectors = await embed(["a", "b"], model=CANDIDATE_MODEL, api_key="k", client=client)

    assert vectors == [[0.1], [0.2]]


@pytest.mark.live
async def test_live_openrouter_embedding_dimension() -> None:
    require_env("OPENROUTER_API_KEY")
    async with httpx.AsyncClient() as client:
        vectors = await embed(
            ["Synthetic brief: replatform a 4,000 product apparel catalog."],
            model=CANDIDATE_MODEL,
            api_key=os.environ["OPENROUTER_API_KEY"],
            client=client,
        )

    dimension = len(vectors[0])
    assert dimension > 0 and all(isinstance(x, float) for x in vectors[0][:8])
    print(json.dumps({"model": CANDIDATE_MODEL, "dimension": dimension}))
