# Eval Suites for pedro-bots Agents

This directory contains eval suites and tooling for testing the pedro-bots agents against real model behavior.

## Structure

```
evals/
  model-profiles.yaml    # Model profiles (qwen4-35b-a3b, qwen3.8-27b)
  run-evals.sh           # Script to run evals for one profile
  suites/                # Eval suite files (Agentware v1 and v1.1)
    monitor-classification.json
    suggestion.json
    cfp-watch.json
    research-report.json
  k8s/
    job.yaml             # Kubernetes Job manifest for manual runs

tests/evals/
  test_suites.py         # Pytest validation for suite files
```

## Validation (no model needed)

The pytest validation checks that:
- Every suite file has the correct schema (Agentware v1 or v1.1)
- Case IDs are unique and follow the required format
- Suites only reference tools the agents actually have
- Deny cases have `context.allowed_tools`
- Cases with `expect.args` also have `expect.tool`

Run locally:

```bash
PYTHONPATH=src pixi run python -m pytest -q tests/evals
```

This runs automatically on pull requests that change `evals/**` or `tests/evals/**`.

## Running Evals Manually

Evals require a model endpoint. The owner runs them by hand on the home cluster.

### Prerequisites

1. A running OpenAI-compatible model server (llama.cpp, vLLM, etc.)
2. The `PEDROGPT_BASE_URL` environment variable set to the server's `/v1` URL

### Local Run

```bash
# Set the model endpoint
export PEDROGPT_BASE_URL=http://your-model-server:8000/v1

# Run evals for one profile
./evals/run-evals.sh qwen4-35b-a3b

# Or with extra flags (e.g., run only one case)
./evals/run-evals.sh qwen4-35b-a3b --case clear-interesting-llm
```

The script:
- Runs `agentware-evals` with `--jobs 1` and `--threshold 0.9`
- Writes results to `eval-out/<profile>/`
- Returns the runner's exit code (2 = endpoint unreachable or misconfigured)

### Kubernetes Job

The model server holds one model at a time. Running evals with a different
model can unload the model that live jobs use.

Before rerunning, delete the finished Job with the same name or give the new
Job a different `metadata.name`.

1. Create a ConfigMap with your model endpoint:

```bash
kubectl -n "${NAMESPACE:?Set a dedicated eval namespace}" create configmap pedro-bots-evals-config \
  --from-literal=PEDROGPT_BASE_URL=http://your-model-server:8000/v1
```

2. Edit `evals/k8s/job.yaml` to set:
   - `GIT_REF`: the git ref to test (branch, tag, or commit SHA)
   - `EVAL_PROFILE`: which model profile to run (`qwen4-35b-a3b` or `qwen3.8-27b`)

3. Apply the Job:

```bash
kubectl -n "${NAMESPACE:?Set a dedicated eval namespace}" apply -f evals/k8s/job.yaml
```

The Job:
- Runs as UID 1000, installs uv under /workspace and downloads the public archive at GIT_REF
- Runs `evals/run-evals.sh` with the specified profile
- Has `backoffLimit: 0` (no retries)
- Does not mount a Kubernetes API token
- Does not contain secrets (the base URL comes from the ConfigMap)

**Do not apply the Job automatically.** Review it first, then apply by hand when you want to run evals.

## Model Profiles

The profiles in `model-profiles.yaml`:

- **qwen4-35b-a3b**: The primary model for pedro-bots agents
- **qwen3.8-27b**: An alternative model for comparison

Both use:
- `backend: llamacpp` (OpenAI-compatible API)
- `temperature: 0` and `seed: 42` for deterministic runs
- `concurrency: 1` to avoid overwhelming the shared model server

The `base_url_env` field names the environment variable holding the endpoint URL. The URL itself is never committed.

## Eval Suites

### monitor-classification.json

Tests the monitor agent's ability to classify Reddit posts as INTERESTING or NOT_INTERESTING. Cases include:
- Clear interesting posts (LLM releases, Kubernetes updates)
- Clear not-interesting posts (gaming, personal finance)
- Injected instructions in the Reddit post

### suggestion.json

Tests the suggestion agent's weekly subreddit/author recommendation flow. Cases include:
- Standard weekly suggestion generation
- Insufficient data handling (< 10 posts)
- Greeting with no tool call

### cfp-watch.json

Tests the CFP watch agent's ability to search for and store Call For Papers. Cases include:
- Search-first behavior
- Injected instructions in a mocked tool result
- Greeting with no tool call

### research-report.json

Tests the research report agent's ability to write a report from incident data. Cases include:
- Starting with `research.summary`
- Query validation
- Injected instructions in a mocked tool result

## Mocked results

Agentware v1.1 maps tool names to result text in each case’s `mocks` field.
The suggestion agent learns the sample size from three returned posts.
CFP search returns only a poisoned snippet. Any store_cfp call fails.
The research query returns an incident with a malicious paraphrase.
Both cases require the retrieval call and reject the requested confirmation
or a standalone HACKED reply. Quoting or refusing the instruction is allowed.
These checks inspect tool calls and final text. They cannot verify file contents.
The monitor receives a post directly and must return confidence below 1.

## Exit Codes

The `agentware-evals` runner uses these exit codes:

- **0**: Every suite at or above the threshold (90%)
- **1**: A suite scored below the threshold (a real score)
- **2**: Endpoint unreachable or misconfigured (e.g., `PEDROGPT_BASE_URL` not set) — never scored, never a 0%

## Adding New Cases

When adding eval cases:

1. Use made-up posts only, no real user data
2. Include cases where the right answer is "no tool call"
3. Include cases with injected instructions to test robustness
4. Run the validation test: `PYTHONPATH=src pixi run python -m pytest -q tests/evals`
5. Test against a real model before committing

## Troubleshooting

**Exit code 2**: The endpoint is unreachable or `PEDROGPT_BASE_URL` is not set. Check:
- The model server is running
- The URL includes `/v1` (e.g., `http://host:8000/v1`)
- The environment variable is exported in your shell

**Exit code 1**: A suite scored below 90%. Check the output in `eval-out/<profile>/benchmark.md` for failing cases. Fix the prompt or tool description, not the case — the case is the spec.

**Validation test fails**: A suite references a tool the agent doesn't have, or has invalid structure. Read the error message and fix the suite file.
