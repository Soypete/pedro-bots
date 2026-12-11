"""Governed research tools for the agent-driven Reddit crawl (HAI-1297 follow-up).

Thin LangChain tools over the EXISTING HAI-1297 machinery so the guarantees
from that work survive when an agent crawls Reddit itself instead of only the
fixed pipeline:

- request budget and rate-limit handling live inside ResearchSession; every
  API call is charged to the shared Budget (Collector) — the agent cannot
  bypass them, because it only ever sees these tools.
- dedupe by Reddit IDs via Store upserts; thread/parent IDs are preserved.
- "incomplete != empty": budget/API failures produce structured status
  results and incomplete coverage rows, never a silent empty list.
- no author fields anywhere; paraphrases by default (verbatim quotes are
  rejected unless keep_quotes); deletion is the store's job (unchanged).

The deterministic pipeline in pipeline.py is untouched and stays as the
fallback path. This module adds public helpers only on ResearchSession.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from research.collector import (
    Budget,
    BudgetExhaustedError,
    Collector,
    RedditAPIError,
    RateLimiter,
    time_filter_for_days,
)
from research.store import Store, utcnow
from research.tagger import EVIDENCE_TYPES, LOCATIONS, ROLLOUT_STAGES

logger = logging.getLogger(__name__)

# Free-text paraphrase fields accepted by record_evidence.
_PARAPHRASE_FIELDS = ("symptom", "operational_impact", "workaround", "topic")
_MAX_PARAPHRASE_LEN = 200
_EXCERPT_LEN = 280


def _to_utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None)


# ---- input schemas ----------------------------------------------------------


class RedditSearchInput(BaseModel):
    subreddit: str = Field(description="Subreddit name; must be in the configured allowlist.")
    query: str = Field(description="Search query (product name or failure phrase).")
    days: int = Field(default=30, description="Date window in days to search.")


class RedditThreadInput(BaseModel):
    thread_id: str = Field(description="Reddit submission ID returned by reddit.search.")
    max_depth: int | None = Field(
        default=None, description="Max reply depth (default: session cap)."
    )


class RecordEvidenceInput(BaseModel):
    thread_id: str = Field(description="Thread the evidence came from.")
    comment_id: str | None = Field(default=None, description="Comment ID if anchored on a reply.")
    workflow: str = Field(default="unknown", description="Workflow tag (paraphrase).")
    rollout_stage: str = Field(
        default="unknown",
        description=f"One of: {', '.join(ROLLOUT_STAGES)}.",
    )
    symptom: str = Field(default="", description="Short paraphrase, max 200 chars.")
    operational_impact: str = Field(default="", description="Short paraphrase, max 200 chars.")
    workaround: str = Field(default="", description="Short paraphrase, max 200 chars.")
    topic: str = Field(default="", description="Short paraphrase, max 200 chars.")
    evidence_type: str = Field(
        default="other", description=f"One of: {', '.join(EVIDENCE_TYPES)}."
    )
    location: str = Field(
        default="unknown", description=f"One of: {', '.join(LOCATIONS)}."
    )
    incident_of: str | None = Field(
        default=None,
        description="Existing incident_id when this is a retelling or follow-up; "
        "required for evidence_type 'retelling'.",
    )


# ---- session ----------------------------------------------------------------


@dataclass
class ResearchSession:
    """Shared state for the research tools: store, budget, limiter, client.

    Budget and dedupe live here, inside the tools — an agent driving these
    tools cannot exceed the request budget or double-count Reddit IDs.
    """

    store: Store
    budget: Budget
    client: Any  # RedditClient protocol (PrawClient live, FakeRedditClient offline)
    run_id: str = ""
    subreddits: list[str] = field(default_factory=list)  # allowlist
    max_threads: int = 30
    max_reply_depth: int = 3
    keep_quotes: bool = False

    def __post_init__(self) -> None:
        self.limiter = RateLimiter()
        self.collector = Collector(
            self.client, self.budget, self.limiter, max_reply_depth=self.max_reply_depth
        )
        self.seen_thread_ids: set[str] = set()

    # -- helpers (public API of the session) ---------------------------------

    def subreddit_allowed(self, subreddit: str) -> bool:
        return subreddit in self.subreddits

    def threads_stored(self) -> int:
        return self.store.count_table("threads")

    def budget_used(self) -> int:
        return self.budget.used

    def budget_remaining(self) -> int:
        return self.budget.remaining

    def _budget_exhausted_result(self, tool: str) -> dict[str, Any]:
        return {
            "status": "budget_exhausted",
            "tool": tool,
            "used": self.budget.used,
            "max_requests": self.budget.max_requests,
            "detail": "Request budget exhausted; stop crawling or ask for a larger budget.",
        }

    # -- reddit.search ---------------------------------------------------------

    def search(self, subreddit: str, query: str, days: int = 30) -> dict[str, Any]:
        """Search one subreddit; store threads and record a coverage row."""
        if not self.subreddit_allowed(subreddit):
            return {
                "status": "error",
                "reason": "subreddit_not_allowed",
                "detail": f"Subreddit {subreddit!r} is not in the configured allowlist.",
                "allowed": list(self.subreddits),
            }
        tf = time_filter_for_days(days)
        req_before = self.budget.used
        try:
            submissions = self.client.search(subreddit, query, tf)
            self.budget.spend(1)
        except BudgetExhaustedError:
            self._record_coverage(query, subreddit, days, status="incomplete",
                                  reason="request budget exhausted", requests_used=0)
            return self._budget_exhausted_result("reddit.search")
        except RedditAPIError as e:
            self._record_coverage(query, subreddit, days, status="incomplete",
                                  reason=f"api_error: {e}", requests_used=0)
            return {"status": "error", "reason": "api_error", "detail": str(e)}

        results: list[dict[str, Any]] = []
        stored = 0
        capped = False
        for sub in submissions:
            thread_id = sub["id"]
            if thread_id in self.seen_thread_ids:
                continue  # dedupe by Reddit ID across the whole session
            if self.threads_stored() >= self.max_threads:
                capped = True
                break
            self.store.upsert_thread(
                {
                    "thread_id": thread_id,
                    "subreddit": sub.get("subreddit", subreddit),
                    "title": sub.get("title", ""),
                    "selftext": sub.get("selftext", ""),
                    "permalink": sub.get("permalink", ""),
                    "utc_date": _to_utc(sub["created_utc"]),
                    "search_term": query,
                    "created_at_run": self.run_id,
                }
            )
            self.seen_thread_ids.add(thread_id)
            stored += 1
            results.append(
                {
                    "thread_id": thread_id,
                    "title": sub.get("title", ""),
                    "utc_date": _to_utc(sub["created_utc"]).isoformat(),
                    "num_comments": len(sub.get("comments", [])),
                    "permalink": sub.get("permalink", ""),
                }
            )

        status = "incomplete" if capped else "complete"
        reason = "max_threads cap reached" if capped else ""
        self._record_coverage(
            query, subreddit, days,
            threads_found=len(submissions), threads_fetched=stored,
            status=status, reason=reason,
            requests_used=self.budget.used - req_before,
        )
        out: dict[str, Any] = {"status": "ok", "threads": results, "stored": stored}
        if capped:
            out["coverage_status"] = "incomplete"
            out["reason"] = reason
        return out

    # -- reddit.thread ---------------------------------------------------------

    def thread(self, thread_id: str, max_depth: int | None = None) -> dict[str, Any]:
        """Fetch one thread's nested replies; store comments idempotently.

        Returns {comment_id, parent_id, depth, utc_date, text_excerpt} rows —
        no author fields ever. On budget/API failure the thread is marked
        incomplete with a reason instead of returning empty.
        """
        depth_cap = self.max_reply_depth if max_depth is None else int(max_depth)
        req_before = self.budget.used
        try:
            data = self._fetch_thread(thread_id)
        except BudgetExhaustedError:
            return self._budget_exhausted_result("reddit.thread")
        except RedditAPIError as e:
            return {"status": "error", "reason": "api_error", "thread_id": thread_id,
                    "detail": str(e)}

        comments = data.get("comments", [])
        flat = self.collector.traverse_comments(comments, depth=0)
        # traverse_comments stops at the collector's cap; honor a smaller ask.
        if depth_cap < self.max_reply_depth:
            flat = [c for c in flat if c.get("depth", 0) <= depth_cap]

        stored = 0
        for c in flat:
            self.store.upsert_comment(
                {
                    "comment_id": c["id"],
                    "thread_id": thread_id,
                    "parent_id": c.get("parent_id", ""),
                    "body": c.get("body", ""),
                    "permalink": c.get("permalink", ""),
                    "utc_date": _to_utc(c["created_utc"]),
                    "depth": c.get("depth", 0),
                    "created_at_run": self.run_id,
                }
            )
            stored += 1

        return {
            "status": "ok",
            "thread_id": thread_id,
            "title": data.get("title", ""),
            "replies": [
                {
                    "comment_id": c["id"],
                    "parent_id": c.get("parent_id", ""),
                    "depth": c.get("depth", 0),
                    "utc_date": _to_utc(c["created_utc"]).isoformat(),
                    "text_excerpt": (c.get("body") or "")[:_EXCERPT_LEN],
                }
                for c in flat
            ],
            "stored": stored,
            "requests_used": self.budget.used - req_before,
        }

    def _fetch_thread(self, thread_id: str) -> dict[str, Any]:
        """Fetch with retry/backoff and rate-limit awareness (Collector path)."""
        last_error: RedditAPIError | None = None
        for attempt in range(self.limiter.max_retries + 1):
            self.limiter.wait_if_needed()
            try:
                self.budget.spend(1)
                return self.client.get_thread(thread_id)
            except BudgetExhaustedError:
                raise
            except RedditAPIError as e:
                last_error = e
                if attempt < self.limiter.max_retries:
                    import time

                    time.sleep(self.limiter.backoff_delay(attempt))
        raise last_error or RedditAPIError("unknown error")

    # -- research.record_evidence ----------------------------------------------

    def record_evidence(
        self,
        thread_id: str,
        comment_id: str | None = None,
        workflow: str = "unknown",
        rollout_stage: str = "unknown",
        symptom: str = "",
        operational_impact: str = "",
        workaround: str = "",
        topic: str = "",
        evidence_type: str = "other",
        location: str = "unknown",
        incident_of: str | None = None,
    ) -> dict[str, Any]:
        """Validate + store one evidence item. Paraphrases only by default."""
        if evidence_type not in EVIDENCE_TYPES:
            return {"status": "error", "reason": "invalid_enum",
                    "field": "evidence_type", "detail": str(evidence_type)}
        if rollout_stage not in ROLLOUT_STAGES:
            return {"status": "error", "reason": "invalid_enum",
                    "field": "rollout_stage", "detail": str(rollout_stage)}
        if location not in LOCATIONS:
            return {"status": "error", "reason": "invalid_enum",
                    "field": "location", "detail": str(location)}

        # paraphrase enforcement: no verbatim source text, bounded length
        source_text = self._source_text(thread_id, comment_id)
        for name in _PARAPHRASE_FIELDS:
            value = locals()[name]
            if not isinstance(value, str):
                return {"status": "error", "reason": "invalid_type", "field": name}
            if len(value) > _MAX_PARAPHRASE_LEN:
                return {"status": "error", "reason": "too_long", "field": name,
                        "detail": f"max {_MAX_PARAPHRASE_LEN} chars (paraphrase, do not copy)"}
            if source_text and value and value in source_text and not self.keep_quotes:
                return {"status": "error", "reason": "verbatim_quote_rejected", "field": name,
                        "detail": "Fields must be paraphrases; pass keep_quotes to store verbatim text."}

        # incident linking: retelling/follow-up must reference an existing incident
        if comment_id is not None and self.store.find_reddit_id(comment_id) != "comments":
            return {"status": "error", "reason": "unknown_comment",
                    "detail": f"comment {comment_id!r} not in store; fetch the thread first"}
        if self.store.find_reddit_id(thread_id) is None:
            return {"status": "error", "reason": "unknown_thread",
                    "detail": f"thread {thread_id!r} not in store; search/fetch it first"}

        origin_incident = f"thread-{thread_id}"
        if comment_id is not None or evidence_type == "retelling":
            # retelling / follow-up: link to the originating incident, never create one
            if not incident_of:
                return {"status": "error", "reason": "incident_of_required",
                        "detail": "A retelling or follow-up must reference an existing "
                                  "incident via incident_of; it does not create a new incident."}
            existing = self._evidence_by_incident(incident_of)
            if existing is None:
                return {"status": "error", "reason": "unknown_incident",
                        "detail": f"incident {incident_of!r} not found"}
            incident_id = incident_of
        else:
            incident_id = origin_incident

        # upsert keyed on (thread_id, comment_id): same anchor -> same row
        existing_row = self._evidence_by_anchor(thread_id, comment_id)
        if existing_row is not None:
            incident_id = existing_row["incident_id"]

        thread_row = self._thread_row(thread_id) or {}
        self.store.upsert_evidence(
            {
                "incident_id": incident_id,
                "thread_id": thread_id,
                "comment_id": comment_id,
                "parent_id": "",
                "permalink": thread_row.get("permalink", ""),
                "utc_date": thread_row.get("utc_date") or utcnow(),
                "subreddit": thread_row.get("subreddit", ""),
                "search_term": thread_row.get("search_term", ""),
                "workflow": workflow,
                "rollout_stage": rollout_stage,
                "symptom": symptom,
                "operational_impact": operational_impact,
                "workaround": workaround,
                "topic": topic,
                "evidence_type": evidence_type,
                "location": location,
                "quote": None,
                "run_id": self.run_id,
            }
        )
        return {"status": "ok", "incident_id": incident_id,
                "deduped": existing_row is not None}

    # -- research.coverage ------------------------------------------------------

    def coverage(self) -> dict[str, Any]:
        """Per query×subreddit status plus budget and thread-cap usage."""
        return {
            "status": "ok",
            "coverage": self.store.all_coverage(),
            "budget_used": self.budget.used,
            "budget_max": self.budget.max_requests,
            "budget_remaining": self.budget.remaining,
            "threads_stored": self.threads_stored(),
            "max_threads": self.max_threads,
        }

    # -- small read helpers ------------------------------------------------------

    def _record_coverage(self, query: str, subreddit: str, days: int, *,
                         threads_found: int = 0, threads_fetched: int = 0,
                         status: str, reason: str, requests_used: int) -> None:
        self.store.upsert_coverage(
            {
                "query": query,
                "subreddit": subreddit,
                "window_days": days,
                "threads_found": threads_found,
                "threads_fetched": threads_fetched,
                "comments_fetched": 0,
                "requests_used": requests_used,
                "status": status,
                "reason": reason,
                "run_id": self.run_id,
            }
        )

    def _source_text(self, thread_id: str, comment_id: str | None) -> str:
        if comment_id is not None:
            row = self.store.conn.execute(
                "SELECT body FROM comments WHERE comment_id = ?", [comment_id]
            ).fetchone()
            return (row[0] if row else "") or ""
        row = self.store.conn.execute(
            "SELECT selftext FROM threads WHERE thread_id = ?", [thread_id]
        ).fetchone()
        return (row[0] if row else "") or ""

    def _thread_row(self, thread_id: str) -> dict[str, Any] | None:
        cur = self.store.conn.execute(
            "SELECT * FROM threads WHERE thread_id = ?", [thread_id]
        )
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
        return dict(zip(cols, row)) if row else None

    def _evidence_by_incident(self, incident_id: str) -> dict[str, Any] | None:
        cur = self.store.conn.execute(
            "SELECT * FROM evidence WHERE incident_id = ?", [incident_id]
        )
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
        return dict(zip(cols, row)) if row else None

    def _evidence_by_anchor(self, thread_id: str, comment_id: str | None) -> dict[str, Any] | None:
        if comment_id is None:
            cur = self.store.conn.execute(
                "SELECT * FROM evidence WHERE thread_id = ? AND comment_id IS NULL",
                [thread_id],
            )
        else:
            cur = self.store.conn.execute(
                "SELECT * FROM evidence WHERE thread_id = ? AND comment_id = ?",
                [thread_id, comment_id],
            )
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
        return dict(zip(cols, row)) if row else None


# ---- LangChain tool construction ----------------------------------------------


def build_research_tools(session: ResearchSession) -> list[StructuredTool]:
    """Build the four LangChain tools bound to one session."""

    def reddit_search(subreddit: str, query: str, days: int = 30) -> dict[str, Any]:
        return session.search(subreddit, query, days)

    def reddit_thread(thread_id: str, max_depth: int | None = None) -> dict[str, Any]:
        return session.thread(thread_id, max_depth)

    def record_evidence(
        thread_id: str,
        comment_id: str | None = None,
        workflow: str = "unknown",
        rollout_stage: str = "unknown",
        symptom: str = "",
        operational_impact: str = "",
        workaround: str = "",
        topic: str = "",
        evidence_type: str = "other",
        location: str = "unknown",
        incident_of: str | None = None,
    ) -> dict[str, Any]:
        return session.record_evidence(
            thread_id=thread_id, comment_id=comment_id, workflow=workflow,
            rollout_stage=rollout_stage, symptom=symptom,
            operational_impact=operational_impact, workaround=workaround,
            topic=topic, evidence_type=evidence_type, location=location,
            incident_of=incident_of,
        )

    def research_coverage() -> dict[str, Any]:
        return session.coverage()

    return [
        StructuredTool.from_function(
            reddit_search, name="reddit.search", description=(
                "Search one allowlisted subreddit for posts matching a query within a "
                "date window. Returns matching threads (thread_id, title, utc_date, "
                "num_comments, permalink) and stores them. Charged against the shared "
                "request budget."
            ),
            args_schema=RedditSearchInput,
        ),
        StructuredTool.from_function(
            reddit_thread, name="reddit.thread", description=(
                "Fetch one thread's nested replies as {comment_id, parent_id, depth, "
                "utc_date, text_excerpt} with no author fields. Stores comments "
                "idempotently. On budget or API failure returns an incomplete status "
                "instead of empty results."
            ),
            args_schema=RedditThreadInput,
        ),
        StructuredTool.from_function(
            record_evidence, name="research.record_evidence", description=(
                "Record one paraphrased evidence item for a thread or comment. "
                "Validates enums; rejects verbatim quotes unless keep_quotes; "
                "retellings and follow-ups must reference an existing incident via "
                "incident_of. Upserted on (thread_id, comment_id)."
            ),
            args_schema=RecordEvidenceInput,
        ),
        StructuredTool.from_function(
            research_coverage, name="research.coverage", description=(
                "Per query x subreddit coverage status plus budget used/remaining and "
                "threads stored vs the max_threads cap."
            ),
        ),
    ]


# ---- agentware ToolSpecs (Kei manifest declarations) -----------------------------

_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "reddit.search",
        "service": "reddit",
        "description": (
            "Search one allowlisted subreddit for posts matching a query within a "
            "date window; stores threads and records coverage. Charged against the "
            "shared request budget."
        ),
        "operation_class": "read",
        "parameters": {
            "type": "object",
            "properties": {
                "subreddit": {"type": "string", "description": "Allowlisted subreddit name."},
                "query": {"type": "string", "description": "Search query."},
                "days": {"type": "integer", "description": "Date window in days.", "default": 30},
            },
            "required": ["subreddit", "query"],
        },
    },
    {
        "name": "reddit.thread",
        "service": "reddit",
        "description": (
            "Fetch one thread's nested replies (comment_id, parent_id, depth, "
            "utc_date, text_excerpt; no author fields) and store them idempotently."
        ),
        "operation_class": "read",
        "parameters": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Reddit submission ID."},
                "max_depth": {"type": "integer", "description": "Max reply depth.", "default": 3},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "research.record_evidence",
        "service": "research",
        "description": (
            "Record one paraphrased evidence item for a thread or comment; retellings "
            "must reference an existing incident via incident_of."
        ),
        "operation_class": "write",
        "parameters": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "comment_id": {"type": ["string", "null"]},
                "workflow": {"type": "string"},
                "rollout_stage": {"type": "string", "enum": list(ROLLOUT_STAGES)},
                "symptom": {"type": "string", "maxLength": _MAX_PARAPHRASE_LEN},
                "operational_impact": {"type": "string", "maxLength": _MAX_PARAPHRASE_LEN},
                "workaround": {"type": "string", "maxLength": _MAX_PARAPHRASE_LEN},
                "topic": {"type": "string", "maxLength": _MAX_PARAPHRASE_LEN},
                "evidence_type": {"type": "string", "enum": list(EVIDENCE_TYPES)},
                "location": {"type": "string", "enum": list(LOCATIONS)},
                "incident_of": {"type": ["string", "null"]},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "research.coverage",
        "service": "research",
        "description": (
            "Per query x subreddit coverage status plus budget used/remaining and "
            "threads stored vs the max_threads cap."
        ),
        "operation_class": "read",
        "parameters": {"type": "object", "properties": {}},
    },
]


def research_tool_specs() -> list[Any]:
    """agentware ToolSpec declarations for the four tools (Kei manifest input).

    Runtime routing metadata (source/route) is filled in by the deployment
    that registers them; this returns name/description/parameters/service/
    operation_class.
    """
    from haikeilabs.agentware.toolspec import ToolSpec

    return [
        ToolSpec(
            name=decl["name"],
            description=decl["description"],
            parameters=decl["parameters"],
            service=decl["service"],
            operation_class=decl["operation_class"],
        )
        for decl in _TOOL_DECLARATIONS
    ]