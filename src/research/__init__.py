"""HAI-1297 Reddit agent-failure research CLI.

Deterministic pipeline: search -> traverse replies -> dedupe -> store (DuckDB)
-> tag -> export CSV. The LLM is used ONLY in the tagging step, routed through
haikeilabs.agentware (audit + response validation). Rules-only tagging works
with --no-llm. Offline mode uses synthetic fixtures; no network.
"""

__all__ = ["config", "schema", "store", "collector", "tagger", "pipeline", "exporter"]