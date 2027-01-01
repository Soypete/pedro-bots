# Reddit Watcher

A self-hosted LLM-powered agent that monitors Reddit and delivers curated digests to Discord. Built with Python 3.11+, LangChain, LangGraph, and runs on Kubernetes with local llama.cpp inference.

## Features

- **Automated Monitoring**: Fetches and classifies Reddit posts 3x daily
- **LLM Classification**: Uses local llama.cpp for relevance filtering
- **Discord Notifications**: Rich message formatting with mentions and @here for high-signal alerts
- **Weekly Suggestions**: Analyzes trends to suggest new subreddits and keywords
- **Database Storage**: All classifications stored in Supabase for future fine-tuning

## Architecture

RedditWatch consists of two LangGraph agents that share a Supabase database:

**MonitorAgent** (runs 3x/day via Kubernetes CronJob)
- Loads active topics from `rw_topics` table
- Fetches posts from Reddit using PRAW
- Classifies each post with the local LLM
- Stores results in `rw_classifications`
- Sends interesting posts to Discord

**SuggestionAgent** (runs weekly)
- Loads last 7 days of classifications from Supabase
- Analyzes patterns to find new subreddit/keyword suggestions
- Sends recommendations to Discord

```
src/
  main.py           # CLI entry: --agent monitor|suggest
  core/
    config.py       # LLM factory, env var loading
    agents/
      monitor.py    # MonitorAgent LangGraph definition
      suggestion.py # SuggestionAgent LangGraph definition
    tools/
      reddit.py     # Reddit API client (PRAW)
      discord.py    # Discord webhook integration
      supabase_tools.py # Database operations
```

## Monitored Subreddits

Topics are stored in `rw_topics` in Supabase and loaded at each run. Default subreddits:

| Subreddit | Category | Priority |
|-----------|----------|----------|
| LocalLLaMA | AI/LLM | 10 |
| MachineLearning | AI/LLM | 10 |
| ollama | AI/LLM | 9 |
| OpenSourceAI | AI/LLM | 8 |
| singularity | AI/LLM | 8 |
| artificial | AI/LLM | 7 |
| kubernetes | Infrastructure | 10 |
| devops | Infrastructure | 8 |
| selfhosted | Infrastructure | 7 |
| golang | Software Eng | 10 |
| Python | Software Eng | 9 |
| programming | Software Eng | 7 |
| startups | Startups/VC | 9 |
| YCombinator | Startups/VC | 9 |
| Physics | Physics | 8 |

To add/remove topics, update the `rw_topics` table directly in Supabase. Set `active = false` to pause a subreddit without deleting it.

## Setup

```bash
pixi install
```

## Configuration

Copy `.env.example` to `.env` and configure:

