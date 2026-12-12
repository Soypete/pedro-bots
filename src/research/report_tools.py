"""Read-only data tools for the research report agent (HAI-1297).

``research.summary`` returns fixed aggregates; ``research.query`` runs one
SELECT the model wrote. Both read a research DuckDB opened ``read_only=True``.

The agent must never see raw Reddit text, so it never gets the stored tables.
It gets three temporary views (``VIEWS``) that expose only tags, paraphrases
and counts: no titles, bodies, quotes, permalinks (their slug is the title) or
author names. Each query is checked against DuckDB's own parse tree before it
runs: one SELECT, only those views, only known functions. A column outside the
views does not exist as far as the query is concerned.

Reddit usernames that slipped into a paraphrase are masked in the views.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
from haikeilabs.agentware.toolspec import ToolSpec
from langchain_core.tools import StructuredTool, ToolException
from pydantic import BaseModel, Field

from core.kei.manifest import EXECUTOR, SOURCE
from research.exporter import NOT_REPRESENTATIVE_NOTE

SUMMARY_TOOL = "research.summary"
QUERY_TOOL = "research.query"

MAX_ROWS = 200
MAX_CELL_CHARS = 2000
QUERY_TIMEOUT_SECONDS = 10.0
_TOP_VALUES = 25

#: The only relations a query may read, with their columns.
VIEWS: dict[str, tuple[str, ...]] = {
    "incidents": (
        "incident_id",
        "posted_on",
        "subreddit",
        "search_term",
        "workflow",
        "rollout_stage",
        "symptom",
        "operational_impact",
        "workaround",
        "topic",
        "evidence_type",
        "location",
        "tagged_by",
    ),
    "collection_coverage": (
        "query",
        "subreddit",
        "window_days",
        "threads_found",
        "threads_fetched",
        "comments_fetched",
        "status",
        "reason",
    ),
    "collection_runs": ("run_id", "mode", "started_at", "finished_at", "requests_used", "status"),
}


class ReportDataError(RuntimeError):
    """The research DB cannot be used for a report."""


class QueryRejectedError(ValueError):
    """A research.query statement is not allowed, or failed to run."""


# ---- SQL validation -----------------------------------------------------------

# Parse-tree nodes without a "class" are query nodes, table references and
# result modifiers. Anything not listed is refused: table functions
# (read_csv, query), SHOW/DESCRIBE, recursive CTEs.
_ALLOWED_NODES = frozenset(
    {
        "SELECT_NODE",
        "SET_OPERATION_NODE",
        "CTE_NODE",
        "BASE_TABLE",
        "SUBQUERY",
        "JOIN",
        "EMPTY",
        "EXPRESSION_LIST",
        "LIMIT_MODIFIER",
        "LIMIT_PERCENT_MODIFIER",
        "ORDER_MODIFIER",
        "DISTINCT_MODIFIER",
        "ORDER_DEFAULT",
        "ASCENDING",
        "DESCENDING",
    }
)

_ALLOWED_FUNCTIONS = frozenset(
    # operators
    "+ - * / // % || ~~ !~~ ~~* !~~* "
    # aggregates and windows
    "count count_star sum avg mean min max median mode quantile_cont any_value first last "
    "arg_max arg_min string_agg group_concat listagg list array_agg bool_or bool_and "
    "row_number rank dense_rank percent_rank ntile lag lead first_value last_value "
    # text
    "lower upper trim ltrim rtrim length strlen substring substr left right replace concat "
    "concat_ws contains starts_with prefix suffix ends_with instr strpos split_part "
    "regexp_matches regexp_replace regexp_extract "
    # numbers
    "round floor ceil ceiling abs trunc greatest least "
    # dates
    "date_trunc date_part date_diff datediff strftime year month week day dayofweek "
    "to_days to_weeks to_months "
    # lists and nulls
    "list_value struct_pack unnest len list_sort list_distinct array_to_string ifnull nullif "
    "isnull if".split()
)


def _nodes(tree: Any) -> Iterator[dict[str, Any]]:
    """Yield every object in a parse tree."""
    if isinstance(tree, dict):
        yield tree
        for value in tree.values():
            yield from _nodes(value)
    elif isinstance(tree, list):
        for value in tree:
            yield from _nodes(value)


def _cte_names(statement: Any) -> set[str]:
    return {
        str(entry["key"]).lower()
        for node in _nodes(statement)
        if isinstance(node.get("cte_map"), dict)
        for entry in node["cte_map"].get("map", [])
    }


def check_query(conn: duckdb.DuckDBPyConnection, sql: str) -> None:
    """Raise QueryRejectedError unless ``sql`` is one SELECT over ``VIEWS``."""
    parsed = json.loads(conn.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()[0])
    if parsed.get("error"):
        if parsed.get("error_type") == "parser":
            raise QueryRejectedError(f"SQL syntax error: {parsed.get('error_message')}")
        raise QueryRejectedError("only SELECT statements are allowed")
    statements = parsed["statements"]
    if len(statements) != 1:
        raise QueryRejectedError(f"send exactly one SELECT statement, got {len(statements)}")

    cte_names = _cte_names(statements)
    # Out of its scope a CTE name falls back to the relation of that name, so
    # a CTE called "comments" could be used to reach the comments table.
    existing = {
        name.lower()
        for (name,) in conn.execute(
            "SELECT view_name FROM duckdb_views() UNION SELECT table_name FROM duckdb_tables()"
        ).fetchall()
    }
    if clash := sorted(cte_names & existing):
        raise QueryRejectedError(f"rename the WITH clause(s) {clash}: the name is reserved")

    for node in _nodes(statements):
        node_type = node.get("type")
        if "class" not in node and isinstance(node_type, str) and node_type not in _ALLOWED_NODES:
            raise QueryRejectedError(f"{node_type.lower().replace('_', ' ')} is not allowed")
        if node_type == "BASE_TABLE":
            _check_table(node, cte_names)
        if "function_name" in node:
            _check_function(node)


def _check_table(node: dict[str, Any], cte_names: set[str]) -> None:
    name = str(node.get("table_name", ""))
    path = (node.get("qualified_name") or {}).get("path", [name])
    qualified = node.get("schema_name") or node.get("catalog_name") or len(path) != 1
    if qualified or name.lower() not in cte_names | set(VIEWS):
        raise QueryRejectedError(
            f"table {'.'.join(map(str, path))!r} is not allowed; use {', '.join(VIEWS)}"
        )


def _check_function(node: dict[str, Any]) -> None:
    name = str(node["function_name"]).lower()
    if node.get("schema") or node.get("catalog") or name not in _ALLOWED_FUNCTIONS:
        raise QueryRejectedError(f"function {name!r} is not allowed")


# ---- data access ----------------------------------------------------------------


def _masked(column: str) -> str:
    """SQL for a paraphrase column with Reddit usernames masked."""
    return (
        f"regexp_replace(e.{column}, '(^|[^A-Za-z0-9_])/?(u|user)/[A-Za-z0-9_-]+', "
        f"'\\1[user]', 'gi') AS {column}"
    )


_MODE_SQL = (
    "coalesce(params_json->>'$.data_mode', params_json->>'$.mode', "
    "CASE WHEN params_json->>'$.live' = 'true' THEN 'live' ELSE 'offline' END)"
)


def _view_sql(has_tagged_by: bool) -> list[str]:
    tagged_by = "e.tagged_by" if has_tagged_by else "NULL::VARCHAR AS tagged_by"
    return [
        # Rows whose thread or comment was deleted stay out of the report.
        f"""
        CREATE TEMP VIEW incidents AS
        SELECT e.incident_id, CAST(e.utc_date AS DATE) AS posted_on, e.subreddit,
               e.search_term, {_masked("workflow")}, e.rollout_stage, {_masked("symptom")},
               {_masked("operational_impact")}, {_masked("workaround")}, {_masked("topic")},
               e.evidence_type, e.location, {tagged_by}
        FROM main.evidence e
        LEFT JOIN main.threads t ON t.thread_id = e.thread_id
        LEFT JOIN main.comments c ON c.comment_id = e.comment_id
        WHERE NOT coalesce(t.is_deleted, FALSE) AND NOT coalesce(c.is_deleted, FALSE)
        """,
        # Coverage describes one run, so only the latest collection run counts
        # (a retag collects nothing). Same rule as Store.latest_run_id.
        """
        CREATE TEMP VIEW collection_coverage AS
        SELECT query, subreddit, window_days, threads_found, threads_fetched,
               comments_fetched, status, reason
        FROM main.coverage
        WHERE run_id = (
            SELECT run_id FROM main.runs
            WHERE params_json->>'$.mode' IS DISTINCT FROM 'retag'
            ORDER BY started_at DESC, rowid DESC LIMIT 1
        )
        """,
        f"""
        CREATE TEMP VIEW collection_runs AS
        SELECT run_id, {_MODE_SQL} AS mode, started_at, finished_at, requests_used, status
        FROM main.runs
        """,
    ]


class ReportData:
    """A research DB opened read-only, limited to ``VIEWS``.

    Safe to share between the agent's parallel tool calls: queries run one at
    a time.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_rows: int = MAX_ROWS,
        timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    ) -> None:
        self.db_path = Path(db_path)
        self._max_rows = max_rows
        self._timeout = timeout_seconds
        self._lock = threading.Lock()
        if not self.db_path.is_file():
            raise ReportDataError(f"no research DB at {self.db_path}; run 'research run' first")
        try:
            self._conn = duckdb.connect(
                str(self.db_path),
                read_only=True,
                config={
                    "enable_external_access": "false",
                    "python_enable_replacements": "false",
                },
            )
        except duckdb.Error as exc:
            raise ReportDataError(f"cannot open {self.db_path} read-only: {exc}") from exc
        try:
            self._create_views()
        except duckdb.Error as exc:
            self._conn.close()
            raise ReportDataError(f"{self.db_path} is not a research DB: {exc}") from exc

    def _create_views(self) -> None:
        has_tagged_by = self._conn.execute(
            "SELECT count(*) FROM duckdb_columns() "
            "WHERE table_name = 'evidence' AND column_name = 'tagged_by'"
        ).fetchone()[0]
        for sql in _view_sql(bool(has_tagged_by)):
            self._conn.execute(sql)
        self._conn.execute("SET lock_configuration = true")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ReportData:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def modes(self) -> set[str]:
        """Data modes ('live' / 'offline') of the runs in this DB."""
        with self._lock:
            return {m for (m,) in self._rows("SELECT DISTINCT mode FROM collection_runs")}

    def incident_count(self) -> int:
        with self._lock:
            return self._rows("SELECT count(*) FROM incidents")[0][0]

    def summary(self) -> dict[str, Any]:
        """Counts over all incidents, and what the last run did not collect."""
        with self._lock:
            total, first, last = self._rows(
                "SELECT count(*), min(posted_on), max(posted_on) FROM incidents"
            )[0]
            tags = ("workflow", "symptom", "operational_impact", "topic", "location")
            return {
                "incidents": total,
                "posted_between": [_cell(first), _cell(last)],
                "by_rollout_stage": self._counts("rollout_stage"),
                "by_evidence_type": self._counts("evidence_type"),
                "by_subreddit": self._counts("subreddit"),
                "by_tag": {tag: self._counts(tag) for tag in tags},
                "by_tagged_by": self._counts("tagged_by"),
                "coverage": self._coverage(),
                "note": NOT_REPRESENTATIVE_NOTE,
            }

    def query(self, sql: str) -> dict[str, Any]:
        """Run one checked SELECT; at most ``max_rows`` rows come back."""
        with self._lock:
            timer = threading.Timer(self._timeout, self._conn.interrupt)
            timer.start()
            try:
                check_query(self._conn, sql)
                cursor = self._conn.execute(sql)
                columns = [d[0] for d in cursor.description]
                rows = cursor.fetchmany(self._max_rows + 1)
            except duckdb.InterruptException as exc:
                raise QueryRejectedError(
                    f"query stopped after {self._timeout:g}s; simplify it"
                ) from exc
            except duckdb.Error as exc:
                raise QueryRejectedError(str(exc)) from exc
            finally:
                timer.cancel()
        return {
            "columns": columns,
            "rows": [[_cell(v) for v in row] for row in rows[: self._max_rows]],
            "truncated": len(rows) > self._max_rows,
        }

    def _rows(self, sql: str) -> list[tuple[Any, ...]]:
        return self._conn.execute(sql).fetchall()

    def _counts(self, column: str) -> dict[str, int]:
        """The most common values of an ``incidents`` column (a fixed name)."""
        return dict(
            self._rows(
                f"SELECT coalesce(nullif({column}, ''), 'unknown') AS value, count(*) AS n "
                f"FROM incidents GROUP BY value ORDER BY n DESC, value LIMIT {_TOP_VALUES}"
            )
        )

    def _coverage(self) -> dict[str, Any]:
        return {
            "searches_by_status": dict(
                self._rows(
                    "SELECT status, count(*) FROM collection_coverage GROUP BY status ORDER BY status"
                )
            ),
            "incomplete_reasons": dict(
                self._rows(
                    "SELECT reason, count(*) AS n FROM collection_coverage "
                    "WHERE status <> 'complete' GROUP BY reason "
                    f"ORDER BY n DESC, reason LIMIT {_TOP_VALUES}"
                )
            ),
        }


