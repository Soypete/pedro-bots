#!/usr/bin/env bash
# Run agentware-evals for one model profile.
# Usage: ./run-evals.sh <profile> [extra agentware-evals flags]
# Requires: PEDROGPT_BASE_URL environment variable set to the OpenAI-compatible /v1 URL.

set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <profile> [extra agentware-evals flags]" >&2
    echo "Profiles: qwen4-35b-a3b, qwen3.8-27b" >&2
    exit 2
fi

PROFILE="$1"
shift

if [[ -z "${PEDROGPT_BASE_URL:-}" ]]; then
    echo "Error: PEDROGPT_BASE_URL is not set" >&2
    echo "Set it to your OpenAI-compatible /v1 URL, e.g.:" >&2
    echo "  export PEDROGPT_BASE_URL=http://your-model-server:8000/v1" >&2
    exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

cd "$REPO_ROOT"

uvx --from "haikeilabs-agentware[evals]==0.21.0" agentware-evals \
    --suite evals/suites \
    --profiles evals/model-profiles.yaml \
    --model-profile "$PROFILE" \
    --jobs 1 \
    --threshold 0.9 \
    --out "eval-out/$PROFILE" \
    "$@"