| Variable | Description |
|----------|-------------|
| `REDDIT_CLIENT_ID` | Reddit API client ID |
| `REDDIT_CLIENT_SECRET` | Reddit API client secret |
| `REDDIT_USER_AGENT` | User agent string |
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_SERVICE_KEY` | Supabase service role key |
| `LLAMA_CPP_BASE_URL` | llama.cpp server URL |
| `LLAMA_CPP_MODEL` | Model file name |
| `DISCORD_WEBHOOK_URL` | Discord webhook URL |
| `DISCORD_NOTIFY_USER_ID` | User ID to mention |
| `PING_THRESHOLD` | Confidence threshold for @here (default: 90) |

## Running

```bash
pixi run monitor   # Fetch + classify + Discord digest
pixi run suggest   # Weekly subreddit/suggestion analysis
```

### Research: retag stored evidence

When LLM tagging falls back to rules (timeouts, HTTP errors), re-tag the stored
rows without fetching Reddit again:

```bash
PYTHONPATH=src python -m main research retag --live --llm-timeout 300   # live DB
PYTHONPATH=src python -m main research retag --live --db <path> --limit 20
```

By default only rows the LLM did not tag are retagged (`--no-only-fallback` does
every row; an LLM-tagged row is never downgraded by a failed call). Tags are
updated in place, the run is recorded with mode `retag`, and the CSVs are
re-exported. Every call still goes through kei-proxy as `llm.classify`. No
Reddit credentials are needed. Each row is saved as soon as it is tagged, so
you can rerun an interrupted retag.

Each tagging call times out after `llm_timeout_seconds` in
`src/research/config.yaml`. The default is 180, up from agentware's fixed 60s.
`--llm-timeout` overrides it for `run` and `retag`. A failed call logs its
HTTP status and the server's error message, truncated and never echoing post
text.

### Research report

Write a Markdown report on the stored evidence:

```bash
PYTHONPATH=src python -m main research report --live                  # live DB
PYTHONPATH=src python -m main research report --live --focus "runaway cost"
PYTHONPATH=src python -m main research report --offline               # synthetic fixture DB
```

A governed Deep Agent (agentware's `create_governed_deep_agent`) plans the
report, reads the data, can hand a theme to a subagent, and drafts in memory.
pedro-bots then writes the draft to
`data/research/<live|offline>/reports/<UTC timestamp>.md`. `--out-dir` and
`--db` override the paths.

- **What it reads:** only `research.summary` (counts and coverage) and
  `research.query` (one `SELECT`, at most 200 rows). Both use a read-only DuckDB
  connection and see tags, paraphrases and counts. Post and comment text, titles,
  permalinks and author names are not reachable, and incidents from deleted posts
  are left out. Reports cite `incident_id`; `evidence.csv` maps it to the
  permalink.
- **It never executes code.** There is no sandbox, and the agent is not given
  `execute` or `delete`. Keep `deepagents.execute` denied in Kei as well.
- **What it needs:** both modes call the local model (`LLAMA_CPP_BASE_URL`,
  `LLAMA_CPP_MODEL`, default `qwen4-35b-a3b`) and kei-proxy. `--offline` only
  selects the synthetic DB. Reddit credentials are not needed. Run
  `research run` first, and not at the same time: DuckDB does not open a file
  that another process is writing.
- **Policy:** kei-proxy decides every call, the subagents' included. Allow
  `research.summary`, `research.query`, and `deepagents.` `write_todos`, `task`,
  `ls`, `read_file`, `write_file`, `edit_file`, `glob` and `grep`. A denied call
  is an error the agent sees. Without `research.summary` or
  `deepagents.write_file` there is no report, and the command says what was denied.

It needs `haikeilabs-agentware[deepagents]` 0.21.0 or later, which pins
`deepagents>=0.7.1,<0.8`; `pyproject.toml` already requires it.

## Kei tool policy

The jobs share one tool manifest in Kei workspace `async-agents`. Each has
its own principal, group, installation and token. Agentware's
`KeiProxyEvaluator` asks the local `kei-proxy serve` daemon over a Unix
socket. The client opens a `kei.session/v2` session for
`PEDRO_BOTS_KEI_SERVICE_PRINCIPAL`. Only an explicit allow runs a governed
tool. Missing registrations, socket errors and timeouts deny the action.

| CronJob agent | Principal and OpenBao role | OpenBao KV v2 path |
|---|---|---|
| monitor | pedro-bots-monitor | secret/apps/kei/pedro-bots-monitor |
| suggest | pedro-bots-suggest | secret/apps/kei/pedro-bots-suggest |
| social-poster | pedro-bots-social | secret/apps/kei/pedro-bots-social |
| cfp | pedro-bots-cfp | secret/apps/kei/pedro-bots-cfp |

### Scheduled runs

**Do not deploy this image with `kei.enabled=false`.** Like `monitor` and
`suggest`, `cfp` and `social-poster` now refuse to run without kei-proxy.

`kei.enabled` defaults to false and leaves the rendered chart unchanged.
To enable it, set `kei.enabled=true` and supply `kei.controlPlaneUrl` in
private release values. The chart creates a Kubernetes service account for
each job. Bind the matching OpenBao role to that account and namespace,
granting access only to its own runtime path and any required application
secrets. The injector reads `kei_runtime_token` through the KV v2
`secret/data/...` API before startup. Keep runtime credentials out of
shared Secrets. `vault.enabled` independently controls application secrets.

All four installations are **ephemeral**. Mark each new CronJob installation
with `--ephemeral` as well. The Linux amd64 image pins kei-proxy 0.24.0 by
SHA-256. Inside the job container the supervisor starts the daemon and waits
for `/readyz` on its Unix socket before starting the job. A daemon failure
stops the job. When the job exits, the supervisor sends SIGTERM, waits up to
20 seconds for audit flushing and returns the job status. No sidecar or
heartbeat survives the run. State and socket use separate per-pod
`emptyDir` volumes. Retries start fresh pods and inherit no runtime state.

The monitor authorizes `llm.classify`. Suggestion authorizes its three
registered tools. CFP and social-poster authorize each fetch, model call,
database operation and publication, including Discord summaries. A denied
publication is logged and skipped. Social items are marked posted only
after at least one publication succeeds.

### 1. Generate and sync the tool manifest

kei-proxy only evaluates tools a harness has registered. Generate the
`kei.tool-manifest/v4` file, then have a Kei admin sync it for the custom
harness:

```bash
pixi run kei-manifest                      # writes build/kei/tools.json
# or: PYTHONPATH=src python -m main kei manifest --out <path>   (--out - for stdout)
kei harness sync --harness custom --manifest build/kei/tools.json
```

`kei harness sync --manifest` lands in kei-cli #289. Until it is released, an
admin can `PUT /api/v1/runtime/tools` with the file as the body and
`Accept: application/vnd.kei.tool-manifest.v4+json`.

The manifest declares `llm.classify`, the four research tools, the report
agent's `research.summary` and `research.query`, the three
suggestion-agent tools, the CFP and social tools in `src/core/kei/manifest.py`, and the ten
Deep Agents built-ins (`deepagents.<name>`, from agentware's `BUILTIN_TOOLS`;
they are omitted with a warning when the installed agentware lacks
`integrations.deepagents`). Every route is `harness_executor` with executor
`pedro-bots`, because the tools run in pedro-bots' own process. Registering a
tool grants nothing: the `tool:<name>` policies do that. Re-run the
sync whenever a tool is added, renamed or changes read/write class.

### 2. Run research locally

Research runs by hand as `pedro-bots-research`. Its installation is **not
ephemeral**. Use its own token and export the principal in the research
process as well as pointing it at the same socket.

Run `kei-proxy serve` beside pedro-bots (same host or container, same UID).
Give it its own state directory and socket, so it doesn't share them with
another harness's kei-proxy on the same machine. Its TCP listener defaults to
`127.0.0.1:8085`, so pick a free port with `KEI_PROXY_LISTEN_ADDR` if
another kei-proxy already uses that one. Take the runtime token from
1Password through `op run`, so it never lands in a file or a shell history:

```bash
export PEDRO_BOTS_KEI_SERVICE_PRINCIPAL=pedro-bots-research
export KEI_RUNTIME_STATE_DIR="$HOME/.local/state/kei-proxy/pedro-bots-research"
export KEI_RUNTIME_SOCKET_PATH="$KEI_RUNTIME_STATE_DIR/runtime.sock"
export KEI_PROXY_LISTEN_ADDR=127.0.0.1:8095     # any free local port
export KEI_RUNTIME_CONTROL_PLANE_URL=<Kei gateway URL, no /api/v1>
mkdir -p "$KEI_RUNTIME_STATE_DIR" && chmod 700 "$KEI_RUNTIME_STATE_DIR"

