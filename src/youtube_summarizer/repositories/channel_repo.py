from collections.abc import Callable

import psycopg
from psycopg.rows import class_row

from youtube_summarizer import db
from youtube_summarizer.models import Channel
from youtube_summarizer.youtube_client import ChannelDto, parse_channel_ref

_COLUMNS = "id, youtube_channel_id, handle, name, tracked, max_videos, max_shorts, last_synced_at"


class ChannelRepo:
    def __init__(self, connect: Callable[[], psycopg.Connection] = db.connect):
        self._connect = connect

    def track(
        self,
        channel: ChannelDto,
        max_videos: int | None,
        max_shorts: int | None,
        default_max_videos: int = 10,
        default_max_shorts: int = 10,
    ) -> Channel:
        """Add a channel to scheduled syncs, or update one that's known. A limit left as
        None keeps the channel's current value (or takes the default for a new one)."""
        with self._connect() as conn, conn.cursor(row_factory=class_row(Channel)) as cur:
            cur.execute(
                f"""
                INSERT INTO channels
                    (youtube_channel_id, handle, name, description, tracked, max_videos, max_shorts)
                VALUES (%(id)s, %(handle)s, %(name)s, %(description)s, TRUE,
                        COALESCE(%(max_videos)s, %(default_videos)s),
                        COALESCE(%(max_shorts)s, %(default_shorts)s))
                ON CONFLICT (youtube_channel_id) DO UPDATE SET
                    handle = EXCLUDED.handle,
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    tracked = TRUE,
                    max_videos = COALESCE(%(max_videos)s, channels.max_videos),
                    max_shorts = COALESCE(%(max_shorts)s, channels.max_shorts)
                RETURNING {_COLUMNS}
                """,
                {
                    "id": channel.youtube_channel_id,
                    "handle": channel.handle,
                    "name": channel.title,
                    "description": channel.description,
                    "max_videos": max_videos,
                    "max_shorts": max_shorts,
                    "default_videos": default_max_videos,
                    "default_shorts": default_max_shorts,
                },
            )
            return cur.fetchone()

    def ensure(self, youtube_channel_id: str, name: str) -> int:
        """The row id for a channel, creating it untracked if it's new. Used for videos
        added one by one, so their channels exist without being synced."""
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO channels (youtube_channel_id, name, tracked) VALUES (%s, %s, FALSE)
                ON CONFLICT (youtube_channel_id) DO UPDATE SET name = EXCLUDED.name
                RETURNING id
                """,
                (youtube_channel_id, name),
            ).fetchone()
            return row[0]

    def list_channels(self, tracked_only: bool = False) -> list[Channel]:
        where = "WHERE tracked" if tracked_only else ""
        with self._connect() as conn, conn.cursor(row_factory=class_row(Channel)) as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM channels {where} ORDER BY name")
            return cur.fetchall()

    def get(self, channel_id: int) -> Channel | None:
        with self._connect() as conn, conn.cursor(row_factory=class_row(Channel)) as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM channels WHERE id = %s", (channel_id,))
            return cur.fetchone()

    def find(self, ref: str) -> Channel | None:
        """Look up a stored channel by @handle, channel id, or channel URL."""
        kind, value = parse_channel_ref(ref)
        column = "youtube_channel_id" if kind == "id" else "lower(handle)"
        with self._connect() as conn, conn.cursor(row_factory=class_row(Channel)) as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM channels WHERE {column} = %s",
                (value if kind == "id" else value.lower(),),
            )
            return cur.fetchone()

    def untrack(self, channel_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE channels SET tracked = FALSE WHERE id = %s", (channel_id,))

    def mark_synced(self, channel_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE channels SET last_synced_at = NOW() WHERE id = %s", (channel_id,))
