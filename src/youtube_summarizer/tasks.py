from datetime import timedelta
from functools import cache

import psycopg
import redis
from celery.utils.log import get_task_logger

from youtube_summarizer.celery_app import TRANSCRIPT_QUEUE, app, settings
from youtube_summarizer.rate_limit import CircuitBreaker, DataCap, Rate, RateLimiter
from youtube_summarizer.repositories.channel_repo import ChannelRepo
from youtube_summarizer.repositories.video_repo import VideoRepo
from youtube_summarizer.services import Ingestor, TranscriptFetcher
from youtube_summarizer.transcript_client import TranscriptClient
from youtube_summarizer.transcription import TranscriptionProvider
from youtube_summarizer.youtube_client import (
    YoutubeClient,
    YoutubeQuotaExceeded,
    YoutubeTransientError,
)

logger = get_task_logger(__name__)

# A queued fetch that hasn't run after this long was probably lost; queue it again.
# Duplicates are harmless: a task whose video is no longer pending does nothing.
STALE_ENQUEUE_AFTER = timedelta(hours=6)
# The sweep tops the transcript queue up to this many tasks, rather than dumping the
# whole backlog in at once.
SWEEP_QUEUE_TARGET = 100
# Longest a transcript task waits for its rate-limit slot before deferring instead.
MAX_SLOT_WAIT_SECONDS = 300

_RETRYABLE = (YoutubeTransientError, psycopg.OperationalError, redis.ConnectionError)


# Clients are built lazily, once per worker process (after Celery forks).
@cache
def _redis() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url)


@cache
def transcript_breaker() -> CircuitBreaker:
    return CircuitBreaker(
        _redis(),
        "transcripts",
        base_cooldown_seconds=settings.transcript_block_cooldown_minutes * 60,
        max_cooldown_seconds=settings.transcript_block_cooldown_max_minutes * 60,
    )


@cache
def proxy_data_cap() -> DataCap | None:
    if settings.transcript_proxy_data_cap_mb is None:
        return None
    return DataCap(_redis(), "proxy", int(settings.transcript_proxy_data_cap_mb * 1_000_000))


@cache
def _ingestor() -> Ingestor:
    limiter = RateLimiter(_redis(), "youtube_api", Rate.parse(settings.youtube_api_rate_limit))
    youtube = YoutubeClient(settings.youtube_api_key.get_secret_value(), limiter=limiter)
    return Ingestor(youtube, ChannelRepo(), VideoRepo())


def _transcription_provider() -> TranscriptionProvider:
    """Where transcripts come from. Swap the implementation here."""
    return TranscriptClient(
        settings.languages,
        proxy_url=settings.transcript_proxy_url,
        rotating=settings.transcript_proxy_rotating,
        data_cap=proxy_data_cap(),
    )


@cache
def _fetcher() -> TranscriptFetcher:
    limiter = RateLimiter(
        _redis(),
        "transcripts",
        Rate.parse(settings.transcript_rate_limit),
        jitter_seconds=settings.transcript_jitter_seconds,
        max_wait_seconds=MAX_SLOT_WAIT_SECONDS,
    )
    return TranscriptFetcher(
        VideoRepo(),
        _transcription_provider(),
        limiter,
        transcript_breaker(),
        settings.transcript_max_attempts,
        data_cap=proxy_data_cap(),
    )


def transcript_queue_length() -> int:
    return _redis().llen(TRANSCRIPT_QUEUE)


def enqueue_transcripts(youtube_video_ids: list[str] | None = None, limit: int | None = None):
    """Queue fetches for pending videos that are due (all of them, or just those ids).
    Nothing is queued while fetching is paused; the sweep catches up once it resumes."""
    if transcript_breaker().is_open():
        return 0
    cap = proxy_data_cap()
    if cap is not None and cap.is_reached():
        return 0
    claimed = VideoRepo().claim_due_transcripts(
        STALE_ENQUEUE_AFTER, limit=limit, youtube_video_ids=youtube_video_ids
    )
    for youtube_video_id in claimed:
        fetch_transcript.delay(youtube_video_id)
    return len(claimed)


@app.task
def sync_all_channels() -> int:
    channels = ChannelRepo().list_channels(tracked_only=True)
    for channel in channels:
        sync_channel.delay(channel.id)
    return len(channels)


@app.task(
    autoretry_for=_RETRYABLE,
    retry_backoff=60,
    retry_backoff_max=1800,
    retry_jitter=True,
    max_retries=5,
)
def sync_channel(channel_id: int) -> int:
    channel = ChannelRepo().get(channel_id)
    if channel is None:
        logger.warning("Channel %s no longer exists", channel_id)
        return 0
    try:
        video_ids = _ingestor().sync_channel(channel)
    except YoutubeQuotaExceeded:
        logger.error("Data API quota exhausted; %s will sync on the next run", channel.name)
        return 0
    queued = enqueue_transcripts(video_ids)
    logger.info(
        "Synced %s: %d recent uploads, %d transcripts queued", channel.name, len(video_ids), queued
    )
    return queued


@app.task(
    autoretry_for=_RETRYABLE,
    retry_backoff=60,
    retry_backoff_max=1800,
    retry_jitter=True,
    max_retries=5,
)
def ingest_videos(youtube_video_ids: list[str]) -> int:
    try:
        found = _ingestor().ingest_videos(youtube_video_ids)
    except YoutubeQuotaExceeded:
        logger.error("Data API quota exhausted; add these videos again after it resets")
        return 0
    if missing := sorted(set(youtube_video_ids) - set(found)):
        logger.warning("Skipped (not found, private, live or upcoming): %s", ", ".join(missing))
    queued = enqueue_transcripts(found)
    logger.info("Recorded %d videos, %d transcripts queued", len(found), queued)
    return queued


@app.task
def enqueue_pending_transcripts() -> int:
    """Periodic sweep: queue deferred videos whose retry time has come, and any whose task
    was lost."""
    breaker = transcript_breaker()
    if breaker.is_open():
        logger.info(
            "Transcript fetching paused for %.0f more minutes", breaker.remaining_seconds() / 60
        )
        return 0
    room = SWEEP_QUEUE_TARGET - transcript_queue_length()
    if room <= 0:
        return 0
    queued = enqueue_transcripts(limit=room)
    if queued:
        logger.info("Queued %d pending transcripts", queued)
    return queued


@app.task(soft_time_limit=MAX_SLOT_WAIT_SECONDS + 120, time_limit=MAX_SLOT_WAIT_SECONDS + 180)
def fetch_transcript(youtube_video_id: str) -> str:
    outcome = _fetcher().process(youtube_video_id)
    logger.info("Transcript %s: %s", youtube_video_id, outcome.value)
    return outcome.value
