"""Retag + LLM-timeout tests (HAI-1297).

Offline only: synthetic fixtures, stub backends, no network, no Reddit.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from research.config import ResearchConfig
from research.pipeline import make_backend

# ---- configurable LLM timeout ------------------------------------------------


def test_config_file_sets_llm_timeout(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("defaults:\n  llm_timeout_seconds: 240\n")
    assert ResearchConfig.load(cfg_file).llm_timeout_seconds == 240


def test_shipped_config_raises_the_timeout_past_agentware_default():
    assert ResearchConfig.load().llm_timeout_seconds > 60


def test_cli_flag_overrides_llm_timeout():
    cfg = ResearchConfig.load()
    cfg.apply_cli(argparse.Namespace(llm_timeout=95))
    assert cfg.llm_timeout_seconds == 95.0


def test_backend_client_uses_the_configured_timeout():
    backend = make_backend(180)
    try:
        timeout = backend.client.timeout
        assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (180,) * 4
    finally:
        backend.client.close()


def test_backend_rejects_non_positive_timeout():
    with pytest.raises(ValueError):
        make_backend(0)


# ---- tagged_by is stored -------------------------------------------------------


def test_store_adds_tagged_by_to_an_existing_db(tmp_path):
    import duckdb

    from research.store import SCHEMA_SQL, Store

    db = tmp_path / "old.duckdb"
    conn = duckdb.connect(str(db))
    conn.execute(SCHEMA_SQL.replace(",\n    tagged_by TEXT", ""))
    conn.execute(
        "INSERT INTO evidence (incident_id, thread_id, permalink, utc_date, subreddit, "
        "search_term, run_id, updated_at) VALUES ('thread-a', 'a', '/r/x', now(), 'x', 'q', 'r1', now())"
    )
    conn.close()

    store = Store(db)
    try:
        [row] = store.all_evidence()
        assert row["tagged_by"] is None  # pre-existing rows: tagger unknown
    finally:
        store.close()


def test_run_records_which_tagger_tagged_each_row(tmp_path):
    from research.pipeline import run_pipeline
    from research.store import Store

    run_pipeline(db_path=tmp_path / "r.duckdb", export_dir=tmp_path / "out")
    store = Store(tmp_path / "r.duckdb")
    try:
        rows = store.all_evidence()
        assert rows and {r["tagged_by"] for r in rows} == {"rules"}
    finally:
        store.close()


# ---- retag ---------------------------------------------------------------------

from research.pipeline import retag_evidence, run_pipeline  # noqa: E402
from research.store import Store  # noqa: E402
from research.tagger import TagResult  # noqa: E402

LLM_TAGS = {
    "workflow": "support_agent",
    "rollout_stage": "production",
    "symptom": "llm symptom",
    "operational_impact": "llm impact",
    "workaround": "llm workaround",
    "topic": "llm topic",
    "evidence_type": "firsthand_incident",
    "location": "unknown",
}


class StubLLMTagger:
    """Tags like the LLM would; records every incident it was asked about."""

    def __init__(self, fail: bool = False) -> None:
        self.seen: list[str] = []
        self.fail = fail

    def tag(self, items):
        out = {}
        for item in items:
            self.seen.append(item.incident_id)
            if self.fail:
                out[item.incident_id] = TagResult(tagged_by="rules")
            else:
                out[item.incident_id] = TagResult(**LLM_TAGS, tagged_by="llm")
        return out


@pytest.fixture()
def no_reddit(monkeypatch):
    """Any attempt to build a Reddit client or collector fails the test."""

    def forbidden(*_a, **_k):
        raise AssertionError("retag must never construct a Reddit client or collector")

    for name in ("PrawClient", "FakeRedditClient", "Collector"):
        monkeypatch.setattr(f"research.pipeline.{name}", forbidden)
        monkeypatch.setattr(f"research.collector.{name}", forbidden)


@pytest.fixture()
def seeded(tmp_path):
    """An offline DB whose evidence was rules-tagged, with one row then marked
    as LLM-tagged."""
    db, out = tmp_path / "r.duckdb", tmp_path / "out"
    run_pipeline(db_path=db, export_dir=out)
    store = Store(db)
    try:
        ids = sorted(store.evidence_tagged_by())
        store.update_evidence_tags(ids[0], {**LLM_TAGS, "symptom": "kept", "tagged_by": "llm"})
    finally:
        store.close()
    return {"db": db, "out": out, "llm_id": ids[0], "fallback_ids": ids[1:]}


def _evidence(db) -> dict[str, dict]:
    store = Store(db)
    try:
        return {r["incident_id"]: r for r in store.all_evidence()}
    finally:
        store.close()


def _retag(seeded, tagger, **kw):
    return retag_evidence(db_path=seeded["db"], export_dir=seeded["out"], tagger=tagger, **kw)


def test_retag_updates_only_fallback_rows(seeded, no_reddit):
    before = _evidence(seeded["db"])
    tagger = StubLLMTagger()
    result = _retag(seeded, tagger)

    assert sorted(tagger.seen) == seeded["fallback_ids"]
    assert result.candidates == result.llm_tagged == len(seeded["fallback_ids"])
    after = _evidence(seeded["db"])
    assert after[seeded["llm_id"]] == before[seeded["llm_id"]]  # untouched
    for iid in seeded["fallback_ids"]:
        row = after[iid]
        assert row["tagged_by"] == "llm" and row["symptom"] == "llm symptom"
        # only tags change: identity, provenance and dates stay
        for col in ("thread_id", "permalink", "utc_date", "search_term", "run_id", "quote"):
            assert row[col] == before[iid][col]


def test_retag_is_idempotent(seeded, no_reddit):
    _retag(seeded, StubLLMTagger())
    first = _evidence(seeded["db"])
    again = StubLLMTagger()
    result = _retag(seeded, again)
    assert again.seen == [] and result.candidates == 0
    second = _evidence(seeded["db"])
    assert {k: {c: v for c, v in r.items() if c != "updated_at"} for k, r in first.items()} == {
        k: {c: v for c, v in r.items() if c != "updated_at"} for k, r in second.items()
    }


def test_retag_rules_fallback_is_idempotent(seeded, no_reddit):
    strip = lambda rows: {k: {c: v for c, v in r.items() if c != "updated_at"} for k, r in rows.items()}  # noqa: E731
    _retag(seeded, None)  # offline: rules
    first = strip(_evidence(seeded["db"]))
    _retag(seeded, None)
    assert strip(_evidence(seeded["db"])) == first


def test_retag_never_downgrades_an_llm_row(seeded, no_reddit):
    result = _retag(seeded, StubLLMTagger(fail=True), only_fallback=False)
    assert result.kept == 1 and result.fallback == len(seeded["fallback_ids"])
    assert _evidence(seeded["db"])[seeded["llm_id"]]["symptom"] == "kept"


def test_retag_limit(seeded, no_reddit):
    tagger = StubLLMTagger()
    result = _retag(seeded, tagger, limit=1)
    assert result.candidates == 1 and len(tagger.seen) == 1


def test_retag_records_a_retag_run_and_reexports(seeded, no_reddit):
    import csv
    import json

    (seeded["out"] / "evidence.csv").unlink()
    result = _retag(seeded, StubLLMTagger())
    store = Store(seeded["db"])
    try:
        params, requests = store.conn.execute(
            "SELECT params_json, requests_used FROM runs WHERE run_id = ?", [result.run_id]
        ).fetchone()
        assert json.loads(params)["mode"] == "retag" and requests == 0
        # a retag run neither changes the DB's data mode nor owns coverage
        assert store.run_modes() == {"offline"}
        assert store.latest_run_id() != result.run_id
    finally:
        store.close()
    with (seeded["out"] / "evidence.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert {r["symptom"] for r in rows} >= {"llm symptom"}
    with (seeded["out"] / "coverage.csv").open() as f:
        assert list(csv.DictReader(f))  # coverage of the collection run, not empty


def test_live_retag_refuses_an_offline_db(seeded, no_reddit):
    from research.pipeline import MixedModeError

    with pytest.raises(MixedModeError):
        _retag(seeded, StubLLMTagger(), live=True)


# ---- live retag: governed LLM path ----------------------------------------------


class RecordingEvaluator:
    def __init__(self, allow: bool = True) -> None:
        self.calls: list[str] = []
        self.allow = allow

    def evaluate(self, tool_name, args, caller):
        from haikeilabs.agentware.middleware import Action, Decision

        self.calls.append(tool_name)
        return Decision(action=Action.ALLOW if self.allow else Action.DENY, reason="test")


def _live_db(tmp_path) -> Path:
    """A live-mode DB holding one rules-tagged evidence row."""
    from datetime import datetime

    db = tmp_path / "live.duckdb"
    store = Store(db)
    try:
        run_id = store.start_run({"mode": "live", "live": True})
        when = datetime(2026, 11, 1)
        store.upsert_thread(
            {"thread_id": "t1", "subreddit": "AI_Agents", "title": "Synthetic agent loop",
             "selftext": "Our agent retries forever in production.", "permalink": "/r/x/t1",
             "utc_date": when, "search_term": "won't stop"}
        )
        store.upsert_evidence(
            {"incident_id": "thread-t1", "thread_id": "t1", "permalink": "/r/x/t1",
             "utc_date": when, "subreddit": "AI_Agents", "search_term": "won't stop",
             "run_id": run_id, "tagged_by": "rules"}
        )
        store.finish_run(run_id, 3)
    finally:
        store.close()
    return db


def _fake_backend(responses):
    import json as _json

    from haikeilabs.agentware.llm.response import Response

    class Backend:
        calls = 0

        def complete(self, messages, tools=None):
            Backend.calls += 1
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return Response(content=_json.dumps(item), tool_calls=[])

    return Backend()


def test_live_retag_goes_through_kei_as_llm_classify(tmp_path, monkeypatch, no_reddit):
    evaluator = RecordingEvaluator()
    monkeypatch.setattr("core.kei.policy.load_policy_evaluator", lambda: evaluator)
    timeouts = []

    def backend(timeout):
        timeouts.append(timeout)
        return _fake_backend([{"evidence_type": "firsthand_incident", "symptom": "loop"}])

    monkeypatch.setattr("research.pipeline.make_backend", backend)
    cfg = ResearchConfig.load()
    cfg.llm_timeout_seconds = 222
    db = _live_db(tmp_path)

    result = retag_evidence(cfg, live=True, db_path=db, export_dir=tmp_path / "out")

    assert timeouts == [222]  # the configured timeout reaches the backend
    assert evaluator.calls == ["llm.classify"]
    assert result.llm_tagged == 1
    assert _evidence(db)["thread-t1"]["symptom"] == "loop"


def test_live_retag_denied_by_kei_falls_back_to_rules(tmp_path, monkeypatch, no_reddit):
    evaluator = RecordingEvaluator(allow=False)
    monkeypatch.setattr("core.kei.policy.load_policy_evaluator", lambda: evaluator)
    fake = _fake_backend([{"evidence_type": "other"}])
    monkeypatch.setattr("research.pipeline.make_backend", lambda _t: fake)
    db = _live_db(tmp_path)

    result = retag_evidence(live=True, db_path=db, export_dir=tmp_path / "out")

    assert fake.calls == 0  # denied before the model is called
    assert result.fallback == 1 and _evidence(db)["thread-t1"]["tagged_by"] == "rules"


def test_live_retag_without_kei_fails_closed_before_writing(tmp_path, monkeypatch, no_reddit):
    from core.kei.policy import POLICY_MODE_ENV, SOCKET_PATH_ENV, KeiNotConfiguredError

    monkeypatch.delenv(POLICY_MODE_ENV, raising=False)
    monkeypatch.delenv(SOCKET_PATH_ENV, raising=False)
    monkeypatch.setattr("research.pipeline.make_backend", lambda _t: _fake_backend([]))
    db = _live_db(tmp_path)

    with pytest.raises(KeiNotConfiguredError):
        retag_evidence(live=True, db_path=db, export_dir=tmp_path / "out")
    store = Store(db)
    try:
        assert store.count_table("runs") == 1  # no retag run recorded
    finally:
        store.close()


def test_live_retag_falls_back_on_backend_errors(tmp_path, monkeypatch, no_reddit):
    import httpx

    monkeypatch.setattr("core.kei.policy.load_policy_evaluator", lambda: RecordingEvaluator())
    fake = _fake_backend([httpx.ReadTimeout("timed out")])
    monkeypatch.setattr("research.pipeline.make_backend", lambda _t: fake)
    db = _live_db(tmp_path)

    result = retag_evidence(live=True, db_path=db, export_dir=tmp_path / "out")

    assert result.fallback == 1 and _evidence(db)["thread-t1"]["tagged_by"] == "rules"


# ---- error diagnostics ------------------------------------------------------------


def _http_error(status, body):
    import httpx

    request = httpx.Request("POST", "http://llm.test/v1/chat/completions")
    response = httpx.Response(status, request=request, **body)
    return httpx.HTTPStatusError("bad", request=request, response=response)


def test_http_error_logs_the_server_message():
    from research.tagger import describe_llm_error

    err = _http_error(400, {"json": {"error": {"code": 400, "message": "tools: bad schema"}}})
    assert describe_llm_error(err, "some post") == "HTTP 400: tools: bad schema"


def test_http_error_message_is_truncated_and_never_echoes_post_text():
    from research.tagger import describe_llm_error

    long = _http_error(400, {"text": "x" * 5000})
    assert len(describe_llm_error(long)) < 400
    post = "Our agent rebooted the wrong server at 3am and nobody noticed"
    echo = _http_error(400, {"json": {"error": {"message": f"cannot parse: {post}"}}})
    described = describe_llm_error(echo, post)
    assert "rebooted" not in described and described.startswith("HTTP 400")


def test_timeout_is_described_as_a_timeout():
    import httpx

    from research.tagger import describe_llm_error

    assert "timed out" in describe_llm_error(httpx.ReadTimeout("x"))


def test_tagger_logs_the_400_reason_and_falls_back(caplog):
    from research.tagger import AgentwareTagger, EvidenceItem

    class Backend:
        def complete(self, messages, tools=None):
            raise _http_error(400, {"json": {"error": {"message": "context overflow"}}})

    item = EvidenceItem(incident_id="i1", thread_id="t1", comment_id=None, text="synthetic post")
    with caplog.at_level("WARNING"):
        out = AgentwareTagger(Backend()).tag([item])
    assert out["i1"].tagged_by == "rules"
    assert "HTTP 400: context overflow" in caplog.text
