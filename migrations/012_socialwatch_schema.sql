-- The socialwatch schema social_tools.py reads and writes: feeds,
-- content_items, posted_content, relevance_scores.
--
-- Until now only alembic/versions/071441bbc59f created it, and alembic is not
-- wired up (no alembic.ini, not a dependency), so nothing in the repo could
-- build it. Same tables, columns and indexes as that revision. Idempotent:
-- a no-op where alembic was run by hand.
--
-- Not seeded: feeds has no unique key, so seeding here would duplicate the
-- rows alembic's e4c276f4430b or 007 put on an existing database.

CREATE SCHEMA IF NOT EXISTS socialwatch;

CREATE TABLE IF NOT EXISTS socialwatch.feeds (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    url         TEXT NOT NULL,
    feed_type   TEXT NOT NULL,
    name        TEXT,
    channel_id  TEXT,
    active      BOOLEAN DEFAULT true,
    created_at  TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS socialwatch.content_items (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    url             TEXT NOT NULL,
    title           TEXT,
    description     TEXT,
    source_feed_id  UUID REFERENCES socialwatch.feeds(id),
    source_type     TEXT NOT NULL,
    added_by        TEXT,
    posted          BOOLEAN DEFAULT false,
    posted_at       TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS socialwatch.posted_content (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    content_item_id  UUID NOT NULL REFERENCES socialwatch.content_items(id),
    platform         TEXT NOT NULL,
    post_id          TEXT,
    post_url         TEXT,
    post_text        TEXT,
    posted_at        TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS socialwatch.relevance_scores (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    content_item_id  UUID NOT NULL REFERENCES socialwatch.content_items(id),
    relevance_score  FLOAT,
    confidence       FLOAT,
    reason           TEXT,
    evaluated_at     TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sw_feeds_active     ON socialwatch.feeds(active);
CREATE INDEX IF NOT EXISTS idx_sw_content_posted   ON socialwatch.content_items(posted);
CREATE INDEX IF NOT EXISTS idx_sw_content_created  ON socialwatch.content_items(created_at);
CREATE INDEX IF NOT EXISTS idx_sw_relevance_item   ON socialwatch.relevance_scores(content_item_id);
CREATE INDEX IF NOT EXISTS idx_sw_posted_item      ON socialwatch.posted_content(content_item_id);
