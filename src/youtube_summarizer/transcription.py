"""What the pipeline expects of anything that produces transcripts, kept apart from any one
way of producing them (YouTube's captions today; perhaps downloading the audio and running
speech-to-text on it later)."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class TranscriptResult:
    language_code: str
    language: str
    is_generated: bool  # machine-made (auto captions, speech-to-text) rather than written
    segments: list[dict]  # [{"text": str, "start": float, "duration": float}, ...]

    @property
    def text(self) -> str:
        return "\n".join(segment["text"] for segment in self.segments)


class TranscriptError(Exception):
    pass


class TranscriptUnavailable(TranscriptError):
    """The video has no usable transcript (captions disabled, private, removed, ...)."""


class TranscriptBlocked(TranscriptError):
    """YouTube is refusing requests from this IP (HTTP 429, captcha, or bot check)."""


class TranscriptTransientError(TranscriptError):
    """Probably temporary (network trouble, an unexpected response); retry later."""


class TranscriptDataCapReached(TranscriptError):
    """The proxy data cap is used up, so the request wasn't sent."""


class TranscriptionProvider(Protocol):
    """Produces the transcript of one YouTube video.

    TranscriptFetcher decides what happens next from the exception a provider raises, so
    every failure must surface as one of these:

    - TranscriptUnavailable: the video has no transcript to give. A video under a day old is
      checked again later; otherwise the video is marked unavailable for good.
    - TranscriptBlocked: YouTube is refusing this IP. Transcript fetching pauses for every
      worker. Retry through other IPs before raising it, if the provider can.
    - TranscriptDataCapReached: the proxy data cap is used up. Fetching waits until usage
      falls back under it.
    - TranscriptTransientError: anything else worth retrying. The video is retried with
      backoff and fails after the configured number of attempts.

    Any other exception fails the task without recording an attempt: the video stays
    pending, the sweep queues it again about 6 hours later, and it can fail that way forever.
    """

    def fetch(self, youtube_video_id: str) -> TranscriptResult: ...
