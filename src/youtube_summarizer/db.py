from pathlib import Path

import psycopg

from youtube_summarizer.config import get_settings

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(dsn: str | None = None) -> psycopg.Connection:
    """A new connection. Use it as a context manager: it commits on success, rolls back on
    error, and closes either way. Connections are short-lived on purpose, so none is held
    while a task sleeps for its rate-limit slot."""
    return psycopg.connect(dsn or get_settings().database_url, connect_timeout=10)


def init_db(dsn: str | None = None) -> None:
    with connect(dsn) as conn:
        conn.execute(SCHEMA_PATH.read_text())
