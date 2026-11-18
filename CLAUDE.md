# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Spec: `BRIEF.md`. Plan: `plans/261117-k7q2-proposal-agent-demo/plan.md` (phases P0-P9, contracts CC1-CC7). Decisions: `docs/decisions.md`.
Work goes phase by phase; the owner reviews each phase before the next starts.

<!-- docs-layer begin (managed by /docs-init - edit outside markers only) -->
## Docs (cohesion layer)
Before a multi-file task: Read docs/codebase-summary.md.
Docs stale relative to code: say so clearly, suggest /docs-update.
<!-- docs-layer end -->

## Rules for shipped files

- 100% synthetic data: no real company, client or person names, no employer code or data.
- Keys only in the gitignored `.env`; commit `.env.example` only.
- English only. Plain hyphen, never an em dash. No emoji. No hype words (list in `.claude/hooks/style-scan.cjs`).
- A backslash-u escape typed into a tool parameter is decoded into the literal character; when source must mention an em dash or emoji, build it at runtime (`chr(0x2014)`) or fix the file afterwards.
- Mock mode stays free and keyless: `docker compose up` plus one click must work on a clean clone with no `.env`.

## Commands

```bash
sh scripts/setup-hooks.sh                 # once per clone: gitleaks pre-commit shim in .git/hooks
docker compose up --wait                  # full stack, mock mode, http://127.0.0.1:8080
sh scripts/compose-smoke.sh --down        # stack + health + proxy allow/deny checks (~3 min cold)
cd backend && uv run pytest -q tests/unit/test_config.py   # one file; also ruff check, ruff format --check, mypy
cd frontend && npm run lint && npm run typecheck && npm test
node --test scripts/tests/checks.test.cjs # style and denylist checks on seeded input
node scripts/style-check.cjs && node scripts/denylist-check.cjs   # what CI runs over tracked files
cd spikes && uv run pytest -v -rs         # P0 spikes (Docker); -m live needs keys in ../.env
```
The style and denylist checks read `git ls-files`, so stage new files before running them.

## Architecture

Compose services: `db` (pgvector Postgres), `api` (FastAPI, the only process that executes graph runs), `web` (nginx + React UI), `mock-integrations` (Jira-like REST + CRM webhook).
Graph: `intake -> retrieve -> draft -> validate (max 3) -> gates -> review (interrupt) -> apply_edits -> gates -> create_tasks`.

Easy to break:
- Gates have two tiers: blocking must be fixed by the reviewer; advisory can be approved over only with `advisory_override`.
- Totals are recomputed server-side in `Decimal`, half-up to 2 places; the reviewer edit model has no totals (CC3).
- The `review` node holds only `interrupt()`: LangGraph re-runs the interrupted node from its top on resume (ADR-001).
- The model fills a plain-typed DTO; the domain model converts and validates it (ADR-005).
- CrewAI runs in a worker thread and reaches the async provider through `asyncio.run_coroutine_threadsafe`; agents need `max_retry_limit=0` (CrewAI otherwise re-runs a task after any error); this pins `openai<3` (ADR-004).
- The Anthropic SDK uses `httpx2`, not `httpx`, for custom clients and mock transports.
- Async psycopg needs a `SelectorEventLoop` on a Windows host (decisions.md, Windows note).

## Harness

- `.claude/hooks/style-scan.cjs` (PostToolUse on Write/Edit) flags secrets, em dashes, emoji and hype words; the git pre-commit hook (`scripts/hooks/pre-commit`, gitleaks with `.gitleaks.toml`) is the real secret gate.
- `setup-hooks.sh` never changes `core.hooksPath`; a machine-wide hooks dir must delegate to `.git/hooks/pre-commit`.
- The employer and real-name denylist is a gitignored `.denylist` locally and the `DENYLIST` Actions secret in CI.
