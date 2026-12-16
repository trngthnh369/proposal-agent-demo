"""Embedder protocol + a local-only `fastembed` adapter (P3, ADR-003).

The embedder has three invariants:

- It names its identity: `model_id`, `revision` and `dimension` are read from the loaded model
  itself, never a configured value. The vector cache key is
  `sha256(model_id + "@" + revision + "\\n" + canonical_text(text))`, so a model change
  invalidates cached vectors (CC7, Risk 3 of P3).
- It is offline: a `LocalEmbedder` opens weights fetched at image build time (Dockerfile), and
  refuses to download at runtime. CC5 bans outbound network in mock mode, and a local embedder
  never needs it.
- `embed_documents` and `embed_queries` return vectors in input order; the implementation may
  batch internally. Inference runs off the event loop with bounded concurrency.

Tests use `StubEmbedder` so the suite never depends on the real model being installed.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from proposal_agent.domain.text import canonical_text


class EmbedderError(RuntimeError):
    """Raised when an embedder cannot load or produce a vector."""


@runtime_checkable
class Embedder(Protocol):
    """Protocol every embedder (local, stub, future remote) implements."""

    @property
    def model_id(self) -> str: ...

    @property
    def revision(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]: ...


def vector_cache_key(model_id: str, revision: str, text: str) -> str:
    """Stable cache key per `(model_id, revision, canonical_text)`.

    A model or revision change invalidates every cached vector, so the seed never ships a
    stale vector past a model upgrade.
    """
    payload = f"{model_id}@{revision}\n{canonical_text(text)}".encode()
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class StubEmbedder:
    """Deterministic test embedder. The `dimension` is configurable; vectors are a simple
    normalised hash per token, so two documents sharing words share cosine similarity.
    """

    model_id: str = "stub-embed-v1"
    revision: str = "r1"
    dimension: int = 8

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [_hash_vector(text, self.dimension) for text in texts]

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return await self.embed_documents(texts)


def _hash_vector(text: str, dimension: int) -> list[float]:
    """Project `text` into a `dimension`-wide unit vector by hashing tokens.

    The hash bins terms into dimension buckets; each occurrence adds 1.0 to its bucket, then
    the vector is L2-normalised. Two texts sharing all words are collinear; disjoint texts are
    close to orthogonal when `dimension` is large enough.
    """
    norm = canonical_text(text).lower()
    vector = [0.0] * dimension
    for token in norm.split():
        bucket = int.from_bytes(hashlib.sha256(token.encode()).digest()[:4], "big") % dimension
        vector[bucket] += 1.0
    magnitude = sum(value * value for value in vector) ** 0.5
    if magnitude == 0.0:
        return vector
    return [value / magnitude for value in vector]


class LocalEmbedder:
    """`fastembed` adapter. Loads one pinned model from a cache directory populated at image
    build time, and inference runs in a worker thread so the event loop never blocks.

    Construction checks the cached revision against `expected_revision` and loads the model
    eagerly, so a missing, unpinned or drifted model surfaces as `EmbedderError` at startup
    (and at image build time, where the Dockerfile constructs one), not at the first request.
    `local_files_only=True` plus the offline flags set by the Dockerfile refuse any download.
    """

    def __init__(
        self,
        model_id: str,
        *,
        cache_dir: str,
        expected_revision: str,
        max_concurrency: int = 2,
    ) -> None:
        try:
            # Lazy import so the test suite never requires fastembed at collection time.
            from fastembed import TextEmbedding
        except ImportError as exc:  # pragma: no cover - import failure is environment-specific
            raise EmbedderError(
                "fastembed is not installed; add it to backend dependencies"
            ) from exc

        revision = cached_model_revision(model_id, cache_dir)
        if revision != expected_revision:
            raise EmbedderError(
                f"embedder {model_id} in {cache_dir} is at revision {revision}, "
                f"expected {expected_revision}; rebuild the image or update the pin"
            )
        try:
            model = TextEmbedding(model_name=model_id, cache_dir=cache_dir, local_files_only=True)
            # The dimension is read from one real embedding, so the vector column follows the
            # loaded model rather than a configured number.
            dimension = len(next(iter(model.embed(["probe"]))))
        except Exception as exc:  # fastembed raises several unrelated types on a bad cache
            raise EmbedderError(f"cannot load embedder {model_id} from {cache_dir}: {exc}") from exc

        self._model = model
        self._model_id = model_id
        self._revision = revision
        self._dimension = dimension
        self._semaphore = asyncio.Semaphore(max_concurrency)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def revision(self) -> str:
        return self._revision

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._embed(list(texts), mode="documents")

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._embed(list(texts), mode="queries")

    async def _embed(self, texts: list[str], *, mode: str) -> list[list[float]]:
        if not texts:
            return []
        try:
            async with self._semaphore:
                return await asyncio.to_thread(self._embed_sync, texts, mode)
        except Exception as exc:  # onnxruntime and tokenizer errors share no base class
            raise EmbedderError(f"embedding failed: {exc}") from exc

    def _embed_sync(self, texts: list[str], mode: str) -> list[list[float]]:
        emit = self._model.query_embed if mode == "queries" else self._model.embed
        return [[float(value) for value in vector] for vector in emit(texts)]


def cached_model_revision(model_id: str, cache_dir: str) -> str:
    """Return the Hugging Face snapshot commit of `model_id` cached under `cache_dir`.

    fastembed stores a model as a Hugging Face cache repo
    (`<cache_dir>/models--<org>--<name>/refs/main` holds the snapshot commit sha). The sha is
    the model's identity in the vector cache key; there is no fallback, because an identity of
    "unknown" or the name alone would let a re-published model reuse stale vectors.
    """
    from fastembed import TextEmbedding
    from huggingface_hub.file_download import repo_folder_name

    descriptions = [
        description
        for description in TextEmbedding.list_supported_models()
        if description["model"] == model_id
    ]
    if not descriptions:
        raise EmbedderError(f"fastembed does not support the model {model_id}")
    hf_repo = (descriptions[0].get("sources") or {}).get("hf")
    if not hf_repo:
        raise EmbedderError(f"model {model_id} has no Hugging Face source to pin a revision")
    ref = Path(cache_dir) / repo_folder_name(repo_id=hf_repo, repo_type="model") / "refs" / "main"
    try:
        revision = ref.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise EmbedderError(f"model {model_id} is not cached under {cache_dir}: {exc}") from exc
    if not revision:
        raise EmbedderError(f"empty revision ref for {model_id} at {ref}")
    return revision


__all__ = [
    "Embedder",
    "EmbedderError",
    "LocalEmbedder",
    "StubEmbedder",
    "cached_model_revision",
    "vector_cache_key",
]
