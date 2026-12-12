import argparse
import logging
import os
import sys

# Ensure src/ is on the path when invoked as a module
sys.path.insert(0, os.path.dirname(__file__))

from core.agents.monitor import run_monitor
from core.agents.suggestion import run_suggestion
from core.agents.social_poster import run_social_poster
from core.agents.cfp_watch import run_cfp_watch
from core.tools.social_tools import add_content_url, add_feed, list_pending
from core.tools.supabase_tools import _get_conn

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)


def cli() -> None:
    parser = argparse.ArgumentParser(description="Pedro Bots CLI")
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    parser_agent = subparsers.add_parser("agent", help="Run an agent")
    parser_agent.add_argument(
        "--agent",
        choices=["monitor", "suggest", "social-poster", "cfp"],
        required=True,
        help="Which agent to run",
    )
    parser_agent.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Fetch and classify but print to stdout instead of posting",
    )

    parser_url = subparsers.add_parser("add-url", help="Add a URL to track")
    parser_url.add_argument("--url", required=True, help="URL to add")
    parser_url.add_argument("--title", help="Optional title for the URL")

    parser_feed = subparsers.add_parser("add-feed", help="Add an RSS feed to track")
    parser_feed.add_argument(
        "--feed-url", help="RSS feed URL (not needed for YouTube channel)"
    )
    parser_feed.add_argument(
        "--feed-type",
        choices=["youtube", "substack", "generic"],
        default="generic",
        help="Feed type",
    )
    parser_feed.add_argument(
        "--channel-id", help="YouTube channel ID (for youtube feed type)"
    )
    parser_feed.add_argument("--name", help="Feed name")

    subparsers.add_parser("list-pending", help="List pending content items")

    parser_db = subparsers.add_parser("db", help="Run SQL against database")
    parser_db.add_argument("--sql", required=True, help="SQL to execute")

    # ---- research CLI (HAI-1297) ------------------------------------------
    parser_research = subparsers.add_parser(
        "research",
        help="Reddit agent-failure research pipeline (offline-first)",
    )
    research_sub = parser_research.add_subparsers(dest="research_command")

    pr_run = research_sub.add_parser("run", help="Run the research pipeline")
    pr_run.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Use synthetic fixtures; no network, no model",
    )
    pr_run.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Required to hit Reddit or the model (gated)",
    )
    pr_run.add_argument("--no-llm", action="store_true", default=False, help="Rules-only tagging")
    pr_run.add_argument(
        "--keep-quotes",
        action="store_true",
        default=False,
        help="Include raw copied comment text in exports (off by default)",
    )
    pr_run.add_argument("--days", type=int, help="Search window in days")
    pr_run.add_argument("--max-threads", type=int, help="Cap threads fetched per run")
    pr_run.add_argument("--max-requests", type=int, help="Hard request budget")
    pr_run.add_argument("--db", help="DuckDB path override")
    pr_run.add_argument("--export-dir", help="CSV export directory override")
    pr_run.add_argument("--fixtures", help="Fixture directory for offline runs")
    pr_run.add_argument(
        "--llm-timeout", type=float,
        help="Seconds per LLM tagging call (default: llm_timeout_seconds in config.yaml)",
    )

    pr_export = research_sub.add_parser("export", help="Re-export CSVs from DuckDB")
    pr_export.add_argument("--db", help="DuckDB path override")
    pr_export.add_argument("--export-dir", help="CSV export directory override")
    pr_export.add_argument(
        "--keep-quotes", action="store_true", default=False,
        help="Include raw copied comment text (off by default)",
    )

    pr_retag = research_sub.add_parser(
        "retag",
        help="Re-tag stored evidence with the LLM (no Reddit calls), then re-export",
    )
    pr_retag.add_argument(
        "--live", action="store_true", default=False,
        help="Tag with the governed LLM on the live DB (default: offline, rules)",
    )
    pr_retag.add_argument(
        "--offline", action="store_true", default=False,
        help="Work on the offline (synthetic) DB with rules tagging",
    )
    pr_retag.add_argument("--db", help="DuckDB path override")
    pr_retag.add_argument("--export-dir", help="CSV export directory override")
    pr_retag.add_argument(
        "--only-fallback", action=argparse.BooleanOptionalAction, default=True,
        help="Retag only rows the LLM did not tag (default); "
        "--no-only-fallback retags every row",
    )
    pr_retag.add_argument(
        "--llm-timeout", type=float,
        help="Seconds per LLM tagging call (default: llm_timeout_seconds in config.yaml)",
    )
    pr_retag.add_argument("--limit", type=int, help="Retag at most N rows")
    pr_retag.add_argument(
        "--keep-quotes", action="store_true", default=False,
        help="Include raw copied comment text in exports (off by default)",
    )

    pr_report = research_sub.add_parser(
        "report",
        help="Write a Markdown report on the stored evidence with the governed agent",
    )
    pr_report.add_argument(
        "--live", action="store_true", default=False, help="Report on the live DB"
    )
    pr_report.add_argument(
        "--offline", action="store_true", default=False,
        help="Report on the offline (synthetic) DB; the default. "
        "Still needs the local model and kei-proxy",
    )
    pr_report.add_argument("--db", help="DuckDB path override (opened read-only)")
    pr_report.add_argument(
        "--out-dir", help="Report directory (default: reports/ in the mode's export dir)"
    )
    pr_report.add_argument("--focus", help="What the report should concentrate on")

    pr_delete = research_sub.add_parser(
        "delete", help="Delete a thread or comment by Reddit ID"
    )
    pr_delete.add_argument("--id", required=True, help="Reddit thread or comment ID")
    pr_delete.add_argument("--db", help="DuckDB path override")

    # ---- Kei -----------------------------------------------------------------
    parser_kei = subparsers.add_parser("kei", help="Kei governance helpers")
    kei_sub = parser_kei.add_subparsers(dest="kei_command")
    kei_manifest = kei_sub.add_parser(
        "manifest",
        help="Write the kei.tool-manifest/v4 JSON for kei harness sync",
    )
    kei_manifest.add_argument(
        "--out", required=True, help="Output path, or - for stdout"
    )

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        return

    if args.command == "agent":
        if args.agent == "monitor":
            run_monitor(dry_run=args.dry_run)
        elif args.agent == "suggest":
            run_suggestion()
        elif args.agent == "social-poster":
            run_social_poster(dry_run=args.dry_run)
        elif args.agent == "cfp":
            run_cfp_watch(dry_run=args.dry_run)
    elif args.command == "add-url":
        add_content_url(args.url, args.title)
    elif args.command == "add-feed":
        add_feed(args.feed_url, args.feed_type, args.name, args.channel_id)
    elif args.command == "list-pending":
        list_pending()
    elif args.command == "db":
        conn = _get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(args.sql)
                if cur.description:
                    for row in cur.fetchall():
                        print(row)
                else:
                    print(f"Rows affected: {cur.rowcount}")
        finally:
            conn.close()
    elif args.command == "research":
        _run_research(args)
    elif args.command == "kei":
        _run_kei(args)


