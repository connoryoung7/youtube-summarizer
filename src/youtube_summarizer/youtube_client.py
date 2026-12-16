"""YouTube Data API v3 access: channel lookup, latest uploads, and video details."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qs, unquote, urlparse

import requests
from pyyoutube import Api, PyYouTubeException
from pyyoutube.error import ErrorCode

from youtube_summarizer.models import VideoKind
from youtube_summarizer.rate_limit import RateLimiter

_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")
_BARE_HANDLE_RE = re.compile(r"[A-Za-z0-9._-]{3,30}")
_DURATION_RE = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
_YOUTUBE_HOSTS = {"youtube.com", "music.youtube.com", "youtube-nocookie.com"}

# Each channel has undocumented auto-generated playlists alongside its uploads playlist
# ("UU" + id): "UULF" holds only long-form videos and "UUSH" only shorts. Reading these
# tells videos and shorts apart exactly, at 1 quota unit per 50 items.
_PLAYLIST_PREFIX = {VideoKind.VIDEO: "UULF", VideoKind.SHORT: "UUSH"}


@dataclass(frozen=True)
class ChannelDto:
    youtube_channel_id: str
    title: str
    description: str
    handle: str | None


@dataclass(frozen=True)
class VideoDto:
    youtube_video_id: str
    youtube_channel_id: str
    channel_title: str
    title: str
    description: str
    published_at: datetime | None
    duration_seconds: int | None
    view_count: int | None
    like_count: int | None
    comment_count: int | None
    # "live" or "upcoming" broadcasts have no transcript yet.
    live_broadcast_content: str = "none"


class YoutubeApiError(Exception):
    def __init__(self, message: str, status_code: int | None = None, reason: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


class YoutubeTransientError(YoutubeApiError):
    """A network error or 5xx/429 response: worth retrying later."""


class YoutubeQuotaExceeded(YoutubeApiError):
    """The project's daily Data API quota is used up; it resets at midnight Pacific time."""


