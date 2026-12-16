from __future__ import annotations

from pathlib import Path

import pytest
from support.data_files import LIBRARY_DIR

from proposal_agent.cli import gen_library
from proposal_agent.domain.gates import GateContext, blocking_failures, run_gates
from proposal_agent.domain.schemas import IntakeResult, LibraryProposal


def _seed_prose(prose_dir: Path, count: int) -> Path:
    """Write a minimal valid prose markdown file for each L###.md id, so tests do not
    depend on the committed prose set under data/library/prose.
    """
    prose_dir.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        proposal_id = f"L{index + 1:03d}"
        text = (
            f"# {proposal_id} - test\n\n"
            "## Summary\n\n"
            "A synthetic proposal used only by tests.\n\n"
            "## Assumptions\n\n"
            "- Staging and production access is ready.\n"
        )
        (prose_dir / f"{proposal_id}.md").write_text(text, encoding="utf-8")
    return prose_dir


def test_same_seed_writes_byte_identical_files(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    prose = _seed_prose(tmp_path / "prose", gen_library.DEFAULT_COUNT)
    gen_library.write_library(first, prose_dir=prose)
    gen_library.write_library(second, prose_dir=prose)
    names = sorted(p.name for p in first.iterdir())
    assert len(names) == gen_library.DEFAULT_COUNT
    assert all((first / n).read_bytes() == (second / n).read_bytes() for n in names)
    assert all(b"\r\n" not in (first / n).read_bytes() for n in names)


def test_a_different_seed_changes_the_library(tmp_path: Path) -> None:
    prose = _seed_prose(tmp_path / "prose", 3)
    assert gen_library.rendered_files(1, 3, prose_dir=prose) != gen_library.rendered_files(
        2, 3, prose_dir=prose
    )


def test_committed_library_matches_the_generator() -> None:
    assert gen_library.stale_files(LIBRARY_DIR) == []


def test_committed_library_prose_is_frozen(library: list[LibraryProposal]) -> None:
    assert all(entry.prose_status == "frozen" for entry in library)


def test_library_is_synthetic_and_internally_consistent(library: list[LibraryProposal]) -> None:
    assert len(library) == gen_library.DEFAULT_COUNT
    assert all(entry.client_name.endswith(" Demo Store") for entry in library)
    assert len({entry.client_name for entry in library}) == len(library)
    for entry in library:
        assert entry.source_platform != entry.target_platform
        # The intake a brief for this proposal would yield: its own capabilities (the CC3
        # rule blocks a draft whose intake found no offered service).
        capabilities = tuple(dict.fromkeys(entry.capability_by_scope_item.values()))
        intake = IntakeResult(requested_capabilities=capabilities)
        ctx = GateContext(intake=intake, hours_ranges={}, is_draft=True)
        assert blocking_failures(run_gates(entry.proposal, ctx)) == ()


def test_write_removes_stale_generated_files_only(tmp_path: Path) -> None:
    prose = _seed_prose(tmp_path / "prose", 2)
    (tmp_path / "L999.json").write_text("{}")
    (tmp_path / "notes.txt").write_text("keep")
    gen_library.write_library(tmp_path, count=2, prose_dir=prose)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "L001.json",
        "L002.json",
        "notes.txt",
        "prose",
    ]


def test_check_mode_reports_stale_and_missing_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prose = _seed_prose(tmp_path / "prose", 2)
    out = ["--out", str(tmp_path / "out"), "--count", "2", "--prose-dir", str(prose)]
    (tmp_path / "out").mkdir()
    assert gen_library.main([*out, "--check"]) == 1
    assert gen_library.main(out) == 0
    assert gen_library.main([*out, "--check"]) == 0
    (tmp_path / "out" / "L001.json").write_text("{}")
    (tmp_path / "out" / "L003.json").write_text("{}")
    assert gen_library.main([*out, "--check"]) == 1
    assert "stale: L001.json" in capsys.readouterr().err
    assert gen_library.stale_files(tmp_path / "out", count=2, prose_dir=prose) == [
        "L001.json",
        "L003.json",
    ]


def test_count_is_bounded_by_the_name_pool(tmp_path: Path) -> None:
    prose = _seed_prose(tmp_path / "prose", 25)
    with pytest.raises(ValueError, match="count must not exceed"):
        gen_library.generate_library(count=10_000, prose_dir=prose)


def test_cli_refuses_an_output_whose_parent_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        gen_library.main(["--out", str(tmp_path / "missing" / "library"), "--check"])
    assert excinfo.value.code == 2


def test_missing_prose_file_fails_generation_loudly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prose = _seed_prose(tmp_path / "prose", 2)
    (prose / "L001.md").unlink()
    rc = gen_library.main(
        ["--out", str(tmp_path / "out"), "--count", "2", "--prose-dir", str(prose)]
    )
    (tmp_path / "out").mkdir(exist_ok=True)
    rc = gen_library.main(
        ["--out", str(tmp_path / "out"), "--count", "2", "--prose-dir", str(prose)]
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert "missing prose file" in captured.err
    assert "L001.md" in captured.err


def test_parse_prose_rejects_a_file_without_summary_section() -> None:
    with pytest.raises(gen_library.ProseError, match="Summary"):
        gen_library.parse_prose("# L999 - test\n\n## Assumptions\n\n- a\n", proposal_id="L999")


def test_parse_prose_rejects_a_file_without_assumptions_section() -> None:
    with pytest.raises(gen_library.ProseError, match="Assumptions"):
        gen_library.parse_prose("# L999 - test\n\n## Summary\n\nhello.\n", proposal_id="L999")


def test_parse_prose_normalises_crlf_line_endings() -> None:
    text = (
        "# L999 - test\r\n\r\n## Summary\r\n\r\n"
        "Line one.\r\nLine two.\r\n\r\n## Assumptions\r\n\r\n- Only bullet.\r\n"
    )
    prose = gen_library.parse_prose(text, proposal_id="L999")
    assert prose.summary == "Line one. Line two."
    assert prose.assumptions == ("Only bullet.",)
