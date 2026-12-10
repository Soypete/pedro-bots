#!/usr/bin/env bash
# Run all pending migrations against Postgres.
# Usage: op run --env-file=.env -- ./scripts/migrate.sh
# Or via pixi: pixi run migrate
set -euo pipefail

MIGRATIONS_DIR="$(cd "$(dirname "$0")/../migrations" && pwd)"

MIGRATIONS_DIR="$MIGRATIONS_DIR" python3 << 'PYEOF'
import glob
import os
import re
import sys

import psycopg2

db_url = os.environ.get("POSTGRES_URL")
if not db_url:
    sys.exit("POSTGRES_URL not set")

migrations_dir = os.environ["MIGRATIONS_DIR"]

# 001-010 are history, not a way to build the schema. They were written against
# a database whose live tables were made by hand in `public`, while 001-007
# create and rename tables in a `redditwatch` schema nothing reads, 007 needs a
# `socialwatch` schema only alembic (never wired up) ever created, and 009/010
# reconcile `public` tables that 001-008 never create. Replaying them fails on
# an empty database and, on a live one, 003/004 would DELETE and DROP data.
#
# So the runner never executes them: any of them not yet recorded is recorded
# as baselined. 011 onward build and converge the schema the code uses, and are
# written to be safe both on an empty database and on the live one.
LEGACY_LAST = 10

MIGRATION_RE = re.compile(r"^(\d{3})_.+\.sql$")

# Serialises concurrent runs (two CronJobs, a human and a CronJob).
LOCK_KEY = "pedro-bots:scripts/migrate.sh"

conn = psycopg2.connect(db_url)
conn.autocommit = False


def reset_session(cur):
    # A file may SET search_path (003-007 do). A SET inside a committed
    # transaction outlives it, so without this the next file -- and the
    # bookkeeping -- would resolve names in the wrong schema.
    cur.execute("RESET ALL")


with conn, conn.cursor() as cur:
    cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (LOCK_KEY,))

with conn, conn.cursor() as cur:
    reset_session(cur)
    # Schema-qualified: never let a file's search_path decide where this lives.
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS public.schema_migrations (
            filename    TEXT PRIMARY KEY,
            applied_at  TIMESTAMPTZ DEFAULT now()
        )
        """
    )
    # NULL: executed by this runner. Otherwise why the file was not executed.
    cur.execute("ALTER TABLE public.schema_migrations ADD COLUMN IF NOT EXISTS note TEXT")
    cur.execute("SELECT filename FROM public.schema_migrations")
    applied = {row[0] for row in cur.fetchall()}

# Only NNN_*.sql. redditwatch.sql is the legacy standalone schema for a
# `redditwatch` schema nothing uses; it is not a numbered migration.
paths = sorted(
    p for p in glob.glob(os.path.join(migrations_dir, "*.sql"))
    if MIGRATION_RE.match(os.path.basename(p))
)

pending = [p for p in paths if os.path.basename(p) not in applied]
legacy = [p for p in pending if int(MIGRATION_RE.match(os.path.basename(p)).group(1)) <= LEGACY_LAST]
to_run = [p for p in pending if p not in legacy]

if not pending:
    print(f"Nothing to do; {len(applied)} migration(s) already recorded.")
    sys.exit(0)

if legacy:
    with conn, conn.cursor() as cur:
        reset_session(cur)
        for path in legacy:
            cur.execute(
                "INSERT INTO public.schema_migrations (filename, note) VALUES (%s, %s)",
                (os.path.basename(path), "baselined: legacy migration, not executed"),
            )
    print(f"Baselined {len(legacy)} legacy migration(s) without running them:")
    for path in legacy:
        print(f"  {os.path.basename(path)}")

for path in to_run:
    name = os.path.basename(path)
    print(f"Running {name}...")
    with open(path) as fh:
        sql = fh.read()
    # One transaction per file: the file and its record commit together, or
    # neither does and the run stops here.
    try:
        with conn, conn.cursor() as cur:
            reset_session(cur)
            cur.execute(sql)
            reset_session(cur)
            cur.execute(
                "INSERT INTO public.schema_migrations (filename) VALUES (%s)", (name,)
            )
    except Exception as exc:
        print(f"  FAILED, rolled back: {exc}", file=sys.stderr)
        sys.exit(1)
    print("  done.")

print(f"Applied {len(to_run)} migration(s).")
PYEOF
