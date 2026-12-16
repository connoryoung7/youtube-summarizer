from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class VideoKind(StrEnum):
    VIDEO = "video"
    SHORT = "short"


class TranscriptStatus(StrEnum):
    PENDING = "pending"  # not fetched yet (may be deferred until transcript_retry_after)
    FETCHED = "fetched"
    UNAVAILABLE = "unavailable"  # YouTube has no usable transcript; won't be retried
    FAILED = "failed"  # gave up after repeated errors; `youtube-summarizer retry-failed` re-queues


@dataclass
class Channel:
    id: int
    youtube_channel_id: str
    handle: str | None
    name: str
    tracked: bool
    max_videos: int
    max_shorts: int
    last_synced_at: datetime | None


@dataclass
class Video:
    id: int
    youtube_video_id: str
    channel_id: int
    kind: VideoKind
    title: str
    published_at: datetime | None
    transcript_status: TranscriptStatus
    transcript_attempts: int

    def __post_init__(self):
        self.kind = VideoKind(self.kind)
        self.transcript_status = TranscriptStatus(self.transcript_status)
