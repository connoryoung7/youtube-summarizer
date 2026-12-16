"""Unit tests run anywhere. Tests that need real services are skipped unless pointed at them:

    TEST_REDIS_URL=redis://localhost:6379/15
    TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/youtube

Both are safe to point at a shared server: Redis tests use unique key names, and database
tests work in a throwaway schema that is dropped afterwards.
"""

import os
import uuid

import psycopg
import pytest
import redis

from youtube_summarizer import db

os.environ.setdefault("YOUTUBE_API_KEY", "test-key")


@pytest.fixture
def redis_client():
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("set TEST_REDIS_URL to run Redis tests")
    client = redis.Redis.from_url(url)
    client.ping()
    yield client
    client.close()


@pytest.fixture
def unique_name():
    return f"test-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def connect():
    """A connection factory bound to a fresh schema holding the app's tables."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to run database tests")
    schema = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")

    def _connect() -> psycopg.Connection:
        return psycopg.connect(url, options=f"-c search_path={schema}")

    with _connect() as conn:
        conn.execute(db.SCHEMA_PATH.read_text())
    yield _connect
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")
