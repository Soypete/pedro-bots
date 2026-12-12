"""research.summary / research.query: read-only, views only, no raw Reddit text.

Offline only: a temporary DuckDB filled with synthetic rows.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import duckdb
import pytest
from langchain_core.messages import ToolMessage

from core.kei.manifest import build_manifest
from research.report_tools import (
    MAX_CELL_CHARS,
    QUERY_TOOL,
    SUMMARY_TOOL,
    VIEWS,
    QueryRejectedError,
    ReportData,
    ReportDataError,
    build_report_tools,
    report_tool_specs,
)
from research.store import Store

RAW_TITLE = "RAW-TITLE synthetic thread title"
RAW_BODY = "RAW-BODY synthetic comment by u/synthetic_person"


def _evidence(n: int, **overrides) -> dict:
    return {
        "incident_id": f"thread-t{n}",
        "thread_id": f"t{n}",
        "permalink": f"/r/n8n/comments/t{n}/raw_title_slug/",
        "utc_date": datetime(2026, 12, n),
        "subreddit": "n8n",
        "search_term": "wrong tool",
        "workflow": "support_agent",
        "rollout_stage": "production",
        "symptom": "duplicate_output",
        "topic": "reliability",
        "evidence_type": "firsthand_incident",
        "quote": RAW_BODY,
        "run_id": "r1",
        "tagged_by": "rules",
        **overrides,
    }


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "research.duckdb"
    store = Store(path)
    run_id = store.start_run({"mode": "offline"})
    for n in (1, 2, 3):
        store.upsert_thread(
            {
                "thread_id": f"t{n}",
                "subreddit": "n8n",
                "title": RAW_TITLE,
                "selftext": RAW_BODY,
                "permalink": f"/r/n8n/comments/t{n}/raw_title_slug/",
                "utc_date": datetime(2026, 12, n),
                "search_term": "wrong tool",
            }
        )
        store.upsert_comment(
            {
                "comment_id": f"c{n}",
                "thread_id": f"t{n}",
                "body": RAW_BODY,
                "utc_date": datetime(2026, 12, n),
            }
        )
    store.upsert_evidence(_evidence(1))
    store.upsert_evidence(
        _evidence(2, rollout_stage="piloting", workaround="u/synthetic_person added a retry cap")
    )
    store.upsert_evidence(_evidence(3))
    store.mark_deleted("threads", "t3")
    store.upsert_coverage({"query": "wrong tool", "subreddit": "n8n", "run_id": run_id})
    store.upsert_coverage(
        {
            "query": "trace",
            "subreddit": "n8n",
            "run_id": run_id,
            "status": "incomplete",
            "reason": "request budget exhausted",
        }
    )
    store.start_run({"mode": "retag", "data_mode": "offline"})  # collects nothing
    store.close()
    return path


@pytest.fixture()
def data(db_path: Path):
    with ReportData(db_path) as opened:
        yield opened


# ---- what a query may do --------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT rollout_stage, count(*) AS n FROM incidents GROUP BY 1 ORDER BY n DESC LIMIT 5;",
        "WITH p AS (SELECT * FROM incidents WHERE symptom ILIKE '%dup%') SELECT count(*) FROM p",
        "SELECT string_agg(DISTINCT workaround, '; ') FROM incidents WHERE workaround <> ''",
        "SELECT i.subreddit, c.status FROM incidents i JOIN collection_coverage c USING (subreddit)",
        "SELECT topic, row_number() OVER (ORDER BY posted_on) FROM INCIDENTS",
        "SELECT mode, date_trunc('day', started_at) FROM collection_runs",
        "SELECT 1 UNION ALL SELECT (SELECT count(*) FROM incidents)",
    ],
)
def test_select_over_the_views_runs(data: ReportData, sql: str):
    assert data.query(sql)["rows"]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO evidence SELECT * FROM evidence",
        "UPDATE evidence SET symptom = 'x'",
        "DELETE FROM evidence",
        "DROP TABLE evidence",
        "CREATE TEMP TABLE x AS SELECT 1",
        "ATTACH 'other.duckdb'",
        "COPY incidents TO 'out.csv'",
        "SET lock_configuration = false",
        "PRAGMA database_list",
        "EXPLAIN SELECT 1",
    ],
)
def test_non_select_is_rejected(data: ReportData, sql: str):
    with pytest.raises(QueryRejectedError, match="only SELECT"):
        data.query(sql)


@pytest.mark.parametrize(
    "sql", ["SELECT 1; SELECT 2", "SELECT 1; DROP TABLE evidence", "SELECT * FROM incidents; SELECT 1;"]
)
def test_multiple_statements_are_rejected(data: ReportData, sql: str):
    with pytest.raises(QueryRejectedError):
        data.query(sql)


@pytest.mark.parametrize("sql", ["", "   ", "-- just a comment", "SELEC 1"])
def test_empty_or_invalid_sql_is_rejected(data: ReportData, sql: str):
    with pytest.raises(QueryRejectedError):
        data.query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT body FROM comments",
        "SELECT title FROM threads",
        "SELECT quote FROM evidence",
        "SELECT quote FROM main.evidence",
        "SELECT * FROM research.main.comments",
        "SELECT * FROM temp.incidents",
        "SELECT * FROM incidents WHERE EXISTS (SELECT 1 FROM comments)",
        "WITH x AS (SELECT body FROM comments) SELECT * FROM x",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM 'other.csv'",
    ],
)
def test_other_tables_are_rejected(data: ReportData, sql: str):
    with pytest.raises(QueryRejectedError, match="not allowed"):
        data.query(sql)


def test_a_cte_cannot_lend_its_name_to_a_raw_table(data: ReportData):
    sql = (
        "SELECT * FROM (WITH comments AS (SELECT 1 AS a) SELECT a FROM comments) s, comments"
    )
    with pytest.raises(QueryRejectedError, match="reserved"):
        data.query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/hosts')",
        "SELECT * FROM read_text('/etc/hosts')",
        "SELECT * FROM query('SELECT body FROM comments')",
        "SELECT * FROM query_table('comments')",
        "SELECT * FROM duckdb_settings()",
        "SELECT current_setting('threads')",
        "SELECT getenv('HOME')",
        "DESCRIBE incidents",
        "SHOW TABLES",
        "WITH RECURSIVE r AS (SELECT 1 UNION ALL SELECT 1 FROM r) SELECT * FROM r",
    ],
)
def test_functions_and_introspection_are_rejected(data: ReportData, sql: str):
    with pytest.raises(QueryRejectedError, match="not allowed"):
        data.query(sql)


@pytest.mark.parametrize(
    "column", ["quote", "permalink", "title", "selftext", "body", "author", "thread_id"]
)
def test_raw_and_author_columns_do_not_exist(data: ReportData, column: str):
    with pytest.raises(QueryRejectedError, match=column):
        data.query(f"SELECT {column} FROM incidents")


def test_views_expose_exactly_the_declared_columns(data: ReportData):
    for view, columns in VIEWS.items():
        assert tuple(data.query(f"SELECT * FROM {view}")["columns"]) == columns


def test_no_raw_text_or_username_is_reachable(data: ReportData):
    seen = [data.summary(), *(data.query(f"SELECT * FROM {view}") for view in VIEWS)]
    text = str(seen)
    for raw in ("RAW-", "raw_title_slug", "synthetic_person"):
        assert raw not in text
    assert "[user] added a retry cap" in text


# ---- limits ---------------------------------------------------------------------


def test_rows_are_capped(db_path: Path):
    with ReportData(db_path, max_rows=1) as data:
        result = data.query("SELECT incident_id FROM incidents")
    assert len(result["rows"]) == 1
    assert result["truncated"] is True


def test_long_cells_are_cut(data: ReportData):
    cell = data.query(f"SELECT '{'x' * (MAX_CELL_CHARS + 50)}'")["rows"][0][0]
    assert len(cell) == MAX_CELL_CHARS + 1


def test_a_slow_query_is_interrupted(db_path: Path):
    joins = ", ".join(f"(SELECT unnest([{','.join('1' * 60)}]) AS a) t{i}" for i in range(8))
    with ReportData(db_path, timeout_seconds=0.2) as data:
        with pytest.raises(QueryRejectedError, match="stopped after"):
            data.query(f"SELECT count(*), sum(t0.a + t7.a) FROM {joins}")
        assert data.query("SELECT 1")["rows"] == [[1]]  # still usable


# ---- read-only --------------------------------------------------------------------


def test_the_connection_cannot_write(data: ReportData, db_path: Path):
    """Even past the validator, DuckDB itself refuses."""
    for sql in (
        "DELETE FROM main.evidence",
        "INSERT INTO main.runs (run_id, params_json, started_at) VALUES ('x', '{}', now())",
        "CREATE TABLE main.t (a INT)",
    ):
        with pytest.raises(duckdb.Error, match="read-only"):
            data._conn.execute(sql)
    for sql in ("SELECT * FROM read_text('/etc/hosts')", "SET enable_external_access = true"):
        with pytest.raises(duckdb.Error):
            data._conn.execute(sql)


def test_missing_or_foreign_db_is_an_error(tmp_path: Path):
    with pytest.raises(ReportDataError, match="no research DB"):
        ReportData(tmp_path / "absent.duckdb")
    assert not (tmp_path / "absent.duckdb").exists()
    other = tmp_path / "other.duckdb"
    duckdb.connect(str(other)).close()
    with pytest.raises(ReportDataError, match="not a research DB"):
        ReportData(other)


def test_db_from_before_tagged_by_still_opens(db_path: Path):
    conn = duckdb.connect(str(db_path))
    conn.execute("ALTER TABLE evidence DROP COLUMN tagged_by")
    conn.close()
    with ReportData(db_path) as data:
        assert data.summary()["by_tagged_by"] == {"unknown": 2}


# ---- summary ------------------------------------------------------------------------


def test_summary_shape(data: ReportData):
    summary = data.summary()
    assert summary["incidents"] == 2  # the deleted thread's incident is left out
    assert summary["posted_between"] == ["2026-12-01", "2026-12-02"]
    assert summary["by_rollout_stage"] == {"piloting": 1, "production": 1}
    assert summary["by_evidence_type"] == {"firsthand_incident": 2}
    assert summary["by_subreddit"] == {"n8n": 2}
    assert summary["by_tag"]["symptom"] == {"duplicate_output": 2}
    assert summary["by_tagged_by"] == {"rules": 2}
    assert summary["coverage"] == {
        "searches_by_status": {"complete": 1, "incomplete": 1},
        "incomplete_reasons": {"request budget exhausted": 1},
    }
    assert "not representative" in summary["note"]


def test_modes_count_a_retag_as_its_data_mode(data: ReportData):
    assert data.modes() == {"offline"}


# ---- tools and specs ------------------------------------------------------------------


def test_rejected_query_is_an_error_tool_message(data: ReportData):
    tools = {t.name: t for t in build_report_tools(data)}
    call = {"name": QUERY_TOOL, "args": {"sql": "DROP TABLE x"}, "id": "c1", "type": "tool_call"}
    message = tools[QUERY_TOOL].invoke(call)
    assert isinstance(message, ToolMessage)
    assert message.status == "error"
    assert "only SELECT" in message.content


def test_specs_match_the_tools_and_the_manifest(data: ReportData):
    specs = {s.name: s for s in report_tool_specs()}
    assert set(specs) == {t.name for t in build_report_tools(data)} == {SUMMARY_TOOL, QUERY_TOOL}
    manifest = {t["name"]: t for t in build_manifest()["tools"]}
    for name, spec in specs.items():
        assert spec.operation_class == "read"
        wire = spec.to_wire()
        assert {k: wire[k] for k in manifest[name]} == manifest[name]
