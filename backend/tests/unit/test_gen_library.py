from __future__ import annotations

from pathlib import Path

import pytest
from support.data_files import LIBRARY_DIR

from proposal_agent.cli import gen_library
from proposal_agent.domain.gates import GateContext, blocking_failures, run_gates
from proposal_agent.domain.schemas import IntakeResult, LibraryProposal


def test_same_seed_writes_byte_identical_files(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    gen_library.write_library(first)
    gen_library.write_library(second)
    names = sorted(p.name for p in first.iterdir())
    assert len(names) == gen_library.DEFAULT_COUNT
    assert all((first / n).read_bytes() == (second / n).read_bytes() for n in names)
    assert all(b"\r\n" not in (first / n).read_bytes() for n in names)


def test_a_different_seed_changes_the_library() -> None:
    assert gen_library.rendered_files(1, 3) != gen_library.rendered_files(2, 3)


def test_committed_library_matches_the_generator() -> None:
    assert gen_library.stale_files(LIBRARY_DIR) == []


def test_library_is_synthetic_and_internally_consistent(library: list[LibraryProposal]) -> None:
    assert len(library) == gen_library.DEFAULT_COUNT
    assert all(entry.client_name.endswith(" Demo Store") for entry in library)
    assert len({entry.client_name for entry in library}) == len(library)
    for entry in library:
        assert entry.source_platform != entry.target_platform
        ctx = GateContext(intake=IntakeResult(), hours_ranges={}, is_draft=True)
        assert blocking_failures(run_gates(entry.proposal, ctx)) == ()


def test_write_removes_stale_generated_files_only(tmp_path: Path) -> None:
    (tmp_path / "L999.json").write_text("{}")
    (tmp_path / "notes.txt").write_text("keep")
    gen_library.write_library(tmp_path, count=2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["L001.json", "L002.json", "notes.txt"]


def test_check_mode_reports_stale_and_missing_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = ["--out", str(tmp_path), "--count", "2"]
    assert gen_library.main([*out, "--check"]) == 1
    assert gen_library.main(out) == 0
    assert gen_library.main([*out, "--check"]) == 0
    (tmp_path / "L001.json").write_text("{}")
    (tmp_path / "L003.json").write_text("{}")
    assert gen_library.main([*out, "--check"]) == 1
    assert "stale: L001.json" in capsys.readouterr().err
    assert gen_library.stale_files(tmp_path, count=2) == ["L001.json", "L003.json"]


def test_count_is_bounded_by_the_name_pool() -> None:
    with pytest.raises(ValueError, match="count must not exceed"):
        gen_library.generate_library(count=10_000)


def test_cli_refuses_an_output_whose_parent_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        gen_library.main(["--out", str(tmp_path / "missing" / "library"), "--check"])
    assert excinfo.value.code == 2