def parse_video_id(ref: str) -> str:
    """Accept a bare video id or a watch, youtu.be, shorts, live or embed URL."""
    ref = ref.strip()
    if _VIDEO_ID_RE.fullmatch(ref):
        return ref
    url = urlparse(ref if "://" in ref else f"https://{ref}")
    host = (url.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    candidate = None
    if host == "youtu.be":
        candidate = url.path.strip("/").split("/")[0]
    elif host in _YOUTUBE_HOSTS:
        if url.path.rstrip("/") == "/watch":
            candidate = parse_qs(url.query).get("v", [""])[0]
        else:
            parts = url.path.strip("/").split("/")
            if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed", "v"):
                candidate = parts[1]
    if candidate and _VIDEO_ID_RE.fullmatch(candidate):
        return candidate
    raise ValueError(f"Not a YouTube video URL or id: {ref!r}")


def parse_channel_ref(ref: str) -> tuple[Literal["id", "handle"], str]:
    """Accept @handle, a bare handle, a UC... channel id, or a youtube.com/@handle or
    youtube.com/channel/UC... URL."""
    ref = ref.strip()
    if _CHANNEL_ID_RE.fullmatch(ref):
        return "id", ref
    if ref.startswith("@") and len(ref) > 1 and "/" not in ref:
        return "handle", ref
    if "youtube.com" in ref:
        url = urlparse(ref if "://" in ref else f"https://{ref}")
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        if parts and parts[0].startswith("@"):
            return "handle", parts[0]
        if len(parts) >= 2 and parts[0] == "channel" and _CHANNEL_ID_RE.fullmatch(parts[1]):
            return "id", parts[1]
    elif _BARE_HANDLE_RE.fullmatch(ref):
        return "handle", f"@{ref}"
    raise ValueError(
        f"Not a channel reference: {ref!r}. Use @handle, a channel id (UC...), "
        "or a youtube.com/@handle or youtube.com/channel/UC... URL."
    )


def parse_duration(value: str | None) -> int | None:
    """ISO 8601 duration as used by the Data API (e.g. "PT1H2M3S") to seconds."""
    if not value:
        return None
    match = _DURATION_RE.fullmatch(value)
    if not match:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


class YoutubeClient:
    def __init__(self, api_key: str, limiter: RateLimiter | None = None, timeout: int = 15):
        self._api = Api(api_key=api_key, timeout=timeout)
        self._limiter = limiter

    def resolve_channel(self, ref: str) -> ChannelDto | None:
        kind, value = parse_channel_ref(ref)
        lookup = {"for_handle": value} if kind == "handle" else {"channel_id": value}
        data = self._call(self._api.get_channel_info, parts="snippet", **lookup)
        items = data.get("items") or []
        if not items:
            return None
        item = items[0]
        snippet = item["snippet"]
        return ChannelDto(
            youtube_channel_id=item["id"],
            title=snippet["title"],
            description=snippet.get("description", ""),
            handle=snippet.get("customUrl"),
        )

    def list_latest_video_ids(self, channel_id: str, kind: VideoKind, limit: int) -> list[str]:
        """The channel's newest uploads of one kind, newest first."""
        if limit <= 0:
            return []
        playlist_id = _PLAYLIST_PREFIX[kind] + channel_id[2:]
        try:
            data = self._call(
                self._api.get_playlist_items,
                playlist_id=playlist_id,
                parts="contentDetails",
                count=limit,
                limit=min(limit, 50),
            )
        except YoutubeApiError as e:
            if e.status_code == 404:  # the channel has no uploads of this kind
                return []
            raise
        return [item["contentDetails"]["videoId"] for item in data.get("items", [])][:limit]

    def is_short(self, video_id: str, channel_id: str) -> bool:
        try:
            data = self._call(
                self._api.get_playlist_items,
                playlist_id=_PLAYLIST_PREFIX[VideoKind.SHORT] + channel_id[2:],
                video_id=video_id,
                parts="id",
                count=1,
                limit=1,
            )
        except YoutubeApiError as e:
            if e.status_code == 404:
                return False
            raise
        return bool(data.get("items"))

    def get_videos(self, video_ids: list[str]) -> list[VideoDto]:
        """Details for up to any number of ids (fetched 50 per request). Ids that don't
        exist or are private are left out."""
        videos = []
        for start in range(0, len(video_ids), 50):
            data = self._call(
                self._api.get_video_by_id,
                video_id=video_ids[start : start + 50],
                parts="snippet,contentDetails,statistics",
            )
            videos.extend(_video_dto(item) for item in data.get("items", []))
        return videos

    def _call(self, method: Callable[..., dict], **kwargs) -> dict:
        if self._limiter is not None:
            self._limiter.wait()
        try:
            return method(return_json=True, **kwargs)
        except PyYouTubeException as e:
            raise _translate_error(e) from e
        except requests.RequestException as e:
            raise YoutubeTransientError(f"Request to the YouTube Data API failed: {e}") from e


def _translate_error(e: PyYouTubeException) -> YoutubeApiError:
    reason = None
    response = e.response
    if isinstance(response, requests.Response):
        try:
            reason = response.json()["error"]["errors"][0]["reason"]
        except (ValueError, KeyError, IndexError, TypeError):
            pass
    status = e.status_code
    message = f"YouTube Data API error {status}: {e.message}"
    if reason in ("quotaExceeded", "dailyLimitExceeded"):
        return YoutubeQuotaExceeded(message, status, reason)
    if status == ErrorCode.HTTP_ERROR or reason == "rateLimitExceeded":
        return YoutubeTransientError(message, status, reason)
    if isinstance(status, int) and (status == 429 or 500 <= status < 600):
        return YoutubeTransientError(message, status, reason)
    return YoutubeApiError(message, status, reason)


def _video_dto(item: dict) -> VideoDto:
    snippet = item["snippet"]
    stats = item.get("statistics", {})
    published = snippet.get("publishedAt")
    return VideoDto(
        youtube_video_id=item["id"],
        youtube_channel_id=snippet["channelId"],
        channel_title=snippet.get("channelTitle", ""),
        title=snippet.get("title", ""),
        description=snippet.get("description", ""),
        published_at=datetime.fromisoformat(published) if published else None,
        duration_seconds=parse_duration(item.get("contentDetails", {}).get("duration")),
        view_count=_to_int(stats.get("viewCount")),
        like_count=_to_int(stats.get("likeCount")),
        comment_count=_to_int(stats.get("commentCount")),
        live_broadcast_content=snippet.get("liveBroadcastContent", "none"),
    )


def _to_int(value: str | None) -> int | None:
    return int(value) if value is not None else None
