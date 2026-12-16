from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables or a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    youtube_api_key: SecretStr
    database_url: str = "postgresql://postgres:postgres@localhost:5432/youtube"
    redis_url: str = "redis://localhost:6379/0"

    # Transcripts come from YouTube's web endpoints (not the Data API), which is where
    # IP blocks happen. Every worker shares this limit through Redis.
    transcript_rate_limit: str = "4/minute"
    # Random extra delay (0..N seconds) added after each request so traffic isn't metronomic.
    transcript_jitter_seconds: float = 5.0
    # When YouTube signals a block, all transcript fetching pauses. The pause doubles on
    # each repeat block within 24h, up to the max.
    transcript_block_cooldown_minutes: int = 30
    transcript_block_cooldown_max_minutes: int = 360
    # Attempts per video for transient errors before it is marked failed.
    transcript_max_attempts: int = 5
    # Comma-separated language codes, in order of preference.
    transcript_languages: str = "en"
    # Optional HTTP(S) proxy for transcript requests, e.g. a rotating residential proxy.
    transcript_proxy_url: str | None = None

    # The Data API is quota-based (10,000 units/day by default); this just keeps bursts polite.
    youtube_api_rate_limit: str = "5/second"

    sync_interval_minutes: int = 360
    pending_sweep_interval_minutes: int = 15
    default_max_videos: int = 10
    default_max_shorts: int = 10

    @property
    def languages(self) -> list[str]:
        return [code.strip() for code in self.transcript_languages.split(",") if code.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
