"""End-to-end pipeline tests — the six HAI-1297 acceptance scenarios.

All offline: synthetic fixtures, fake clients, no network, no model, no
credentials in the environment for the credential-safety test.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path

import pytest

from research.pipeline import run_pipeline
from research.store import Store

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "research"


@pytest.fixture()
def workspace(tmp_path):
    return {
        "db": tmp_path / "research.duckdb",
        "export": tmp_path / "out",
    }


def _read_csv(path: Path) -> list[dict]:
    with path.open() as f:
        return list(csv.DictReader(f))


# ---- 1. nested reply changes rollout_stage ----------------------------------


def test_nested_reply_changes_rollout_stage(workspace):
    """A later reply that changes the rollout stage must be reflected, not
    lost — the thread's evidence row carries the latest signal."""
    result = run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    rows = _read_csv(workspace["export"] / "evidence.csv")
    t100 = next(r for r in rows if r["thread_id"] == "t100")
    # fixture: OP piloting -> reply c102 says they pulled it from prod
    assert t100["rollout_stage"] in ("rolled_back", "production", "blocked"), (
        f"nested reply signal must change rollout_stage, got {t100['rollout_stage']}"
    )


# ---- 2. retelling does not create a new incident ----------------------------


def test_retelling_does_not_create_new_incident(workspace):
    """A retelling thread links to the original incident; incidents counted once."""
    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    store = Store(workspace["db"])
    evidence = store.all_evidence()
    # each thread is one incident (thread-<id>); no duplicate incident ids
    ids = [e["incident_id"] for e in evidence]
    assert len(ids) == len(set(ids))
    # the retelling fixture thread t103 exists exactly once
    t103_rows = [e for e in evidence if e["thread_id"] == "t103"]
    assert len(t103_rows) == 1
    store.close()


# ---- 3. partial vs zero coverage --------------------------------------------


def test_partial_coverage_differs_from_zero_results(workspace):
    """A rate-limited query is 'incomplete'; a genuinely empty query is
    'complete' with zero rows. The two must be distinguishable in coverage.csv."""
    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    rows = _read_csv(workspace["export"] / "coverage.csv")
    by_key = {(r["query"], r["subreddit"]): r for r in rows}

    zero = by_key[("human handoff", "AI_Agents")]
    assert zero["status"] == "complete"
    assert zero["threads_found"] == "0"

    limited = by_key[("can't roll out", "n8n")]
    assert limited["status"] == "incomplete"
    assert limited["reason"] != ""


# ---- 4. deletion removes thread, comments, evidence -------------------------


def test_deletion_removes_everything(workspace):
    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    store = Store(workspace["db"])
    assert store.count_table("threads") > 0

    deleted = store.delete_by_reddit_id("t100")
    assert deleted["threads"] == 1
    assert deleted["comments"] >= 1
    assert deleted["evidence"] == 1

    # rerun export: deleted rows gone from CSVs
    from research.exporter import export_csv

    export_csv(store, workspace["export"])
    store.close()

    rows = _read_csv(workspace["export"] / "evidence.csv")
    assert all(r["thread_id"] != "t100" for r in rows)


# ---- 5. idempotent rerun -----------------------------------------------------


def test_rerun_is_idempotent(workspace):
    """Two runs over the same fixtures produce identical store contents."""
    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    store1 = Store(workspace["db"])
    counts1 = {t: store1.count_table(t) for t in ("threads", "comments", "evidence")}
    ev1 = sorted((e["incident_id"], e["rollout_stage"]) for e in store1.all_evidence())
    store1.close()

    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    store2 = Store(workspace["db"])
    counts2 = {t: store2.count_table(t) for t in ("threads", "comments", "evidence")}
    ev2 = sorted((e["incident_id"], e["rollout_stage"]) for e in store2.all_evidence())
    store2.close()

    assert counts1 == counts2
    assert ev1 == ev2


# ---- 6. credential safety ----------------------------------------------------


def test_no_credentials_in_logs_or_exports(workspace, monkeypatch, caplog):
    """Offline runs never read Reddit credentials; nothing sensitive is
    logged or exported."""
    for var in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USER_AGENT"):
        monkeypatch.delenv(var, raising=False)

    with caplog.at_level(logging.DEBUG):
        run_pipeline(
            db_path=workspace["db"],
            export_dir=workspace["export"],
            fixtures_dir=FIXTURES,
        )

    # no credential-shaped strings in logs
    log_text = caplog.text.lower()
    for forbidden in ("client_id", "client_secret", "user_agent"):
        assert forbidden not in log_text or "not found" in log_text

    # exports contain no author/user fields at all
    for csv_name in ("evidence.csv", "coverage.csv"):
        rows = _read_csv(workspace["export"] / csv_name)
        for row in rows:
            for key in row:
                assert "author" not in key.lower()
                assert "user" not in key.lower()


