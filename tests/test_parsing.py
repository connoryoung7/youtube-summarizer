import pytest

from youtube_summarizer.rate_limit import Rate
from youtube_summarizer.youtube_client import parse_channel_ref, parse_duration, parse_video_id


@pytest.mark.parametrize(
    "ref",
    [
        "dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s&list=PL123",
        "youtube.com/watch?v=dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?si=abc",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://youtube.com/shorts/dQw4w9WgXcQ?feature=share",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "  dQw4w9WgXcQ  ",
    ],
)
def test_parse_video_id(ref):
    assert parse_video_id(ref) == "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "short",
        "https://www.youtube.com/watch",
        "https://www.youtube.com/@channel",
        "https://example.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=tooshort",
    ],
)
def test_parse_video_id_rejects(ref):
    with pytest.raises(ValueError):
        parse_video_id(ref)


@pytest.mark.parametrize(
    "ref, expected",
    [
        ("@thatpickleballguy", ("handle", "@thatpickleballguy")),
        ("thatpickleballguy", ("handle", "@thatpickleballguy")),
        ("https://www.youtube.com/@Richard_pickleball", ("handle", "@Richard_pickleball")),
        ("https://www.youtube.com/@Richard_pickleball/videos", ("handle", "@Richard_pickleball")),
        ("youtube.com/@pickleballplaybook", ("handle", "@pickleballplaybook")),
        ("UCuHP7q94VYp-9W19pk8cjjw", ("id", "UCuHP7q94VYp-9W19pk8cjjw")),
        (
            "https://www.youtube.com/channel/UCuHP7q94VYp-9W19pk8cjjw",
            ("id", "UCuHP7q94VYp-9W19pk8cjjw"),
        ),
    ],
)
def test_parse_channel_ref(ref, expected):
    assert parse_channel_ref(ref) == expected


@pytest.mark.parametrize(
    "ref", ["https://www.youtube.com/c/legacyname", "https://example.com/@x", "has space"]
)
def test_parse_channel_ref_rejects(ref):
    with pytest.raises(ValueError):
        parse_channel_ref(ref)


@pytest.mark.parametrize(
    "value, seconds",
    [
        ("PT45S", 45),
        ("PT3M", 180),
        ("PT1H2M3S", 3723),
        ("P1DT1S", 86401),
        ("P0D", 0),
        (None, None),
        ("garbage", None),
    ],
)
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds


@pytest.mark.parametrize(
    "spec, interval",
    [("4/minute", 15), ("4/m", 15), ("5/s", 0.2), ("5/second", 0.2), ("120/hour", 30)],
)
def test_rate_parse(spec, interval):
    assert Rate.parse(spec).interval_seconds == pytest.approx(interval)


@pytest.mark.parametrize("spec", ["4", "0/m", "4/day", "four/minute", "-1/s"])
def test_rate_parse_rejects(spec):
    with pytest.raises(ValueError):
        Rate.parse(spec)
