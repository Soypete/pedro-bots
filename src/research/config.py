"""Configuration loading for the research CLI.

Defaults live in src/research/config.yaml and are overridable by CLI flags.
Secrets (Reddit credentials) are never part of this config — they come from
environment variables injected by ``op run --env-file=.env``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PACKAGE_DIR / "config.yaml"

# Seed subreddits from the HAI-1297 spec.
SEED_SUBREDDITS = [
    "AI_Agents",
    "n8n",
    "LocalLLaMA",
    "sysadmin",
    "Python",
    "golang",
    "rust",
]

# Product-name searches from the spec.
PRODUCT_QUERIES = ["LangSmith", "Langfuse", "LangChain"]

# Phrase queries from the spec ("sovereignty" deliberately not required).
PHRASE_QUERIES = [
    "my agent keeps failing",
    "wrong tool",
    "sent twice",
    "won't stop",
    "human handoff",
    "can't figure out what happened",
    "trace",
    "unexpected cost",
    "permissions",
    "can't roll out",
]


@dataclass
class ResearchConfig:
    """Resolved research configuration (config file + CLI overrides)."""

    db_path: str = "data/research/research.duckdb"
    export_dir: str = "data/research"
    days: int = 30
    max_threads: int = 30
    max_requests: int = 150
    max_reply_depth: int = 3
    subreddits: list[str] = field(default_factory=lambda: list(SEED_SUBREDDITS))
    queries: list[str] = field(
        default_factory=lambda: PRODUCT_QUERIES + PHRASE_QUERIES
    )
    keep_quotes: bool = False
    no_llm: bool = False
    offline: bool = False
    live: bool = False
    fixtures_dir: str | None = None

    @classmethod
    def load(cls, path: str | Path | None = None) -> "ResearchConfig":
        """Load defaults from the YAML config file (if present)."""
        cfg = cls()
        config_path = Path(path) if path else DEFAULT_CONFIG_PATH
        if config_path.exists():
            with open(config_path) as f:
                raw: dict[str, Any] = yaml.safe_load(f) or {}
            defaults = raw.get("defaults", {})
            for key in (
                "db_path",
                "export_dir",
                "days",
                "max_threads",
                "max_requests",
                "max_reply_depth",
            ):
                if key in defaults:
                    setattr(cfg, key, defaults[key])
            if isinstance(defaults.get("subreddits"), list):
                cfg.subreddits = [str(s) for s in defaults["subreddits"]]
            if isinstance(defaults.get("queries"), list):
                cfg.queries = [str(q) for q in defaults["queries"]]
        return cfg

    def apply_cli(self, args: Any) -> "ResearchConfig":
        """Apply CLI flag overrides (only values explicitly provided)."""
        mapping = {
            "days": ("days", int),
            "max_threads": ("max_threads", int),
            "max_requests": ("max_requests", int),
            "max_reply_depth": ("max_reply_depth", int),
            "db": ("db_path", str),
            "export_dir": ("export_dir", str),
            "fixtures": ("fixtures_dir", str),
        }
        for attr, (target, caster) in mapping.items():
            value = getattr(args, attr, None)
            if value is not None:
                setattr(self, target, caster(value))
        for attr in ("subreddits", "queries"):
            value = getattr(args, attr, None)
            if value:
                setattr(self, attr, list(value))
        for flag in ("keep_quotes", "no_llm", "offline", "live"):
            if getattr(args, flag.replace("_", "_"), False):
                setattr(self, flag, True)
        return self

    def window_seconds(self) -> int:
        return self.days * 24 * 3600


def require_live_credentials(cfg: ResearchConfig) -> None:
    """Fail closed before a live run if Reddit credentials are missing.

    Never prints the values — only which variables are unset.
    """
    missing = [
        name
        for name in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USER_AGENT")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(
            "live research run requires environment variables: "
            + ", ".join(missing)
            + " (run via: op run --env-file=.env -- ...)"
        )