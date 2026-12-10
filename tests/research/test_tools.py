"""Governed research tools tests — offline via FakeRedditClient + temp DuckDB.

Covers the HAI-1297 guarantees that must survive the agent-driven crawl:
budget charging, dedupe by Reddit IDs, parent_id preservation, no author
fields, incomplete != empty, allowlist enforcement, paraphrase-only evidence,
retelling incident linking, and coverage numbers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from research.collector import Budget, FakeRedditClient
from research.store import Store
from research.tools import ResearchSession, build_research_tools, research_tool_specs

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "research"


@pytest.fixture()
def session(tmp_path):
    store = Store(tmp_path / "research.duckdb")
    budget = Budget(max_requests=10)
    client = FakeRedditClient(FIXTURES)
    sess = ResearchSession(
        store=store,
        budget=budget,
        client=client,
        run_id="testrun",
        subreddits=["AI_Agents", "n8n"],
        max_threads=30,
        max_reply_depth=3,
    )
    yield sess
    store.close()


# ---- reddit.search -----------------------------------------------------------


def test_search_stores_threads_and_charges_budget(session):
    result = session.search("AI_Agents", "my agent keeps failing", days=30)
    assert result["status"] == "ok"
    assert result["stored"] >= 1
    ids = {t["thread_id"] for t in result["threads"]}
    assert {"t100"} <= ids
    # budget charged: exactly one search request
    assert session.budget_used() == 1
    # threads stored with dedupe keys
    assert session.store.find_reddit_id("t100") == "threads"
    first = result["threads"][0]
    assert set(first) == {"thread_id", "title", "utc_date", "num_comments", "permalink"}


def test_search_dedupes_by_reddit_id(session):
    session.search("AI_Agents", "my agent keeps failing", days=30)
    before = session.threads_stored()
    # searching the same query again must not double-count threads
    result = session.search("AI_Agents", "my agent keeps failing", days=30)
    assert result["stored"] == 0
    assert session.threads_stored() == before


def test_search_disallowed_subreddit_rejected(session):
    result = session.search("wallstreetbets", "anything", days=7)
    assert result["status"] == "error"
    assert result["reason"] == "subreddit_not_allowed"
    # no budget charged for a rejected call
    assert session.budget_used() == 0


def test_search_records_complete_coverage(session):
    session.search("AI_Agents", "my agent keeps failing", days=30)
    rows = session.store.all_coverage()
    assert len(rows) == 1
    assert rows[0]["status"] == "complete"
    assert rows[0]["query"] == "my agent keeps failing"


# ---- reddit.thread -----------------------------------------------------------


def test_thread_keeps_parent_id_and_has_no_author_fields(session):
    session.search("AI_Agents", "my agent keeps failing", days=30)
    result = session.thread("t100")
    assert result["status"] == "ok"
    replies = result["replies"]
    assert replies, "fixture thread t100 has comments"
    for r in replies:
        assert set(r) == {"comment_id", "parent_id", "depth", "utc_date", "text_excerpt"}
        assert "author" not in r and "user" not in r
    # parent chain preserved: c102's parent is c101
    by_id = {r["comment_id"]: r for r in replies}
    assert by_id["c102"]["parent_id"] == "c101"
    # comments stored idempotently
    assert session.store.find_reddit_id("c101") == "comments"
    again = session.thread("t100")
    assert again["status"] == "ok"


def test_thread_budget_exhaustion_returns_status_not_empty(session):
    session.budget.used = session.budget.max_requests  # spend it all
    result = session.thread("t100")
    assert result["status"] == "budget_exhausted"
    assert "detail" in result


def test_thread_api_error_marks_incomplete_not_empty(tmp_path):
    store = Store(tmp_path / "research.duckdb")
    client = FakeRedditClient(FIXTURES)
    sess = ResearchSession(
        store=store, budget=Budget(max_requests=10), client=client,
        run_id="t", subreddits=["AI_Agents"],
    )
    # a thread id that does not exist -> RedditAPIError, structured result
    out = sess.thread("does_not_exist")
    assert out["status"] == "error"
    assert out["reason"] == "api_error"
    store.close()


# ---- budget exhaustion across tools -------------------------------------------


def test_search_budget_exhausted_status(session):
    session.budget.used = session.budget.max_requests
    result = session.search("AI_Agents", "my agent keeps failing", days=30)
    assert result["status"] == "budget_exhausted"
    # coverage row marked incomplete, not silently complete/empty
    rows = session.store.all_coverage()
    assert any(r["status"] == "incomplete" and "budget" in r["reason"] for r in rows)


# ---- research.record_evidence ---------------------------------------------------


def _seed_thread(session):
    session.search("AI_Agents", "my agent keeps failing", days=30)
    session.thread("t100")


def test_record_evidence_dedupe_call_twice_one_row(session):
    _seed_thread(session)
    args = dict(
        thread_id="t100", symptom="agent loops on tool selection",
        evidence_type="firsthand_incident",
    )
    first = session.record_evidence(**args)
    second = session.record_evidence(**args)
    assert first["status"] == "ok" and second["status"] == "ok"
    assert second["deduped"] is True
    assert first["incident_id"] == second["incident_id"]
    rows = [e for e in session.store.all_evidence() if e["thread_id"] == "t100"]
    assert len(rows) == 1


def test_record_evidence_invalid_enum_rejected(session):
    _seed_thread(session)
    out = session.record_evidence(thread_id="t100", evidence_type="not_a_type")
    assert out["status"] == "error" and out["reason"] == "invalid_enum"


def test_retelling_without_incident_of_rejected(session):
    _seed_thread(session)
    out = session.record_evidence(
        thread_id="t100", comment_id="c101", evidence_type="retelling",
        symptom="heard of a duplicate alert issue",
    )
    assert out["status"] == "error" and out["reason"] == "incident_of_required"


def test_retelling_with_incident_of_creates_no_new_incident(session):
    _seed_thread(session)
    origin = session.record_evidence(
        thread_id="t100", evidence_type="firsthand_incident",
        symptom="support agent loops on multi-step tasks",
    )
    assert origin["status"] == "ok"
    followup = session.record_evidence(
        thread_id="t100", comment_id="c102", evidence_type="retelling",
        incident_of=origin["incident_id"], symptom="OP pulled it from prod after incident",
    )
    assert followup["status"] == "ok"
    assert followup["incident_id"] == origin["incident_id"]
    incidents = {e["incident_id"] for e in session.store.all_evidence()}
    assert len(incidents) == 1


def test_record_evidence_quote_length_rejected(session):
    _seed_thread(session)
    long_text = "x" * 201
    out = session.record_evidence(thread_id="t100", symptom=long_text)
    assert out["status"] == "error" and out["reason"] == "too_long"


def test_record_evidence_verbatim_quote_rejected(session):
    _seed_thread(session)
    # verbatim source text is rejected unless keep_quotes (thread path)
    thread_body = session.store.conn.execute(
        "SELECT selftext FROM threads WHERE thread_id = 't100'"
    ).fetchone()[0]
    out2 = session.record_evidence(thread_id="t100", symptom=thread_body)
    assert out2["status"] == "error" and out2["reason"] == "verbatim_quote_rejected"


def test_record_evidence_unknown_thread_rejected(session):
    out = session.record_evidence(thread_id="nope", symptom="whatever")
    assert out["status"] == "error" and out["reason"] == "unknown_thread"


# ---- research.coverage -----------------------------------------------------------


def test_coverage_numbers(session):
    session.search("AI_Agents", "my agent keeps failing", days=30)
    cov = session.coverage()
    assert cov["status"] == "ok"
    assert len(cov["coverage"]) == 1
    row = cov["coverage"][0]
    assert row["query"] == "my agent keeps failing"
    assert row["subreddit"] == "AI_Agents"
    assert cov["budget_used"] == session.budget_used()
    assert cov["budget_remaining"] == session.budget_remaining()
    assert cov["threads_stored"] == session.threads_stored()
    assert cov["max_threads"] == 30


# ---- tool wiring -------------------------------------------------------------------


def test_build_tools_names_and_invoke(session):
    tools = build_research_tools(session)
    names = [t.name for t in tools]
    assert names == ["reddit.search", "reddit.thread", "research.record_evidence",
                     "research.coverage"]
    by_name = {t.name: t for t in tools}
    out = by_name["reddit.search"].invoke(
        {"subreddit": "AI_Agents", "query": "my agent keeps failing", "days": 30}
    )
    assert out["status"] == "ok"
    cov = by_name["research.coverage"].invoke({})
    assert cov["budget_used"] >= 1


def test_tool_specs_names_and_services():
    specs = research_tool_specs()
    assert [s.name for s in specs] == ["reddit.search", "reddit.thread",
                                       "research.record_evidence", "research.coverage"]
    services = {s.name: s.service for s in specs}
    assert services["reddit.search"] == "reddit"
    assert services["reddit.thread"] == "reddit"
    assert services["research.record_evidence"] == "research"
    assert services["research.coverage"] == "research"