def _run_kei(args: argparse.Namespace) -> None:
    from core.kei.manifest import build_manifest, manifest_json, write_manifest

    if args.kei_command != "manifest":
        print("usage: python -m main kei manifest --out <path>")
        return
    if args.out == "-":
        sys.stdout.write(manifest_json(build_manifest()))
        return
    manifest = write_manifest(args.out)
    print(f"wrote {len(manifest['tools'])} tools to {args.out}", file=sys.stderr)


def _run_research(args: argparse.Namespace) -> None:
    from research.config import ResearchConfig, require_live_credentials
    from research.pipeline import run_pipeline
    from research.store import Store
    from research.exporter import export_csv

    cfg = ResearchConfig.load().apply_cli(args)

    if args.research_command == "run":
        if cfg.live and not cfg.offline:
            require_live_credentials(cfg)
        result = run_pipeline(
            cfg,
            live=cfg.live and not cfg.offline,
            no_llm=cfg.no_llm,
            keep_quotes=cfg.keep_quotes,
        )
        print(
            f"run {result.run_id}: {result.threads_stored} threads, "
            f"{result.comments_stored} comments, {result.evidence_rows} evidence rows, "
            f"{result.requests_used} requests"
            + (f" [INTERRUPTED: {result.interrupt_reason}]" if result.interrupted else "")
        )
        print(f"exports in {result.export_dir}")
        from research.exporter import NOT_REPRESENTATIVE_NOTE

        print(NOT_REPRESENTATIVE_NOTE)
    elif args.research_command == "retag":
        from research.pipeline import retag_evidence

        result = retag_evidence(
            cfg,
            live=cfg.live and not cfg.offline,
            only_fallback=args.only_fallback,
            limit=args.limit,
            keep_quotes=cfg.keep_quotes,
        )
        print(
            f"retag {result.run_id}: {result.candidates} rows, "
            f"{result.llm_tagged} tagged by the LLM, {result.fallback} still rules, "
            f"{result.kept} LLM tags kept"
            + (" [INTERRUPTED]" if result.interrupted else "")
        )
        print(f"exports in {result.export_dir}")
    elif args.research_command == "report":
        _run_research_report(cfg, args)
    elif args.research_command == "export":
        store = Store(cfg.db_path)
        paths = export_csv(store, cfg.export_dir, keep_quotes=cfg.keep_quotes)
        for name, path in paths.items():
            print(f"{name}: {path}")
        store.close()
    elif args.research_command == "delete":
        store = Store(cfg.db_path)
        deleted = store.delete_by_reddit_id(args.id)
        total = sum(deleted.values())
        if total == 0:
            print(f"no rows found for {args.id}")
        else:
            print(
                f"deleted {args.id}: "
                + ", ".join(f"{k}={v}" for k, v in deleted.items() if v)
            )
        store.close()
    else:
        print("usage: python -m main research {run|retag|report|export|delete} ...")


def _run_research_report(cfg, args: argparse.Namespace) -> None:
    from research import report_agent
    from research.report_tools import ReportDataError

    try:
        result = report_agent.run_report(cfg, out_dir=args.out_dir, focus=args.focus)
    except (report_agent.ReportError, ReportDataError) as exc:
        raise SystemExit(f"research report: {exc}") from exc
    print(f"report on {result.incidents} incidents, {result.tool_calls} tool calls: {result.path}")
    if result.denied:
        denied = ", ".join(f"{name} x{n}" for name, n in sorted(result.denied.items()))
        print(f"denied by policy: {denied}")


if __name__ == "__main__":
    cli()
