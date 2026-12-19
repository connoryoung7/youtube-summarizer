from datetime import UTC, datetime, timedelta

import pytest

from youtube_summarizer.models import TranscriptStatus, Video, VideoKind
from youtube_summarizer.rate_limit import Reservation
from youtube_summarizer.services import Outcome, TranscriptFetcher
from youtube_summarizer.transcription import (
    TranscriptBlocked,
    TranscriptDataCapReached,
    TranscriptResult,
    TranscriptTransientError,
    TranscriptUnavailable,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
VIDEO_ID = "dQw4w9WgXcQ"
GRANTED = Reservation(True, 0.0)
RESULT = TranscriptResult("en", "English", True, [{"text": "hi", "start": 0.0, "duration": 1.0}])


def make_video(status=TranscriptStatus.PENDING, published_at=NOW - timedelta(days=3)) -> Video:
    return Video(
        id=1,
        youtube_video_id=VIDEO_ID,
        channel_id=1,
        kind=VideoKind.VIDEO,
        title="A video",
        published_at=published_at,
        transcript_status=status,
        transcript_attempts=0,
    )


class FakeVideos:
    def __init__(self, video: Video | None):
        self.video = video
        self.attempts = 0
        self.deferred = None
        self.finished = None
        self.saved = None

    def get(self, youtube_video_id):
        return self.video

    def defer(self, youtube_video_id, until, error=None):
        self.deferred = (until, error)

    def finish(self, youtube_video_id, status, error):
        self.finished = (status, error)

    def record_attempt(self, youtube_video_id, error):
        self.attempts += 1
        return self.attempts

    def save_transcript(self, youtube_video_id, result):
        self.saved = result


class FakeProvider:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = 0

    def fetch(self, youtube_video_id):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class FakeLimiter:
    def __init__(self, reservation=GRANTED, on_acquire=None):
        self.reservation = reservation
        self.on_acquire = on_acquire
        self.calls = 0

    def acquire(self):
        self.calls += 1
        if self.on_acquire:
            self.on_acquire()
        return self.reservation


class FakeBreaker:
    def __init__(self, open_for: float = 0.0, cooldown: float = 1800.0):
        self.open_for = open_for
        self.cooldown = cooldown
        self.tripped_with = None

    def is_open(self):
        return self.open_for > 0

    def remaining_seconds(self):
        return self.open_for

    def trip(self, reason):
        self.tripped_with = reason
        self.open_for = self.cooldown
        return self.cooldown


class FakeCap:
    def __init__(self, reached: bool = False):
        self.reached = reached

    def is_reached(self):
        return self.reached


@pytest.fixture
def build():
    def _build(
        video=None, outcome=RESULT, limiter=None, breaker=None, max_attempts=3, data_cap=None
    ):
        parts = {
            "videos": FakeVideos(make_video() if video is None else video),
            "provider": FakeProvider(outcome),
            "limiter": limiter or FakeLimiter(),
            "breaker": breaker or FakeBreaker(),
        }
        fetcher = TranscriptFetcher(
            **parts, max_attempts=max_attempts, now=lambda: NOW, data_cap=data_cap
        )
        return fetcher, parts

    return _build


def test_fetches_and_saves(build):
    fetcher, p = build()
    assert fetcher.process(VIDEO_ID) == Outcome.FETCHED
    assert p["videos"].saved == RESULT
    assert p["limiter"].calls == 1


@pytest.mark.parametrize("status", [TranscriptStatus.FETCHED, TranscriptStatus.UNAVAILABLE])
def test_skips_videos_no_longer_pending(build, status):
    fetcher, p = build(video=make_video(status=status))
    assert fetcher.process(VIDEO_ID) == Outcome.SKIPPED
    assert p["limiter"].calls == 0  # duplicates don't use up a rate-limit slot
    assert p["provider"].calls == 0


def test_skips_unknown_videos(build):
    fetcher, p = build()
    p["videos"].video = None
    assert fetcher.process(VIDEO_ID) == Outcome.SKIPPED


def test_open_breaker_defers_without_touching_youtube(build):
    fetcher, p = build(breaker=FakeBreaker(open_for=600))
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    # No retry time of its own: it's released as soon as the breaker closes.
    assert p["videos"].deferred[0] is None
    assert p["limiter"].calls == 0
    assert p["provider"].calls == 0


def test_breaker_tripped_while_waiting_for_a_slot_defers(build):
    breaker = FakeBreaker()
    limiter = FakeLimiter(on_acquire=lambda: setattr(breaker, "open_for", 300))
    fetcher, p = build(limiter=limiter, breaker=breaker)
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert p["provider"].calls == 0


def test_no_slot_soon_enough_defers_until_one_frees_up(build):
    fetcher, p = build(limiter=FakeLimiter(Reservation(False, 420.0)))
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert p["videos"].deferred[0] == NOW + timedelta(seconds=420)
    assert p["provider"].calls == 0


def test_block_trips_the_breaker_and_defers_until_it_closes(build):
    breaker = FakeBreaker(cooldown=1800)
    fetcher, p = build(outcome=TranscriptBlocked("IpBlocked: too many requests"), breaker=breaker)
    assert fetcher.process(VIDEO_ID) == Outcome.BLOCKED
    assert breaker.tripped_with == "IpBlocked: too many requests"
    assert p["videos"].deferred[0] is None
    assert p["videos"].attempts == 0  # a block isn't the video's fault


def test_unavailable_on_an_old_video_is_final(build):
    fetcher, p = build(outcome=TranscriptUnavailable("TranscriptsDisabled: off"))
    assert fetcher.process(VIDEO_ID) == Outcome.UNAVAILABLE
    assert p["videos"].finished == (TranscriptStatus.UNAVAILABLE, "TranscriptsDisabled: off")


@pytest.mark.parametrize(
    "age_hours, recheck_at_hours", [(0.5, 2), (1.9, 2), (2, 6), (7, 12), (13, 24)]
)
def test_unavailable_on_a_new_video_is_rechecked_later(build, age_hours, recheck_at_hours):
    published = NOW - timedelta(hours=age_hours)
    fetcher, p = build(
        video=make_video(published_at=published),
        outcome=TranscriptUnavailable("TranscriptsDisabled: off"),
    )
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert p["videos"].deferred[0] == published + timedelta(hours=recheck_at_hours)
    assert p["videos"].finished is None


def test_unavailable_after_a_day_is_final(build):
    fetcher, p = build(
        video=make_video(published_at=NOW - timedelta(hours=25)),
        outcome=TranscriptUnavailable("TranscriptsDisabled: off"),
    )
    assert fetcher.process(VIDEO_ID) == Outcome.UNAVAILABLE


def test_transient_errors_back_off_then_fail(build):
    fetcher, p = build(outcome=TranscriptTransientError("Network error"), max_attempts=3)
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert p["videos"].deferred[0] == NOW + timedelta(minutes=15)
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert p["videos"].deferred[0] == NOW + timedelta(minutes=30)
    assert fetcher.process(VIDEO_ID) == Outcome.FAILED
    assert p["videos"].finished == (TranscriptStatus.FAILED, "Network error")


def test_waits_without_a_slot_or_a_request_once_the_data_cap_is_reached(build):
    fetcher, parts = build(data_cap=FakeCap(reached=True))
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert parts["limiter"].calls == 0
    assert parts["provider"].calls == 0
    until, error = parts["videos"].deferred
    assert until is None  # queued again as soon as usage is back under the cap
    assert "data cap" in error


def test_data_cap_reached_mid_fetch_defers_without_counting_as_a_block(build):
    fetcher, parts = build(outcome=TranscriptDataCapReached("cap"), data_cap=FakeCap())
    assert fetcher.process(VIDEO_ID) == Outcome.DEFERRED
    assert parts["breaker"].tripped_with is None
    assert parts["videos"].attempts == 0
    assert parts["videos"].deferred[0] is None
