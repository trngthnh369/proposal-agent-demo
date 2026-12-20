# eval

The 10 synthetic eval briefs in `briefs/` landed in P2 and are frozen; they are **not**
embedded by the P3 seed and do not take part in threshold measurement.
Retrieval threshold measurement in P3 uses a separate set of probe briefs under
`data/briefs/probes/` so the eval briefs stay unseen by the system that is later evaluated.

## Files

- `manifest.toml`: 10 `clean` cases (`eval-01`..`eval-10`) and 4 mock-only `fault` cases with
  independently authored expectations (outcome, retrieval mode, deadline, required capabilities,
  relevant library ids, expected blocking gates).
- `thresholds.toml`: explicit minimum/maximum gates enforced by CI.
- `thresholds.failing.toml`: deliberately strict fixture proving the CI gate exits non-zero on
  regression.
- `reports/`: generated `<timestamp>-<mode>.json` and `.md` reports.

## Running the eval

With the compose stack running (`docker compose up --build --wait`):

```sh
uv run --project backend python -m proposal_agent.cli.eval
```

The runner drives every case through the HTTP API (CC1: single executor) and exits `0` when all
thresholds pass or `1` when any threshold fails.

Useful flags:

- `--base-url http://127.0.0.1:8080`
- `--manifest eval/manifest.toml`
- `--thresholds eval/thresholds.toml`
- `--output-dir eval/reports`
- `--check-report eval/reports/<timestamp>-<mode>.json` (re-check a saved JSON report without
  re-running the stack)

## Reading and comparing reports

- Every report records `mode`, `providers`, `requested_models`, `response_models`,
  `embedding_model`, `embedding_revision`, `corpus_version`, and `app_version` from `/api/meta`
  and the ledger.
- Clean-quality and fault-recovery cases appear in separate tables. In `live` mode, fault cases
  are recorded as `not_applicable` with their own denominator and skipped by threshold checks.
- Every metric prints `value (observed/eligible, planned)` so no case is dropped silently.
- Timeouts are counted separately and excluded from mean/p95 latency over completed cases.
- Any unknown LLM call cost (`cost_usd = null`) marks the run cost `unknown` and prints
  `unknown` instead of `0`.

## Anti-tautology and regression checks

CI (`.github/workflows/eval.yml`) runs two negative checks on every push:

1. Re-checks the generated report against `eval/thresholds.failing.toml` and asserts exit non-zero.
2. Recreates `api` with `scripts/compose.eval-baseline.yml` (`RETRIEVAL_FORCE_MODE=catalog_baseline`)
   and asserts eval exits non-zero because retrieval expectations fail.

The `.claude/skills/run-eval` shortcut is added by the owner session after P9.
