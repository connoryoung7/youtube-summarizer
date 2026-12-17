"""Transcript downloads via youtube-transcript-api, with its errors sorted by what to do next."""

import logging
from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import DecodeError, ProtocolError, ReadTimeoutError
from urllib3.exceptions import SSLError as Urllib3SSLError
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

from youtube_summarizer.rate_limit import DataCap

logger = logging.getLogger(__name__)

# Retries through fresh IPs before a block counts, when the proxy rotates.
ROTATING_PROXY_BLOCK_RETRIES = 3
# What a proxy carries beyond the HTTP messages, as measured through a local proxy: about
# 7 KB per connection for the CONNECT exchange and TLS handshake, and about 4% on top of what
# is received for TLS record framing. Both are rounded up, and every request is charged a
# handshake even when its connection is reused, so the count errs high.
CONNECTION_OVERHEAD_BYTES = 8 * 1024
FRAMING_OVERHEAD = 0.05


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


class TranscriptDataCapReached(TranscriptError):
    """The proxy data cap is used up, so the request wasn't sent."""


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


class _MeteredAdapter(HTTPAdapter):
    """Counts the data each request sends and receives against a cap, and refuses to send
    anything once the cap is reached."""

    def __init__(self, data_cap: DataCap):
        super().__init__()
        self._data_cap = data_cap

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        if self._data_cap.is_reached():
            raise TranscriptDataCapReached(
                f"Proxy data cap reached ({self._data_cap.cap_bytes / 1e6:g} MB in 30 days)"
            )
        transferred = CONNECTION_OVERHEAD_BYTES + _request_bytes(request)
        try:
            response = super().send(
                request, stream=True, timeout=timeout, verify=verify, cert=cert, proxies=proxies
            )
            # Read the body here instead of leaving it to requests, so its size as it came
            # over the wire (still compressed) can be counted.
            response._content = _read_body(response.raw)
            response._content_consumed = True
            received = response.raw.tell() + _headers_bytes(response.headers)
            transferred += int(received * (1 + FRAMING_OVERHEAD))
            return response
        finally:
            self._data_cap.record(transferred)


def _request_bytes(request: requests.PreparedRequest) -> int:
    body = request.body or b""
    return (
        len(f"{request.method} {request.url} HTTP/1.1\r\n")
        + _headers_bytes(request.headers)
        + len(body.encode() if isinstance(body, str) else body)
    )


def _headers_bytes(headers) -> int:
    return sum(len(name) + len(value) + 4 for name, value in headers.items())


def _read_body(raw) -> bytes:
    # The same translation of urllib3 errors that requests applies when it reads a body.
    try:
        return raw.read(decode_content=True)
    except ProtocolError as e:
        raise requests.exceptions.ChunkedEncodingError(e) from e
    except DecodeError as e:
        raise requests.exceptions.ContentDecodingError(e) from e
    except ReadTimeoutError as e:
        raise requests.exceptions.ConnectionError(e) from e
    except Urllib3SSLError as e:
        raise requests.exceptions.SSLError(e) from e


class _RotatingProxyConfig(GenericProxyConfig):
    """Asks for a new connection for every request, so a rotating proxy gives each one a new
    IP. The library can also retry blocked fetches itself (``retries_when_blocked``), but that
    would also make urllib3 sleep for whatever Retry-After a 429 carries, and report a block
    that outlasts its retries as a network error. TranscriptClient retries instead."""

    @property
    def prevent_keeping_connections_alive(self) -> bool:
        return True


class TranscriptClient:
    def __init__(
        self,
        languages: list[str],
        proxy_url: str | None = None,
        *,
        rotating: bool = False,
        data_cap: DataCap | None = None,
        timeout: float = 20,
    ):
        session = _TimeoutSession(timeout)
        if data_cap is not None:
            adapter = _MeteredAdapter(data_cap)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
        if proxy_url is None:
            proxy = None
        elif rotating:
            proxy = _RotatingProxyConfig(http_url=proxy_url, https_url=proxy_url)
        else:
            proxy = GenericProxyConfig(http_url=proxy_url, https_url=proxy_url)
        self._api = YouTubeTranscriptApi(proxy_config=proxy, http_client=session)
        self._session = session
        self._languages = languages
        # Through a rotating proxy each attempt comes from a new IP, so one blocked IP is no
        # reason to pause fetching for everyone.
        self._block_retries = ROTATING_PROXY_BLOCK_RETRIES if proxy and rotating else 0

    def fetch(self, video_id: str) -> TranscriptResult:
        """Prefer the configured languages (manual captions over auto-generated ones),
        falling back to whatever language the video has. Raises TranscriptBlocked only once
        every attempt has been blocked."""
        attempts = self._block_retries + 1
        for attempt in range(1, attempts):
            try:
                return self._fetch_once(video_id)
            except TranscriptBlocked as e:
                logger.info(
                    "Blocked fetching %s (attempt %d of %d); retrying through a new proxy IP: %s",
                    video_id,
                    attempt,
                    attempts,
                    e,
                )
        try:
            return self._fetch_once(video_id)
        except TranscriptBlocked as e:
            if attempts == 1:
                raise
            raise TranscriptBlocked(f"Blocked on all {attempts} attempts. {e}") from e

    def _fetch_once(self, video_id: str) -> TranscriptResult:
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
