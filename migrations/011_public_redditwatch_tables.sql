-- Build, or converge, the public tables supabase_tools.py reads and writes:
-- rw_topics, rw_classifications, rw_cfps.
--
-- 001-010 cannot build these from an empty database (scripts/migrate.sh
-- baselines them instead of running them). This file is the starting point
-- for a new database and a no-op on one already reconciled by 008-010.
-- It is idempotent and only adds or renames: no DROP, no DELETE.
--
-- Everything is schema-qualified and the information_schema checks filter on
-- table_schema = 'public', so a leftover `redditwatch` copy of these tables
-- (from 001-005) cannot satisfy or confuse them, which 009/010 could.

-- rw_topics ----------------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.rw_topics (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    query       TEXT NOT NULL,
    category    TEXT,
    priority    TEXT DEFAULT 'medium',
    active      BOOLEAN DEFAULT true,
    created_at  TIMESTAMPTZ DEFAULT now()
);

-- Twitter-era tables carried the subreddit as `subreddit` (see 009).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_topics'
                 AND column_name = 'subreddit')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_topics'
                 AND column_name = 'query') THEN
        ALTER TABLE public.rw_topics RENAME COLUMN subreddit TO query;
    END IF;
END $$;

ALTER TABLE public.rw_topics ADD COLUMN IF NOT EXISTS query      TEXT;
ALTER TABLE public.rw_topics ADD COLUMN IF NOT EXISTS category   TEXT;
ALTER TABLE public.rw_topics ADD COLUMN IF NOT EXISTS priority   TEXT DEFAULT 'medium';
ALTER TABLE public.rw_topics ADD COLUMN IF NOT EXISTS active     BOOLEAN DEFAULT true;
ALTER TABLE public.rw_topics ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT now();

-- add_topic() relies on ON CONFLICT (query).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'public.rw_topics'::regclass
                     AND conname = 'rw_topics_query_key') THEN
        ALTER TABLE public.rw_topics ADD CONSTRAINT rw_topics_query_key UNIQUE (query);
    END IF;
END $$;

-- rw_classifications -------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.rw_classifications (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    post_id         TEXT NOT NULL,
    post_url        TEXT,
    author_handle   TEXT,
    topic_query     TEXT,
    classification  TEXT NOT NULL
                    CHECK (classification IN ('INTERESTING', 'NOT_INTERESTING')),
    confidence      FLOAT,
    reason          TEXT,
    summary         TEXT,
    raw_post        JSONB,
    classified_at   TIMESTAMPTZ DEFAULT now()
);

-- Same Twitter-era names as 010 handles.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_classifications'
                 AND column_name = 'subreddit')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_classifications'
                 AND column_name = 'topic_query') THEN
        ALTER TABLE public.rw_classifications RENAME COLUMN subreddit TO topic_query;
    END IF;

    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_classifications'
                 AND column_name = 'raw_json')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_classifications'
                 AND column_name = 'raw_post') THEN
        ALTER TABLE public.rw_classifications RENAME COLUMN raw_json TO raw_post;
    END IF;

    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_classifications'
                 AND column_name = 'created_at')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_classifications'
                 AND column_name = 'classified_at') THEN
        ALTER TABLE public.rw_classifications RENAME COLUMN created_at TO classified_at;
    END IF;
END $$;

ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS post_id        TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS post_url       TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS author_handle  TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS topic_query    TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS classification TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS confidence     FLOAT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS reason         TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS summary        TEXT;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS raw_post       JSONB;
ALTER TABLE public.rw_classifications ADD COLUMN IF NOT EXISTS classified_at  TIMESTAMPTZ DEFAULT now();

-- store_classification() relies on ON CONFLICT (post_id).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'public.rw_classifications'::regclass
                     AND conname = 'rw_classifications_post_id_key') THEN
        ALTER TABLE public.rw_classifications
            ADD CONSTRAINT rw_classifications_post_id_key UNIQUE (post_id);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_rw_class_label
    ON public.rw_classifications(classification);
CREATE INDEX IF NOT EXISTS idx_rw_class_classified_at
    ON public.rw_classifications(classified_at DESC);

-- rw_cfps ------------------------------------------------------------------
-- Same shape 008 creates; 008 left it in whatever schema search_path named.

CREATE TABLE IF NOT EXISTS public.rw_cfps (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_name    TEXT NOT NULL,
    event_url     TEXT NOT NULL,
    cfp_url       TEXT,
    location      TEXT,
    event_date    TEXT,     -- human-readable: "Nov 15-17, 2026", "TBD 2026"
    cfp_deadline  TEXT,     -- human-readable: "July 1, 2026", "TBD", "CLOSED"
    topics        TEXT[],
    source        TEXT,
    created_at    TIMESTAMPTZ DEFAULT now()
);

ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS cfp_url      TEXT;
ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS location     TEXT;
ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS event_date   TEXT;
ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS cfp_deadline TEXT;
ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS topics       TEXT[];
ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS source       TEXT;
ALTER TABLE public.rw_cfps ADD COLUMN IF NOT EXISTS created_at   TIMESTAMPTZ DEFAULT now();

-- Older tables typed topics as TEXT and cfp_deadline as DATE (see 008).
-- Only altered when the type is still the old one, so a re-run rewrites nothing.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_cfps'
                 AND column_name = 'topics' AND udt_name = 'text') THEN
        ALTER TABLE public.rw_cfps
            ALTER COLUMN topics TYPE TEXT[] USING CASE
                WHEN topics IS NULL OR topics = '' THEN ARRAY[]::TEXT[]
                ELSE string_to_array(topics, ',')
            END;
    END IF;

    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'rw_cfps'
                 AND column_name = 'cfp_deadline' AND data_type <> 'text') THEN
        ALTER TABLE public.rw_cfps ALTER COLUMN cfp_deadline TYPE TEXT USING cfp_deadline::TEXT;
    END IF;
END $$;

-- store_cfp() relies on ON CONFLICT (event_url).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'public.rw_cfps'::regclass
                     AND conname = 'rw_cfps_event_url_key') THEN
        ALTER TABLE public.rw_cfps ADD CONSTRAINT rw_cfps_event_url_key UNIQUE (event_url);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_rw_cfps_created_at ON public.rw_cfps(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_rw_cfps_topics     ON public.rw_cfps USING GIN(topics);
