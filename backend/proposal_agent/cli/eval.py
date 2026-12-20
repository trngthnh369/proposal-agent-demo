"""HTTP evaluation runner and threshold gate for proposal-agent-demo (P9).

Drives every case through the HTTP API so the API remains the single graph executor (CC1).
Separates clean-quality and fault-recovery metrics, reports planned/eligible/observed counts
for every metric, records unknown LLM costs as unknown (never 0), and enforces explicit
thresholds from `eval/thresholds.toml`.
"""

from __future__ import annotations

import argparse
import json
import math
import time
import tomllib
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import httpx

from proposal_agent.domain.schemas import Capability, Fault, GateName, RetrievalMode

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_MANIFEST = REPO_ROOT / "eval" / "manifest.toml"
DEFAULT_THRESHOLDS = REPO_ROOT / "eval" / "thresholds.toml"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "eval" / "reports"
DEFAULT_BASE_URL = "http://127.0.0.1:8080"

VALID_CATEGORIES = frozenset({"clean", "fault"})
VALID_OUTCOMES = frozenset({"reaches_review", "blocked_at_review", "failed"})
STOP_STATUSES = frozenset({"awaiting_review", "completed", "rejected", "failed", "delivery_failed"})

# Keyword cues checked across scope titles/descriptions and line descriptions so coverage
# works for both mock and live model outputs.
CAPABILITY_KEYWORDS: dict[Capability, tuple[str, ...]] = {
    Capability.PLATFORM_SETUP: ("platform setup", "store configuration", "checkout", "catalog"),
    Capability.DATA_MIGRATION: ("data migration", "migration", "import", "product and category"),
    Capability.THEME_BUILD: ("theme", "storefront", "responsive", "design"),
    Capability.ERP_INTEGRATION: ("erp",),
    Capability.CRM_INTEGRATION: ("crm",),
    Capability.PIM_INTEGRATION: ("pim",),
    Capability.PAYMENT_INTEGRATION: ("payment", "gateway"),
    Capability.SHIPPING_INTEGRATION: ("shipping", "fulfilment", "fulfillment"),
    Capability.SEO_MIGRATION: ("seo", "redirect", "metadata"),
    Capability.QA: ("qa", "quality assurance", "testing", "uat"),
    Capability.PROJECT_MANAGEMENT: ("project management", "reporting", "launch coordination"),
}

THRESHOLD_MIN_METRICS = (
    "outcome_match",
    "schema_valid_first_attempt",
    "schema_valid_after_retries",
    "blocking_gate_pass",
    "retrieval_hit_rate",
    "capability_coverage",
    "retrieval_mode_match",
)


@dataclass(frozen=True)
class EvalCase:
    id: str
    category: Literal["clean", "fault"]
    brief_path: Path
    fault: Fault | None
    expected_outcome: str
    expected_retrieval_mode: RetrievalMode
    deadline_s: float
    required_capabilities: tuple[Capability, ...]
    relevant_library_ids: tuple[str, ...]
    expected_blocking_reasons: tuple[GateName, ...]


@dataclass(frozen=True)
class CaseResult:
    id: str
    category: Literal["clean", "fault"]
    run_id: str | None
    status: str
    expected_outcome: str
    observed_outcome: str
    outcome_match: bool | None
    expected_retrieval_mode: str
    observed_retrieval_mode: str | None
    retrieval_mode_match: bool | None
    schema_valid_first_attempt: bool | None
    schema_valid_after_retries: bool | None
    blocking_gate_pass: bool | None
    has_advisory_flag: bool | None
    failed_blocking_gates: list[str]
    retrieved_ids: list[str]
    retrieval_hit: bool | None
    capability_coverage: float | None
    latency_ms: int | None
    llm_cost_usd: float | None
    cost_unknown: bool
    providers: list[str]
    requested_models: list[str]
    response_models: list[str]


@dataclass(frozen=True)
class MetricRatio:
    observed: int
    eligible: int
    planned: int
    value: float | None


@dataclass(frozen=True)
class CategorySummary:
    category: str
    planned: int
    not_applicable: int
    completed: int
    timeouts: int
    metrics: dict[str, MetricRatio]
    mean_latency_ms: float | None
    p95_latency_ms: float | None
    mean_llm_cost_usd: float | None
    unknown_cost_cases: int


