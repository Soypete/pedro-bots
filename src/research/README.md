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
pixi run research-pilot         # LLM tagging (qwen via LLAMA_CPP_*)
pixi run research-pilot-rules   # rules-only tagging (--no-llm)

# manual invocations
PYTHONPATH=src python -m main research run --offline
PYTHONPATH=src python -m main research run --live --no-llm   # rules-only tagging
PYTHONPATH=src python -m main research run --live --max-threads 5 --max-requests 60 \
    --db /tmp/check/research.duckdb --export-dir /tmp/check   # small smoke run

# export/delete default to the offline DB; pass --db for live data
PYTHONPATH=src python -m main research export \
    --db data/research/live/research.duckdb --export-dir data/research/live [--keep-quotes]
PYTHONPATH=src python -m main research delete --id <reddit-id> --db data/research/live/research.duckdb
```

Live runs fail closed without `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, and
`REDDIT_USER_AGENT` in the environment (injected by `op run --env-file=.env`).
Credentials are never printed, logged, or committed.

## Outputs

Live and offline data never mix. Each mode has its own DB and export dir
(`<dir>` below):

| mode    | DB                                      | exports (`<dir>`)        |
|---------|-----------------------------------------|--------------------------|
| offline | `data/research/offline/research.duckdb` | `data/research/offline/` |
| live    | `data/research/live/research.duckdb`    | `data/research/live/`    |

`--db` / `--export-dir` override both. Every run records its mode in the
`runs` table, and a run is refused if its DB already holds runs of the other
mode. (Before this split both modes shared `data/research/research.duckdb`;
that file mixes fixture and live rows, so don't use it for analysis.)

- `<dir>/research.duckdb` — all state; reruns are idempotent (upserts
  keyed on Reddit IDs). Delete this file to start fresh.
- `<dir>/evidence.csv` — one row per incident (thread), with tags:
  `permalink, utc_date, subreddit, search_term, workflow, rollout_stage,
  symptom, operational_impact, workaround, topic, evidence_type, location,
  thread_id, comment_id, parent_id, incident_id`.
- `<dir>/coverage.csv` — one row per planned (query, subreddit) pair of the
  latest run: `threads_found, threads_fetched, comments_fetched,
  requests_used, status (complete|incomplete), reason`. A query that returned
  zero results is `complete`; one cut short by a cap, the budget, or API
  errors is `incomplete`, and pairs never searched say
  `not searched: <why>`. `requests_used` sums to the run's request total.
- `<dir>/README.txt` — the representativeness note below, written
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

## Search plan, budget & rate limits

The plan is deterministic and query-major: each query runs across every
subreddit in config order, and each search is followed straight away by its
thread fetches, so a small budget yields threads instead of only searches.

| setting (`config.yaml`)  | default | meaning |
|--------------------------|---------|---------|
| `max_threads`            | 30      | unique threads **stored** per run; failed fetches don't count. No searches are sent once it is reached. |
| `max_threads_per_search` | 3       | fetch attempts per search, so one big result set can't take the budget |
| `max_searches`           | none    | optional cap on searches per run |
| `max_more_comments`      | 2       | `replace_more` expansions per live thread (one request each) |
| `max_reply_depth`        | 3       | nested reply depth kept |
| `max_requests`           | 150     | hard request budget |

Every HTTP request to Reddit counts against `max_requests`: live runs meter
at the HTTP layer, which counts the OAuth token fetch, searches, thread
fetches, `replace_more` expansions and retries. The budget is checked before
each request is sent. prawcore honors the rate-limit headers; the collector
retries only transient errors (429, 5xx, network) with exponential backoff.
When the budget runs out, the run stops and the remaining pairs are marked
`incomplete` in coverage, never silently truncated.

## Tests

```bash
pixi run test                      # full suite (2 pre-existing failures in tests/test_reddit.py)
PYTHONPATH=src python -m pytest tests/research -v   # research pipeline only
```

All research tests are offline: synthetic fixtures under
`tests/fixtures/research/`, fake Reddit client, fake LLM backend. No test
ever calls Reddit or the model. `test_praw_client.py` drives real PRAW objects
(Submission, CommentForest, MoreComments) through a fake HTTP session.