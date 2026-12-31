#!/usr/bin/env bash
# Give every Pedro agent workspace its Kei model profile. Safe to rerun: it only
# adds what is missing (a profile, the workspace default, an agent assignment)
# and never changes or deletes anything.
#
#   kei login
#   export KEI_PEDROGPT_URL=https://HOST/v1      # pedrogpt's OpenAI-compatible URL
#   scripts/setup-kei-model-profiles.sh          # show what is missing
#   scripts/setup-kei-model-profiles.sh --run    # create it
#
# The URL is not in this repo because the repo is public. KEI_PEDROGPT_URL is
# read only when a profile has to be created. Existing profiles are never
# edited: if one has another model than the table below, the script says so.
#
# Models are what each agent runs today, from the deployed values:
#   Default       coding agents        qwen4-35b-a3b
#   discord-bots  clef-moderator       clef
#   async-agents  pedro-bots jobs      qwen3.8-27b  (charts/pedro-agents/values.yaml)
#   voice-agent   pedro-talk           qwen3.8-27b  (pedro-talk docs/setup.md)
#   twitch-bots   iam_pedro Twitch bot qwen3.8-27b  (iam_pedro charts/pedro-bots)
set -euo pipefail

# workspace|profile name|model
PROFILES=(
	"Default|pedrogpt qwen4-35b-a3b|qwen4-35b-a3b"
	"discord-bots|pedrogpt clef|clef"
	"async-agents|pedrogpt qwen3.8-27b|qwen3.8-27b"
	"voice-agent|pedrogpt qwen3.8-27b|qwen3.8-27b"
	"twitch-bots|pedrogpt qwen3.8-27b|qwen3.8-27b"
)

case "${1:-}" in
"") run=false ;;
--run) run=true ;;
*) echo "usage: $0 [--run]" >&2; exit 2 ;;
esac

missing=0
do_or_show() {
	missing=$((missing + 1))
	if $run; then "$@"; else printf 'missing:'; printf ' %q' "$@"; echo; fi
}

# A listing that fails must stop the script: read as empty, it would make
# everything look missing and --run would create duplicates.
list() { local out; out=$("$@") || { echo "failed: $*" >&2; exit 1; }; printf '%s' "$out"; }

workspaces=$(list kei workspaces list --json)
bots=$(list kei bot list --json --all)

for row in "${PROFILES[@]}"; do
	IFS='|' read -r workspace name model <<<"$row"

	workspace_id=$(jq -r --arg w "$workspace" '.[]? | select(.name == $w) | .id' <<<"$workspaces")
	if [ -z "$workspace_id" ]; then
		echo "skipped: workspace '$workspace' does not exist" >&2
		missing=$((missing + 1))
		continue
	fi

	profiles=$(list kei model-profiles list --workspace "$workspace" --json)
	profile=$(jq -c --arg n "$name" '[.[]? | select(.display_name == $n)] | first // empty' <<<"$profiles")

	if [ -z "$profile" ]; then
		if [ -z "${KEI_PEDROGPT_URL:-}" ]; then
			if $run; then echo "set KEI_PEDROGPT_URL to create '$name' in $workspace" >&2; exit 1; fi
			endpoint='"$KEI_PEDROGPT_URL"'
			do_or_show kei model-profiles create --workspace "$workspace" --display-name "$name" \
				--endpoint "$endpoint" --default-model "$model" --auth-type none --workspace-default
		else
			do_or_show kei model-profiles create --workspace "$workspace" --display-name "$name" \
				--endpoint "$KEI_PEDROGPT_URL" --default-model "$model" --auth-type none --workspace-default
		fi
		# Re-read it so the assignments below see the new profile.
		$run || profile='{}'
		$run && profile=$(list kei model-profiles list --workspace "$workspace" --json | jq -c --arg n "$name" '[.[]? | select(.display_name == $n)] | first')
	else
		have=$(jq -r '.default_model' <<<"$profile")
		if [ "$have" != "$model" ]; then
			echo "differs: '$name' in $workspace has model '$have', expected '$model'. Not changed." >&2
			missing=$((missing + 1))
		fi
		if [ "$(jq -r '.is_workspace_default' <<<"$profile")" != true ]; then
			do_or_show kei model-profiles set-default "$name" --workspace "$workspace"
		fi
	fi

	# Every agent of every installation in this workspace uses the profile.
	assigned=$(jq -r '(.assigned_agent_ids // [])[]' <<<"$profile")
	while IFS= read -r installation; do
		[ -n "$installation" ] || continue
		agents=$(list kei bot agents list --installation "$installation" | jq -r '.[]?.agent_id')
		while IFS= read -r agent; do
			[ -n "$agent" ] || continue
			grep -qxF "$agent" <<<"$assigned" ||
				do_or_show kei model-profiles assign "$name" --workspace "$workspace" --agent "$agent"
		done <<<"$agents"
	done < <(jq -r --arg w "$workspace_id" '.[]? | select(.workspace_ids | index($w)) | .id' <<<"$bots")
done

if [ "$missing" -eq 0 ]; then echo "Nothing is missing."; fi
