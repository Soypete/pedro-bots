"""scripts/migrate.sh against a real Postgres.

Skipped unless MIGRATE_TEST_POSTGRES_URL points at a Postgres server the test
may create and drop databases on (a local container, never a shared one). Each
test runs in its own freshly created, empty database.

    MIGRATE_TEST_POSTGRES_URL=postgresql://postgres:pw@127.0.0.1:5432/postgres \
        pixi run test tests/test_migrations.py
"""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

ADMIN_URL = os.environ.get("MIGRATE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL, reason="MIGRATE_TEST_POSTGRES_URL not set"
)

REPO = Path(__file__).resolve().parent.parent
MIGRATE_SH = REPO / "scripts" / "migrate.sh"

# What src/core/tools/supabase_tools.py and social_tools.py read and write.
EXPECTED_COLUMNS = {
    ("public", "rw_topics"): {"query", "category", "priority", "active"},
    ("public", "rw_classifications"): {
        "post_id", "post_url", "author_handle", "topic_query", "classification",
        "confidence", "reason", "summary", "raw_post", "classified_at",
    },
    ("public", "rw_cfps"): {
        "event_name", "event_url", "cfp_url", "location", "event_date",
        "cfp_deadline", "topics", "source", "created_at",
    },
    ("socialwatch", "feeds"): {
        "id", "url", "feed_type", "name", "channel_id", "active", "created_at",
    },
    ("socialwatch", "content_items"): {
        "id", "url", "title", "description", "source_feed_id", "source_type",
        "added_by", "posted", "posted_at", "created_at",
    },
    ("socialwatch", "posted_content"): {
        "content_item_id", "platform", "post_id", "post_url", "post_text", "posted_at",
    },
    ("socialwatch", "relevance_scores"): {
        "content_item_id", "relevance_score", "confidence", "reason",
    },
}


def _with_db(url: str, dbname: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path="/" + dbname))


@pytest.fixture
def empty_db():
    import psycopg2

    name = f"migtest_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(ADMIN_URL)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    try:
        yield _with_db(ADMIN_URL, name)
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def run_migrate(db_url: str, script: Path = MIGRATE_SH) -> subprocess.CompletedProcess:
    env = {**os.environ, "POSTGRES_URL": db_url}
    # The heredoc runs `python3`; make it this interpreter, which has psycopg2.
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=120
    )


def columns(db_url: str) -> dict[tuple[str, str], set[str]]:
    import psycopg2

    with psycopg2.connect(db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT table_schema, table_name, column_name FROM information_schema.columns"
            " WHERE table_schema IN ('public', 'socialwatch')"
        )
        found: dict[tuple[str, str], set[str]] = {}
        for schema, table, column in cur.fetchall():
            found.setdefault((schema, table), set()).add(column)
    conn.close()
    return found


def assert_schema_matches_code(db_url: str) -> None:
    found = columns(db_url)
    for table, wanted in EXPECTED_COLUMNS.items():
        assert table in found, f"{table} missing"
        assert wanted <= found[table], f"{table} missing {wanted - found[table]}"


def test_empty_database_migrates_then_has_nothing_to_do(empty_db):
    first = run_migrate(empty_db)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "Baselined 10 legacy migration(s)" in first.stdout
    assert "Running 011_public_redditwatch_tables.sql" in first.stdout
    assert "Running 012_socialwatch_schema.sql" in first.stdout

    second = run_migrate(empty_db)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "Nothing to do" in second.stdout

    assert_schema_matches_code(empty_db)


