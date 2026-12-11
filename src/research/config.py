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


# Live and offline (synthetic fixture) data never share a DB or export dir.
MODE_PATHS: dict[str, dict[str, str]] = {
    "offline": {
        "db_path": "data/research/offline/research.duckdb",
        "export_dir": "data/research/offline",
    },
    "live": {
        "db_path": "data/research/live/research.duckdb",
        "export_dir": "data/research/live",
    },
}


@dataclass
class ResearchConfig:
    """Resolved research configuration (config file + CLI overrides).

    ``db_path`` / ``export_dir`` follow the run mode (see ``use_mode``) unless
    set explicitly (``--db`` / ``--export-dir``). Until a mode is chosen they
    point at the offline paths, so nothing touches live data by default.
    """

    db_path: str = MODE_PATHS["offline"]["db_path"]
    export_dir: str = MODE_PATHS["offline"]["export_dir"]
    days: int = 30
    max_threads: int = 30
    max_requests: int = 150
    max_reply_depth: int = 3
    # fetch attempts per search, so one big result set cannot take the budget
    max_threads_per_search: int | None = 3
    # searches per run (None = no cap); unsearched pairs are listed in coverage
    max_searches: int | None = None
    # replace_more expansions per live thread; each costs one request
    max_more_comments: int = 2
    # HTTP timeout (seconds) for each LLM tagging call
    llm_timeout_seconds: float = 180.0
    mode_paths: dict[str, dict[str, str]] = field(
        default_factory=lambda: {m: dict(p) for m, p in MODE_PATHS.items()}
    )
    explicit_paths: set[str] = field(default_factory=set, repr=False)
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
                "days",
                "max_threads",
                "max_requests",
                "max_reply_depth",
                "max_threads_per_search",
                "max_searches",
                "max_more_comments",
                "llm_timeout_seconds",
            ):
                if key in defaults:
                    setattr(cfg, key, defaults[key])
            # a single db_path/export_dir in the file applies to both modes
            for key in ("db_path", "export_dir"):
                if key in defaults:
                    cfg.set_path(key, str(defaults[key]))
            for mode, paths in (raw.get("paths") or {}).items():
                if mode in cfg.mode_paths and isinstance(paths, dict):
                    cfg.mode_paths[mode].update(
                        {k: str(v) for k, v in paths.items() if k in ("db_path", "export_dir")}
                    )
            cfg.use_mode(live=False)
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
            "fixtures": ("fixtures_dir", str),
            "llm_timeout": ("llm_timeout_seconds", float),
        }
        for attr, (target, caster) in mapping.items():
            value = getattr(args, attr, None)
            if value is not None:
                setattr(self, target, caster(value))
        for attr, target in (("db", "db_path"), ("export_dir", "export_dir")):
            value = getattr(args, attr, None)
            if value is not None:
                self.set_path(target, str(value))
        for attr in ("subreddits", "queries"):
            value = getattr(args, attr, None)
            if value:
                setattr(self, attr, list(value))
        for flag in ("keep_quotes", "no_llm", "offline", "live"):
            if getattr(args, flag, False):
                setattr(self, flag, True)
        self.use_mode(live=self.live and not self.offline)
        return self

    def set_path(self, key: str, value: str) -> None:
        """Explicitly set db_path or export_dir; it then ignores the mode."""
        setattr(self, key, value)
        self.explicit_paths.add(key)

    def use_mode(self, live: bool) -> "ResearchConfig":
        """Point db_path/export_dir at the live or offline defaults, keeping
        any path that was set explicitly."""
        paths = self.mode_paths["live" if live else "offline"]
        for key in ("db_path", "export_dir"):
            if key not in self.explicit_paths:
                setattr(self, key, paths[key])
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