from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb

from youtube_summarizer import db
from youtube_summarizer.models import TranscriptStatus, Video, VideoKind
from youtube_summarizer.transcription import TranscriptResult
from youtube_summarizer.youtube_client import VideoDto

_OLDEST = datetime.min.replace(tzinfo=UTC)

_COLUMNS = (
    "id, youtube_video_id, channel_id, kind, title, published_at, "
    "transcript_status, transcript_attempts"
)


class VideoRepo:
    def __init__(self, connect: Callable[[], psycopg.Connection] = db.connect):
        self._connect = connect

    def upsert_videos(self, channel_id: int, videos: list[tuple[VideoDto, VideoKind]]) -> None:
        """Insert new videos and refresh the metadata of known ones. Transcript state is
        left alone, so a video is never fetched twice."""
        if not videos:
            return
        with self._connect() as conn:
            for dto, kind in videos:
                conn.execute(
                    """
                    INSERT INTO videos (youtube_video_id, channel_id, kind, title, description,
                        published_at, duration, view_count, like_count, comment_count)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (youtube_video_id) DO UPDATE SET
                        channel_id = EXCLUDED.channel_id,
                        kind = EXCLUDED.kind,
                        title = EXCLUDED.title,
                        description = EXCLUDED.description,
                        published_at = EXCLUDED.published_at,
                        duration = EXCLUDED.duration,
                        view_count = EXCLUDED.view_count,
                        like_count = EXCLUDED.like_count,
                        comment_count = EXCLUDED.comment_count,
                        updated_at = NOW()
                    """,
                    (
                        dto.youtube_video_id,
                        channel_id,
                        kind.value,
                        dto.title,
                        dto.description,
                        dto.published_at,
                        timedelta(seconds=dto.duration_seconds)
                        if dto.duration_seconds is not None
                        else None,
                        dto.view_count,
                        dto.like_count,
                        dto.comment_count,
                    ),
                )

    def get(self, youtube_video_id: str) -> Video | None:
        with self._connect() as conn, conn.cursor(row_factory=class_row(Video)) as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM videos WHERE youtube_video_id = %s", (youtube_video_id,)
            )
            return cur.fetchone()

    def claim_due_transcripts(
        self,
        stale_after: timedelta,
        limit: int | None = None,
        youtube_video_ids: list[str] | None = None,
    ) -> list[str]:
        """Mark pending videos as queued and return their ids, newest first. A video
        qualifies when it isn't deferred and has no task queued, or its task was queued so
        long ago (``stale_after``) that it was probably lost. Pass ids to only consider
        those videos."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                UPDATE videos SET transcript_enqueued_at = NOW()
                WHERE id IN (
                    SELECT id FROM videos
                    WHERE transcript_status = 'pending'
                      AND (transcript_retry_after IS NULL OR transcript_retry_after <= NOW())
                      AND (transcript_enqueued_at IS NULL
                           OR transcript_enqueued_at < NOW() - %(stale)s)
                      AND (%(ids)s::text[] IS NULL OR youtube_video_id = ANY(%(ids)s))
                    ORDER BY published_at DESC NULLS LAST
                    LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING youtube_video_id, published_at
                """,
                {"stale": stale_after, "ids": youtube_video_ids, "limit": limit},
            ).fetchall()
        rows.sort(key=lambda r: r[1] or _OLDEST, reverse=True)
        return [r[0] for r in rows]

    def save_transcript(self, youtube_video_id: str, result: TranscriptResult) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO transcripts
                    (video_id, language_code, language, is_generated, text, segments)
                SELECT id, %s, %s, %s, %s, %s FROM videos WHERE youtube_video_id = %s
                ON CONFLICT (video_id) DO UPDATE SET
                    language_code = EXCLUDED.language_code,
                    language = EXCLUDED.language,
                    is_generated = EXCLUDED.is_generated,
                    text = EXCLUDED.text,
                    segments = EXCLUDED.segments,
                    fetched_at = NOW()
                """,
                (
                    result.language_code,
                    result.language,
                    result.is_generated,
                    result.text,
                    Jsonb(result.segments),
                    youtube_video_id,
                ),
            )
            self._set_status(conn, youtube_video_id, TranscriptStatus.FETCHED, None)

    def finish(self, youtube_video_id: str, status: TranscriptStatus, error: str) -> None:
        """Record a final outcome without a transcript (unavailable or failed)."""
        with self._connect() as conn:
            self._set_status(conn, youtube_video_id, status, error)

    def record_attempt(self, youtube_video_id: str, error: str) -> int:
        """Count a failed fetch attempt. Returns the attempts so far."""
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE videos SET transcript_attempts = transcript_attempts + 1,
                    transcript_error = %s, updated_at = NOW()
                WHERE youtube_video_id = %s
                RETURNING transcript_attempts
                """,
                (error, youtube_video_id),
            ).fetchone()
            return row[0] if row else 0

    def defer(
        self, youtube_video_id: str, until: datetime | None, error: str | None = None
    ) -> None:
        """Leave the video pending for the periodic sweep to queue again: after ``until``,
        or with None, as soon as transcript fetching isn't paused."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE videos SET transcript_retry_after = %s, transcript_enqueued_at = NULL,
                    transcript_error = COALESCE(%s, transcript_error), updated_at = NOW()
                WHERE youtube_video_id = %s
                """,
                (until, error, youtube_video_id),
            )

    def requeue_failed(self) -> int:
        """Give failed videos a fresh set of attempts. Returns how many."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE videos SET transcript_status = 'pending', transcript_attempts = 0,
                    transcript_error = NULL, transcript_retry_after = NULL,
                    transcript_enqueued_at = NULL, updated_at = NOW()
                WHERE transcript_status = 'failed'
                """
            )
            return cur.rowcount

    def status_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT transcript_status, count(*) FROM videos GROUP BY transcript_status"
            ).fetchall()
        return {status: count for status, count in rows}

    def fetched_transcripts(self, channel_id: int | None = None) -> list[dict]:
        with self._connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT c.handle, c.youtube_channel_id, c.name AS channel_name,
                    v.youtube_video_id, v.kind, v.title, v.published_at,
                    t.language_code, t.is_generated, t.text
                FROM transcripts t
                JOIN videos v ON v.id = t.video_id
                JOIN channels c ON c.id = v.channel_id
                WHERE %(channel_id)s::bigint IS NULL OR c.id = %(channel_id)s
                ORDER BY c.name, v.published_at DESC NULLS LAST
                """,
                {"channel_id": channel_id},
            )
            return cur.fetchall()

    def transcripts_saved_after(
        self, after: tuple[datetime, int] | None, limit: int, settle: timedelta
    ) -> list[dict]:
        """Up to `limit` transcripts in the order they were last saved, starting after the
        position `after`: a transcript's fetched_at and video id. A re-fetched transcript
        moves to the end.

        Transcripts saved within the last `settle` are held back. fetched_at is when the
        saving transaction began, but the row only becomes visible when it commits, so one
        saved just now could still appear behind a position already handed out and be
        skipped. Saving a transcript takes milliseconds, so a settle time of a minute or so
        means nothing is skipped."""
        after_at, after_id = after or (_OLDEST, 0)
        with self._connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT t.video_id, t.fetched_at, t.language_code, t.language,
                    t.is_generated, t.segments,
                    v.youtube_video_id, v.kind, v.title, v.published_at, v.duration,
                    c.youtube_channel_id, c.handle, c.name AS channel_name
                FROM transcripts t
                JOIN videos v ON v.id = t.video_id
                JOIN channels c ON c.id = v.channel_id
                WHERE (t.fetched_at, t.video_id) > (%(after_at)s, %(after_id)s)
                    AND t.fetched_at <= NOW() - %(settle)s
                ORDER BY t.fetched_at, t.video_id
                LIMIT %(limit)s
                """,
                {"after_at": after_at, "after_id": after_id, "settle": settle, "limit": limit},
            )
            return cur.fetchall()

    @staticmethod
    def _set_status(
        conn: psycopg.Connection, youtube_video_id: str, status: TranscriptStatus, error: str | None
    ) -> None:
        conn.execute(
            """
            UPDATE videos SET transcript_status = %s, transcript_error = %s,
                transcript_enqueued_at = NULL, transcript_retry_after = NULL, updated_at = NOW()
            WHERE youtube_video_id = %s
            """,
            (status.value, error, youtube_video_id),
        )
