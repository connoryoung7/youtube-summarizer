from datetime import UTC, datetime, timedelta

import pytest

from youtube_summarizer.models import TranscriptStatus, VideoKind
from youtube_summarizer.repositories.channel_repo import ChannelRepo
from youtube_summarizer.repositories.video_repo import VideoRepo
from youtube_summarizer.transcript_client import TranscriptResult
from youtube_summarizer.youtube_client import ChannelDto, VideoDto

CHANNEL = ChannelDto(
    "UCuHP7q94VYp-9W19pk8cjjw", "That Pickleball Guy", "desc", "@thatpickleballguy"
)
LONG_AGO = timedelta(hours=6)


def video_dto(video_id: str, days_old: int = 1, **overrides) -> VideoDto:
    fields = dict(
        youtube_video_id=video_id,
        youtube_channel_id=CHANNEL.youtube_channel_id,
        channel_title=CHANNEL.title,
        title=f"Video {video_id}",
        description="",
        published_at=datetime.now(UTC) - timedelta(days=days_old),
        duration_seconds=125,
        view_count=10,
        like_count=2,
        comment_count=1,
    )
    return VideoDto(**(fields | overrides))


@pytest.fixture
def channels(connect):
    return ChannelRepo(connect)


@pytest.fixture
def videos(connect):
    return VideoRepo(connect)


@pytest.fixture
def channel(channels):
    return channels.track(CHANNEL, max_videos=3, max_shorts=2)


def test_track_creates_then_updates_keeping_unset_limits(channels):
    created = channels.track(CHANNEL, max_videos=None, max_shorts=4, default_max_videos=7)
    assert (created.max_videos, created.max_shorts, created.tracked) == (7, 4, True)
    updated = channels.track(CHANNEL, max_videos=20, max_shorts=None)
    assert updated.id == created.id
    assert (updated.max_videos, updated.max_shorts) == (20, 4)


def test_find_by_handle_any_case_or_id(channels, channel):
    assert channels.find("@ThatPickleballGuy").id == channel.id
    assert channels.find(CHANNEL.youtube_channel_id).id == channel.id
    assert channels.find("https://www.youtube.com/@thatpickleballguy").id == channel.id
    assert channels.find("@someoneelse") is None


def test_ensure_creates_untracked_channels_and_reuses_existing(channels, channel):
    assert channels.ensure(CHANNEL.youtube_channel_id, CHANNEL.title) == channel.id
    other = channels.ensure("UC" + "x" * 22, "Other")
    assert [c.id for c in channels.list_channels(tracked_only=True)] == [channel.id]
    assert other in [c.id for c in channels.list_channels()]


def test_untrack_and_mark_synced(channels, channel):
    channels.mark_synced(channel.id)
    channels.untrack(channel.id)
    stored = channels.get(channel.id)
    assert stored.last_synced_at is not None
    assert not stored.tracked


def test_upsert_refreshes_metadata_but_keeps_transcript_state(videos, channel):
    videos.upsert_videos(channel.id, [(video_dto("aaaaaaaaaaa"), VideoKind.VIDEO)])
    videos.finish("aaaaaaaaaaa", TranscriptStatus.UNAVAILABLE, "disabled")
    videos.upsert_videos(channel.id, [(video_dto("aaaaaaaaaaa", title="Renamed"), VideoKind.VIDEO)])
    stored = videos.get("aaaaaaaaaaa")
    assert stored.title == "Renamed"
    assert stored.transcript_status == TranscriptStatus.UNAVAILABLE


def test_claim_returns_due_videos_newest_first_and_only_once(videos, channel):
    videos.upsert_videos(
        channel.id,
        [
            (video_dto("old________", days_old=5), VideoKind.VIDEO),
            (video_dto("new________", days_old=1), VideoKind.SHORT),
            (video_dto("mid________", days_old=3), VideoKind.VIDEO),
        ],
    )
    assert videos.claim_due_transcripts(LONG_AGO) == ["new________", "mid________", "old________"]
    assert videos.claim_due_transcripts(LONG_AGO) == []
    # A task queued longer ago than the stale window counts as lost and is claimed again.
    assert len(videos.claim_due_transcripts(timedelta(0))) == 3


def test_claim_respects_limit_and_id_filter(videos, channel):
    ids = [f"vid{i:08d}" for i in range(4)]
    videos.upsert_videos(channel.id, [(video_dto(i), VideoKind.VIDEO) for i in ids])
    assert sorted(videos.claim_due_transcripts(LONG_AGO, youtube_video_ids=ids[:2])) == ids[:2]
    assert len(videos.claim_due_transcripts(LONG_AGO, limit=1)) == 1


def test_claim_skips_deferred_until_due(videos, channel):
    videos.upsert_videos(channel.id, [(video_dto("deferred___"), VideoKind.VIDEO)])
    videos.defer("deferred___", datetime.now(UTC) + timedelta(hours=1), "blocked")
    assert videos.claim_due_transcripts(LONG_AGO) == []
    videos.defer("deferred___", datetime.now(UTC) - timedelta(seconds=1))
    assert videos.claim_due_transcripts(LONG_AGO) == ["deferred___"]


def test_save_transcript_marks_fetched(videos, channel, connect):
    videos.upsert_videos(channel.id, [(video_dto("fetched____"), VideoKind.VIDEO)])
    videos.claim_due_transcripts(LONG_AGO)
    segments = [
        {"text": "hello", "start": 0.0, "duration": 1.5},
        {"text": "world", "start": 1.5, "duration": 1.0},
    ]
    videos.save_transcript("fetched____", TranscriptResult("en", "English", False, segments))

    assert videos.get("fetched____").transcript_status == TranscriptStatus.FETCHED
    assert videos.claim_due_transcripts(timedelta(0)) == []
    [row] = videos.fetched_transcripts(channel.id)
    assert row["text"] == "hello\nworld"
    assert row["kind"] == "video"
    with connect() as conn:
        stored = conn.execute("SELECT segments FROM transcripts").fetchone()[0]
    assert stored == segments


def test_attempts_failure_and_requeue(videos, channel):
    videos.upsert_videos(channel.id, [(video_dto("flaky______"), VideoKind.VIDEO)])
    assert videos.record_attempt("flaky______", "timeout") == 1
    assert videos.record_attempt("flaky______", "timeout") == 2
    videos.finish("flaky______", TranscriptStatus.FAILED, "timeout")
    assert videos.status_counts() == {"failed": 1}

    assert videos.requeue_failed() == 1
    stored = videos.get("flaky______")
    assert stored.transcript_status == TranscriptStatus.PENDING
    assert stored.transcript_attempts == 0
    assert videos.claim_due_transcripts(LONG_AGO) == ["flaky______"]
