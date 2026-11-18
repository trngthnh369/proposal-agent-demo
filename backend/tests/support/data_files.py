"""Paths and loaders for the committed synthetic data, shared by the unit tests."""

from __future__ import annotations

from pathlib import Path

from proposal_agent.domain.schemas import SampleBrief

REPO_ROOT = Path(__file__).resolve().parents[3]
LIBRARY_DIR = REPO_ROOT / "data" / "library"
SAMPLE_DIR = REPO_ROOT / "data" / "briefs" / "samples"
EVAL_DIR = REPO_ROOT / "eval" / "briefs"


def load_briefs(directory: Path) -> list[SampleBrief]:
    return [
        SampleBrief.model_validate_json(path.read_bytes())
        for path in sorted(directory.glob("*.json"))
    ]


SAMPLE_BRIEFS = load_briefs(SAMPLE_DIR)
EVAL_BRIEFS = load_briefs(EVAL_DIR)
ALL_BRIEFS = SAMPLE_BRIEFS + EVAL_BRIEFS
