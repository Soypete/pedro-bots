# Research pipeline (HAI-1297)

Offline-first, rerunnable research CLI that mines Reddit for AI agent-failure
reports and exports structured evidence for analysis.

**Pipeline:** search → traverse replies → dedupe → store (DuckDB) → tag → export CSV.

The LLM is used **only** in the tagging step, routed through
`haikeilabs.agentware` (policy + audit). Everything else is deterministic.

## Usage

```bash
# offline: synthetic fixtures, no network, no model
pixi run research-offline

# live pilot (gated behind --live; requires Reddit credentials via op run)
pixi run research-pilot

# manual invocations
PYTHONPATH=src python -m main research run --offline
PYTHONPATH=src python -m main research run --live --no-llm   # rules-only tagging
PYTHONPATH=src python -m main research export [--keep-quotes]
PYTHONPATH=src python -m main research delete --id <reddit-id>
```

Live runs fail closed without `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, and
`REDDIT_USER_AGENT` in the environment (injected by `op run --env-file=.env`).
Credentials are never printed, logged, or committed.

## Outputs

- `data/research/research.duckdb` — all state; reruns are idempotent (upserts
  keyed on Reddit IDs). Delete this file to start fresh.
- `data/research/evidence.csv` — one row per incident (thread), with tags:
  `permalink, utc_date, subreddit, search_term, workflow, rollout_stage,
  symptom, operational_impact, workaround, topic, evidence_type, location,
  thread_id, comment_id, parent_id, incident_id`.
- `data/research/coverage.csv` — one row per (query, subreddit):
  `threads_found, threads_fetched, comments_fetched, requests_used,
  status (complete|incomplete), reason`. A query that returned zero results is
  `complete`; a query cut short by budget caps or API errors is `incomplete`.
- `data/research/README.txt` — the representativeness note below, written
  next to the CSVs on every export.

## Not representative

The sample is bounded by the chosen seed subreddits, the product and phrase
queries, the search window (default 30 days), and the request budget. It is
**not representative of all builders** — communities that do not post in these
subreddits, phrasings outside the query list, and older incidents are
systematically missing. Read the evidence as qualitative signal about failure
modes, not as a frequency estimate or population sample; consult
`coverage.csv` for what was and was not collected.

## Privacy defaults

- **No author names** are stored or exported — no username fields anywhere in
  the schema or CSVs.
- **Paraphrases by default.** Raw copied comment text is only included with
  `--keep-quotes` (adds a `raw_quote` column to evidence.csv).
- No contact enrichment, no outreach.

## Tagging

- `RulesTagger` — deterministic keyword/regex tagging (`--no-llm`, and the
  default for offline runs).
- `AgentwareTagger` — LLM tagging through `haikeilabs.agentware`
  (`AuditedToolClient.Execute`); model output is validated against a strict
  tag schema and falls back to rules on any failure. Tagging never blocks the
  pipeline.

Both implement the same `Tagger` interface, so tests can plug in a fake.

## Budget & rate limits

Every API request counts against `max_requests` (default 150). Rate-limit
headers (`Retry-After`, `X-Ratelimit-*`) are honored with backoff; retries use
exponential backoff. When the budget runs out, the run stops and the affected
coverage rows are marked `incomplete` — never silently truncated.

## Tests

```bash
pixi run test                      # full suite (2 pre-existing failures in tests/test_reddit.py)
PYTHONPATH=src python -m pytest tests/research -v   # research pipeline only
```

All research tests are offline: synthetic fixtures under
`tests/fixtures/research/`, fake Reddit client, fake LLM backend. No test
ever calls Reddit or the model.