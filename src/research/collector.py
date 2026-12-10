"""Reddit collection for the HAI-1297 research pipeline.

Deterministic search -> traverse replies, with a hard request budget,
rate-limit-aware retries, and per (query, subreddit) coverage rows that
distinguish "complete with zero results" from "incomplete (limit / API error)".

No HTML scraping. Author fields are never read or stored. The live client is
PRAW over the official OAuth Data API; offline runs use a synthetic fixture
client with no network.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# Reddit search time filters accepted by praw Subreddit.search.
TIME_FILTERS = {"all", "year", "month", "week", "day", "hour"}


class RedditAPIError(Exception):
    """Raised when the Reddit API returns an error we cannot recover from."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class BudgetExhaustedError(Exception):
    """Raised when the configured request budget is spent."""


class RedditClient(Protocol):
    """Minimal surface the collector needs from a Reddit client.

    Implemented by praw in live mode and by FakeRedditClient in tests.
    """

    def search(self, subreddit: str, query: str, time_filter: str) -> list[dict[str, Any]]:
        """Return matching submissions as plain dicts (id, title, selftext,
        permalink, created_utc). Counts as one request."""
        ...

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        """Return a submission with nested comments. Counts as one request."""
        ...


class Budget:
    """Counts every API request against a configurable ceiling."""

    def __init__(self, max_requests: int) -> None:
        self.max_requests = max_requests
        self.used = 0

    def spend(self, n: int = 1) -> None:
        if self.used + n > self.max_requests:
            raise BudgetExhaustedError(
                f"request budget exhausted ({self.used}/{self.max_requests})"
            )
        self.used += n

    @property
    def remaining(self) -> int:
        return max(0, self.max_requests - self.used)


def _sleep(seconds: float) -> None:
    """Indirection so tests can stub sleeping."""
    time.sleep(seconds)


class RateLimiter:
    """Respects X-Ratelimit-Remaining/Reset and Retry-After with backoff.

    ``note_ratelimit`` records headers from the most recent response;
    ``wait_if_needed`` sleeps before the next request when the budget is
    nearly spent or a Retry-After was seen. Retries use exponential backoff.
    """

    def __init__(self, max_retries: int = 3, base_delay: float = 1.0) -> None:
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.reset_after: float | None = None  # epoch seconds until which to wait
        self.retry_after: float | None = None

    def note_ratelimit(self, headers: dict[str, str]) -> None:
        remaining = headers.get("x-ratelimit-remaining") or headers.get(
            "X-Ratelimit-Remaining"
        )
        reset = headers.get("x-ratelimit-reset") or headers.get("X-Ratelimit-Reset")
        retry = headers.get("retry-after") or headers.get("Retry-After")
        if retry:
            try:
                self.retry_after = float(retry)
            except ValueError:
                pass
        if remaining is not None and reset is not None:
            try:
                if int(remaining) <= 1:
                    self.reset_after = float(reset)
            except ValueError:
                pass

    def wait_if_needed(self) -> float:
        """Sleep as needed; returns seconds slept."""
        now = time.time()
        delay = 0.0
        if self.retry_after and self.retry_after > 0:
            delay = max(delay, self.retry_after)
            self.retry_after = None
        if self.reset_after and self.reset_after > now:
            delay = max(delay, self.reset_after - now)
        if delay > 0:
            _sleep(min(delay, 60.0))
            return min(delay, 60.0)
        return 0.0

    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff for retries."""
        return self.base_delay * (2**attempt)


def _to_utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None)


@dataclass
class CoverageRow:
    query: str
    subreddit: str
    window_days: int
    threads_found: int = 0
    threads_fetched: int = 0
    comments_fetched: int = 0
    requests_used: int = 0
    status: str = "complete"
    reason: str = ""


@dataclass
class CollectionResult:
    threads: list[dict[str, Any]] = field(default_factory=list)
    coverage: list[CoverageRow] = field(default_factory=list)
    requests_used: int = 0
    interrupted: bool = False
    interrupt_reason: str = ""


def time_filter_for_days(days: int) -> str:
    """Map a day window onto praw's coarse time filters."""
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    if days <= 31:
        return "month"
    return "year"


