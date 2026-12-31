"""pedro-bots' Kei tool manifest (``kei.tool-manifest/v4``).

Kei evaluates only tools a harness has registered. This module declares
every tool pedro-bots asks Kei about, exports them as a v4 manifest for
``kei harness sync --harness custom --manifest <file>``, and exposes the
same declarations as the trusted registry the policy evaluator authorizes
against (see ``core.kei.policy``).

All tools run inside pedro-bots' own process, so every route is a
``harness_executor`` route with executor ``pedro-bots``; none carries
connector fields or a plan.

The validation rules mirror the catalog's v4 decoder
(kei-policy-catalog ``pkg/toolsync/manifest_v4.go``) plus pedro-bots'
naming rules: a dotted name's first segment is its service, and the
``deepagents.`` prefix is reserved for the Deep Agents built-ins.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA = "kei.tool-manifest/v4"
# merge: syncing adds or updates these tools and never removes tools other
# harnesses registered.
SYNC_MODE = "merge"
SYNC_MODES = ("replace", "merge")
EXECUTOR = "pedro-bots"
# A manifest source must match ^[a-z][a-z0-9_]{0,63}$, so no hyphen.
SOURCE = "pedro_bots"

DEEPAGENTS_SERVICE = "deepagents"
DEEPAGENTS_PREFIX = f"{DEEPAGENTS_SERVICE}."

CLASSIFY_TOOL = {
    "name": "llm.classify",
    "service": "llm",
    "operation_class": "read",
    "description": (
        "Classify one Reddit post with the local LLM (monitor digest and "
        "research evidence tagging). Sends post text to the on-homelab model "
        "only."
    ),
}

# The weekly suggestion agent's tools (core/agents/suggestion.py). Their
# names are the plain function names the agent registers, so they carry no
# service prefix; the service names the system each one touches.
SUGGESTION_TOOLS = (
    {
        "name": "get_interesting_posts",
        "service": "supabase",
        "operation_class": "read",
        "description": "Load the last N days of INTERESTING Reddit classifications from Supabase.",
    },
    {
        "name": "get_trending_subreddits",
        "service": "reddit",
        "operation_class": "read",
        "description": "List currently trending subreddits from the Reddit API.",
    },
    {
        "name": "send_discord_message",
        "service": "discord",
        "operation_class": "write",
        "description": "Post a message to the configured Discord channel.",
    },
)

MAX_TOOLS = 256
MAX_NAME_LEN = 128
MAX_SERVICE_LEN = 64
MAX_DESCRIPTION_LEN = 1024
OPERATION_CLASSES = ("read", "write")
_NAME_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_TOP_KEYS = {"schema", "sync_mode", "tools"}
_TOOL_KEYS = {"name", "service", "source", "operation_class", "description", "route", "enabled"}


class ManifestError(ValueError):
    """The manifest breaks a v4 or pedro-bots rule."""


def _entry(name: str, service: str, operation_class: str, description: str) -> dict[str, Any]:
    return {
        "name": name,
        "service": service,
        "source": SOURCE,
        "operation_class": operation_class,
        "description": description,
        "route": {"harness_executor": {"executor": EXECUTOR, "registration": name}},
    }


def _research_entries() -> list[dict[str, Any]]:
    from research.report_tools import report_tool_specs
    from research.tools import research_tool_specs

    entries = []
    for spec in [*research_tool_specs(), *report_tool_specs()]:
        if not spec.service or not spec.operation_class:
            raise ManifestError(f"research tool {spec.name!r} lacks service or operation_class")
        entries.append(_entry(spec.name, spec.service, spec.operation_class, spec.description))
    return entries


def deepagents_builtins() -> Mapping[str, Any] | None:
    """Agentware's Deep Agents built-in table, or None when this agentware lacks it.

    Imported lazily: agentware main does not ship
    ``integrations.deepagents`` yet, and pedro-bots must still import there.
    """
    try:
        from haikeilabs.agentware.integrations.deepagents import BUILTIN_TOOLS
    except ImportError:
        return None
    return BUILTIN_TOOLS


def _deepagents_entries() -> list[dict[str, Any]]:
    builtins = deepagents_builtins()
    if builtins is None:
        logger.warning(
            "haikeilabs.agentware.integrations.deepagents is unavailable; "
            "the manifest omits the Deep Agents built-ins"
        )
        return []
    return [
        _entry(b.policy_name, DEEPAGENTS_SERVICE, b.operation_class, b.description)
        for b in builtins.values()
    ]


def build_manifest() -> dict[str, Any]:
    """Build and validate pedro-bots' v4 tool manifest, tools sorted by name."""
    tools = [
        _entry(**CLASSIFY_TOOL),
        *_research_entries(),
        _entry("llm.cfp", "llm", "read", "Request one CFP research completion."),
        _entry("duckduckgo_search", "duckduckgo", "read", "Search for CFPs."),
        _entry("fetch_cfp_page", "web", "read", "Fetch one CFP page."),
        _entry("get_recent_cfps", "supabase", "read", "Read recent CFPs for the digest."),
        _entry("store_cfp", "supabase", "write", "Store a CFP."),
        _entry("llm.voice", "llm", "read", "Analyze writing style from recent posts."),
        _entry("llm.relevance", "llm", "read", "Evaluate social content relevance."),
        _entry("llm.rewrite", "llm", "read", "Draft a platform-specific post."),
        _entry("fetch_rss_feed", "rss", "read", "Fetch an RSS feed."),
        _entry("fetch_youtube_channel", "youtube", "read", "Fetch a channel feed."),
        _entry("fetch_substack_feed", "substack", "read", "Fetch a publication feed."),
        _entry("fetch_github_user_events", "github", "read", "Fetch recent user events."),
        _entry("load_active_feeds", "supabase", "read", "List active social feeds."),
        _entry("check_url_posted", "supabase", "read", "Check for a duplicate URL."),
        _entry("get_unposted_items", "supabase", "read", "List pending content."),
        _entry("get_recent_posted_text", "supabase", "read", "Read recent social posts."),
        _entry("add_content_item", "supabase", "write", "Queue a feed item."),
        _entry("store_relevance_score", "supabase", "write", "Record a relevance score."),
        _entry("mark_item_posted", "supabase", "write", "Mark published content."),
        _entry("post_to_linkedin", "linkedin", "write", "Publish a post with optional URL comment."),
        _entry("post_to_bluesky", "bluesky", "write", "Publish a Bluesky post."),
        *(_entry(**t) for t in SUGGESTION_TOOLS),
        *_deepagents_entries(),
    ]
    manifest = {
        "schema": SCHEMA,
        "sync_mode": SYNC_MODE,
        "tools": sorted(tools, key=lambda t: t["name"]),
    }
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    """Raise ManifestError on the first rule the manifest breaks."""
    if not isinstance(manifest, Mapping):
        raise ManifestError("manifest must be a JSON object")
    unknown = set(manifest) - _TOP_KEYS
    if unknown:
        raise ManifestError(f"unknown manifest fields: {sorted(unknown)}")
    if manifest.get("schema") != SCHEMA:
        raise ManifestError(f"schema must be {SCHEMA}")
    if manifest.get("sync_mode", "replace") not in SYNC_MODES:
        raise ManifestError("sync_mode must be replace or merge")
    tools = manifest.get("tools")
    if not isinstance(tools, list) or not tools:
        raise ManifestError("tools must be a non-empty list")
    if len(tools) > MAX_TOOLS:
        raise ManifestError(f"at most {MAX_TOOLS} tools")

    builtins = deepagents_builtins()
    builtin_names = (
        {b.policy_name for b in builtins.values()} if builtins is not None else None
    )
    seen: set[str] = set()
    for i, tool in enumerate(tools):
        _validate_tool(i, tool, seen, builtin_names)


