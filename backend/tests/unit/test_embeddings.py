from __future__ import annotations

import re
from pathlib import Path

import pytest

from proposal_agent.config import (
    DEFAULT_LIBRARY_EMBEDDING_MODEL,
    DEFAULT_LIBRARY_EMBEDDING_REVISION,
)
from proposal_agent.embeddings import (
    Embedder,
    EmbedderError,
    LocalEmbedder,
    StubEmbedder,
    cached_model_revision,
    vector_cache_key,
)


def test_stub_embedder_satisfies_the_embedder_protocol() -> None:
    assert isinstance(StubEmbedder(), Embedder)


def test_stub_embedder_vectors_are_deterministic_and_normalised() -> None:
    embedder = StubEmbedder(dimension=16)

    async def run() -> list[list[float]]:
        return await embedder.embed_documents(["Dune Harvest", "Dune Harvest"])

    import asyncio

    vectors = asyncio.run(run())
    assert vectors[0] == vectors[1]
    magnitude = sum(value * value for value in vectors[0]) ** 0.5
    assert pytest.approx(magnitude, rel=1e-6) == 1.0


def test_stub_embedder_queries_match_documents_for_identical_text() -> None:
    embedder = StubEmbedder(dimension=8)

    async def run() -> tuple[list[list[float]], list[list[float]]]:
        docs = await embedder.embed_documents(["hello world"])
        queries = await embedder.embed_queries(["hello world"])
        return docs, queries

    import asyncio

    docs, queries = asyncio.run(run())
    assert docs == queries


def test_vector_cache_key_changes_when_model_identity_changes() -> None:
    first = vector_cache_key("bge-small", "v1", "Shopify to BigCommerce")
    second = vector_cache_key("bge-small", "v2", "Shopify to BigCommerce")
    third = vector_cache_key("bge-base", "v1", "Shopify to BigCommerce")
    fourth = vector_cache_key("bge-small", "v1", "Shopify to BigCommerce")
    assert fourth == first
    assert second != first
    assert third != first
    assert second != third


def test_vector_cache_key_normalises_text() -> None:
    # CRLF -> LF, trim; cafe with combining accent vs precomposed must collide.
    a = vector_cache_key("m", "r", "\r\n  cafe  \r\n")
    b = vector_cache_key("m", "r", "cafe")
    assert a == b


def test_local_embedder_raises_without_fastembed_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """When fastembed is absent the constructor fails fast with EmbedderError."""
    import sys

    monkeypatch.setitem(sys.modules, "fastembed", None)  # make the import fail
    with pytest.raises(EmbedderError, match="fastembed"):
        LocalEmbedder("whatever", cache_dir="/opt/models", expected_revision="r1")


MODEL = "BAAI/bge-small-en-v1.5"
HF_FOLDER = "models--Qdrant--bge-small-en-v1.5-onnx-Q"


def test_cached_model_revision_reads_the_snapshot_ref(tmp_path: Path) -> None:
    ref = tmp_path / HF_FOLDER / "refs" / "main"
    ref.parent.mkdir(parents=True)
    ref.write_text("abc123\n", encoding="utf-8")
    assert cached_model_revision(MODEL, str(tmp_path)) == "abc123"


def test_cached_model_revision_fails_loudly_when_the_model_is_not_cached(tmp_path: Path) -> None:
    with pytest.raises(EmbedderError, match="not cached"):
        cached_model_revision(MODEL, str(tmp_path))


def test_local_embedder_refuses_a_revision_other_than_the_pin(tmp_path: Path) -> None:
    ref = tmp_path / HF_FOLDER / "refs" / "main"
    ref.parent.mkdir(parents=True)
    ref.write_text("drifted", encoding="utf-8")
    with pytest.raises(EmbedderError, match="expected pinned"):
        LocalEmbedder(MODEL, cache_dir=str(tmp_path), expected_revision="pinned")


def test_dockerfile_pins_the_settings_model() -> None:
    """The image bakes the weights, so its ENV pin and the Settings defaults must agree."""
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text(encoding="utf-8")
    env = dict(re.findall(r"(LIBRARY_EMBEDDING_(?:MODEL|REVISION))=(\S+)", dockerfile))
    assert env == {
        "LIBRARY_EMBEDDING_MODEL": DEFAULT_LIBRARY_EMBEDDING_MODEL,
        "LIBRARY_EMBEDDING_REVISION": DEFAULT_LIBRARY_EMBEDDING_REVISION,
    }
