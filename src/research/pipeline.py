"""Pipeline orchestration for the HAI-1297 research CLI.

search -> traverse replies -> dedupe -> store (DuckDB) -> tag -> export CSV.
retag: stored evidence -> tag again -> export CSV (no Reddit calls).

Offline mode uses FakeRedditClient + RulesTagger (no network, no model).
Live mode requires --live and real credentials; it is gated by an explicit
flag so a stray run can never hit Reddit or the model accidentally.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from research.collector import (
    Budget,
    Collector,
    FakeRedditClient,
    PrawClient,
    RateLimiter,
    store_collection,
)
from research.config import ResearchConfig
from research.exporter import export_csv
from research.store import Store
from research.tagger import EvidenceItem, RulesTagger, Tagger

logger = logging.getLogger(__name__)


class MixedModeError(RuntimeError):
    """A live run was pointed at an offline DB, or the reverse."""


@dataclass
class PipelineResult:
    run_id: str
    threads_stored: int
    comments_stored: int
    evidence_rows: int
    requests_used: int
    interrupted: bool
    interrupt_reason: str
    export_dir: Path | None = None


def _incident_id_for(thread_id: str) -> str:
    """Stable incident id: one incident per thread, counted once."""
    return f"thread-{thread_id}"


def build_evidence_items(store: Store) -> list[EvidenceItem]:
    """Build taggable evidence items from stored threads.

    Thread bodies are the incident origins; replies inherit their thread's
    incident id (parent_id carries the chain), so a retelling never creates
    a second incident. A nested reply that changes the rollout stage (or
    adds symptom signal) is folded into the thread's text so the evidence
    row reflects the latest state of the incident, not just the OP.
    """
    items: list[EvidenceItem] = []
    comments_by_thread: dict[str, list[dict]] = {}
    for c in store.all_comments():
        comments_by_thread.setdefault(c["thread_id"], []).append(c)

    for t in store.all_threads():
        text = f"{t['title']}\n{t['selftext']}".strip()
        if not text:
            continue
        # fold in nested reply signals (rollout-stage changes, updates)
        replies = comments_by_thread.get(t["thread_id"], [])
        reply_text = "\n".join(
            f"[reply] {c['body']}" for c in sorted(replies, key=lambda c: c["utc_date"])
        )
        if reply_text:
            text = f"{text}\n{reply_text}"
        iid = _incident_id_for(t["thread_id"])
        items.append(
            EvidenceItem(
                incident_id=iid,
                thread_id=t["thread_id"],
                comment_id=None,
                text=text,
                search_term=t.get("search_term", ""),
                subreddit=t.get("subreddit", ""),
            )
        )
    return items


def run_pipeline(
    config: ResearchConfig | None = None,
    *,
    live: bool = False,
    no_llm: bool = False,
    keep_quotes: bool = False,
    db_path: str | Path | None = None,
    export_dir: str | Path | None = None,
    fixtures_dir: str | Path | None = None,
    tagger: Tagger | None = None,
) -> PipelineResult:
    """Execute one full pipeline run. Idempotent: reruns upsert, never duplicate.

    Live and offline runs use separate default DBs and export dirs, and a DB
    that already holds runs of the other mode is refused (MixedModeError).
    """
    config = config or ResearchConfig.load()
    if db_path is not None:
        config.set_path("db_path", str(db_path))
    if export_dir is not None:
        config.set_path("export_dir", str(export_dir))
    config.use_mode(live)
    mode = "live" if live else "offline"

    store = _open_store(config, mode)
    run_id = store.start_run(
        {
            "mode": mode,
            "live": live,
            "no_llm": no_llm,
            "keep_quotes": keep_quotes,
            "days": config.days,
            "max_threads": config.max_threads,
            "max_requests": config.max_requests,
            "max_threads_per_search": config.max_threads_per_search,
            "max_searches": config.max_searches,
            "max_more_comments": config.max_more_comments,
            "llm_timeout_seconds": config.llm_timeout_seconds,
            "db_path": str(config.db_path),
        }
    )

    # ---- collect -----------------------------------------------------------
    budget = Budget(config.max_requests)
    if live:
        # raises if credentials are missing; meters every HTTP call on budget
        client = PrawClient(
            budget,
            max_reply_depth=config.max_reply_depth,
            max_more_comments=config.max_more_comments,
        )
    else:
        fx = Path(fixtures_dir) if fixtures_dir else None
        if fx is None:
            fx = (
                Path(__file__).resolve().parent.parent.parent
                / "tests"
                / "fixtures"
                / "research"
            )
        client = FakeRedditClient(fx)

    collector = Collector(
        client,
        budget,
        RateLimiter(),
        max_reply_depth=config.max_reply_depth,
        max_threads_per_search=config.max_threads_per_search,
        max_searches=config.max_searches,
    )
    result = collector.run(
        config.subreddits,
        config.queries,
        config.days,
        config.max_threads,
    )

    # ---- store (dedupe via upserts keyed on reddit ids) --------------------
    store_collection(store, result, run_id)
    threads_stored = len(result.threads)
    comments_stored = sum(len(t.get("comments", [])) for t in result.threads)

    # ---- tag ----------------------------------------------------------------
    if tagger is None:
        if no_llm or not live:
            tagger = RulesTagger()
        else:
            from research.tagger import AgentwareTagger

            tagger = AgentwareTagger(make_backend(config.llm_timeout_seconds))

    items = build_evidence_items(store)
    tags = tagger.tag(items) if items else {}

    # ---- evidence rows -------------------------------------------------------
    threads = {t["thread_id"]: t for t in store.all_threads()}
    evidence_rows = 0
    for item in items:
        tag = tags.get(item.incident_id)
        if tag is None:
            continue
        thread = threads.get(item.thread_id, {})
        store.upsert_evidence(
            {
                "incident_id": item.incident_id,
                "thread_id": item.thread_id,
                "comment_id": None,
                "parent_id": "",
                "permalink": thread.get("permalink", ""),
                "utc_date": thread.get("utc_date"),
                "subreddit": item.subreddit,
                "search_term": item.search_term,
                "workflow": tag.workflow,
                "rollout_stage": tag.rollout_stage,
                "symptom": tag.symptom,
                "operational_impact": tag.operational_impact,
                "workaround": tag.workaround,
                "topic": tag.topic,
                "evidence_type": tag.evidence_type,
                "location": tag.location,
                "tagged_by": tag.tagged_by,
                "quote": None,  # paraphrases only; raw quotes gated by --keep-quotes at export
                "run_id": run_id,
            }
        )
        evidence_rows += 1

    store.finish_run(
        run_id, result.requests_used, "interrupted" if result.interrupted else "complete"
    )

    # ---- export ---------------------------------------------------------------
    out_dir = Path(config.export_dir)
    export_csv(store, out_dir, keep_quotes=keep_quotes, run_id=run_id)
    store.close()

    return PipelineResult(
        run_id=run_id,
        threads_stored=threads_stored,
        comments_stored=comments_stored,
        evidence_rows=evidence_rows,
        requests_used=result.requests_used,
        interrupted=result.interrupted,
        interrupt_reason=result.interrupt_reason,
        export_dir=out_dir,
    )


@dataclass
class RetagResult:
    run_id: str
    candidates: int  # evidence rows selected for retagging
    llm_tagged: int  # rows the LLM tagged this run
    fallback: int  # rows the LLM still could not tag (rules tags written)
    kept: int  # LLM-tagged rows left as they were because the retag failed
    interrupted: bool
    export_dir: Path


def retag_evidence(
    config: ResearchConfig | None = None,
    *,
    live: bool = False,
    only_fallback: bool = True,
    limit: int | None = None,
    keep_quotes: bool = False,
    db_path: str | Path | None = None,
    export_dir: str | Path | None = None,
    tagger: Tagger | None = None,
) -> RetagResult:
    """Re-tag evidence rows already in DuckDB, then re-export the CSVs.

    Never touches Reddit: items are rebuilt from stored threads and comments.
    Live mode tags with the governed LLM tagger (every call authorized by
    kei-proxy as llm.classify, fail-closed); offline mode uses rules, like
    ``run``. With ``only_fallback`` (the default) only rows not tagged by the
    LLM are retagged. Each row is written as soon as it is tagged, so an
    interrupted retag keeps its progress and a rerun picks up the rest. A
    row the LLM tagged before is never downgraded to rules by a failed call.
    """
    config = config or ResearchConfig.load()
    if db_path is not None:
        config.set_path("db_path", str(db_path))
    if export_dir is not None:
        config.set_path("export_dir", str(export_dir))
    config.use_mode(live)
    mode = "live" if live else "offline"

    if tagger is None:
        if live:
            from research.tagger import AgentwareTagger

            # builds the kei-proxy evaluator now: misconfigured Kei fails here
            tagger = AgentwareTagger(make_backend(config.llm_timeout_seconds))
        else:
            tagger = RulesTagger()

    store = _open_store(config, mode)
    run_id = store.start_run(
        {
            "mode": "retag",
            "data_mode": mode,
            "only_fallback": only_fallback,
            "limit": limit,
            "keep_quotes": keep_quotes,
            "llm_timeout_seconds": config.llm_timeout_seconds,
            "db_path": str(config.db_path),
        }
    )

    tagged_by = store.evidence_tagged_by()
    items = [
        item
        for item in build_evidence_items(store)
        if item.incident_id in tagged_by
        and not (only_fallback and tagged_by[item.incident_id] == "llm")
    ]
    if limit is not None:
        items = items[:limit]

    llm_tagged = fallback = kept = 0
    status = "interrupted"
    try:
        for n, item in enumerate(items, 1):
            tag = tagger.tag([item])[item.incident_id]
            if tag.tagged_by != "llm" and tagged_by[item.incident_id] == "llm":
                kept += 1
                continue
            store.update_evidence_tags(
                item.incident_id,
                {
                    "workflow": tag.workflow,
                    "rollout_stage": tag.rollout_stage,
                    "symptom": tag.symptom,
                    "operational_impact": tag.operational_impact,
                    "workaround": tag.workaround,
                    "topic": tag.topic,
                    "evidence_type": tag.evidence_type,
                    "location": tag.location,
                    "tagged_by": tag.tagged_by,
                },
            )
            if tag.tagged_by == "llm":
                llm_tagged += 1
            else:
                fallback += 1
            logger.info("retag %d/%d %s: %s", n, len(items), item.incident_id, tag.tagged_by)
        status = "complete"
    finally:
        store.finish_run(run_id, 0, status)
        out_dir = Path(config.export_dir)
        export_csv(store, out_dir, keep_quotes=keep_quotes)
        store.close()

    return RetagResult(
        run_id=run_id,
        candidates=len(items),
        llm_tagged=llm_tagged,
        fallback=fallback,
        kept=kept,
        interrupted=status != "complete",
        export_dir=out_dir,
    )


def _open_store(config: ResearchConfig, mode: str) -> Store:
    """Open the store for a ``mode`` run, refusing a DB of the other mode."""
    store = Store(config.db_path)
    other_modes = store.run_modes() - {mode}
    if other_modes:
        store.close()
        raise MixedModeError(
            f"{config.db_path} already holds {', '.join(sorted(other_modes))} runs; "
            f"refusing to mix them with a {mode} run. Use the {mode} default "
            f"({config.mode_paths[mode]['db_path']}) or another --db/--export-dir."
        )
    return store


def make_backend(timeout_seconds: float):
    """Build the live LLM backend from environment config.

    OpenAIBackend's own client times out at a fixed 60s, which a slow local
    model exceeds; pass our own httpx client so the timeout is configurable
    (``llm_timeout_seconds`` / ``--llm-timeout``).
    """
    import os

    import httpx
    from haikeilabs.agentware.llm.openai_backend import OpenAIBackend

    if timeout_seconds <= 0:
        raise ValueError(f"llm timeout must be positive, got {timeout_seconds}")
    base_url = os.environ.get("LLAMA_CPP_BASE_URL", "http://pedrogpt:8000/v1")
    model = os.environ.get("LLAMA_CPP_MODEL", "qwen4-35b-a3b")
    return OpenAIBackend(
        model=model,
        base_url=base_url,
        api_key="",
        client=httpx.Client(timeout=timeout_seconds),
    )


def delete_by_reddit_id(store: Store, reddit_id: str) -> dict[str, int]:
    """Delete a thread or comment and everything linked to it."""
    return store.delete_by_reddit_id(reddit_id)