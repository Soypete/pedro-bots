"""Unit tests for PB2: monitor classification routed through agentware.

Covers the audit + response-validation guardrail wiring with a fake LLM —
no secrets, no network.
"""
import json
from unittest.mock import MagicMock, patch

from haikeilabs.agentware.middleware import AuditFilter


def _valid_payload(**overrides):
    payload = {
        "classification": "INTERESTING",
        "confidence": 0.9,
        "reason": "Relevant to LLMs",
        "summary": "New model release",
    }
    payload.update(overrides)
    return payload


def _fake_llm(content: str) -> MagicMock:
    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=content)
    return llm


# --- valid JSON passes through the guardrail ---

@patch("core.agents.monitor.get_llm")
def test_classify_valid_json_passes_guardrail(mock_get_llm):
    from core.agents.monitor import _classify_post
    from core.middleware_config import build_classify_middleware

    llm = _fake_llm(json.dumps(_valid_payload()))
    mock_get_llm.return_value = llm
    mw, auditor = build_classify_middleware(llm)

    result = _classify_post({"post_id": "p1", "text": "x"}, middleware=mw, auditor=auditor)

    assert result["classification"] == "INTERESTING"
    assert result["confidence"] == 0.9


# --- missing field is rejected by the guardrail and retried ---

@patch("core.agents.monitor.get_llm")
def test_classify_missing_field_rejected_then_retried(mock_get_llm):
    from core.agents.monitor import _classify_post
    from core.middleware_config import build_classify_middleware

    llm = MagicMock()
    llm.invoke.side_effect = [
        # First response is missing "summary" — guardrail must reject it.
        MagicMock(content=json.dumps({"classification": "INTERESTING", "confidence": 0.8, "reason": "ok"})),
        MagicMock(content=json.dumps(_valid_payload())),
    ]
    mock_get_llm.return_value = llm
    mw, auditor = build_classify_middleware(llm)

    result = _classify_post({"post_id": "p2", "text": "x"}, middleware=mw, auditor=auditor)

    assert result["classification"] == "INTERESTING"
    # Two attempts: the invalid one was rejected, the valid one accepted.
    assert llm.invoke.call_count == 2


@patch("core.agents.monitor.get_llm")
def test_classify_all_attempts_invalid_falls_back(mock_get_llm):
    from core.agents.monitor import _classify_post
    from core.middleware_config import build_classify_middleware

    llm = MagicMock()
    llm.invoke.side_effect = [
        MagicMock(content=json.dumps({"classification": "INTERESTING", "confidence": 0.5, "reason": "r"}))
        for _ in range(3)
    ]
    mock_get_llm.return_value = llm
    mw, auditor = build_classify_middleware(llm)

    result = _classify_post({"post_id": "p3", "text": "x"}, middleware=mw, auditor=auditor)

    assert result["classification"] == "NOT_INTERESTING"
    assert result["reason"] == "parse error"
    assert llm.invoke.call_count == 3


# --- the classification call appears in the audit log ---

@patch("core.agents.monitor.get_llm")
def test_classification_call_appears_in_audit_log(mock_get_llm):
    from core.agents.monitor import _classify_post
    from core.middleware_config import CLASSIFY_TOOL_NAME, build_classify_middleware

    llm = _fake_llm(json.dumps(_valid_payload()))
    mock_get_llm.return_value = llm
    mw, auditor = build_classify_middleware(llm)

    _classify_post({"post_id": "p4", "text": "x"}, middleware=mw, auditor=auditor)

    records = auditor.query(AuditFilter(tool_name=CLASSIFY_TOOL_NAME))
    assert len(records) == 1
    record = records[0]
    assert record.decision.action.value == "allow"
    assert record.framework == "langchain"
    assert record.session_id == "monitor"


@patch("core.agents.monitor.get_llm")
def test_audit_records_every_attempt(mock_get_llm):
    """Each retried attempt is audited, so the trail shows rejected outputs too."""
    from core.agents.monitor import _classify_post
    from core.middleware_config import CLASSIFY_TOOL_NAME, build_classify_middleware

    llm = MagicMock()
    llm.invoke.side_effect = [
        MagicMock(content="not json at all"),
        MagicMock(content=json.dumps(_valid_payload())),
    ]
    mock_get_llm.return_value = llm
    mw, auditor = build_classify_middleware(llm)

    _classify_post({"post_id": "p5", "text": "x"}, middleware=mw, auditor=auditor)

    records = auditor.query(AuditFilter(tool_name=CLASSIFY_TOOL_NAME))
    assert len(records) == 2


# --- run_monitor wires the classify middleware end to end ---

@patch("core.agents.monitor.send_discord_message")
@patch("core.agents.monitor.store_classification")
@patch("core.agents.monitor.get_seen_post_ids", return_value=set())
@patch("core.agents.monitor.load_active_topics", return_value=["LocalLLaMA"])
@patch("core.agents.monitor.search_reddit_posts")
@patch("core.agents.monitor.get_llm")
def test_run_monitor_routes_classification_through_middleware(
    mock_get_llm, mock_fetch, _mock_topics, _mock_seen, mock_store, mock_discord
):
    from core.agents.monitor import run_monitor
    from core.middleware_config import CLASSIFY_TOOL_NAME

    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=json.dumps(_valid_payload()))
    mock_get_llm.return_value = llm
    post = {
        "post_id": "p6",
        "text": "Test post p6\n\nbody",
        "author_handle": "u",
        "created_at": __import__("time").time(),
        "post_url": "https://reddit.com/r/LocalLLaMA/comments/p6",
        "topic_query": "LocalLLaMA",
        "score": 100,
        "num_comments": 1,
    }
    mock_fetch.return_value = [post]

    run_monitor(dry_run=True)

    # The LLM was invoked (through middleware) and the post was classified.
    assert llm.invoke.called