"""Collector tests — budget, retries, coverage semantics, offline fixtures.

All offline: FakeRedditClient reads synthetic fixtures; no network, no Reddit
credentials. Sleep is stubbed so retry/backoff tests run instantly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from research.collector import (
    Budget,
    BudgetExhaustedError,
    Collector,
    FakeRedditClient,
    RateLimiter,
    RedditAPIError,
    store_collection,
    time_filter_for_days,
)
from research.store import Store

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "research"


@pytest.fixture()
def fake_client():
    return FakeRedditClient(FIXTURES)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("research.collector._sleep", lambda s: None)


# ---- budget ---------------------------------------------------------------


def test_budget_counts_every_request(fake_client):
    budget = Budget(max_requests=3)
    collector = Collector(fake_client, budget)
    result = collector.run(["AI_Agents"], ["my agent keeps failing"], 30, 30)
    # 1 search + 3 thread fetches (t100, t103, t105)
    assert budget.used == 4 or result.interrupted
    assert result.requests_used == budget.used


def test_budget_exhaustion_marks_incomplete(fake_client):
    budget = Budget(max_requests=2)
    collector = Collector(fake_client, budget)
    result = collector.run(["AI_Agents"], ["my agent keeps failing"], 30, 30)
    # search (1) + one thread fetch (1) = budget spent; next fetch raises
    incomplete = [r for r in result.coverage if r.status == "incomplete"]
    assert incomplete, "budget exhaustion must produce an incomplete coverage row"
    assert "budget" in incomplete[0].reason
    assert result.interrupted


def test_budget_raises_when_spent():
    budget = Budget(max_requests=1)
    budget.spend(1)
    with pytest.raises(BudgetExhaustedError):
        budget.spend(1)


# ---- rate limiting / retries ----------------------------------------------


def test_rate_limiter_respects_retry_after(monkeypatch):
    slept = []
    monkeypatch.setattr("research.collector._sleep", lambda s: slept.append(s))
    limiter = RateLimiter()
    limiter.note_ratelimit({"Retry-After": "5"})
    assert limiter.wait_if_needed() == 5.0
    assert slept == [5.0]


def test_rate_limiter_respects_reset_when_nearly_spent(monkeypatch):
    import time

    slept = []
    monkeypatch.setattr("research.collector._sleep", lambda s: slept.append(s))
    limiter = RateLimiter()
    limiter.note_ratelimit({"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": str(time.time() + 3)})
    limiter.wait_if_needed()
    assert len(slept) == 1
    assert 0 < slept[0] <= 3.5


def test_retries_with_backoff_then_succeeds(monkeypatch):
    calls = {"n": 0}

    class FlakyClient:
        def search(self, subreddit, query, time_filter):
            return [{"id": "t1", "title": "x", "selftext": "", "permalink": "/p", "created_utc": 1, "subreddit": "s"}]

        def get_thread(self, thread_id):
            calls["n"] += 1
            if calls["n"] < 3:
                raise RedditAPIError("transient 500")
            return {"id": "t1", "title": "x", "selftext": "", "permalink": "/p", "created_utc": 1, "subreddit": "s", "comments": []}

    delays = []
    monkeypatch.setattr("research.collector._sleep", lambda s: delays.append(s))
    collector = Collector(FlakyClient(), Budget(10), RateLimiter(max_retries=3, base_delay=1.0))
    result = collector.run(["s"], ["q"], 30, 30)
    assert len(result.threads) == 1
    assert delays[:2] == [1.0, 2.0]  # exponential backoff


def test_persistent_api_error_marks_incomplete(monkeypatch):
    class DeadClient:
        def search(self, subreddit, query, time_filter):
            raise RedditAPIError("api down", status_code=503)

        def get_thread(self, thread_id):
            raise RedditAPIError("api down")

    collector = Collector(DeadClient(), Budget(10))
    result = collector.run(["s"], ["q"], 30, 30)
    assert len(result.coverage) == 1
    row = result.coverage[0]
    assert row.status == "incomplete"
    assert "api_error" in row.reason


# ---- coverage semantics ----------------------------------------------------


def test_partial_coverage_differs_from_zero_results(fake_client):
    """A query that hit an API error must be distinguishable from zero results."""
    budget = Budget(max_requests=100)
    collector = Collector(fake_client, budget)
    result = collector.run(
        ["AI_Agents", "n8n"],
        ["my agent keeps failing", "can't roll out", "human handoff"],
        30,
        30,
    )
    rows = {(r.query, r.subreddit): r for r in result.coverage}

    zero = rows[("human handoff", "AI_Agents")]
    assert zero.status == "complete"
    assert zero.threads_found == 0
    assert zero.reason == ""

    limited = rows[("can't roll out", "n8n")]
    assert limited.status == "incomplete"
    assert "api_error" in limited.reason

    # and the two are stored distinguishably in coverage.csv terms
    store = Store(":memory:")
    store_collection(store, result, "run-test")
    stored = {(r["query"], r["subreddit"]): r for r in store.all_coverage()}
    assert stored[("human handoff", "AI_Agents")]["status"] == "complete"
    assert stored[("can't roll out", "n8n")]["status"] == "incomplete"
    store.close()


def test_zero_results_is_complete_with_zero_rows(fake_client):
    budget = Budget(max_requests=10)
    collector = Collector(fake_client, budget)
    result = collector.run(["AI_Agents"], ["human handoff"], 30, 30)
    row = result.coverage[0]
    assert row.status == "complete"
    assert row.threads_found == 0
    assert len(result.threads) == 0


def test_max_threads_cap_marks_incomplete(fake_client):
    budget = Budget(max_requests=100)
    collector = Collector(fake_client, budget)
    result = collector.run(["AI_Agents"], ["my agent keeps failing"], 30, max_threads=1)
    assert len(result.threads) == 1
    row = result.coverage[0]
    assert row.status == "incomplete"
    assert "max_threads" in row.reason


def test_time_filter_mapping():
    assert time_filter_for_days(1) == "day"
    assert time_filter_for_days(7) == "week"
    assert time_filter_for_days(30) == "month"
    assert time_filter_for_days(90) == "year"


# ---- traversal -------------------------------------------------------------


def test_traverse_preserves_parent_links_and_depth(fake_client):
    # fixture comments are flat with parent_id links; traversal keeps them
    # linkable and respects the depth cap for genuinely nested replies.
    thread = fake_client.get_thread("t100")
    collector = Collector(fake_client, Budget(10), max_reply_depth=3)
    flat = collector.traverse_comments(thread["comments"])
    by_id = {c["id"]: c for c in flat}
    assert by_id["c101"]["parent_id"] == "t100"
    assert by_id["c102"]["parent_id"] == "c101"

    nested = [
        {"id": "r1", "parent_id": "t1", "body": "a", "replies": [
            {"id": "r2", "parent_id": "r1", "body": "b", "replies": [
                {"id": "r3", "parent_id": "r2", "body": "c", "replies": []},
            ]},
        ]},
    ]
    flat = collector.traverse_comments(nested)
    depths = {c["id"]: c["depth"] for c in flat}
    assert depths == {"r1": 0, "r2": 1, "r3": 2}

    # beyond max_reply_depth the subtree is cut
    collector2 = Collector(fake_client, Budget(10), max_reply_depth=1)
    flat2 = collector2.traverse_comments(nested)
    assert {c["id"] for c in flat2} == {"r1", "r2"}


def test_store_collection_roundtrip(fake_client):
    budget = Budget(max_requests=100)
    collector = Collector(fake_client, budget)
    result = collector.run(["AI_Agents"], ["my agent keeps failing"], 30, 30)
    store = Store(":memory:")
    store_collection(store, result, "run-1")
    assert store.count_table("threads") == 3
    assert store.count_table("comments") == 3
    # rerun is idempotent at the store level
    store_collection(store, result, "run-2")
    assert store.count_table("threads") == 3
    assert store.count_table("comments") == 3
    store.close()


def test_fixture_file_is_valid_json():
    data = json.loads((FIXTURES / "search_results.json").read_text())
    assert "queries" in data
    assert any(isinstance(v, str) for v in data["queries"].values()), (
        "fixture must include at least one API-error query for coverage tests"
    )

# ---- max_threads counts stored threads; fetch ordering ----------------------


class _ScriptedClient:
    """Each search returns ``per_search`` threads; ids in ``broken`` fail."""

    def __init__(self, per_search=5, broken=(), retryable=False):
        self.per_search = per_search
        self.broken = set(broken)
        self.retryable = retryable
        self.calls: list[tuple[str, str]] = []

    def search(self, subreddit, query, time_filter):
        self.calls.append(("search", f"{subreddit}/{query}"))
        return [
            {"id": f"{subreddit}-{query}-{i}", "title": "t", "selftext": "",
             "permalink": "/p", "created_utc": 1, "subreddit": subreddit}
            for i in range(self.per_search)
        ]

    def get_thread(self, thread_id):
        self.calls.append(("thread", thread_id))
        if thread_id in self.broken:
            raise RedditAPIError("boom", retryable=self.retryable)
        return {"id": thread_id, "title": "t", "selftext": "", "permalink": "/p",
                "created_utc": 1, "subreddit": thread_id.split("-")[0],
                "comments": [{"id": "c", "created_utc": 1}]}


def test_max_threads_counts_stored_threads_not_failed_attempts():
    broken = {f"s-q-{i}" for i in range(3)}
    client = _ScriptedClient(per_search=6, broken=broken)
    result = Collector(client, Budget(100)).run(["s"], ["q"], 30, max_threads=2)
    # three failures do not use up the cap: the two stored threads do
    assert [t["id"] for t in result.threads] == ["s-q-3", "s-q-4"]
    row = result.coverage[0]
    assert row.threads_fetched == 2
    assert "max_threads cap reached" in row.reason
    assert "api_error" in row.reason


def test_non_retryable_errors_are_not_retried():
    client = _ScriptedClient(per_search=1, broken={"s-q-0"}, retryable=False)
    budget = Budget(100)
    Collector(client, budget, RateLimiter(max_retries=3)).run(["s"], ["q"], 30, 5)
    assert client.calls.count(("thread", "s-q-0")) == 1
    assert budget.used == 2  # one search + one attempt


def test_threads_are_fetched_right_after_each_search():
    client = _ScriptedClient(per_search=5)
    collector = Collector(client, Budget(100), max_threads_per_search=2)
    result = collector.run(["a", "b"], ["q1", "q2"], 30, max_threads=30)
    # query-major: q1 across every subreddit, then q2
    assert client.calls[:4] == [
        ("search", "a/q1"), ("thread", "a-q1-0"), ("thread", "a-q1-1"), ("search", "b/q1"),
    ]
    assert len(result.threads) == 8  # 4 searches x 2
    assert all("max_threads_per_search" in r.reason for r in result.coverage)


def test_small_budget_still_yields_threads_with_many_planned_searches():
    """The pilot shape: 91 planned searches, 150 requests. Threads arrive early."""
    subs = [f"s{i}" for i in range(7)]
    queries = [f"q{i}" for i in range(13)]
    client = _ScriptedClient(per_search=50)
    collector = Collector(client, Budget(150), max_threads_per_search=2)
    result = collector.run(subs, queries, 30, max_threads=30)
    assert len(result.threads) == 30
    assert len(result.coverage) == 91
    # 15 searches x (1 search + 2 fetches); no searches after the cap
    assert result.requests_used == 45
    assert not result.interrupted
    assert {t["subreddit"] for t in result.threads} == set(subs)
    unsearched = [r for r in result.coverage if r.reason.startswith("not searched")]
    assert len(unsearched) == 91 - 15
    assert all(r.reason == "not searched: max_threads cap reached" for r in unsearched)


def test_max_searches_cap_and_unsearched_pairs_get_coverage_rows():
    client = _ScriptedClient(per_search=0)
    result = Collector(client, Budget(100), max_searches=2).run(
        ["a"], ["q1", "q2", "q3"], 30, 30
    )
    assert [c for c in client.calls if c[0] == "search"] == [("search", "a/q1"), ("search", "a/q2")]
    last = result.coverage[2]
    assert (last.query, last.status) == ("q3", "incomplete")
    assert last.reason == "not searched: max_searches cap reached"
    assert last.requests_used == 0


def test_pairs_after_budget_exhaustion_are_listed_incomplete():
    client = _ScriptedClient(per_search=3)
    result = Collector(client, Budget(3)).run(["a"], ["q1", "q2", "q3"], 30, 30)
    assert result.interrupted
    assert [r.query for r in result.coverage] == ["q1", "q2", "q3"]
    assert result.coverage[2].reason == "not searched: request budget exhausted"
    # per-row attribution reconciles with the budget total
    assert sum(r.requests_used for r in result.coverage) == result.requests_used == 3


def test_search_is_not_sent_when_budget_is_spent():
    client = _ScriptedClient(per_search=0)
    Collector(client, Budget(1)).run(["a"], ["q1", "q2"], 30, 30)
    assert client.calls == [("search", "a/q1")]