class Collector:
    """Searches subreddits and traverses nested public replies under budget."""

    def __init__(
        self,
        client: RedditClient,
        budget: Budget,
        limiter: RateLimiter | None = None,
        max_reply_depth: int = 3,
    ) -> None:
        self.client = client
        self.budget = budget
        self.limiter = limiter or RateLimiter()
        self.max_reply_depth = max_reply_depth

    def run(
        self,
        subreddits: list[str],
        queries: list[str],
        days: int,
        max_threads: int,
    ) -> CollectionResult:
        result = CollectionResult()
        tf = time_filter_for_days(days)
        seen_thread_ids: set[str] = set()

        for subreddit in subreddits:
            for query in queries:
                row = CoverageRow(query=query, subreddit=subreddit, window_days=days)
                req_before = self.budget.used
                try:
                    submissions = self.client.search(subreddit, query, tf)
                    self.budget.spend(1)
                    row.threads_found = len(submissions)

                    for sub in submissions:
                        if len(seen_thread_ids) >= max_threads:
                            row.status = "incomplete"
                            row.reason = "max_threads cap reached"
                            break
                        thread_id = sub["id"]
                        if thread_id in seen_thread_ids:
                            continue
                        seen_thread_ids.add(thread_id)
                        try:
                            thread = self._fetch_thread(thread_id)
                        except BudgetExhaustedError:
                            row.status = "incomplete"
                            row.reason = "request budget exhausted"
                            result.interrupted = True
                            result.interrupt_reason = row.reason
                            break
                        except RedditAPIError as e:
                            row.status = "incomplete"
                            row.reason = f"api_error: {e}"
                            logger.warning(
                                "thread %s fetch failed: %s", thread_id, e
                            )
                            continue

                        thread["search_term"] = query
                        result.threads.append(thread)
                        row.threads_fetched += 1
                        row.comments_fetched += len(thread.get("comments", []))

                    if result.interrupted:
                        # record the interrupted row before breaking out
                        row.requests_used = self.budget.used - req_before
                        result.coverage.append(row)
                        break
                except BudgetExhaustedError:
                    row.status = "incomplete"
                    row.reason = "request budget exhausted"
                    result.interrupted = True
                    result.interrupt_reason = row.reason
                    row.requests_used = self.budget.used - req_before
                    result.coverage.append(row)
                    break
                except RedditAPIError as e:
                    row.status = "incomplete"
                    row.reason = f"api_error: {e}"
                    logger.warning("search failed %s/%s: %s", subreddit, query, e)

                row.requests_used = self.budget.used - req_before
                result.coverage.append(row)

            if result.interrupted:
                break

        result.requests_used = self.budget.used
        return result

    def _fetch_thread(self, thread_id: str) -> dict[str, Any]:
        """Fetch one thread with nested comments, honoring rate limits."""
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
                    delay = self.limiter.backoff_delay(attempt)
                    logger.warning(
                        "thread %s attempt %d failed (%s); retrying in %.1fs",
                        thread_id,
                        attempt + 1,
                        e,
                        delay,
                    )
                    _sleep(delay)
        raise last_error or RedditAPIError("unknown error")

    def traverse_comments(
        self, comments: list[dict[str, Any]], depth: int = 0
    ) -> list[dict[str, Any]]:
        """Flatten nested comments, preserving parent_id links and depth."""
        flat: list[dict[str, Any]] = []
        for c in comments:
            entry = dict(c)
            entry["depth"] = depth
            flat.append(entry)
            if depth < self.max_reply_depth:
                flat.extend(self.traverse_comments(c.get("replies", []), depth + 1))
        return flat


class PrawClient:
    """Live Reddit client over PRAW (official OAuth Data API only).

    Credentials come from environment variables injected by op run; they are
    never logged. Rate-limit headers are observed and retried per guidance.
    """

    def __init__(self) -> None:
        import os

        import praw

        from core.config import get_secret

        client_id = get_secret("reddit_client_id")
        client_secret = get_secret("reddit_client_secret")
        user_agent = get_secret("reddit_user_agent") or "RedditWatch/1.0"
        if not client_id or not client_secret:
            raise RedditAPIError(
                "REDDIT_CLIENT_ID or REDDIT_CLIENT_SECRET not found in environment"
            )
        self._praw = praw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            user_agent=user_agent,
            ratelimit_seconds=300,
            check_for_async=False,
        )
    def search(self, subreddit: str, query: str, time_filter: str) -> list[dict[str, Any]]:
        if time_filter not in TIME_FILTERS:
            time_filter = "month"
        try:
            sub = self._praw.subreddit(subreddit)
            out = []
            for submission in sub.search(query, sort="relevance", time_filter=time_filter):
                out.append(
                    {
                        "id": submission.id,
                        "title": submission.title,
                        "selftext": submission.selftext or "",
                        "permalink": f"https://reddit.com{submission.permalink}",
                        "created_utc": submission.created_utc,
                        "subreddit": subreddit,
                    }
                )
            return out
        except Exception as e:  # noqa: BLE001 - normalize to RedditAPIError
            raise RedditAPIError(str(e)) from e

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        try:
            submission = self._praw.submission(id=thread_id)
            submission.comments.replace_more(limit=0)
            comments = []

            def walk(comment_list, depth):
                for c in comment_list:
                    if getattr(c, "body", None) in ("[deleted]", "[removed]"):
                        continue
                    parent = getattr(c, "parent_id", "") or ""
                    entry = {
                        "id": c.id,
                        "parent_id": parent,
                        "body": c.body or "",
                        "permalink": f"https://reddit.com{getattr(c, 'permalink', '')}",
                        "created_utc": c.created_utc,
                        "depth": depth,
                    }
                    comments.append(entry)
                    if depth < 10:
                        try:
                            replies = getattr(c, "replies", None)
                            if replies is not None:
                                walk(replies, depth + 1)
                        except Exception:
                            pass

            walk(submission.comments._first_comment_tree, 0)
            return {
                "id": submission.id,
                "title": submission.title,
                "selftext": submission.selftext or "",
                "permalink": f"https://reddit.com{submission.permalink}",
                "created_utc": submission.created_utc,
                "subreddit": str(submission.subreddit),
                "comments": comments,
            }
        except Exception as e:  # noqa: BLE001
            raise RedditAPIError(str(e)) from e


