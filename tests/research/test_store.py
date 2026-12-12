"""Tests for src/research/store.py — DuckDB state, idempotency, deletion.

Offline only: synthetic fixture data is inserted directly through the store
API (no Reddit client, no network).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from research.store import Store

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "research"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "research.duckdb")
    yield s
    s.close()


def _ts(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None)


def load_fixture_threads():
    data = json.loads((FIXTURES / "search_results.json").read_text())
    threads = []
    for key, items in data["queries"].items():
        if isinstance(items, list):
            for t in items:
                threads.append(t)
    return threads


def insert_thread(store: Store, t: dict, run_id: str = "run1") -> None:
    store.upsert_thread(
        {
            "thread_id": t["thread_id"],
            "subreddit": t["subreddit"],
            "title": t["title"],
            "selftext": t.get("selftext", ""),
            "permalink": t["permalink"],
            "utc_date": _ts(t["created_utc"]),
            "search_term": t["search_term"],
            "created_at_run": run_id,
        }
    )
    for c in t.get("comments", []):
        store.upsert_comment(
            {
                "comment_id": c["comment_id"],
                "thread_id": t["thread_id"],
                "parent_id": c["parent_id"],
                "body": c["body"],
                "permalink": c.get("permalink", ""),
                "utc_date": _ts(c["created_utc"]),
                "depth": c.get("depth", 0),
                "created_at_run": run_id,
            }
        )


def test_upsert_thread_and_comment_roundtrip(store):
    t = load_fixture_threads()[0]
    insert_thread(store, t)
    threads = store.all_threads()
    assert len(threads) == 1
    assert threads[0]["thread_id"] == "t100"
    comments = store.all_comments()
    assert len(comments) == 2
    # parent/child links preserved so a reply can clarify the original report
    by_id = {c["comment_id"]: c for c in comments}
    assert by_id["c102"]["parent_id"] == "c101"
    assert by_id["c101"]["parent_id"] == "t100"


def test_rerun_same_fixtures_is_idempotent(store):
    """Rerunning with the same fixtures must not duplicate rows (upserts)."""
    threads = load_fixture_threads()
    for t in threads:
        insert_thread(store, t, run_id="run1")
    before = (store.count_table("threads"), store.count_table("comments"))

    # simulate a rerun with identical data under a new run id
    for t in threads:
        insert_thread(store, t, run_id="run2")
    after = (store.count_table("threads"), store.count_table("comments"))
    assert before == after
    # created_at_run reflects the latest upsert
    assert store.all_threads()[0]["created_at_run"] == "run2"


def test_delete_thread_removes_comments_and_evidence(store):
    threads = load_fixture_threads()
    insert_thread(store, threads[0], run_id="run1")  # t100 + c101 + c102
    store.upsert_evidence(
        {
            "incident_id": "inc-t100",
            "thread_id": "t100",
            "comment_id": None,
            "permalink": "/r/AI_Agents/comments/t100/",
            "utc_date": _ts(1763683200),
            "subreddit": "AI_Agents",
            "search_term": "my agent keeps failing",
            "evidence_type": "firsthand_incident",
            "run_id": "run1",
        }
    )
    store.upsert_evidence(
        {
            "incident_id": "inc-c102",
            "thread_id": "t100",
            "comment_id": "c102",
            "permalink": "/r/AI_Agents/comments/t100/c102/",
            "utc_date": _ts(1763780000),
            "subreddit": "AI_Agents",
            "search_term": "my agent keeps failing",
            "evidence_type": "firsthand_incident",
            "run_id": "run1",
        }
    )
    assert store.count_table("evidence") == 2

    deleted = store.delete_by_reddit_id("t100")
    assert deleted["threads"] == 1
    assert deleted["comments"] == 2
    assert deleted["evidence"] == 2
    assert store.count_table("threads") == 0
    assert store.count_table("comments") == 0
    assert store.count_table("evidence") == 0


def test_delete_comment_removes_only_that_comment_and_its_evidence(store):
    threads = load_fixture_threads()
    insert_thread(store, threads[0], run_id="run1")
    store.upsert_evidence(
        {
            "incident_id": "inc-c102",
            "thread_id": "t100",
            "comment_id": "c102",
            "permalink": "/x/",
            "utc_date": _ts(1763780000),
            "subreddit": "AI_Agents",
            "search_term": "s",
            "evidence_type": "firsthand_incident",
            "run_id": "run1",
        }
    )
    deleted = store.delete_by_reddit_id("c102")
    assert deleted["comments"] == 1
    assert deleted["evidence"] == 1
    # thread and sibling comment survive
    assert store.count_table("threads") == 1
    assert store.count_table("comments") == 1
    remaining = {c["comment_id"] for c in store.all_comments()}
    assert remaining == {"c101"}


def test_delete_unknown_id_is_noop(store):
    deleted = store.delete_by_reddit_id("nope")
    assert deleted == {"threads": 0, "comments": 0, "evidence": 0}


def test_coverage_upsert_and_distinguishable_status(store):
    store.upsert_coverage(
        {
            "query": "zero results query",
            "subreddit": "AI_Agents",
            "window_days": 30,
            "threads_found": 0,
            "threads_fetched": 0,
            "comments_fetched": 0,
            "requests_used": 1,
            "status": "complete",
            "reason": "",
            "run_id": "run1",
        }
    )
    store.upsert_coverage(
        {
            "query": "limited query",
            "subreddit": "n8n",
            "window_days": 30,
            "threads_found": 5,
            "threads_fetched": 2,
            "comments_fetched": 3,
            "requests_used": 4,
            "status": "incomplete",
            "reason": "api_error: rate limit exceeded",
            "run_id": "run1",
        }
    )
    rows = {(r["query"], r["subreddit"]): r for r in store.all_coverage()}
    assert rows[("zero results query", "AI_Agents")]["status"] == "complete"
    assert rows[("limited query", "n8n")]["status"] == "incomplete"
    # re-recording a row within the same run upserts instead of duplicating
    store.upsert_coverage(
        {
            "query": "zero results query",
            "subreddit": "AI_Agents",
            "window_days": 30,
            "threads_found": 0,
            "status": "complete",
            "run_id": "run1",
        }
    )
    assert store.count_table("coverage") == 2
    # another run's coverage is kept separately, never mixed into run1's
    store.upsert_coverage(
        {
            "query": "zero results query",
            "subreddit": "AI_Agents",
            "window_days": 30,
            "requests_used": 1,
            "status": "complete",
            "run_id": "run2",
        }
    )
    assert store.count_table("coverage") == 3
    assert len(store.all_coverage("run1")) == 2
    assert [r["run_id"] for r in store.all_coverage("run2")] == ["run2"]


def test_legacy_coverage_table_is_rekeyed_per_run(tmp_path):
    """A DB created before coverage was keyed per run is migrated in place."""
    import duckdb

    db = tmp_path / "legacy.duckdb"
    conn = duckdb.connect(str(db))
    conn.execute(
        """CREATE TABLE coverage (query TEXT NOT NULL, subreddit TEXT NOT NULL,
        window_days INTEGER NOT NULL, threads_found INTEGER DEFAULT 0,
        threads_fetched INTEGER DEFAULT 0, comments_fetched INTEGER DEFAULT 0,
        requests_used INTEGER DEFAULT 0, status TEXT NOT NULL DEFAULT 'complete',
        reason TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL,
        PRIMARY KEY (query, subreddit))"""
    )
    conn.execute("INSERT INTO coverage VALUES ('q', 's', 30, 1, 1, 0, 2, 'complete', '', 'old')")
    conn.close()

    s = Store(db)
    assert [r["run_id"] for r in s.all_coverage()] == ["old"]
    s.upsert_coverage({"query": "q", "subreddit": "s", "run_id": "new"})
    assert s.count_table("coverage") == 2
    s.close()


def test_run_modes_and_latest_run(store):
    assert store.run_modes() == set() and store.latest_run_id() is None
    store.start_run({"live": False})  # legacy params without "mode"
    live_id = store.start_run({"mode": "live", "live": True})
    assert store.run_modes() == {"offline", "live"}
    assert store.latest_run_id() == live_id


def test_checkpoint_roundtrip(store):
    store.save_checkpoint("search:my agent keeps failing|AI_Agents", {"done": True, "n": 3})
    cp = store.load_checkpoint("search:my agent keeps failing|AI_Agents")
    assert cp == {"done": True, "n": 3}
    store.save_checkpoint("search:my agent keeps failing|AI_Agents", {"done": True, "n": 9})
    assert store.load_checkpoint("search:my agent keeps failing|AI_Agents")["n"] == 9
    assert store.load_checkpoint("missing") is None


def test_runs_lifecycle(store):
    run_id = store.start_run({"days": 30, "max_threads": 30})
    store.finish_run(run_id, requests_used=7)
    row = store.conn.execute(
        "SELECT status, requests_used FROM runs WHERE run_id = ?", [run_id]
    ).fetchone()
    assert row == ("complete", 7)


def test_no_author_fields_in_schema(store):
    """Author names must never be storable — schema has no author columns."""
    cols = {
        r[1]
        for r in store.conn.execute("PRAGMA table_info('threads')").fetchall()
    } | {
        r[1]
        for r in store.conn.execute("PRAGMA table_info('comments')").fetchall()
    }
    assert not any("author" in c or "user" in c for c in cols)