@dataclass(frozen=True)
class ThresholdConfig:
    clean: dict[str, float]
    fault: dict[str, float]


def load_manifest(path: Path) -> list[EvalCase]:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"manifest {path} must define a non-empty [[cases]] list")
    base_dir = path.parent
    cases: list[EvalCase] = []
    seen_ids: set[str] = set()
    for entry in raw_cases:
        case_id = str(entry["id"])
        if case_id in seen_ids:
            raise ValueError(f"duplicate case id: {case_id}")
        seen_ids.add(case_id)
        category = str(entry["category"])
        if category not in VALID_CATEGORIES:
            raise ValueError(f"case {case_id}: invalid category {category!r}")
        expected_outcome = str(entry["expected_outcome"])
        if expected_outcome not in VALID_OUTCOMES:
            raise ValueError(f"case {case_id}: invalid expected_outcome {expected_outcome!r}")
        brief_path = (base_dir / str(entry["brief"])).resolve()
        if not brief_path.is_file():
            raise ValueError(f"case {case_id}: brief file missing: {brief_path}")
        raw_fault = entry.get("fault")
        fault = Fault(str(raw_fault)) if raw_fault is not None else None
        if category == "clean" and fault is not None:
            raise ValueError(f"case {case_id}: clean case must not set fault")
        if category == "fault" and fault is None:
            raise ValueError(f"case {case_id}: fault case must set fault")
        deadline_s = float(entry.get("deadline_s", 60.0))
        if deadline_s <= 0:
            raise ValueError(f"case {case_id}: deadline_s must be > 0")
        cases.append(
            EvalCase(
                id=case_id,
                category=category,  # type: ignore[arg-type]
                brief_path=brief_path,
                fault=fault,
                expected_outcome=expected_outcome,
                expected_retrieval_mode=RetrievalMode(str(entry["expected_retrieval_mode"])),
                deadline_s=deadline_s,
                required_capabilities=tuple(
                    Capability(str(c)) for c in entry.get("required_capabilities", ())
                ),
                relevant_library_ids=tuple(str(i) for i in entry.get("relevant_library_ids", ())),
                expected_blocking_reasons=tuple(
                    GateName(str(g)) for g in entry.get("expected_blocking_reasons", ())
                ),
            )
        )
    return cases


def load_thresholds(path: Path) -> ThresholdConfig:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    clean = {str(k): float(v) for k, v in dict(raw.get("clean", {})).items()}
    fault = {str(k): float(v) for k, v in dict(raw.get("fault", {})).items()}
    return ThresholdConfig(clean=clean, fault=fault)


