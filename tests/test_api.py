import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from youtube_summarizer import api
from youtube_summarizer.models import VideoKind
from youtube_summarizer.repositories.channel_repo import ChannelRepo
from youtube_summarizer.repositories.video_repo import VideoRepo
from youtube_summarizer.transcription import TranscriptResult
from youtube_summarizer.youtube_client import ChannelDto, VideoDto

OPENAPI_SNAPSHOT = Path(__file__).parents[1] / "openapi.json"
CHANNEL = ChannelDto(
    "UCuHP7q94VYp-9W19pk8cjjw", "That Pickleball Guy", "desc", "@thatpickleballguy"
)
TRANSCRIPT = TranscriptResult(
    language_code="en",
    language="English (auto-generated)",
    is_generated=True,
    segments=[
        {"text": "keep your paddle up", "start": 1.5, "duration": 2.0},
        {"text": "and reset to the kitchen", "start": 3.5, "duration": 2.25},
    ],
)


def test_openapi_matches_snapshot():
    """openapi.json is the contract other applications build against. When this fails, the
    contract changed: make sure the change is backward compatible (adding a field is;
    renaming or removing one isn't, and belongs under a new /v2), then regenerate it with
    UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/test_api.py"""
    current = json.dumps(api.app.openapi(), indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_OPENAPI_SNAPSHOT"):
        OPENAPI_SNAPSHOT.write_text(current)
    assert current == OPENAPI_SNAPSHOT.read_text()


def test_cursor_round_trips():
    fetched_at = datetime(2026, 12, 19, 8, 30, 1, 123456, tzinfo=UTC)
    assert api.decode_cursor(api.encode_cursor(fetched_at, 42)) == (fetched_at, 42)


@pytest.mark.parametrize(
    "cursor",
    ["", "not-a-cursor", api.encode_cursor(datetime(2026, 12, 19), 42)],  # last: no timezone
)
def test_rejects_cursors_it_did_not_issue(cursor):
    with pytest.raises(api.InvalidCursor):
        api.decode_cursor(cursor)


def test_invalid_cursor_is_a_bad_request():
    response = TestClient(api.app).get("/v1/transcripts", params={"after": "not-a-cursor"})
    assert response.status_code == 400


@pytest.mark.parametrize("limit", [0, api.MAX_PAGE_SIZE + 1])
def test_limit_out_of_range_is_rejected(limit):
    response = TestClient(api.app).get("/v1/transcripts", params={"limit": limit})
    assert response.status_code == 422


@pytest.fixture
def client(connect):
    api.app.dependency_overrides[api.video_repo] = lambda: VideoRepo(connect)
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


@pytest.fixture
def save(connect):
    """Saves a transcript for a video, as fetched `minutes_ago` (or just now)."""
    channel = ChannelRepo(connect).track(CHANNEL, max_videos=3, max_shorts=2)
    videos = VideoRepo(connect)

    def _save(video_id: str, minutes_ago: int | None, kind: VideoKind = VideoKind.VIDEO):
        dto = VideoDto(
            youtube_video_id=video_id,
            youtube_channel_id=CHANNEL.youtube_channel_id,
            channel_title=CHANNEL.title,
            title=f"Video {video_id}",
            description="",
            published_at=datetime(2026, 12, 1, tzinfo=UTC),
            duration_seconds=125,
            view_count=10,
            like_count=2,
            comment_count=1,
        )
        videos.upsert_videos(channel.id, [(dto, kind)])
        videos.save_transcript(video_id, TRANSCRIPT)
        if minutes_ago is not None:
            with connect() as conn:
                conn.execute(
                    """
                    UPDATE transcripts SET fetched_at = NOW() - %s
                    WHERE video_id = (SELECT id FROM videos WHERE youtube_video_id = %s)
                    """,
                    (timedelta(minutes=minutes_ago), video_id),
                )

    return _save


def ids(page: dict) -> list[str]:
    return [item["youtube_video_id"] for item in page["items"]]


def test_pages_through_transcripts_in_the_order_they_were_saved(client, save):
    save("ccc", minutes_ago=10)
    save("aaa", minutes_ago=30)
    save("bbb", minutes_ago=20)

    first = client.get("/v1/transcripts", params={"limit": 2}).json()
    assert (ids(first), first["has_more"]) == (["aaa", "bbb"], True)

    second = client.get("/v1/transcripts", params={"limit": 2, "after": first["next_cursor"]})
    second = second.json()
    assert (ids(second), second["has_more"]) == (["ccc"], False)

    # Nothing new: the cursor stays put, ready for the next poll.
    third = client.get("/v1/transcripts", params={"after": second["next_cursor"]}).json()
    assert third == {"items": [], "next_cursor": second["next_cursor"], "has_more": False}


def test_serves_a_refetched_transcript_again(client, save):
    save("aaa", minutes_ago=30)
    save("bbb", minutes_ago=20)
    cursor = client.get("/v1/transcripts").json()["next_cursor"]

    save("aaa", minutes_ago=5)

    assert ids(client.get("/v1/transcripts", params={"after": cursor}).json()) == ["aaa"]


def test_holds_back_transcripts_saved_within_the_settle_time(client, save):
    save("old", minutes_ago=30)
    save("new", minutes_ago=None)

    assert ids(client.get("/v1/transcripts").json()) == ["old"]


def test_an_empty_store_has_no_cursor_yet(client):
    assert client.get("/v1/transcripts").json() == {
        "items": [],
        "next_cursor": None,
        "has_more": False,
    }


def test_item_carries_video_channel_and_timed_segments(client, save):
    save("short1", minutes_ago=30, kind=VideoKind.SHORT)

    item = client.get("/v1/transcripts").json()["items"][0]

    assert item["kind"] == "short"
    assert item["title"] == "Video short1"
    assert item["duration_seconds"] == 125
    assert item["published_at"].startswith("2026-12-01T00:00:00")
    assert item["channel"] == {
        "youtube_channel_id": CHANNEL.youtube_channel_id,
        "handle": "@thatpickleballguy",
        "name": "That Pickleball Guy",
    }
    transcript = item["transcript"]
    assert (transcript["language_code"], transcript["is_generated"]) == ("en", True)
    assert transcript["segments"] == TRANSCRIPT.segments
