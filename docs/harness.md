# AI coding harness

This repository was built with an AI coding harness designed so conventions, secret hygiene, and runtime invariants are enforced by tools and CI gates instead of relying on prompts or memory.

## Components

| Layer | Files | Purpose |
|---|---|---|
| Project contract | [CLAUDE.md](../CLAUDE.md) | Concise specification map, rules for shipped files, exact commands, and invariants that are easy to break (single status writer, review-only `interrupt()`, server-side `Decimal` totals, pinned embedding revision). |
| Project skill | [.claude/skills/add-gate/SKILL.md](../.claude/skills/add-gate/SKILL.md) | Step-by-step recipe for adding a new quality gate (tier choice, pure function contract, registration, normal-validation tests, and clean-sample regression check). |
| Editor PostToolUse hook | [.claude/settings.json](../.claude/settings.json), [.claude/hooks/style-scan.cjs](../.claude/hooks/style-scan.cjs) | Runs on every `Write`, `Edit`, and `MultiEdit`. Flags API key shapes, em dashes, emoji, and hype words immediately before files reach git. |
| Git pre-commit secret gate | [scripts/setup-hooks.sh](../scripts/setup-hooks.sh), [scripts/hooks/pre-commit](../scripts/hooks/pre-commit), [.gitleaks.toml](../.gitleaks.toml) | Installs a local shim in `.git/hooks/pre-commit` (without overwriting `core.hooksPath`) that runs `gitleaks` with custom token rules before every commit. |
| Tracked-file and history gates | [scripts/style-check.cjs](../scripts/style-check.cjs), [scripts/denylist-check.cjs](../scripts/denylist-check.cjs), [scripts/tests/checks.test.cjs](../scripts/tests/checks.test.cjs) | Reuses `style-scan.cjs` across all tracked files in CI and scans full git history against a private `DENYLIST` secret (never committed). Seeded-input tests verify every check catches bad input and leaks zero matched values. |
| Fork-safe CI | [.github/workflows/ci.yml](../.github/workflows/ci.yml) | Runs every keyless job on fork pull requests; the secret-backed `denylist` job runs on trusted refs only and reports skipped (not failed) on forks. |
| Runtime and quality contracts | [.github/workflows/hardening.yml](../.github/workflows/hardening.yml), [.github/workflows/eval.yml](../.github/workflows/eval.yml), [.github/workflows/e2e.yml](../.github/workflows/e2e.yml) | Turns crash recovery, idempotency, schema drift, offline embeddings, cold-start timing, browser golden paths, and eval thresholds into failing CI checks. |

## Why these choices

- **Shared rules, zero drift:** CI (`scripts/style-check.cjs`) imports the exact `scan()` helper used by the editor hook (`.claude/hooks/style-scan.cjs`), so local feedback and CI agree.
- **Anti-tautology checks:** `ci.yml` plants synthetic canary `.env` files in every Docker build context and asserts that the canary scanner actually detects a control file inside each container. `eval.yml` verifies both a deliberately strict failing threshold fixture and a degraded `catalog_baseline` retrieval override exit non-zero.
- **No secrets in scripts or logs:** `denylist-check.cjs` reads terms from the gitignored `.denylist` locally or `secrets.DENYLIST` in CI, folds case/diacritics/whitespace, and prints only locations (file line, commit SHA, or index position), never the matched term.
- **Incremental docs:** architectural decisions live in [docs/decisions.md](decisions.md), and phase handoffs live in [docs/phase-handoff.md](phase-handoff.md) so each implementation step starts from verified state.

## Running the harness checks locally

```sh
sh scripts/setup-hooks.sh
node --test scripts/tests/checks.test.cjs
node scripts/style-check.cjs
node scripts/denylist-check.cjs
```