def _validate_tool(
    i: int, tool: Any, seen: set[str], builtin_names: set[str] | None
) -> None:
    def fail(msg: str) -> ManifestError:
        return ManifestError(f"tools[{i}]: {msg}")

    if not isinstance(tool, Mapping):
        raise fail("must be an object")
    unknown = set(tool) - _TOOL_KEYS
    if unknown:
        raise fail(f"unknown fields {sorted(unknown)} (harness routes carry no connector fields or plan)")
    name = tool.get("name")
    if not isinstance(name, str) or len(name) > MAX_NAME_LEN or not _NAME_RE.match(name):
        raise fail("invalid name")
    if name in seen:
        raise fail(f"duplicate name {name!r}")
    seen.add(name)

    service = tool.get("service")
    if (
        not isinstance(service, str)
        or not service
        or len(service) > MAX_SERVICE_LEN
        or any(c.isspace() for c in service)
    ):
        raise fail("invalid service")
    if "." in name and name.split(".", 1)[0] != service:
        raise fail(f"name {name!r} must start with its service {service!r}")
    if name.startswith(DEEPAGENTS_PREFIX) and builtin_names is not None and name not in builtin_names:
        raise fail(f"{DEEPAGENTS_PREFIX} is reserved for the Deep Agents built-ins")

    if not isinstance(tool.get("source"), str) or not _SOURCE_RE.match(tool["source"]):
        raise fail("invalid source")
    if tool.get("operation_class") not in OPERATION_CLASSES:
        raise fail("operation_class must be read or write")
    description = tool.get("description", "")
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION_LEN:
        raise fail("invalid description")
    if "enabled" in tool and not isinstance(tool["enabled"], bool):
        raise fail("enabled must be a boolean")

    route = tool.get("route")
    if not isinstance(route, Mapping) or set(route) != {"harness_executor"}:
        raise fail("route must be exactly one harness_executor branch")
    harness = route["harness_executor"]
    if (
        not isinstance(harness, Mapping)
        or not str(harness.get("executor", "")).strip()
        or not str(harness.get("registration", "")).strip()
    ):
        raise fail("harness_executor needs executor and registration")


def manifest_json(manifest: Mapping[str, Any]) -> str:
    """Serialize deterministically (diffable, trailing newline)."""
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def write_manifest(path: str | Path) -> dict[str, Any]:
    """Build, validate and write the manifest to ``path``; return it."""
    manifest = build_manifest()
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(manifest_json(manifest), encoding="utf-8")
    return manifest


class ManifestRegistry:
    """The manifest as the trusted registry ``KeiProxyEvaluator`` authorizes against.

    ``registered_action`` returns a tool's operation class, or None for a
    tool the manifest does not declare (the evaluator then denies it with
    ``tool_not_registered`` without asking kei-proxy).
    """

    def __init__(self, manifest: Mapping[str, Any] | None = None) -> None:
        manifest = manifest if manifest is not None else build_manifest()
        validate_manifest(manifest)
        self._actions = {t["name"]: t["operation_class"] for t in manifest["tools"]}

    def registered_action(self, name: str) -> str | None:
        return self._actions.get(name)

    def names(self) -> list[str]:
        return sorted(self._actions)