def _brief_text(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    return str(data["text"])


def observed_outcome(view: dict[str, Any], *, timed_out: bool) -> str:
    if timed_out:
        return "timeout"
    status = str(view.get("status", ""))
    if status == "failed":
        return "failed"
    if status == "awaiting_review":
        gates = view.get("gate_results") or []
        if any(g.get("tier") == "blocking" and not g.get("passed") for g in gates):
            return "blocked_at_review"
        return "reaches_review"
    return status


def compute_capability_coverage(
    proposal_view: dict[str, Any] | None,
    required: Sequence[Capability],
) -> float | None:
    if not required:
        return None
    if proposal_view is None:
        return 0.0
    proposal = proposal_view.get("proposal") or {}
    parts: list[str] = []
    for scope in proposal.get("scope_items") or []:
        parts.append(str(scope.get("title", "")))
        parts.append(str(scope.get("description", "")))
    for line in proposal.get("line_items") or []:
        parts.append(str(line.get("description", "")))
    haystack = " ".join(parts).lower()
    matched = sum(
        1 for cap in required if any(keyword in haystack for keyword in CAPABILITY_KEYWORDS[cap])
    )
    return matched / len(required)


def _extract_llm_cost(ledger: dict[str, Any] | None) -> tuple[float | None, bool]:
    """Sum LLM call costs; return (None, True) if any call has unknown cost."""
    if ledger is None:
        return None, True
    llm_calls = ledger.get("llm_calls") or []
    if not llm_calls:
        return None, True
    total = Decimal("0")
    for call in llm_calls:
        raw_cost = call.get("cost_usd")
        if raw_cost is None:
            return None, True
        try:
            total += Decimal(str(raw_cost))
        except InvalidOperation:
            return None, True
    return float(total), False


def _extract_models(ledger: dict[str, Any] | None) -> tuple[list[str], list[str], list[str]]:
    if ledger is None:
        return [], [], []
    llm_calls = ledger.get("llm_calls") or []
    providers = sorted({str(c["provider"]) for c in llm_calls if c.get("provider")})
    requested = sorted({str(c["requested_model"]) for c in llm_calls if c.get("requested_model")})
    response = sorted({str(c["response_model"]) for c in llm_calls if c.get("response_model")})
    return providers, requested, response


def build_case_result(
    case: EvalCase,
    *,
    run_id: str | None,
    view: dict[str, Any] | None,
    ledger: dict[str, Any] | None,
    latency_ms: int | None,
    timed_out: bool,
    not_applicable: bool = False,
) -> CaseResult:
    if not_applicable:
        return CaseResult(
            id=case.id,
            category=case.category,
            run_id=None,
            status="not_applicable",
            expected_outcome=case.expected_outcome,
            observed_outcome="not_applicable",
            outcome_match=None,
            expected_retrieval_mode=case.expected_retrieval_mode.value,
            observed_retrieval_mode=None,
            retrieval_mode_match=None,
            schema_valid_first_attempt=None,
            schema_valid_after_retries=None,
            blocking_gate_pass=None,
            has_advisory_flag=None,
            failed_blocking_gates=[],
            retrieved_ids=[],
            retrieval_hit=None,
            capability_coverage=None,
            latency_ms=None,
            llm_cost_usd=None,
            cost_unknown=False,
            providers=[],
            requested_models=[],
            response_models=[],
        )

    if timed_out or view is None:
        return CaseResult(
            id=case.id,
            category=case.category,
            run_id=run_id,
            status="timeout",
            expected_outcome=case.expected_outcome,
            observed_outcome="timeout",
            outcome_match=False,
            expected_retrieval_mode=case.expected_retrieval_mode.value,
            observed_retrieval_mode=None,
            retrieval_mode_match=False,
            schema_valid_first_attempt=None,
            schema_valid_after_retries=None,
            blocking_gate_pass=None,
            has_advisory_flag=None,
            failed_blocking_gates=[],
            retrieved_ids=[],
            retrieval_hit=False if case.relevant_library_ids else None,
            capability_coverage=0.0 if case.required_capabilities else None,
            latency_ms=None,
            llm_cost_usd=None,
            cost_unknown=True,
            providers=[],
            requested_models=[],
            response_models=[],
        )

    obs_outcome = observed_outcome(view, timed_out=False)
    gates = view.get("gate_results") or []
    failed_blocking = [
        str(g["gate"]) for g in gates if g.get("tier") == "blocking" and not g.get("passed")
    ]
    expected_blocking = {g.value for g in case.expected_blocking_reasons}
    outcome_ok = obs_outcome == case.expected_outcome and expected_blocking.issubset(
        set(failed_blocking)
    )

    attempts = view.get("attempts") or []
    first_valid = any(a.get("attempt") == 1 and bool(a.get("valid")) for a in attempts)
    any_valid = any(bool(a.get("valid")) for a in attempts)

    proposal_view = view.get("proposal")
    blocking_ok: bool | None = None
    if proposal_view is not None and case.expected_outcome == "reaches_review":
        blocking_ok = not failed_blocking
    advisory_flag: bool | None = None
    if proposal_view is not None:
        advisory_flag = any(g.get("tier") == "advisory" and not g.get("passed") for g in gates)

    obs_mode = view.get("retrieval_mode")
    mode_ok = str(obs_mode) == case.expected_retrieval_mode.value if obs_mode is not None else False

    retrieved_ids = [str(s["id"]) for s in (view.get("similar_proposals") or []) if s.get("id")]
    retrieval_hit: bool | None = None
    if case.relevant_library_ids:
        retrieval_hit = bool(set(retrieved_ids) & set(case.relevant_library_ids))

    coverage = compute_capability_coverage(proposal_view, case.required_capabilities)
    cost_usd, cost_unknown = _extract_llm_cost(ledger)
    providers, requested, response = _extract_models(ledger)

    return CaseResult(
        id=case.id,
        category=case.category,
        run_id=run_id,
        status=str(view.get("status", "")),
        expected_outcome=case.expected_outcome,
        observed_outcome=obs_outcome,
        outcome_match=outcome_ok,
        expected_retrieval_mode=case.expected_retrieval_mode.value,
        observed_retrieval_mode=str(obs_mode) if obs_mode is not None else None,
        retrieval_mode_match=mode_ok,
        schema_valid_first_attempt=first_valid if attempts else None,
        schema_valid_after_retries=any_valid if attempts else None,
        blocking_gate_pass=blocking_ok,
        has_advisory_flag=advisory_flag,
        failed_blocking_gates=failed_blocking,
        retrieved_ids=retrieved_ids,
        retrieval_hit=retrieval_hit,
        capability_coverage=coverage,
        latency_ms=latency_ms,
        llm_cost_usd=cost_usd,
        cost_unknown=cost_unknown,
        providers=providers,
        requested_models=requested,
        response_models=response,
    )


def _bool_ratio(values: list[bool | None], planned: int) -> MetricRatio:
    eligible_vals = [v for v in values if v is not None]
    eligible = len(eligible_vals)
    observed = sum(1 for v in eligible_vals if v)
    return MetricRatio(
        observed=observed,
        eligible=eligible,
        planned=planned,
        value=(observed / eligible) if eligible else None,
    )


def _avg_ratio(values: list[float | None], planned: int) -> MetricRatio:
    eligible_vals = [v for v in values if v is not None]
    eligible = len(eligible_vals)
    if not eligible:
        return MetricRatio(observed=0, eligible=0, planned=planned, value=None)
    return MetricRatio(
        observed=eligible,
        eligible=eligible,
        planned=planned,
        value=sum(eligible_vals) / eligible,
    )


def _p95(values: list[int]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def summarize_category(category: str, results: list[CaseResult]) -> CategorySummary:
    planned = len(results)
    not_applicable = sum(1 for r in results if r.status == "not_applicable")
    timeouts = sum(1 for r in results if r.status == "timeout")
    completed = [r for r in results if r.status not in ("not_applicable", "timeout")]

    latencies = [r.latency_ms for r in completed if r.latency_ms is not None]
    mean_latency = (sum(latencies) / len(latencies)) if latencies else None
    p95_latency = _p95(latencies)

    unknown_cost_cases = sum(1 for r in completed if r.cost_unknown)
    known_costs = [r.llm_cost_usd for r in completed if r.llm_cost_usd is not None]
    mean_cost: float | None = None
    if completed and unknown_cost_cases == 0 and len(known_costs) == len(completed):
        mean_cost = sum(known_costs) / len(known_costs)

    metrics = {
        "outcome_match": _bool_ratio([r.outcome_match for r in results], planned),
        "schema_valid_first_attempt": _bool_ratio(
            [r.schema_valid_first_attempt for r in results], planned
        ),
        "schema_valid_after_retries": _bool_ratio(
            [r.schema_valid_after_retries for r in results], planned
        ),
        "blocking_gate_pass": _bool_ratio([r.blocking_gate_pass for r in results], planned),
        "advisory_flag_rate": _bool_ratio([r.has_advisory_flag for r in results], planned),
        "retrieval_hit_rate": _bool_ratio([r.retrieval_hit for r in results], planned),
        "capability_coverage": _avg_ratio([r.capability_coverage for r in results], planned),
        "retrieval_mode_match": _bool_ratio([r.retrieval_mode_match for r in results], planned),
    }

    return CategorySummary(
        category=category,
        planned=planned,
        not_applicable=not_applicable,
        completed=len(completed),
        timeouts=timeouts,
        metrics=metrics,
        mean_latency_ms=mean_latency,
        p95_latency_ms=p95_latency,
        mean_llm_cost_usd=mean_cost,
        unknown_cost_cases=unknown_cost_cases,
    )


def evaluate_thresholds(
    summaries: dict[str, CategorySummary],
    thresholds: ThresholdConfig,
    *,
    mode: str,
) -> list[str]:
    violations: list[str] = []
    checks: list[tuple[str, dict[str, float]]] = [("clean", thresholds.clean)]
    if mode == "mock":
        checks.append(("fault", thresholds.fault))
    for category, rules in checks:
        summary = summaries.get(category)
        if summary is None:
            violations.append(f"{category}: missing summary")
            continue
        if "max_timeouts" in rules and summary.timeouts > rules["max_timeouts"]:
            violations.append(
                f"{category}.timeouts={summary.timeouts} exceeds "
                f"max_timeouts={rules['max_timeouts']:.0f}"
            )
        for metric_name in THRESHOLD_MIN_METRICS:
            key = f"min_{metric_name}"
            if key not in rules:
                continue
            ratio = summary.metrics.get(metric_name)
            min_val = rules[key]
            if ratio is None or ratio.value is None:
                violations.append(
                    f"{category}.{metric_name} has no eligible cases (min {min_val:.2f})"
                )
            elif ratio.value < min_val:
                violations.append(
                    f"{category}.{metric_name}={ratio.value:.3f} "
                    f"({ratio.observed}/{ratio.eligible}) below min {min_val:.2f}"
                )
    return violations


def _fmt_ratio(ratio: MetricRatio) -> str:
    if ratio.value is None:
        return f"n/a (0/{ratio.eligible}, planned {ratio.planned})"
    return f"{ratio.value:.3f} ({ratio.observed}/{ratio.eligible}, planned {ratio.planned})"


def render_markdown(report: dict[str, Any]) -> str:
    meta = report["meta"]
    lines = [
        f"# Eval report ({meta['mode']})",
        "",
        f"- Timestamp: `{report['timestamp']}`",
        f"- Mode: `{meta['mode']}`",
        f"- Providers: `{', '.join(meta['providers']) or 'none'}`",
        f"- Requested models: `{', '.join(meta['requested_models']) or 'none'}`",
        f"- Response models: `{', '.join(meta['response_models']) or 'none'}`",
        f"- Embedding model: `{meta['embedding_model']}@{meta['embedding_revision']}`",
        f"- Corpus version: `{meta['corpus_version']}`",
        f"- App version: `{meta['app_version']}`",
        "",
    ]
    for category in ("clean", "fault"):
        s = report["summaries"][category]
        cost_str = "unknown" if s["mean_llm_cost_usd"] is None else f"${s['mean_llm_cost_usd']:.6f}"
        mean_lat = "n/a" if s["mean_latency_ms"] is None else f"{s['mean_latency_ms']:.1f} ms"
        p95_lat = "n/a" if s["p95_latency_ms"] is None else f"{s['p95_latency_ms']:.1f} ms"
        lines.extend(
            [
                f"## {category.capitalize()} cases",
                "",
                f"Planned: `{s['planned']}` | Completed: `{s['completed']}` | "
                f"Timeouts: `{s['timeouts']}` | Not applicable: `{s['not_applicable']}` | "
                f"Unknown cost cases: `{s['unknown_cost_cases']}`",
                "",
                "| Metric | Value (observed/eligible, planned) |",
                "|---|---|",
            ]
        )
        for name, raw_ratio in s["metrics"].items():
            ratio = MetricRatio(**raw_ratio)
            lines.append(f"| `{name}` | {_fmt_ratio(ratio)} |")
        lines.extend(
            [
                f"| `mean_latency_ms` | {mean_lat} (over {s['completed']} completed) |",
                f"| `p95_latency_ms` | {p95_lat} (over {s['completed']} completed) |",
                f"| `mean_llm_cost_usd` | {cost_str} |",
                "",
            ]
        )
    lines.extend(
        [
            "## Per-case results",
            "",
            "| Case | Category | Expected | Observed | Mode | Retrieval hit "
            "| Cap. cov. | Latency | Cost |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for r in report["cases"]:
        lat = "n/a" if r["latency_ms"] is None else f"{r['latency_ms']} ms"
        cost = (
            "unknown"
            if r["cost_unknown"]
            else ("n/a" if r["llm_cost_usd"] is None else f"${r['llm_cost_usd']:.6f}")
        )
        cov = "n/a" if r["capability_coverage"] is None else f"{r['capability_coverage']:.2f}"
        hit = "n/a" if r["retrieval_hit"] is None else str(r["retrieval_hit"])
        mode = f"{r['observed_retrieval_mode'] or 'none'} (want {r['expected_retrieval_mode']})"
        lines.append(
            f"| `{r['id']}` | {r['category']} | {r['expected_outcome']} | "
            f"{r['observed_outcome']} | {mode} | {hit} | {cov} | {lat} | {cost} |"
        )
    return "\n".join(lines) + "\n"


def _summary_from_dict(raw: dict[str, Any]) -> CategorySummary:
    return CategorySummary(
        category=str(raw["category"]),
        planned=int(raw["planned"]),
        not_applicable=int(raw["not_applicable"]),
        completed=int(raw["completed"]),
        timeouts=int(raw["timeouts"]),
        metrics={k: MetricRatio(**v) for k, v in dict(raw["metrics"]).items()},
        mean_latency_ms=raw["mean_latency_ms"],
        p95_latency_ms=raw["p95_latency_ms"],
        mean_llm_cost_usd=raw["mean_llm_cost_usd"],
        unknown_cost_cases=int(raw["unknown_cost_cases"]),
    )


def run_eval(
    *,
    base_url: str,
    manifest_path: Path,
    output_dir: Path,
    poll_s: float = 0.5,
) -> dict[str, Any]:
    cases = load_manifest(manifest_path)
    results: list[CaseResult] = []
    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        meta_res = client.get("/api/meta")
        meta_res.raise_for_status()
        api_meta = dict(meta_res.json())
        mode = str(api_meta["mode"])

        for case in cases:
            if mode == "live" and case.category == "fault":
                results.append(
                    build_case_result(
                        case,
                        run_id=None,
                        view=None,
                        ledger=None,
                        latency_ms=None,
                        timed_out=False,
                        not_applicable=True,
                    )
                )
                continue
            payload: dict[str, Any] = {"brief": _brief_text(case.brief_path)}
            if case.fault is not None:
                payload["fault"] = case.fault.value
            started = time.monotonic()
            create_res = client.post("/api/runs", json=payload)
            create_res.raise_for_status()
            run_id = str(create_res.json()["run_id"])
            deadline = started + case.deadline_s
            view: dict[str, Any] | None = None
            timed_out = True
            while time.monotonic() < deadline:
                get_res = client.get(f"/api/runs/{run_id}")
                get_res.raise_for_status()
                view = dict(get_res.json())
                if view.get("status") in STOP_STATUSES:
                    timed_out = False
                    break
                time.sleep(poll_s)
            latency_ms = int((time.monotonic() - started) * 1000) if not timed_out else None
            ledger: dict[str, Any] | None = None
            if not timed_out:
                ledger_res = client.get(f"/api/runs/{run_id}/ledger")
                if ledger_res.status_code == 200:
                    ledger = dict(ledger_res.json())
            results.append(
                build_case_result(
                    case,
                    run_id=run_id,
                    view=view,
                    ledger=ledger,
                    latency_ms=latency_ms,
                    timed_out=timed_out,
                )
            )

    clean_results = [r for r in results if r.category == "clean"]
    fault_results = [r for r in results if r.category == "fault"]
    summaries = {
        "clean": summarize_category("clean", clean_results),
        "fault": summarize_category("fault", fault_results),
    }
    providers = sorted({p for r in results for p in r.providers})
    requested_models = sorted({m for r in results for m in r.requested_models})
    response_models = sorted({m for r in results for m in r.response_models})
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report = {
        "timestamp": timestamp,
        "meta": {
            "mode": mode,
            "providers": providers,
            "requested_models": requested_models,
            "response_models": response_models,
            "embedding_model": api_meta["embedding_model"],
            "embedding_revision": api_meta["embedding_revision"],
            "corpus_version": api_meta["corpus_version"],
            "app_version": api_meta["app_version"],
        },
        "summaries": {k: asdict(v) for k, v in summaries.items()},
        "cases": [asdict(r) for r in results],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{timestamp}-{mode}"
    (output_dir / f"{stem}.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (output_dir / f"{stem}.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run or check the proposal-agent HTTP eval.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--check-report", type=Path, default=None)
    args = parser.parse_args(argv)

    thresholds = load_thresholds(args.thresholds)
    if args.check_report is not None:
        report = json.loads(args.check_report.read_text(encoding="utf-8"))
    else:
        report = run_eval(
            base_url=args.base_url,
            manifest_path=args.manifest,
            output_dir=args.output_dir,
        )
    print(render_markdown(report))
    summaries = {k: _summary_from_dict(v) for k, v in report["summaries"].items()}
    mode = str(report["meta"]["mode"])
    violations = evaluate_thresholds(summaries, thresholds, mode=mode)
    if violations:
        print("THRESHOLD FAILURES:")
        for line in violations:
            print(f"- {line}")
        return 1
    print("All eval thresholds passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
