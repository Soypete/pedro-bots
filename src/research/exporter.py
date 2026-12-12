"""CSV export for the HAI-1297 research pipeline.

Exports evidence.csv and coverage.csv from DuckDB. Paraphrases/tags by
default; --keep-quotes adds raw copied comment text in a separate column
that is empty unless explicitly requested. Author fields are never exported.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

EVIDENCE_COLUMNS = [
    "permalink",
    "utc_date",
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
    "thread_id",
    "comment_id",
    "parent_id",
    "incident_id",
]

COVERAGE_COLUMNS = [
    "query",
    "subreddit",
    "window",
    "threads_found",
    "threads_fetched",
    "comments_fetched",
    "requests_used",
    "status",
    "reason",
]


def _fmt_date(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def export_evidence(
    store, out_dir: str | Path, keep_quotes: bool = False
) -> Path:
    """Write evidence.csv. Returns the path."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "evidence.csv"

    threads = {t["thread_id"]: t for t in store.all_threads()}
    comments = {c["comment_id"]: c for c in store.all_comments()}

    columns = list(EVIDENCE_COLUMNS)
    if keep_quotes:
        columns.append("raw_quote")

    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in store.all_evidence():
            thread = threads.get(row["thread_id"], {})
            comment = comments.get(row["comment_id"], {}) if row["comment_id"] else {}
            permalink = (
                comment.get("permalink") or thread.get("permalink", "")
            )
            utc_date = comment.get("utc_date") or thread.get("utc_date")
            out = {
                "permalink": permalink,
                "utc_date": _fmt_date(utc_date),
                "subreddit": row["subreddit"] or thread.get("subreddit", ""),
                "search_term": row["search_term"],
                "workflow": row["workflow"],
                "rollout_stage": row["rollout_stage"],
                "symptom": row["symptom"],
                "operational_impact": row["operational_impact"],
                "workaround": row["workaround"],
                "topic": row["topic"],
                "evidence_type": row["evidence_type"],
                "location": row["location"],
                "thread_id": row["thread_id"],
                "comment_id": row["comment_id"] or "",
                "parent_id": row["parent_id"],
                "incident_id": row["incident_id"],
            }
            if keep_quotes:
                out["raw_quote"] = comment.get("body", "") if row["comment_id"] else thread.get("selftext", "")
            writer.writerow(out)
    return path


def export_coverage(store, out_dir: str | Path, run_id: str | None = None) -> Path:
    """Write coverage.csv for one run (default: the latest). Returns the path.

    Coverage describes what a single run did and did not collect, so rows of
    different runs are never mixed: requests_used sums to that run's total.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "coverage.csv"
    run_id = run_id or store.latest_run_id()

    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COVERAGE_COLUMNS)
        writer.writeheader()
        for row in store.all_coverage(run_id):
            writer.writerow(
                {
                    "query": row["query"],
                    "subreddit": row["subreddit"],
                    "window": f"{row['window_days']}d",
                    "threads_found": row["threads_found"],
                    "threads_fetched": row["threads_fetched"],
                    "comments_fetched": row["comments_fetched"],
                    "requests_used": row["requests_used"],
                    "status": row["status"],
                    "reason": row["reason"],
                }
            )
    return path


NOT_REPRESENTATIVE_NOTE = (
    "Note: this sample is not representative; see coverage.csv for what was "
    "and was not collected."
)


def write_readme_note(out_dir: str | Path) -> Path:
    """Write the representativeness note next to the CSVs."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "README.txt"
    path.write_text(NOT_REPRESENTATIVE_NOTE + "\n", encoding="utf-8")
    return path


def export_csv(
    store, out_dir: str | Path, keep_quotes: bool = False, run_id: str | None = None
) -> dict[str, Path]:
    """Export all research CSVs plus the README.txt note. Returns {name: path}.

    Coverage is for ``run_id`` (default: the store's latest run).
    """
    return {
        "evidence": export_evidence(store, out_dir, keep_quotes=keep_quotes),
        "coverage": export_coverage(store, out_dir, run_id=run_id),
        "readme": write_readme_note(out_dir),
    }