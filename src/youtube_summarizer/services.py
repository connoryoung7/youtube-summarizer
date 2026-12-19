"""The pipeline's decisions, kept free of Celery so they can be tested directly."""

import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from youtube_summarizer.models import Channel, TranscriptStatus, Video, VideoKind
from youtube_summarizer.rate_limit import CircuitBreaker, DataCap, RateLimiter
from youtube_summarizer.repositories.channel_repo import ChannelRepo
from youtube_summarizer.repositories.video_repo import VideoRepo
from youtube_summarizer.transcription import (
    TranscriptBlocked,
    TranscriptDataCapReached,
    TranscriptionProvider,
    TranscriptTransientError,
    TranscriptUnavailable,
)
from youtube_summarizer.youtube_client import VideoDto, YoutubeClient

logger = logging.getLogger(__name__)

# YouTube's auto-generated captions can take hours to appear after upload, so "no
# transcript" on a new video is rechecked at these ages before it's taken as final.
FRESH_VIDEO_CHECKPOINTS = (
    timedelta(hours=2),
    timedelta(hours=6),
    timedelta(hours=12),
    timedelta(hours=24),
)
TRANSIENT_BACKOFF_BASE = timedelta(minutes=15)
TRANSIENT_BACKOFF_MAX = timedelta(hours=6)


class Ingestor:
    """Discovers videos through the Data API and records them, ready for transcripts."""

    def __init__(self, youtube: YoutubeClient, channels: ChannelRepo, videos: VideoRepo):
        self._youtube = youtube
        self._channels = channels
        self._videos = videos

    def sync_channel(self, channel: Channel) -> list[str]:
        """Record the channel's newest videos and shorts. Returns their ids."""
        kinds: dict[str, VideoKind] = {}
        for kind, limit in (
            (VideoKind.VIDEO, channel.max_videos),
            (VideoKind.SHORT, channel.max_shorts),
        ):
            for video_id in self._youtube.list_latest_video_ids(
                channel.youtube_channel_id, kind, limit
            ):
                kinds.setdefault(video_id, kind)
        details = _without_live(self._youtube.get_videos(list(kinds)))
        self._videos.upsert_videos(
            channel.id, [(dto, kinds[dto.youtube_video_id]) for dto in details]
        )
        self._channels.mark_synced(channel.id)
        return [dto.youtube_video_id for dto in details]

    def ingest_videos(self, video_ids: list[str]) -> list[str]:
        """Record specific videos from any channel. Returns the ids that were recorded;
        missing, private, live and upcoming videos are left out."""
        details = _without_live(self._youtube.get_videos(video_ids))
        by_channel: dict[tuple[str, str], list[VideoDto]] = defaultdict(list)
        for dto in details:
            by_channel[(dto.youtube_channel_id, dto.channel_title)].append(dto)
        for (youtube_channel_id, channel_title), group in by_channel.items():
            channel_id = self._channels.ensure(youtube_channel_id, channel_title)
            items = [
                (
                    dto,
                    VideoKind.SHORT
                    if self._youtube.is_short(dto.youtube_video_id, youtube_channel_id)
                    else VideoKind.VIDEO,
                )
                for dto in group
            ]
            self._videos.upsert_videos(channel_id, items)
        return [dto.youtube_video_id for dto in details]


class Outcome(StrEnum):
    FETCHED = "fetched"
    UNAVAILABLE = "unavailable"
    DEFERRED = "deferred"  # left pending; the sweep re-queues it once its retry time passes
    BLOCKED = "blocked"  # YouTube pushed back; transcript fetching is paused for everyone
    FAILED = "failed"
    SKIPPED = "skipped"  # unknown video, or no longer pending (e.g. a duplicate task)


