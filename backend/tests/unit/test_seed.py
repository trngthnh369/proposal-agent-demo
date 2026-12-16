from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from support.data_files import LIBRARY_DIR

from proposal_agent.cli._fake_seed_backend import FakeSeedBackend
from proposal_agent.cli.seed import seed
from proposal_agent.embeddings import StubEmbedder


def _run(coroutine):
    return asyncio.run(coroutine)


def test_seed_is_idempotent_against_the_committed_library() -> None:
    backend = FakeSeedBackend()
    embedder = StubEmbedder()

    first = _run(seed(backend=backend, embedder=embedder, library_dir=LIBRARY_DIR))
    second = _run(seed(backend=backend, embedder=embedder, library_dir=LIBRARY_DIR))

    assert first.proposals_upserted == 25
    assert first.chunks_upserted > 0
    assert first.line_items_upserted > 0
    assert first.hours_ranges_upserted > 0
    assert first.vectors_computed == first.chunks_upserted
    assert first.proposals_deleted == 0 and first.chunks_deleted == 0

    # Second run: nothing changed, so no writes and no vector recomputation.
    assert second.writes == 0
    assert second.vectors_computed == 0
    assert second.vectors_reused == first.chunks_upserted


def test_seed_recomputes_vectors_when_model_identity_changes() -> None:
    backend = FakeSeedBackend()
    first_embedder = StubEmbedder(model_id="m1", revision="r1")
    other_embedder = StubEmbedder(model_id="m1", revision="r2")

    first = _run(seed(backend=backend, embedder=first_embedder, library_dir=LIBRARY_DIR))
    second = _run(seed(backend=backend, embedder=other_embedder, library_dir=LIBRARY_DIR))

    assert second.vectors_computed == first.chunks_upserted
    assert second.vectors_reused == 0


def test_seed_deletes_managed_rows_no_longer_in_source(tmp_path: Path) -> None:
    # Prepare a tmp library of just one entry, then drop it between runs.
    import json

    library = tmp_path / "library"
    library.mkdir()
    sample = next(LIBRARY_DIR.glob("L001.json"))
    (library / "L001.json").write_bytes(sample.read_bytes())

    backend = FakeSeedBackend()
    embedder = StubEmbedder()
    first = _run(seed(backend=backend, embedder=embedder, library_dir=library))
    assert first.proposals_upserted == 1
    assert first.chunks_upserted > 0

    # Remove the file; re-run against the same backend.
    (library / "L001.json").unlink()
    (library / "L002.json").write_bytes(
        json.dumps(
            {
                "id": "L002",
                "client_name": "Demo",
                "industry": "toys",
                "source_platform": "shopify",
                "target_platform": "bigcommerce",
                "sku_count": 100,
                "capability_by_scope_item": {"S1": "qa"},
                "proposal": {
                    "summary": "Demo summary used in the stale deletion test.",
                    "scope_items": [{"id": "S1", "title": "QA", "description": "Testing scope"}],
                    "line_items": [
                        {
                            "id": "L1",
                            "scope_item_id": "S1",
                            "category": "qa",
                            "description": "Regression",
                            "hours": "10",
                            "rate": "100",
                        }
                    ],
                    "assumptions": ["demo"],
                    "risks": [],
                    "exclusions": [],
                    "stated_totals": {"total_hours": "10.00", "total_usd": "1000.00"},
                },
                "prose_status": "frozen",
            }
        ).encode("utf-8")
    )

    second = _run(seed(backend=backend, embedder=embedder, library_dir=library))
    assert second.proposals_deleted == 1
    assert second.chunks_deleted >= 1  # chunks of L001 removed
    # All of L001's line items removed; the new L002 entry has one line item inserted.
    assert second.line_items_deleted == first.line_items_upserted
    assert second.line_items_upserted == 1


def test_seed_missing_library_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _run(seed(backend=FakeSeedBackend(), embedder=StubEmbedder(), library_dir=tmp_path))