class FakeRedditClient:
    """Synthetic fixture client for offline runs and tests. No network."""

    def __init__(self, fixtures_dir: str | Path) -> None:
        self.fixtures_dir = Path(fixtures_dir)
        data = json.loads((self.fixtures_dir / "search_results.json").read_text())
        self.queries: dict[str, list[dict[str, Any]]] = {}
        for key, value in data["queries"].items():
            query, subreddit = key.split("|", 1)
            if isinstance(value, str):
                # e.g. "LIMIT_ERROR" — simulate an API failure for this pair
                self.queries[key] = []
                self._errors = getattr(self, "_errors", {})
                self._errors[key] = value
            else:
                # normalize fixture thread_id -> id (collector contract)
                normalized = []
                for t in value:
                    t = dict(t)
                    t["id"] = t.pop("thread_id")
                    normalized.append(t)
                self.queries[key] = normalized
        self.search_calls = 0
        self.thread_calls = 0

    def search(self, subreddit: str, query: str, time_filter: str) -> list[dict[str, Any]]:
        self.search_calls += 1
        key = f"{query}|{subreddit}"
        errors = getattr(self, "_errors", {})
        if key in errors:
            raise RedditAPIError(f"fixture error: {errors[key]}", status_code=429)
        return list(self.queries.get(key, []))

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        self.thread_calls += 1
        for items in self.queries.values():
            if not isinstance(items, list):
                continue
            for t in items:
                if t["id"] == thread_id:
                    return {
                        "id": t["id"],
                        "title": t["title"],
                        "selftext": t.get("selftext", ""),
                        "permalink": t["permalink"],
                        "created_utc": t["created_utc"],
                        "subreddit": t["subreddit"],
                        "comments": [
                            {
                                "id": c["comment_id"],
                                "parent_id": c["parent_id"],
                                "body": c["body"],
                                "permalink": c.get("permalink", ""),
                                "created_utc": c["created_utc"],
                                "depth": c.get("depth", 0),
                            }
                            for c in t.get("comments", [])
                        ],
                    }
        raise RedditAPIError(f"fixture thread {thread_id} not found")


def store_collection(store, result: CollectionResult, run_id: str) -> None:
    """Persist a CollectionResult into the DuckDB store (upserts)."""
    for thread in result.threads:
        store.upsert_thread(
            {
                "thread_id": thread["id"],
                "subreddit": thread.get("subreddit", ""),
                "title": thread.get("title", ""),
                "selftext": thread.get("selftext", ""),
                "permalink": thread.get("permalink", ""),
                "utc_date": _to_utc(thread["created_utc"]),
                "search_term": thread.get("search_term", ""),
                "created_at_run": run_id,
            }
        )
        for c in thread.get("comments", []):
            store.upsert_comment(
                {
                    "comment_id": c["id"],
                    "thread_id": thread["id"],
                    "parent_id": c.get("parent_id", ""),
                    "body": c.get("body", ""),
                    "permalink": c.get("permalink", ""),
                    "utc_date": _to_utc(c["created_utc"]),
                    "depth": c.get("depth", 0),
                    "created_at_run": run_id,
                }
            )
    for row in result.coverage:
        store.upsert_coverage(
            {
                "query": row.query,
                "subreddit": row.subreddit,
                "window_days": row.window_days,
                "threads_found": row.threads_found,
                "threads_fetched": row.threads_fetched,
                "comments_fetched": row.comments_fetched,
                "requests_used": row.requests_used,
                "status": row.status,
                "reason": row.reason,
                "run_id": run_id,
            }
        )