def test_code_queries_run_against_migrated_database(empty_db, monkeypatch):
    result = run_migrate(empty_db)
    assert result.returncode == 0, result.stdout + result.stderr

    from core.tools import social_tools, supabase_tools

    monkeypatch.setattr(supabase_tools, "get_secret", lambda _key: empty_db)
    monkeypatch.setattr(social_tools, "get_secret", lambda _key: empty_db)

    assert supabase_tools.add_topic("LocalLLaMA", "AI/LLM", "high")
    assert supabase_tools.add_topic("LocalLLaMA", "AI/LLM", "high")  # ON CONFLICT
    assert supabase_tools.load_active_topics() == ["LocalLLaMA"]

    post = {
        "post_id": "abc123",
        "post_url": "https://reddit.com/r/LocalLLaMA/abc123",
        "author_handle": "someone",
        "topic_query": "LocalLLaMA",
    }
    verdict = {"classification": "INTERESTING", "confidence": 0.9,
               "reason": "r", "summary": "s"}
    assert supabase_tools.store_classification(post, verdict)
    assert supabase_tools.store_classification(post, verdict)  # ON CONFLICT
    assert supabase_tools.get_seen_post_ids() == {"abc123"}
    assert [p["post_id"] for p in supabase_tools.get_interesting_posts(7)] == ["abc123"]

    cfp = {"event_name": "Conf", "event_url": "https://conf.example",
           "cfp_deadline": "TBD", "topics": "local-ai,agents"}
    assert supabase_tools.store_cfp.invoke(cfp)
    assert supabase_tools.store_cfp.invoke(cfp)  # ON CONFLICT (event_url)
    assert supabase_tools.get_seen_cfp_urls() == {"https://conf.example"}
    assert len(supabase_tools.get_recent_cfps(30)) == 1

    assert social_tools.add_feed("https://feed.example/rss", "substack", "Feed")
    assert social_tools.load_active_feeds()[0]["name"] == "Feed"
    assert social_tools.add_content_item("https://post.example", "Post")
    items = social_tools.get_unposted_items()
    assert [i["url"] for i in items] == ["https://post.example"]
    item_id = items[0]["id"]
    assert social_tools.store_relevance_score(item_id, 0.8, 0.9, "fits")
    assert social_tools.store_posted_content(item_id, "bluesky", "p1", "https://x", "hello")
    assert social_tools.mark_item_posted(item_id)
    assert social_tools.check_url_posted("https://post.example")
    assert social_tools.get_recent_posted_text() == ["hello"]


def test_twitter_era_live_database_converges(empty_db):
    """The shape production is believed to have: hand-made public tables with
    Twitter-era column names, and a schema_migrations the old runner left with
    only 001-002 recorded (it died at 003). Nothing may be dropped or lost."""
    import psycopg2

    with psycopg2.connect(empty_db) as conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE public.schema_migrations (
                filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now());
            INSERT INTO public.schema_migrations (filename)
                VALUES ('001_tweetwatch.sql'), ('002_seed_topics.sql');
            CREATE TABLE public.rw_topics (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                subreddit TEXT NOT NULL, keywords TEXT[],
                active BOOLEAN DEFAULT true);
            INSERT INTO public.rw_topics (subreddit) VALUES ('golang');
            CREATE TABLE public.rw_classifications (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                post_id TEXT NOT NULL, post_url TEXT, post_title TEXT,
                subreddit TEXT, classification TEXT, confidence FLOAT,
                reason TEXT, summary TEXT, raw_json JSONB,
                created_at TIMESTAMPTZ DEFAULT now());
            INSERT INTO public.rw_classifications (post_id, subreddit, raw_json)
                VALUES ('p1', 'golang', '{"k": 1}');
        """)
    conn.close()

    result = run_migrate(empty_db)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Baselined 8 legacy migration(s)" in result.stdout
    assert_schema_matches_code(empty_db)

    with psycopg2.connect(empty_db) as conn, conn.cursor() as cur:
        cur.execute("SELECT query, priority, keywords FROM public.rw_topics")
        assert cur.fetchall() == [("golang", "medium", None)]
        cur.execute("SELECT post_id, topic_query, raw_post, post_title"
                    " FROM public.rw_classifications")
        assert cur.fetchall() == [("p1", "golang", {"k": 1}, None)]
    conn.close()

    assert "Nothing to do" in run_migrate(empty_db).stdout


def test_failing_migration_rolls_back_and_stops(empty_db, tmp_path):
    # Copy the runner beside a migrations dir holding one extra, broken file.
    (tmp_path / "scripts").mkdir()
    shutil.copy(MIGRATE_SH, tmp_path / "scripts" / "migrate.sh")
    shutil.copytree(REPO / "migrations", tmp_path / "migrations")
    (tmp_path / "migrations" / "998_half.sql").write_text(
        "CREATE TABLE public.half_done (id int);\nSELECT * FROM no_such_table;\n"
    )
    (tmp_path / "migrations" / "999_after.sql").write_text(
        "CREATE TABLE public.after_failure (id int);\n"
    )

    result = run_migrate(empty_db, tmp_path / "scripts" / "migrate.sh")
    assert result.returncode == 1
    assert "998_half.sql" in result.stdout
    assert "FAILED, rolled back" in result.stderr
    assert "999_after.sql" not in result.stdout

    import psycopg2

    with psycopg2.connect(empty_db) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.half_done'), to_regclass('public.after_failure')")
        assert cur.fetchone() == (None, None)
        cur.execute("SELECT filename FROM public.schema_migrations ORDER BY 1 DESC LIMIT 1")
        assert cur.fetchone() == ("012_socialwatch_schema.sql",)
    conn.close()