class TranscriptFetcher:
    """Fetches one video's transcript at a time, within the shared rate limit, and records
    what happened. It never retries in place: anything that should be tried again is
    deferred in the database, and the periodic sweep re-queues it when it's due."""

    def __init__(
        self,
        videos: VideoRepo,
        provider: TranscriptionProvider,
        limiter: RateLimiter,
        breaker: CircuitBreaker,
        max_attempts: int,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        data_cap: DataCap | None = None,
    ):
        self._videos = videos
        self._provider = provider
        self._limiter = limiter
        self._breaker = breaker
        self._max_attempts = max_attempts
        self._now = now
        self._data_cap = data_cap

    def process(self, youtube_video_id: str) -> Outcome:
        video = self._videos.get(youtube_video_id)
        if video is None or video.transcript_status != TranscriptStatus.PENDING:
            return Outcome.SKIPPED
        if self._breaker.is_open():
            return self._wait_out_block(youtube_video_id)
        # A proxied provider enforces the cap on every request; checking here as well spares
        # a task that can't fetch anything from waiting for a rate-limit slot first.
        if self._data_cap is not None and self._data_cap.is_reached():
            return self._wait_out_data_cap(youtube_video_id)

        reservation = self._limiter.acquire()
        if not reservation.granted:  # too many workers ahead in line; come back later
            self._videos.defer(
                youtube_video_id, self._now() + timedelta(seconds=reservation.wait_seconds)
            )
            return Outcome.DEFERRED
        # Another worker may have been blocked while this one waited for its slot.
        if self._breaker.is_open():
            return self._wait_out_block(youtube_video_id)

        try:
            result = self._provider.fetch(youtube_video_id)
        except TranscriptBlocked as e:
            cooldown = self._breaker.trip(str(e))
            logger.warning(
                "YouTube blocked transcript requests; pausing for %.0f minutes: %s",
                cooldown / 60,
                e,
            )
            self._videos.defer(
                youtube_video_id, None, f"Blocked by YouTube; waiting out the pause. {e}"
            )
            return Outcome.BLOCKED
        except TranscriptDataCapReached:
            return self._wait_out_data_cap(youtube_video_id)
        except TranscriptUnavailable as e:
            return self._handle_unavailable(video, str(e))
        except TranscriptTransientError as e:
            attempts = self._videos.record_attempt(youtube_video_id, str(e))
            if attempts >= self._max_attempts:
                self._videos.finish(youtube_video_id, TranscriptStatus.FAILED, str(e))
                return Outcome.FAILED
            backoff = min(TRANSIENT_BACKOFF_BASE * 2 ** (attempts - 1), TRANSIENT_BACKOFF_MAX)
            self._videos.defer(youtube_video_id, self._now() + backoff)
            return Outcome.DEFERRED

        self._videos.save_transcript(youtube_video_id, result)
        return Outcome.FETCHED

    def _wait_out_block(self, youtube_video_id: str) -> Outcome:
        # No retry time of its own: the breaker alone holds the pause, so ending it early
        # (`youtube-summarizer unblock`) releases every waiting video at once.
        self._videos.defer(youtube_video_id, None)
        return Outcome.DEFERRED

    def _wait_out_data_cap(self, youtube_video_id: str) -> Outcome:
        # Like a block: the sweep queues the video again once usage is back under the cap.
        logger.warning("Proxy data cap reached; leaving %s pending", youtube_video_id)
        self._videos.defer(
            youtube_video_id, None, "Proxy data cap reached; waiting for usage to fall under it."
        )
        return Outcome.DEFERRED

    def _handle_unavailable(self, video: Video, error: str) -> Outcome:
        now = self._now()
        if video.published_at is not None:
            for checkpoint in FRESH_VIDEO_CHECKPOINTS:
                if video.published_at + checkpoint > now:
                    self._videos.defer(
                        video.youtube_video_id,
                        video.published_at + checkpoint,
                        f"No transcript yet; the video is new, so checking again later. {error}",
                    )
                    return Outcome.DEFERRED
        self._videos.finish(video.youtube_video_id, TranscriptStatus.UNAVAILABLE, error)
        return Outcome.UNAVAILABLE


def _without_live(videos: list[VideoDto]) -> list[VideoDto]:
    """Live and upcoming broadcasts have no transcript yet; a later sync picks them up."""
    return [v for v in videos if v.live_broadcast_content == "none"]
