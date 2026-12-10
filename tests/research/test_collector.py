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