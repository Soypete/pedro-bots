"""PrawClient against real PRAW objects, offline.

A fake requests.Session answers PRAW's HTTP calls with canned Reddit JSON, so
real praw Submission / Comment / CommentForest / MoreComments objects are
built and traversed with no network and dummy credentials. This is the
regression test for the live pilot failure ('CommentForest' object has no
attribute '_first_comment_tree').
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import pytest

from research.collector import (
    Budget,
    BudgetExhaustedError,
    Collector,
    PrawClient,
    RedditAPIError,
)

DUMMY_CREDENTIALS = ("dummy-id", "dummy-secret", "research-tests/0.1 (offline)")


class FakeResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)
        self.content = self.text.encode()
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._payload


def _comment(cid, parent, link, body, depth, replies=None):
    return {
        "kind": "t1",
        "data": {
            "id": cid,
            "name": f"t1_{cid}",
            "parent_id": parent,
            "link_id": link,
            "body": body,
            "permalink": f"/r/AI_Agents/comments/abc/x/{cid}/",
            "created_utc": 1765000000.0,
            "depth": depth,
            "subreddit": "AI_Agents",
            "replies": {"kind": "Listing", "data": {"children": replies or []}}
            if replies
            else "",
        },
    }


def _more(mid, parent, children, depth):
    return {
        "kind": "more",
        "data": {
            "id": mid,
            "name": f"t1_{mid}",
            "parent_id": parent,
            "count": len(children),
            "children": children,
            "depth": depth,
        },
    }


SUBMISSION = {
    "kind": "t3",
    "data": {
        "id": "abc",
        "name": "t3_abc",
        "title": "agent keeps calling the wrong tool",
        "selftext": "synthetic body",
        "permalink": "/r/AI_Agents/comments/abc/x/",
        "created_utc": 1765000000.0,
        "subreddit": "AI_Agents",
        "num_comments": 6,
    },
}

# c1 -> c2 -> c3 -> c4 (depth 3) ; c5 top-level ; one MoreComments for m1
COMMENT_TREE = [
    _comment(
        "c1", "t3_abc", "t3_abc", "top", 0,
        replies=[
            _comment(
                "c2", "t1_c1", "t3_abc", "reply", 1,
                replies=[
                    _comment(
                        "c3", "t1_c2", "t3_abc", "[removed]", 2,
                        replies=[_comment("c4", "t1_c3", "t3_abc", "deep", 3)],
                    )
                ],
            )
        ],
    ),
    _comment("c5", "t3_abc", "t3_abc", "second top", 0),
    _more("m1", "t3_abc", ["c6"], 0),
]

MORE_CHILDREN = {
    "json": {
        "errors": [],
        "data": {"things": [_comment("c6", "t3_abc", "t3_abc", "expanded", 0)]},
    }
}


class FakeSession:
    """requests.Session stand-in: routes PRAW's calls to canned JSON."""

    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.calls: list[str] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        path = urlparse(url).path
        self.calls.append(path)
        if path.endswith("/api/v1/access_token"):
            return FakeResponse(
                200,
                {"access_token": "t", "expires_in": 3600, "scope": "*", "token_type": "bearer"},
            )
        if path.startswith("/comments/abc"):
            return FakeResponse(
                200,
                [
                    {"kind": "Listing", "data": {"children": [SUBMISSION]}},
                    {"kind": "Listing", "data": {"children": COMMENT_TREE}},
                ],
            )
        if path.startswith("/api/morechildren"):
            return FakeResponse(200, MORE_CHILDREN)
        if path.startswith("/r/AI_Agents/search"):
            return FakeResponse(
                200,
                {"kind": "Listing", "data": {"after": None, "children": [SUBMISSION]}},
            )
        if path.startswith("/comments/gone"):
            return FakeResponse(404, {"message": "Not Found", "error": 404})
        raise AssertionError(f"unexpected request {method} {path}")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("research.collector._sleep", lambda s: None)


def _client(budget=None, **kwargs) -> tuple[PrawClient, FakeSession]:
    session = FakeSession()
    client = PrawClient(budget, credentials=DUMMY_CREDENTIALS, session=session, **kwargs)
    return client, session


def test_get_thread_walks_real_praw_comment_forest():
    client, _ = _client(max_reply_depth=3)
    thread = client.get_thread("abc")
    by_id = {c["id"]: c for c in thread["comments"]}
    # [removed] c3 is not stored, but its reply c4 still is
    assert set(by_id) == {"c1", "c2", "c4", "c5"}
    assert by_id["c1"]["parent_id"] == "abc"
    assert by_id["c2"]["parent_id"] == "c1"
    assert by_id["c4"]["parent_id"] == "c3"
    assert by_id["c4"]["link_id"] == "abc"
    assert {c["id"]: c["depth"] for c in thread["comments"]} == {
        "c1": 0, "c2": 1, "c4": 3, "c5": 0,
    }
    assert thread["subreddit"] == "AI_Agents"
    assert by_id["c1"]["permalink"].startswith("https://reddit.com/r/AI_Agents/")


def test_get_thread_respects_max_reply_depth():
    client, _ = _client(max_reply_depth=1)
    thread = client.get_thread("abc")
    assert {c["id"] for c in thread["comments"]} == {"c1", "c2", "c5"}


def test_every_http_request_is_metered_including_replace_more():
    budget = Budget(10)
    client, session = _client(budget, max_more_comments=5)
    thread = client.get_thread("abc")
    assert "c6" in {c["id"] for c in thread["comments"]}  # MoreComments expanded
    # token + thread fetch + one morechildren expansion
    assert len(session.calls) == 3
    assert budget.used == len(session.calls)


def test_replace_more_is_bounded_by_remaining_budget():
    budget = Budget(2)  # token + thread fetch, nothing left for expansions
    client, session = _client(budget, max_more_comments=5)
    thread = client.get_thread("abc")
    assert "c6" not in {c["id"] for c in thread["comments"]}
    assert budget.used == 2 == len(session.calls)


def test_budget_is_checked_before_the_request_is_sent():
    budget = Budget(1)  # only the token fits
    client, session = _client(budget)
    with pytest.raises(BudgetExhaustedError):
        client.get_thread("abc")
    assert budget.used == 1 == len(session.calls)


def test_not_found_is_not_retryable():
    client, _ = _client()
    with pytest.raises(RedditAPIError) as err:
        client.get_thread("gone")
    assert err.value.status_code == 404
    assert err.value.retryable is False


def test_collector_with_praw_client_stores_threads_and_reconciles_budget():
    budget = Budget(20)
    client, session = _client(budget, max_more_comments=1)
    collector = Collector(client, budget, max_reply_depth=3)
    result = collector.run(["AI_Agents"], ["wrong tool"], 30, max_threads=5)
    assert [t["id"] for t in result.threads] == ["abc"]
    row = result.coverage[0]
    assert row.threads_fetched == 1
    assert row.comments_fetched == 5
    # the client meters itself: no double counting by the collector
    assert budget.used == len(session.calls) == row.requests_used
    assert sum(r.requests_used for r in result.coverage) == result.requests_used
