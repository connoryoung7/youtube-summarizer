"""An HTTP API for other applications: the transcripts this service has fetched, and a
way to add channels for it to sync.

Its request and response models are the contract those applications depend on.
openapi.json at the root of the repository is a snapshot of it, and a test fails when the
two differ. Run it with:

    uvicorn youtube_summarizer.api:app --port 8000
"""

import base64
import logging
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from youtube_summarizer.config import get_settings
from youtube_summarizer.models import VideoKind
from youtube_summarizer.repositories.channel_repo import ChannelRepo
from youtube_summarizer.repositories.video_repo import VideoRepo
from youtube_summarizer.youtube_client import (
    YoutubeApiError,
    YoutubeClient,
    YoutubeQuotaExceeded,
    YoutubeTransientError,
    parse_channel_ref,
)

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
# Transcripts saved this recently aren't served yet, so none is ever skipped. See
# VideoRepo.transcripts_saved_after.
SETTLE_TIME = timedelta(minutes=1)


class Segment(BaseModel):
    text: str
    start: float = Field(description="Seconds from the start of the video.")
    duration: float = Field(description="Seconds.")


class Channel(BaseModel):
    youtube_channel_id: str = Field(examples=["UCuHP7q94VYp-9W19pk8cjjw"])
    handle: str | None = Field(examples=["@thatpickleballguy"])
    name: str


class TrackedChannel(Channel):
    max_videos: int = Field(description="How many of the newest long-form videos each sync pulls.")
    max_shorts: int = Field(description="How many of the newest shorts each sync pulls.")
    last_synced_at: datetime | None = Field(description="Null until its first sync.")


class ChannelToAdd(BaseModel):
    channel: str = Field(
        description="An @handle, a channel id (UC...), or a youtube.com/@handle or "
        "youtube.com/channel/UC... URL.",
        examples=["@thatpickleballguy"],
    )
    max_videos: int | None = Field(
        default=None,
        ge=0,
        description="How many of the newest long-form videos each sync pulls. Omit to keep "
        "the channel's current limit, or to take the default for a new channel.",
    )
    max_shorts: int | None = Field(
        default=None,
        ge=0,
        description="How many of the newest shorts each sync pulls; 0 skips shorts. Omit as "
        "for max_videos.",
    )

    @field_validator("channel")
    @classmethod
    def _is_a_channel_reference(cls, value: str) -> str:
        parse_channel_ref(value)  # its ValueError becomes a 422 response
        return value


class Transcript(BaseModel):
    language_code: str = Field(examples=["en"])
    language: str = Field(examples=["English (auto-generated)"])
    is_generated: bool = Field(
        description="Machine-made captions, rather than captions the creator provided."
    )
    fetched_at: datetime = Field(
        description="When this transcript was last saved. A re-fetched transcript is served "
        "again, with a later fetched_at."
    )
    segments: list[Segment]


class VideoTranscript(BaseModel):
    youtube_video_id: str = Field(examples=["dQw4w9WgXcQ"])
    kind: VideoKind
    title: str
    published_at: datetime | None
    duration_seconds: int | None
    channel: Channel
    transcript: Transcript


class TranscriptPage(BaseModel):
    items: list[VideoTranscript]
    next_cursor: str | None = Field(
        description="Pass as `after` to get the transcripts saved after this page. When "
        "there's nothing new it stays the same, so store it and poll with it later. Null "
        "only when no transcript has been served yet."
    )
    has_more: bool = Field(
        description="More transcripts are ready now: request the next page straight away."
    )


class InvalidCursor(ValueError):
    pass


def encode_cursor(fetched_at: datetime, video_id: int) -> str:
    raw = f"{fetched_at.isoformat()}|{video_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        fetched_at, video_id = raw.split("|")
        position = datetime.fromisoformat(fetched_at), int(video_id)
    except ValueError as e:
        raise InvalidCursor(cursor) from e
    if position[0].tzinfo is None:
        raise InvalidCursor(cursor)
    return position


app = FastAPI(
    title="youtube-summarizer",
    version="1",
    description="Read the transcripts this service has fetched, and add channels for it to sync.",
)


def video_repo() -> VideoRepo:
    return VideoRepo()


def channel_repo() -> ChannelRepo:
    return ChannelRepo()