KEI_RUNTIME_TOKEN="op://pedro/<runtime item>/credential" \
  op run -- kei-proxy serve
```

`op run` resolves the `op://` reference into the environment of `kei-proxy`
only. Then point pedro-bots at the same socket:

| Variable | Description |
|----------|-------------|
| `KEI_RUNTIME_SOCKET_PATH` | The kei-proxy serve Unix socket. Required: without it pedro-bots refuses to run tool calls (`KeiNotConfiguredError`). |
| `KEI_RUNTIME_TOKEN` | The runtime installation credential, from 1Password (`op://` in `.env`). The socket client reads it from the environment. Never pass it as an argument or log it. |
| `PEDRO_BOTS_KEI_SERVICE_PRINCIPAL` | The Kei service principal pedro-bots acts as (default `pedro-bots`). It is passed to the socket client explicitly, so agentware's `KEI_SERVICE_PRINCIPAL_NAME` is neither needed nor read. |
| `PEDRO_BOTS_POLICY` | Leave unset (or `kei`). See the escape hatch below. |

The agent ID is discovered from the runtime installation, so don't set an
agent-ID variable. A configured socket that is down is a refusal. It never
falls back to the `kei-proxy authorize` CLI. pedro-bots needs
`haikeilabs-agentware` 0.21.0 or later for service-principal sessions; with an
older one it stops at startup with `KeiNotConfiguredError`.

### Dev escape hatch

For local development without kei-proxy, set `PEDRO_BOTS_POLICY=allow-all-dev`.
Every tool call is then allowed, and a warning is logged at startup. Never
set it in a deployed environment. With kei-proxy unconfigured and this variable
unset, the four jobs and a live LLM-tagged research run
stop at startup with `KeiNotConfiguredError`. The unit tests set it in
`tests/conftest.py`.

## Kubernetes Deployment

```bash
helm install reddit-watcher charts/reddit-watcher
```

## Documentation

- [Deployment Guide](docs/deployment.md)
- [PRD & Engineering Design](docs/RedditWatch-PRD-EDD.md)
- [Architecture Decision Records](docs/adr/)
- [ROADMAP.md](ROADMAP.md)