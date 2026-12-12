"""DuckDB state store for the HAI-1297 research pipeline.

State lives in a local DuckDB file so reruns are idempotent: every Reddit ID
(thread id, comment id) is upserted, and each run gets a runs row with params,
timing and request count. CSVs are exported from this store (see exporter.py).

Author data is never stored — no author/user fields exist in the schema.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    params_json TEXT NOT NULL,
    started_at TIMESTAMP NOT NULL,
    finished_at TIMESTAMP,
    requests_used INTEGER DEFAULT 0,
    status TEXT DEFAULT 'running'
);

CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT PRIMARY KEY,
    subreddit TEXT NOT NULL,
    title TEXT NOT NULL,
    selftext TEXT NOT NULL DEFAULT '',
    permalink TEXT NOT NULL,
    utc_date TIMESTAMP NOT NULL,
    search_term TEXT NOT NULL,
    created_at_run TEXT NOT NULL,
    is_deleted BOOLEAN DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS comments (
    comment_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    permalink TEXT NOT NULL DEFAULT '',
    utc_date TIMESTAMP NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    created_at_run TEXT NOT NULL,
    is_deleted BOOLEAN DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS evidence (
    incident_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    comment_id TEXT,
    parent_id TEXT NOT NULL DEFAULT '',
    permalink TEXT NOT NULL,
    utc_date TIMESTAMP NOT NULL,
    subreddit TEXT NOT NULL,
    search_term TEXT NOT NULL,
    workflow TEXT NOT NULL DEFAULT 'unknown',
    rollout_stage TEXT NOT NULL DEFAULT 'unknown',
    symptom TEXT NOT NULL DEFAULT '',
    operational_impact TEXT NOT NULL DEFAULT '',
    workaround TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    evidence_type TEXT NOT NULL DEFAULT 'other',
    location TEXT NOT NULL DEFAULT 'unknown',
    quote TEXT,
    run_id TEXT NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    tagged_by TEXT
);

CREATE TABLE IF NOT EXISTS coverage (
    query TEXT NOT NULL,
    subreddit TEXT NOT NULL,
    window_days INTEGER NOT NULL,
    threads_found INTEGER DEFAULT 0,
    threads_fetched INTEGER DEFAULT 0,
    comments_fetched INTEGER DEFAULT 0,
    requests_used INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'complete',
    reason TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL,
    PRIMARY KEY (run_id, query, subreddit)
);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at TIMESTAMP NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Store:
    """Thin DuckDB wrapper with upserts keyed on Reddit IDs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = duckdb.connect(str(self.db_path))
        self.conn.execute(SCHEMA_SQL)
        self._migrate_coverage_key()
        self._migrate_evidence_tagged_by()

    def _migrate_coverage_key(self) -> None:
        """Coverage used to be keyed (query, subreddit), so rows from older
        runs survived next to newer ones and the export mixed runs. Re-key it
        per run, keeping existing rows under their recorded run_id."""
        row = self.conn.execute(
            "SELECT constraint_column_names FROM duckdb_constraints() "
            "WHERE table_name = 'coverage' AND constraint_type = 'PRIMARY KEY'"
        ).fetchone()
        if row is None or "run_id" in row[0]:
            return
        self.conn.execute("ALTER TABLE coverage RENAME TO coverage_legacy")
        self.conn.execute(SCHEMA_SQL)
        self.conn.execute("INSERT INTO coverage SELECT * FROM coverage_legacy")
        self.conn.execute("DROP TABLE coverage_legacy")

    def _migrate_evidence_tagged_by(self) -> None:
        """Evidence rows used to drop which tagger produced them. Add the
        column; rows written before it stay NULL (unknown, so a retag treats
        them as not LLM-tagged)."""
        self.conn.execute("ALTER TABLE evidence ADD COLUMN IF NOT EXISTS tagged_by TEXT")

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    # ---- runs -------------------------------------------------------------

    def start_run(self, params: dict[str, Any]) -> str:
        run_id = uuid4().hex[:12]
        self.conn.execute(
            "INSERT INTO runs (run_id, params_json, started_at, requests_used) VALUES (?, ?, ?, 0)",
            [run_id, json.dumps(params, sort_keys=True), utcnow()],
        )
        return run_id

    def run_modes(self) -> set[str]:
        """Data modes ('live' / 'offline') of every run recorded in this DB.

        A retag run (mode 'retag') counts as the data mode it worked on.
        """
        modes = set()
        for (params_json,) in self.conn.execute("SELECT params_json FROM runs").fetchall():
            params = json.loads(params_json)
            modes.add(
                params.get("data_mode")
                or params.get("mode")
                or ("live" if params.get("live") else "offline")
            )
        return modes

    def latest_run_id(self) -> str | None:
        """The most recently started collection run, or None if there is none.

        Retag runs collect nothing (no coverage rows), so they are skipped.
        """
        rows = self.conn.execute(
            "SELECT run_id, params_json FROM runs ORDER BY started_at DESC, rowid DESC"
        ).fetchall()
        for run_id, params_json in rows:
            if json.loads(params_json).get("mode") != "retag":
                return run_id
        return None

    def run_requests_used(self, run_id: str) -> int | None:
        row = self.conn.execute(
            "SELECT requests_used FROM runs WHERE run_id = ?", [run_id]
        ).fetchone()
        return row[0] if row else None

    def finish_run(self, run_id: str, requests_used: int, status: str = "complete") -> None:
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, requests_used = ?, status = ? WHERE run_id = ?",
            [utcnow(), requests_used, status, run_id],
        )

    # ---- threads / comments (upserts on Reddit IDs) -----------------------

    def upsert_thread(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO threads (thread_id, subreddit, title, selftext, permalink,
                                 utc_date, search_term, created_at_run, is_deleted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, FALSE)
            ON CONFLICT (thread_id) DO UPDATE SET
                subreddit = excluded.subreddit,
                title = excluded.title,
                selftext = excluded.selftext,
                permalink = excluded.permalink,
                utc_date = excluded.utc_date,
                search_term = excluded.search_term,
                created_at_run = excluded.created_at_run,
                is_deleted = FALSE
            """,
            [
                row["thread_id"],
                row["subreddit"],
                row.get("title", ""),
                row.get("selftext", ""),
                row.get("permalink", ""),
                row["utc_date"],
                row.get("search_term", ""),
                row.get("created_at_run", utcnow()),
            ],
        )

    def upsert_comment(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO comments (comment_id, thread_id, parent_id, body, permalink,
                                  utc_date, depth, created_at_run, is_deleted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, FALSE)
            ON CONFLICT (comment_id) DO UPDATE SET
                thread_id = excluded.thread_id,
                parent_id = excluded.parent_id,
                body = excluded.body,
                permalink = excluded.permalink,
                utc_date = excluded.utc_date,
                depth = excluded.depth,
                created_at_run = excluded.created_at_run,
                is_deleted = FALSE
            """,
            [
                row["comment_id"],
                row["thread_id"],
                row.get("parent_id", ""),
                row.get("body", ""),
                row.get("permalink", ""),
                row["utc_date"],
                int(row.get("depth", 0)),
                row.get("created_at_run", utcnow()),
            ],
        )

    def mark_deleted(self, table: str, reddit_id: str) -> bool:
        """Mark a thread or comment deleted by Reddit ID. Returns True if found."""
        col = "thread_id" if table == "threads" else "comment_id"
        cur = self.conn.execute(
            f"UPDATE {table} SET is_deleted = TRUE WHERE {col} = ?", [reddit_id]
        )
        return (cur.fetchone() or [0])[0] > 0

    def find_reddit_id(self, reddit_id: str) -> str | None:
        """Return 'threads' or 'comments' if the ID exists in either table."""
        row = self.conn.execute(
            "SELECT 1 FROM threads WHERE thread_id = ?", [reddit_id]
        ).fetchone()
        if row:
            return "threads"
        row = self.conn.execute(
            "SELECT 1 FROM comments WHERE comment_id = ?", [reddit_id]
        ).fetchone()
        if row:
            return "comments"
        return None

    def delete_by_reddit_id(self, reddit_id: str) -> dict[str, int]:
        """Remove a thread or comment (and its evidence) from the store.

        Deleting a thread removes its comments and any evidence rows that
        reference it. Deleting a comment removes that comment and any evidence
        anchored on it. Returns counts of deleted rows per table.
        """
        deleted = {"threads": 0, "comments": 0, "evidence": 0}
        table = self.find_reddit_id(reddit_id)
        if table == "threads":
            thread_ids = [reddit_id]
        elif table == "comments":
            row = self.conn.execute(
                "SELECT thread_id FROM comments WHERE comment_id = ?", [reddit_id]
            ).fetchone()
            thread_ids = [row[0]] if row else []
        else:
            return deleted

        for tid in thread_ids:
            n_ev = self.conn.execute(
                "DELETE FROM evidence WHERE thread_id = ? OR comment_id IN "
                "(SELECT comment_id FROM comments WHERE thread_id = ?)",
                [tid, tid],
            ).fetchone()
            deleted["evidence"] += (n_ev or [0])[0]
            if table == "comments":
                n_c = self.conn.execute(
                    "DELETE FROM comments WHERE comment_id = ?", [reddit_id]
                ).fetchone()
                deleted["comments"] += (n_c or [0])[0]
            else:
                n_c = self.conn.execute(
                    "DELETE FROM comments WHERE thread_id = ?", [tid]
                ).fetchone()
                deleted["comments"] += (n_c or [0])[0]
                n_t = self.conn.execute(
                    "DELETE FROM threads WHERE thread_id = ?", [tid]
                ).fetchone()
                deleted["threads"] += (n_t or [0])[0]
        return deleted

    # ---- evidence ----------------------------------------------------------

    def upsert_evidence(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO evidence (incident_id, thread_id, comment_id, parent_id, permalink,
                                  utc_date, subreddit, search_term, workflow, rollout_stage,
                                  symptom, operational_impact, workaround, topic,
                                  evidence_type, location, quote, run_id, updated_at,
                                  tagged_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (incident_id) DO UPDATE SET
                thread_id = excluded.thread_id,
                comment_id = excluded.comment_id,
                parent_id = excluded.parent_id,
                permalink = excluded.permalink,
                utc_date = excluded.utc_date,
                subreddit = excluded.subreddit,
                search_term = excluded.search_term,
                workflow = excluded.workflow,
                rollout_stage = excluded.rollout_stage,
                symptom = excluded.symptom,
                operational_impact = excluded.operational_impact,
                workaround = excluded.workaround,
                topic = excluded.topic,
                evidence_type = excluded.evidence_type,
                location = excluded.location,
                quote = excluded.quote,
                run_id = excluded.run_id,
                updated_at = excluded.updated_at,
                tagged_by = excluded.tagged_by
            """,
            [
                row["incident_id"],
                row["thread_id"],
                row.get("comment_id"),
                row.get("parent_id", ""),
                row.get("permalink", ""),
                row["utc_date"],
                row.get("subreddit", ""),
                row.get("search_term", ""),
                row.get("workflow", "unknown"),
                row.get("rollout_stage", "unknown"),
                row.get("symptom", ""),
                row.get("operational_impact", ""),
                row.get("workaround", ""),
                row.get("topic", ""),
                row.get("evidence_type", "other"),
                row.get("location", "unknown"),
                row.get("quote"),
                row.get("run_id", ""),
                utcnow(),
                row.get("tagged_by"),
            ],
        )

    def evidence_tagged_by(self) -> dict[str, str | None]:
        """incident_id -> tagged_by ('llm', 'rules', or None if unknown)."""
        return dict(
            self.conn.execute("SELECT incident_id, tagged_by FROM evidence").fetchall()
        )

    def update_evidence_tags(self, incident_id: str, tags: dict[str, Any]) -> None:
        """Replace an evidence row's tags in place; every other column is kept."""
        self.conn.execute(
            """
            UPDATE evidence SET
                workflow = ?, rollout_stage = ?, symptom = ?, operational_impact = ?,
                workaround = ?, topic = ?, evidence_type = ?, location = ?,
                tagged_by = ?, updated_at = ?
            WHERE incident_id = ?
            """,
            [
                tags["workflow"],
                tags["rollout_stage"],
                tags["symptom"],
                tags["operational_impact"],
                tags["workaround"],
                tags["topic"],
                tags["evidence_type"],
                tags["location"],
                tags["tagged_by"],
                utcnow(),
                incident_id,
            ],
        )

    def delete_evidence_for(self, thread_id: str) -> int:
        rows = self.conn.execute(
            "SELECT incident_id FROM evidence WHERE thread_id = ?", [thread_id]
        ).fetchall()
        for (incident_id,) in rows:
            self.conn.execute("DELETE FROM evidence WHERE incident_id = ?", [incident_id])
        return len(rows)

    # ---- coverage ----------------------------------------------------------

    def upsert_coverage(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO coverage (query, subreddit, window_days, threads_found,
                                  threads_fetched, comments_fetched, requests_used,
                                  status, reason, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (run_id, query, subreddit) DO UPDATE SET
                window_days = excluded.window_days,
                threads_found = excluded.threads_found,
                threads_fetched = excluded.threads_fetched,
                comments_fetched = excluded.comments_fetched,
                requests_used = excluded.requests_used,
                status = excluded.status,
                reason = excluded.reason
            """,
            [
                row["query"],
                row["subreddit"],
                int(row.get("window_days", 30)),
                int(row.get("threads_found", 0)),
                int(row.get("threads_fetched", 0)),
                int(row.get("comments_fetched", 0)),
                int(row.get("requests_used", 0)),
                row.get("status", "complete"),
                row.get("reason", ""),
                row.get("run_id", ""),
            ],
        )

    # ---- checkpoints -------------------------------------------------------

    def save_checkpoint(self, key: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO checkpoints (checkpoint_key, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT (checkpoint_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            [key, json.dumps(payload), utcnow()],
        )

    def load_checkpoint(self, key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT payload_json FROM checkpoints WHERE checkpoint_key = ?", [key]
        ).fetchone()
        return json.loads(row[0]) if row else None

    # ---- reads -------------------------------------------------------------

    def all_threads(self) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM threads WHERE NOT is_deleted ORDER BY utc_date"
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def all_comments(self) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM comments WHERE NOT is_deleted ORDER BY utc_date"
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def all_evidence(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM evidence ORDER BY utc_date")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def all_coverage(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Coverage rows; all runs, or only ``run_id``'s."""
        if run_id is None:
            cur = self.conn.execute(
                "SELECT * FROM coverage ORDER BY run_id, query, subreddit"
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM coverage WHERE run_id = ? ORDER BY query, subreddit",
                [run_id],
            )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def count_table(self, table: str) -> int:
        assert table in ("runs", "threads", "comments", "evidence", "coverage", "checkpoints")
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]