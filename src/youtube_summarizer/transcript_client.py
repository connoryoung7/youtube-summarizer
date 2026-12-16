"""Transcript downloads via youtube-transcript-api, with its errors sorted by what to do next."""

from dataclasses import dataclass

import requests
from youtube_transcript_api import (
    AgeRestricted,
    CouldNotRetrieveTranscript,
    InvalidVideoId,
    NoTranscriptFound,
    NotTranslatable,
    RequestBlocked,
    TranscriptsDisabled,
    TranslationLanguageNotAvailable,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeTranscriptApi,
)
from youtube_transcript_api.proxies import GenericProxyConfig


@dataclass(frozen=True)
class TranscriptResult:
    language_code: str
    language: str
    is_generated: bool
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


_UNAVAILABLE = (
    TranscriptsDisabled,
    NoTranscriptFound,
    VideoUnavailable,
    VideoUnplayable,
    InvalidVideoId,
    AgeRestricted,
    NotTranslatable,
    TranslationLanguageNotAvailable,
)


class _TimeoutSession(requests.Session):
    """youtube-transcript-api sets no timeout, so a hung connection would stall a worker."""

    def __init__(self, timeout: float):
        super().__init__()
        self._timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


class TranscriptClient:
    def __init__(self, languages: list[str], proxy_url: str | None = None, timeout: float = 20):
        proxy = GenericProxyConfig(http_url=proxy_url, https_url=proxy_url) if proxy_url else None
        self._api = YouTubeTranscriptApi(proxy_config=proxy, http_client=_TimeoutSession(timeout))
        self._languages = languages

    def fetch(self, video_id: str) -> TranscriptResult:
        """Prefer the configured languages (manual captions over auto-generated ones),
        falling back to whatever language the video has."""
        try:
            transcripts = self._api.list(video_id)
            try:
                transcript = transcripts.find_transcript(self._languages)
            except NoTranscriptFound:
                transcript = next(iter(transcripts))
            fetched = transcript.fetch()
        except RequestBlocked as e:  # includes IpBlocked; must precede the base class below
            raise TranscriptBlocked(_describe(e)) from e
        except _UNAVAILABLE as e:
            raise TranscriptUnavailable(_describe(e)) from e
        except StopIteration as e:
            raise TranscriptUnavailable("The video lists no transcripts") from e
        except CouldNotRetrieveTranscript as e:
            raise TranscriptTransientError(_describe(e)) from e
        except requests.RequestException as e:
            raise TranscriptTransientError(f"Network error: {e}") from e
        return TranscriptResult(
            language_code=fetched.language_code,
            language=fetched.language,
            is_generated=fetched.is_generated,
            segments=fetched.to_raw_data(),
        )


def _describe(e: CouldNotRetrieveTranscript) -> str:
    # str(e) carries a long GitHub-issue boilerplate; the cause alone is what's useful.
    return f"{type(e).__name__}: {e.cause.strip()}"[:2000]
