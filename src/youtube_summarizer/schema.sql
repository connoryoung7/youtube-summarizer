-- Idempotent: safe to re-run (`uv run youtube-summarizer init-db`).

CREATE TABLE IF NOT EXISTS channels (
    id BIGSERIAL PRIMARY KEY,
    youtube_channel_id VARCHAR(64) UNIQUE NOT NULL,  -- e.g. UCxxxxxx
    handle TEXT,                                     -- e.g. @thatpickleballguy
    name TEXT NOT NULL,
    description TEXT,
    tracked BOOLEAN NOT NULL DEFAULT TRUE,  -- included in scheduled syncs
    max_videos INT NOT NULL DEFAULT 10,     -- newest long-form videos to pull per sync
    max_shorts INT NOT NULL DEFAULT 10,     -- newest shorts to pull per sync
    last_synced_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS videos (
    id BIGSERIAL PRIMARY KEY,
    youtube_video_id VARCHAR(64) UNIQUE NOT NULL,  -- e.g. dQw4w9WgXcQ
    channel_id BIGINT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('video', 'short')),
    title TEXT NOT NULL,
    description TEXT,
    published_at TIMESTAMPTZ,
    duration INTERVAL,
    view_count BIGINT,
    like_count BIGINT,
    comment_count BIGINT,
    transcript_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (transcript_status IN ('pending', 'fetched', 'unavailable', 'failed')),
    transcript_error TEXT,
    transcript_attempts INT NOT NULL DEFAULT 0,  -- transient failures so far
    transcript_enqueued_at TIMESTAMPTZ,          -- a fetch task is queued (NULL = none)
    transcript_retry_after TIMESTAMPTZ,          -- deferred: don't queue before this
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Removed: summarizing belongs to the applications that read transcripts, not this service.
-- Nothing ever wrote to it.
ALTER TABLE videos DROP COLUMN IF EXISTS summarization;

CREATE INDEX IF NOT EXISTS videos_pending_idx
    ON videos (transcript_retry_after) WHERE transcript_status = 'pending';
CREATE INDEX IF NOT EXISTS videos_channel_published_idx
    ON videos (channel_id, published_at DESC);

CREATE TABLE IF NOT EXISTS transcripts (
    video_id BIGINT PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
    language_code TEXT NOT NULL,
    language TEXT NOT NULL,
    is_generated BOOLEAN NOT NULL,  -- auto-generated captions vs. uploaded by the creator
    text TEXT NOT NULL,
    segments JSONB NOT NULL,        -- [{"text", "start", "duration"}, ...], times in seconds
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The HTTP API pages through transcripts in the order they were saved.
CREATE INDEX IF NOT EXISTS transcripts_fetched_idx ON transcripts (fetched_at, video_id);
