import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest
import requests
from pydantic import ValidationError

from youtube_summarizer.config import Settings
from youtube_summarizer.rate_limit import DataCap
from youtube_summarizer.transcript_client import (
    CONNECTION_OVERHEAD_BYTES,
    FRAMING_OVERHEAD,
    ROTATING_PROXY_BLOCK_RETRIES,
    TranscriptClient,
    _MeteredAdapter,
)
from youtube_summarizer.transcription import (
    TranscriptBlocked,
    TranscriptDataCapReached,
    TranscriptionProvider,
    TranscriptResult,
    TranscriptUnavailable,
)

PROXY = "http://user:pass@proxy.example.com:8080"
RESULT = TranscriptResult("en", "English", True, [{"text": "hi", "start": 0.0, "duration": 1.0}])


class FakeCap(DataCap):
    """Counts in memory instead of Redis."""

    def __init__(self, cap_bytes: int = 10**9):
        self.cap_bytes = cap_bytes
        self.records: list[int] = []

    def is_reached(self) -> bool:
        return sum(self.records) >= self.cap_bytes

    def record(self, nbytes: int) -> None:
        self.records.append(nbytes)


def script(client: TranscriptClient, *outcomes):
    """Make each _fetch_once call take the next outcome: raise it, or return it."""
    calls = []

    def fetch_once(video_id):
        outcome = outcomes[len(calls)]
        calls.append(video_id)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    client._fetch_once = fetch_once
    return calls


def test_is_a_transcription_provider():
    client = TranscriptClient(["en"])
    script(client, RESULT)
    provider: TranscriptionProvider = client  # the type checker holds it to the Protocol
    assert provider.fetch(youtube_video_id="dQw4w9WgXcQ") == RESULT


# --- Proxy settings ---


def test_rotating_proxy_opens_a_new_connection_per_request():
    client = TranscriptClient(["en"], proxy_url=PROXY, rotating=True)
    assert client._session.headers["Connection"] == "close"
    assert client._session.proxies == {"http": PROXY, "https": PROXY}


def test_plain_proxy_keeps_connections_alive():
    client = TranscriptClient(["en"], proxy_url=PROXY)
    assert client._session.headers["Connection"] == "keep-alive"
    assert client._session.proxies == {"http": PROXY, "https": PROXY}


@pytest.fixture
def no_proxy_env(monkeypatch):
    """Settings also read the environment, which may hold a real proxy setup."""
    for suffix in ("URL", "ROTATING", "DATA_CAP_MB"):
        monkeypatch.delenv(f"TRANSCRIPT_PROXY_{suffix}", raising=False)


@pytest.mark.usefixtures("no_proxy_env")
@pytest.mark.parametrize(
    "options",
    [{"transcript_proxy_rotating": True}, {"transcript_proxy_data_cap_mb": 900}],
)
def test_proxy_options_need_a_proxy_url(options):
    with pytest.raises(ValidationError, match="needs TRANSCRIPT_PROXY_URL"):
        Settings(_env_file=None, youtube_api_key="k", **options)
    Settings(_env_file=None, youtube_api_key="k", transcript_proxy_url=PROXY, **options)


@pytest.mark.usefixtures("no_proxy_env")
def test_data_cap_must_be_positive():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            youtube_api_key="k",
            transcript_proxy_url=PROXY,
            transcript_proxy_data_cap_mb=0,
        )


# --- Retrying blocks through a rotating proxy ---


def test_rotating_proxy_retries_a_block_through_new_ips():
    client = TranscriptClient(["en"], proxy_url=PROXY, rotating=True)
    calls = script(client, TranscriptBlocked("bot check"), TranscriptBlocked("429"), RESULT)
    assert client.fetch("vid") == RESULT
    assert len(calls) == 3


def test_rotating_proxy_gives_up_after_its_retries():
    client = TranscriptClient(["en"], proxy_url=PROXY, rotating=True)
    attempts = ROTATING_PROXY_BLOCK_RETRIES + 1
    calls = script(client, *[TranscriptBlocked("bot check")] * attempts)
    with pytest.raises(TranscriptBlocked, match=f"Blocked on all {attempts} attempts"):
        client.fetch("vid")
    assert len(calls) == attempts


@pytest.mark.parametrize("proxy_url", [None, PROXY])
def test_without_rotation_a_block_is_not_retried(proxy_url):
    client = TranscriptClient(["en"], proxy_url=proxy_url)
    calls = script(client, TranscriptBlocked("bot check"), RESULT)
    with pytest.raises(TranscriptBlocked, match="^bot check$"):
        client.fetch("vid")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "error", [TranscriptUnavailable("disabled"), TranscriptDataCapReached("cap")]
)
def test_rotating_proxy_retries_only_blocks(error):
    client = TranscriptClient(["en"], proxy_url=PROXY, rotating=True)
    calls = script(client, error, RESULT)
    with pytest.raises(type(error)):
        client.fetch("vid")
    assert len(calls) == 1


# --- Counting data against the cap ---

# Repetitive like a web page, so it compresses well but not to nothing.
BODY = b"".join(f"<p>caption line {i}, said at {i * 1.7:.1f}s</p>\n".encode() for i in range(8000))
COMPRESSED = gzip.compress(BODY)


class GzipServer(ThreadingHTTPServer):
    hits = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class GzipHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        cast(GzipServer, self.server).hits += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Encoding", "gzip")
        if self.path == "/chunked":  # how YouTube sends its pages
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for start in range(0, len(COMPRESSED), 4096):
                chunk = COMPRESSED[start : start + 4096]
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        else:
            self.send_header("Content-Length", str(len(COMPRESSED)))
            self.end_headers()
            self.wfile.write(COMPRESSED)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def server():
    httpd = GzipServer(("127.0.0.1", 0), GzipHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def metered_session(cap: FakeCap) -> requests.Session:
    session = requests.Session()
    session.mount("http://", _MeteredAdapter(cap))
    return session


@pytest.mark.parametrize("path", ["/plain", "/chunked"])
def test_counts_the_compressed_size_and_still_decodes(server, path):
    cap = FakeCap()
    response = metered_session(cap).get(server.url + path)
    assert response.content == BODY
    assert response.text.startswith("<p>caption line 0")
    [counted] = cap.records
    least = CONNECTION_OVERHEAD_BYTES + len(COMPRESSED) * (1 + FRAMING_OVERHEAD)
    assert least <= counted <= least + 1024  # plus headers
    assert counted < len(BODY) / 2  # the compressed size, not the decompressed one


def test_reused_connections_still_work(server):
    cap = FakeCap()
    session = metered_session(cap)
    for _ in range(3):
        assert session.get(server.url + "/chunked").content == BODY
    assert len(cap.records) == 3


def test_refuses_to_send_once_the_cap_is_reached(server):
    cap = FakeCap(cap_bytes=1)
    session = metered_session(cap)
    session.get(server.url + "/plain")
    with pytest.raises(TranscriptDataCapReached):
        session.get(server.url + "/plain")
    assert server.hits == 1


def test_counts_a_failed_request_too():
    cap = FakeCap()
    with pytest.raises(requests.ConnectionError):
        metered_session(cap).get("http://127.0.0.1:9/", timeout=2)  # nothing listens on 9
    [counted] = cap.records
    assert counted >= CONNECTION_OVERHEAD_BYTES