def _cell(value: Any) -> Any:
    """Make one value JSON-safe and bounded."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value.isoformat() if isinstance(value, (date, datetime)) else str(value)
    return text if len(text) <= MAX_CELL_CHARS else text[:MAX_CELL_CHARS] + "…"


# ---- LangChain tools and their ToolSpecs ------------------------------------------

_SUMMARY_DESCRIPTION = (
    "Counts of the collected incidents by rollout stage, evidence type, subreddit and tag, "
    "plus what the last collection run did and did not cover. Call this first."
)
_QUERY_DESCRIPTION = (
    "Run one read-only SELECT (DuckDB SQL) over the research data. Returns tags, short "
    f"paraphrases and counts, at most {MAX_ROWS} rows. Tables: "
    + "; ".join(f"{view}({', '.join(columns)})" for view, columns in VIEWS.items())
    + "."
)


class SummaryInput(BaseModel):
    """research.summary takes no arguments."""


class QueryInput(BaseModel):
    sql: str = Field(description="One SELECT statement over the listed tables.")


def build_report_tools(data: ReportData) -> list[StructuredTool]:
    """The two LangChain tools, bound to one open DB.

    A rejected query becomes an error tool message, so the model can fix it.
    """

    def research_summary() -> str:
        return _json(data.summary())

    def research_query(sql: str) -> str:
        try:
            return _json(data.query(sql))
        except QueryRejectedError as exc:
            raise ToolException(f"Query rejected: {exc}") from exc

    return [
        StructuredTool.from_function(
            research_summary,
            name=SUMMARY_TOOL,
            description=_SUMMARY_DESCRIPTION,
            args_schema=SummaryInput,
        ),
        StructuredTool.from_function(
            research_query,
            name=QUERY_TOOL,
            description=_QUERY_DESCRIPTION,
            args_schema=QueryInput,
            handle_tool_error=True,
        ),
    ]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def report_tool_specs() -> list[ToolSpec]:
    """agentware ToolSpecs for the two tools, as the Kei manifest declares them."""
    return [
        _spec(SUMMARY_TOOL, _SUMMARY_DESCRIPTION, SummaryInput),
        _spec(QUERY_TOOL, _QUERY_DESCRIPTION, QueryInput),
    ]


def _spec(name: str, description: str, args: type[BaseModel]) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        parameters=args.model_json_schema(),
        service="research",
        source=SOURCE,
        operation_class="read",
        route={"harness_executor": {"executor": EXECUTOR, "registration": name}},
    )