def youtube_client() -> YoutubeClient:
    return YoutubeClient(get_settings().youtube_api_key.get_secret_value())


@app.get(
    "/v1/transcripts",
    responses={400: {"description": "`after` is not a cursor this API issued."}},
)
def list_transcripts(
    repo: Annotated[VideoRepo, Depends(video_repo)],
    after: Annotated[
        str | None,
        Query(description="A `next_cursor` from an earlier page. Omit to start from the first."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> TranscriptPage:
    """Fetched transcripts in the order they were saved, oldest first, with their video's
    metadata.

    To stay in sync, keep the last `next_cursor` and poll with it. Each page carries only
    transcripts saved since, including ones fetched again (for instance when a creator's
    captions replace auto-generated ones), so a consumer should replace what it holds for
    a video rather than add to it. A transcript is served about a minute after it is saved.
    """
    try:
        position = decode_cursor(after) if after else None
    except InvalidCursor:
        raise HTTPException(400, "Invalid cursor") from None
    rows = repo.transcripts_saved_after(position, limit + 1, SETTLE_TIME)
    page = rows[:limit]
    if page:
        next_cursor = encode_cursor(page[-1]["fetched_at"], page[-1]["video_id"])
    else:
        next_cursor = after or None
    return TranscriptPage(
        items=[_video_transcript(row) for row in page],
        next_cursor=next_cursor,
        has_more=len(rows) > limit,
    )


def _video_transcript(row: dict) -> VideoTranscript:
    duration = row["duration"]
    return VideoTranscript(
        youtube_video_id=row["youtube_video_id"],
        kind=row["kind"],
        title=row["title"],
        published_at=row["published_at"],
        duration_seconds=int(duration.total_seconds()) if duration is not None else None,
        channel=Channel(
            youtube_channel_id=row["youtube_channel_id"],
            handle=row["handle"],
            name=row["channel_name"],
        ),
        transcript=Transcript(
            language_code=row["language_code"],
            language=row["language"],
            is_generated=row["is_generated"],
            fetched_at=row["fetched_at"],
            segments=[Segment(**segment) for segment in row["segments"]],
        ),
    )


@app.post(
    "/v1/channels",
    responses={
        404: {"description": "YouTube has no channel with that handle, id or URL."},
        502: {"description": "The YouTube Data API returned an error."},
        503: {
            "description": "The YouTube Data API is unreachable, or its daily quota is used "
            "up (it resets at midnight Pacific time). Try again later."
        },
    },
)
def add_channel(
    body: ChannelToAdd,
    repo: Annotated[ChannelRepo, Depends(channel_repo)],
    youtube: Annotated[YoutubeClient, Depends(youtube_client)],
) -> TrackedChannel:
    """Track a channel. Scheduled syncs then pull its newest videos and shorts, and fetch
    their transcripts. Nothing is synced straight away: the channel waits for the next
    scheduled sync.

    Adding a channel that's already stored tracks it again if it had been removed, and
    changes only the limits given.
    """
    try:
        found = youtube.resolve_channel(body.channel)
    except YoutubeQuotaExceeded:
        logger.exception("Couldn't look up channel %r", body.channel)
        raise HTTPException(503, "The YouTube Data API's daily quota is used up") from None
    except YoutubeTransientError:
        logger.exception("Couldn't look up channel %r", body.channel)
        raise HTTPException(503, "The YouTube Data API is unreachable") from None
    except YoutubeApiError:
        # The detail stays generic: a failed request's message can carry its URL, and with
        # it the API key.
        logger.exception("Couldn't look up channel %r", body.channel)
        raise HTTPException(502, "The YouTube Data API returned an error") from None
    if found is None:
        raise HTTPException(404, f"No YouTube channel found for {body.channel}")
    settings = get_settings()
    channel = repo.track(
        found,
        body.max_videos,
        body.max_shorts,
        settings.default_max_videos,
        settings.default_max_shorts,
    )
    return TrackedChannel(
        youtube_channel_id=channel.youtube_channel_id,
        handle=channel.handle,
        name=channel.name,
        max_videos=channel.max_videos,
        max_shorts=channel.max_shorts,
        last_synced_at=channel.last_synced_at,
    )