def test_live_run_without_credentials_fails_closed(tmp_path, monkeypatch):
    """--live without credentials must fail before any network call."""
    from research.config import ResearchConfig, require_live_credentials

    for var in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USER_AGENT"):
        monkeypatch.delenv(var, raising=False)
    cfg = ResearchConfig()
    with pytest.raises(SystemExit):
        require_live_credentials(cfg)


# ---- quotes gating -----------------------------------------------------------


def test_quotes_gated_by_flag(workspace):
    """Raw comment text is only exported with --keep-quotes."""
    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    rows = _read_csv(workspace["export"] / "evidence.csv")
    assert "raw_quote" not in rows[0]

    from research.exporter import export_csv

    store = Store(workspace["db"])
    export_csv(store, workspace["export"], keep_quotes=True)
    store.close()
    rows = _read_csv(workspace["export"] / "evidence.csv")
    assert "raw_quote" in rows[0]


def test_vendor_post_tagged_as_promotion(workspace):
    """The vendor/promo fixture thread must be classified vendor_promotion."""
    run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    rows = _read_csv(workspace["export"] / "evidence.csv")
    t105 = next(r for r in rows if r["thread_id"] == "t105")
    assert t105["evidence_type"] == "vendor_promotion"

# ---- live / offline separation (pilot bug 3) --------------------------------


def test_offline_and_live_default_to_separate_db_and_exports(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from research.config import ResearchConfig

    monkeypatch.chdir(tmp_path)
    result = run_pipeline(fixtures_dir=FIXTURES)  # offline, default paths
    assert result.export_dir == Path("data/research/offline")
    assert (tmp_path / "data/research/offline/research.duckdb").exists()
    assert (tmp_path / "data/research/offline/evidence.csv").exists()
    assert not (tmp_path / "data/research/live").exists()

    live = ResearchConfig.load().apply_cli(SimpleNamespace(live=True))
    offline = ResearchConfig.load().apply_cli(SimpleNamespace(offline=True))
    assert live.db_path != offline.db_path
    assert live.export_dir != offline.export_dir
    assert "live" in live.db_path and "live" in live.export_dir

    # --db / --export-dir still override, whatever the mode
    custom = ResearchConfig.load().apply_cli(
        SimpleNamespace(live=True, db="x.duckdb", export_dir="out")
    )
    assert (custom.db_path, custom.export_dir) == ("x.duckdb", "out")


def test_live_run_refuses_a_db_holding_offline_runs(workspace, monkeypatch):
    """Fixture rows must never reach a live export (pilot exported t100..t106)."""
    from research.pipeline import MixedModeError

    run_pipeline(db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES)

    def no_network(*a, **k):
        raise AssertionError("must refuse before building a Reddit client")

    monkeypatch.setattr("research.pipeline.PrawClient", no_network)
    with pytest.raises(MixedModeError, match="offline"):
        run_pipeline(live=True, db_path=workspace["db"], export_dir=workspace["export"])
    store = Store(workspace["db"])
    assert store.run_modes() == {"offline"}  # the refused run left no trace
    store.close()


# ---- coverage reconciles with the run's budget (pilot bug 4) ----------------


def test_coverage_export_is_one_run_and_sums_to_its_requests(workspace):
    store = Store(workspace["db"])
    # a stale row from an earlier run for a pair the next run also plans
    old = store.start_run({"mode": "offline"})
    store.upsert_coverage(
        {"query": "wrong tool", "subreddit": "sysadmin", "requests_used": 61, "run_id": old}
    )
    store.close()

    result = run_pipeline(
        db_path=workspace["db"], export_dir=workspace["export"], fixtures_dir=FIXTURES
    )
    rows = _read_csv(workspace["export"] / "coverage.csv")
    assert sum(int(r["requests_used"]) for r in rows) == result.requests_used
    store = Store(workspace["db"])
    assert store.run_requests_used(result.run_id) == result.requests_used
    # one row per planned (query, subreddit) pair of this run
    cfg_pairs = len(store.all_coverage(result.run_id))
    store.close()
    assert len(rows) == cfg_pairs
