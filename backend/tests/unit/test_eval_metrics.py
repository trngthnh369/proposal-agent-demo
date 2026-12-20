"""Unit tests for the P9 eval manifest, metric math, denominators, and threshold gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from proposal_agent.cli.eval import (
    DEFAULT_MANIFEST,
    DEFAULT_THRESHOLDS,
    REPO_ROOT,
    EvalCase,
    build_case_result,
    evaluate_thresholds,
    load_manifest,
    load_thresholds,
    main,
    render_markdown,
    summarize_category,
)
from proposal_agent.domain.schemas import Capability, GateName, RetrievalMode


def _make_case(
    case_id: str,
    *,
    category: str = "clean",
    expected_outcome: str = "reaches_review",
    expected_mode: RetrievalMode = RetrievalMode.VECTOR,
    required_capabilities: tuple[Capability, ...] = (Capability.PLATFORM_SETUP,),
    relevant_library_ids: tuple[str, ...] = ("L001",),
    expected_blocking: tuple[GateName, ...] = (),
) -> EvalCase:
    return EvalCase(
        id=case_id,
        category=category,  # type: ignore[arg-type]
        brief_path=REPO_ROOT / "eval" / "briefs" / "eval-01.json",
        fault=None,
        expected_outcome=expected_outcome,
        expected_retrieval_mode=expected_mode,
        deadline_s=60.0,
        required_capabilities=required_capabilities,
        relevant_library_ids=relevant_library_ids,
        expected_blocking_reasons=expected_blocking,
    )


def _sample_view(
    *,
    status: str = "awaiting_review",
    mode: str = "vector",
    similar_ids: list[str] | None = None,
    attempts: list[dict[str, Any]] | None = None,
    blocking_failed: list[str] | None = None,
    advisory_failed: list[str] | None = None,
    with_proposal: bool = True,
) -> dict[str, Any]:
    gates = []
    for g in blocking_failed or []:
        gates.append({"gate": g, "tier": "blocking", "passed": False, "details": []})
    for g in advisory_failed or []:
        gates.append({"gate": g, "tier": "advisory", "passed": False, "details": []})
    proposal = (
        {
            "version": 1,
            "proposal": {
                "scope_items": [
                    {"title": "Platform setup", "description": "Store configuration and checkout"}
                ],
                "line_items": [{"description": "Store configuration"}],
            },
        }
        if with_proposal
        else None
    )
    return {
        "status": status,
        "retrieval_mode": mode,
        "similar_proposals": [
            {"id": i} for i in (similar_ids if similar_ids is not None else ["L001"])
        ],
        "attempts": attempts
        if attempts is not None
        else [{"attempt": 1, "valid": True, "errors": []}],
        "gate_results": gates,
        "proposal": proposal,
    }


def _ledger(costs: list[str | None]) -> dict[str, Any]:
    return {
        "llm_calls": [
            {
                "provider": "mock",
                "requested_model": "mock-composer",
                "response_model": "mock-composer",
                "cost_usd": cost,
            }
            for cost in costs
        ]
    }


def test_committed_manifest_and_thresholds_are_valid() -> None:
    cases = load_manifest(DEFAULT_MANIFEST)
    clean = [c for c in cases if c.category == "clean"]
    fault = [c for c in cases if c.category == "fault"]
    assert len(clean) == 10
    assert len(fault) == 4
    valid_lib_ids = {f"L{i:03d}" for i in range(1, 26)}
    for case in cases:
        assert set(case.relevant_library_ids) <= valid_lib_ids
    thresholds = load_thresholds(DEFAULT_THRESHOLDS)
    assert "min_outcome_match" in thresholds.clean
    assert "min_outcome_match" in thresholds.fault
    failing = load_thresholds(REPO_ROOT / "eval" / "thresholds.failing.toml")
    assert failing.fault["min_schema_valid_first_attempt"] >= 0.99


def test_denominators_timeouts_and_unknown_cost_are_handled_honestly() -> None:
    c_ok = _make_case("c1", relevant_library_ids=("L001",))
    c_no_lib = _make_case("c2", relevant_library_ids=(), required_capabilities=())
    c_timeout = _make_case("c3", relevant_library_ids=("L002",))

    r1 = build_case_result(
        c_ok,
        run_id="1",
        view=_sample_view(),
        ledger=_ledger(["0.00"]),
        latency_ms=100,
        timed_out=False,
    )
    r2 = build_case_result(
        c_no_lib,
        run_id="2",
        view=_sample_view(similar_ids=[], advisory_failed=["hours_in_library_range"]),
        ledger=_ledger([None]),
        latency_ms=300,
        timed_out=False,
    )
    r3 = build_case_result(
        c_timeout, run_id="3", view=None, ledger=None, latency_ms=None, timed_out=True
    )

    summary = summarize_category("clean", [r1, r2, r3])
    assert summary.planned == 3
    assert summary.completed == 2
    assert summary.timeouts == 1
    # Unknown cost on r2 means aggregate mean cost MUST be None (never 0).
    assert summary.unknown_cost_cases == 1
    assert summary.mean_llm_cost_usd is None
    # Latency excludes timeouts.
    assert summary.mean_latency_ms == 200.0
    assert summary.p95_latency_ms == 300.0
    # Empty relevant_library_ids excluded from eligible denominator, preserved in planned.
    hit = summary.metrics["retrieval_hit_rate"]
    assert (hit.observed, hit.eligible, hit.planned) == (1, 2, 3)


def test_live_mode_marks_fault_cases_not_applicable_and_skips_fault_thresholds() -> None:
    clean_case = _make_case("c1")
    fault_case = _make_case("f1", category="fault")
    r_clean = build_case_result(
        clean_case,
        run_id="1",
        view=_sample_view(),
        ledger=_ledger(["0.012"]),
        latency_ms=500,
        timed_out=False,
    )
    r_fault = build_case_result(
        fault_case,
        run_id=None,
        view=None,
        ledger=None,
        latency_ms=None,
        timed_out=False,
        not_applicable=True,
    )
    summaries = {
        "clean": summarize_category("clean", [r_clean]),
        "fault": summarize_category("fault", [r_fault]),
    }
    assert summaries["fault"].not_applicable == 1
    assert summaries["fault"].metrics["outcome_match"].eligible == 0
    assert evaluate_thresholds(summaries, load_thresholds(DEFAULT_THRESHOLDS), mode="live") == []


def test_check_report_cli_fails_on_deliberately_strict_threshold_fixture(tmp_path: Path) -> None:
    clean_case = _make_case("c1")
    fault_case = _make_case("f1", category="fault")
    r_clean = build_case_result(
        clean_case,
        run_id="1",
        view=_sample_view(),
        ledger=_ledger(["0.0"]),
        latency_ms=100,
        timed_out=False,
    )
    r_fault = build_case_result(
        fault_case,
        run_id="2",
        view=_sample_view(
            attempts=[
                {"attempt": 1, "valid": False, "errors": ["bad json"]},
                {"attempt": 2, "valid": True, "errors": []},
            ]
        ),
        ledger=_ledger(["0.0", "0.0"]),
        latency_ms=120,
        timed_out=False,
    )
    from dataclasses import asdict

    report = {
        "timestamp": "20261220T000000Z",
        "meta": {
            "mode": "mock",
            "providers": ["mock"],
            "requested_models": ["mock-composer"],
            "response_models": ["mock-composer"],
            "embedding_model": "BAAI/bge-small-en-v1.5",
            "embedding_revision": "aa8f8b060edb00e03bfdd08813a2949946c8ba55",
            "corpus_version": "abc123",
            "app_version": "dev",
        },
        "summaries": {
            "clean": asdict(summarize_category("clean", [r_clean])),
            "fault": asdict(summarize_category("fault", [r_fault])),
        },
        "cases": [asdict(r_clean), asdict(r_fault)],
    }
    md = render_markdown(report)
    assert "BAAI/bge-small-en-v1.5" in md
    assert "mock-composer" in md
    assert "abc123" in md

    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    assert main(["--check-report", str(report_path), "--thresholds", str(DEFAULT_THRESHOLDS)]) == 0
    assert (
        main(
            [
                "--check-report",
                str(report_path),
                "--thresholds",
                str(REPO_ROOT / "eval" / "thresholds.failing.toml"),
            ]
        )
        == 1
    )
