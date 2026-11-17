# Brief: proposal and quote drafting agent (portfolio demo)

Owner: trngthnh369. Written 2026-11-17.
Purpose: a public portfolio piece for an application to an "AI Engineer" role at an e-commerce agency (Magento, Shopify, BigCommerce builds for US mid-market clients).
The job description asks for exactly this kind of system, so the demo should show each skill below working, not described.

## Process for this session (required order)

1. `/brainstorm` - explore approaches and stack choices with the owner; do not write code.
2. `/plan` - turn the chosen approach into a phased plan with success criteria.
3. `/cook` - implement phase by phase.

Ask the owner at each decision point; do not skip to code.

## What the agent does

An agency salesperson pastes a client brief (for example "migrate a Magento 2 store with 5k SKUs to Shopify Plus, keep SEO, integrate an ERP").
The system drafts a proposal and a quote that a human reviews before anything leaves the building:

- Retrieves similar past proposals and estimate line items (RAG over a synthetic library of 20-30 proposals).
- Drafts the proposal as structured output (scope items, hours per item, assumptions, risks, exclusions) validated against a schema; invalid output is retried a bounded number of times.
- Runs quality gates in code: totals add up, every line item maps to a scope item, out-of-scope requests are flagged, hours stay within a range learned from the library.
- Human-in-the-loop: a reviewer edits and approves in a small UI; only an approved proposal creates follow-up tasks (mocked Jira / CRM webhook).
- Traces every step with token cost and latency (Langfuse or LangSmith).

## Skills the demo must show (from the job description)

Python async with FastAPI; LLM APIs (Anthropic and/or OpenAI, Gemini optional); an agent framework (LangGraph or CrewAI; justify the choice); structured outputs and schema validation; RAG with a vector store (PostgreSQL + pgvector preferred); human-in-the-loop approval; tracing and cost monitoring; Docker / docker compose; tests; CI (GitHub Actions); a simple frontend (Streamlit, or React + TypeScript); Jira or CRM integration (mocked is fine).
Nice to show: the harness used to build it (CLAUDE.md, skills, hooks, tests) since the role asks for AI-native development inside a well-designed harness.

## Hard constraints

- 100% synthetic data. No real client names, no data, code or workflows from the owner's employer.
- No secrets in the repo; `.env.example` only.
- Runs locally with one command (`docker compose up`) and a seeded demo; works without paid keys in a "mock LLM" mode so a reviewer can try it for free.
- English for code, docs and commit messages; plain hyphen, no em dash, no hype words, no emoji in shipped files.
- README leads with a 60-second GIF or screenshots, an architecture diagram, and a "what this demonstrates" table mapped to the job requirements.

## Success criteria

- `docker compose up` then one click produces a validated proposal from a sample brief, in mock mode and in live mode.
- An eval script over 10 sample briefs reports schema-valid rate, gate pass rate, mean cost and latency per proposal.
- CI green on push. Public GitHub repo under trngthnh369.
