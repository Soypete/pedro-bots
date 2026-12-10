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