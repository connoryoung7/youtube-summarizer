"""Command line for managing channels and queueing work. The work itself runs in the
Celery workers; see the README for how to start them."""

import argparse
import re
import sys
from pathlib import Path

from youtube_summarizer import db, tasks
from youtube_summarizer.config import get_settings
from youtube_summarizer.repositories.channel_repo import ChannelRepo
from youtube_summarizer.repositories.video_repo import VideoRepo
from youtube_summarizer.youtube_client import YoutubeClient, parse_video_id


def cmd_init_db(args: argparse.Namespace) -> int:
    db.init_db()
    print("Database schema is up to date.")
    return 0


def cmd_channels_add(args: argparse.Namespace) -> int:
    settings = get_settings()
    youtube = YoutubeClient(settings.youtube_api_key.get_secret_value())
    repo = ChannelRepo()
    status = 0
    for ref in args.channels:
        try:
            found = youtube.resolve_channel(ref)
        except ValueError as e:
            print(e, file=sys.stderr)
            status = 1
            continue
        if found is None:
            print(f"No YouTube channel found for {ref}", file=sys.stderr)
            status = 1
            continue
        channel = repo.track(
            found,
            args.max_videos,
            args.max_shorts,
            settings.default_max_videos,
            settings.default_max_shorts,
        )
        print(
            f"Tracking {channel.name} ({channel.handle or channel.youtube_channel_id}): newest "
            f"{channel.max_videos} videos and {channel.max_shorts} shorts each sync"
        )
        if not args.no_sync:
            tasks.sync_channel.delay(channel.id)
    return status


def cmd_channels_list(args: argparse.Namespace) -> int:
    channels = ChannelRepo().list_channels(tracked_only=not args.all)
    if not channels:
        print("No channels yet. Add some with: youtube-summarizer channels add @handle")
    for c in channels:
        synced = c.last_synced_at.strftime("%Y-%m-%d %H:%M UTC") if c.last_synced_at else "never"
        flag = "" if c.tracked else "  [not tracked]"
        print(
            f"{c.handle or c.youtube_channel_id:<32} {c.name:<40} videos={c.max_videos:<3} "
            f"shorts={c.max_shorts:<3} last sync: {synced}{flag}"
        )
    return 0


def cmd_channels_remove(args: argparse.Namespace) -> int:
    repo = ChannelRepo()
    status = 0
    for ref in args.channels:
        channel = repo.find(ref)
        if channel is None:
            print(f"Not a stored channel: {ref}", file=sys.stderr)
            status = 1
            continue
        repo.untrack(channel.id)
        print(f"Stopped syncing {channel.name}; its videos and transcripts are kept.")
    return status


def cmd_sync(args: argparse.Namespace) -> int:
    if not args.channels:
        tasks.sync_all_channels.delay()
        print("Queued a sync of every tracked channel.")
        return 0
    repo = ChannelRepo()
    status = 0
    for ref in args.channels:
        channel = repo.find(ref)
        if channel is None:
            print(f"Not a stored channel: {ref} (add it with `channels add`)", file=sys.stderr)
            status = 1
            continue
        tasks.sync_channel.delay(channel.id)
        print(f"Queued a sync of {channel.name}.")
    return status


def cmd_videos_add(args: argparse.Namespace) -> int:
    ids, status = [], 0
    for ref in args.videos:
        try:
            ids.append(parse_video_id(ref))
        except ValueError as e:
            print(e, file=sys.stderr)
            status = 1
    if ids:
        tasks.ingest_videos.delay(ids)
        print(f"Queued {len(ids)} video(s); their transcripts will follow.")
    return status


def cmd_status(args: argparse.Namespace) -> int:
    counts = VideoRepo().status_counts()
    print("Transcripts:")
    for status in ("pending", "fetched", "unavailable", "failed"):
        print(f"  {status:<12} {counts.get(status, 0)}")
    print(f"Transcript tasks in queue: {tasks.transcript_queue_length()}")
    cap = tasks.proxy_data_cap()
    used = cap.used_bytes() if cap is not None else 0
    cap_reached = cap is not None and used >= cap.cap_bytes
    breaker = tasks.transcript_breaker()
    if breaker.is_open():
        print(
            f"Transcript fetching PAUSED for {breaker.remaining_seconds() / 60:.0f} more minutes "
            f"(blocks in the last 24h: {breaker.strikes()}). Reason: {breaker.reason()}"
        )
    if cap_reached:
        print(
            "Transcript fetching PAUSED: the proxy data cap is reached. It resumes as older "
            "usage ages out, or raise TRANSCRIPT_PROXY_DATA_CAP_MB and restart the workers."
        )
    if not breaker.is_open() and not cap_reached:
        print(f"Transcript fetching active (blocks in the last 24h: {breaker.strikes()})")
    if cap is not None:
        print(
            f"Proxy data in the last 30 days: {used / 1e6:.1f} MB of {cap.cap_bytes / 1e6:g} MB "
            f"({used / cap.cap_bytes:.0%})"
        )
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    count = VideoRepo().requeue_failed()
    if count:
        tasks.enqueue_pending_transcripts.delay()
    print(f"Re-queued {count} failed transcript(s).")
    return 0


def cmd_unblock(args: argparse.Namespace) -> int:
    tasks.transcript_breaker().reset()
    tasks.enqueue_pending_transcripts.delay()
    print("Cleared the transcript pause; pending transcripts are being queued.")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    channel_id = None
    if args.channel:
        channel = ChannelRepo().find(args.channel)
        if channel is None:
            print(f"Not a stored channel: {args.channel}", file=sys.stderr)
            return 1
        channel_id = channel.id
    rows = VideoRepo().fetched_transcripts(channel_id)
    out = Path(args.directory)
    for row in rows:
        folder = out / _safe_name(row["handle"] or row["youtube_channel_id"])
        folder.mkdir(parents=True, exist_ok=True)
        date = row["published_at"].strftime("%Y-%m-%d") if row["published_at"] else "undated"
        source = "auto-generated" if row["is_generated"] else "creator-provided"
        header = (
            f"Title: {row['title']}\n"
            f"Channel: {row['channel_name']}\n"
            f"URL: https://www.youtube.com/watch?v={row['youtube_video_id']}\n"
            f"Type: {row['kind']}\n"
            f"Published: {date}\n"
            f"Transcript: {row['language_code']}, {source}\n\n"
        )
        path = folder / f"{date}_{row['kind']}_{row['youtube_video_id']}.txt"
        path.write_text(header + row["text"] + "\n", encoding="utf-8")
    print(f"Wrote {len(rows)} transcript(s) to {out}/")
    return 0


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]+", "_", value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create or update the database tables").set_defaults(
        func=cmd_init_db
    )

    channels = sub.add_parser("channels", help="manage the channels that are synced")
    channels_sub = channels.add_subparsers(dest="channels_command", required=True)
    add = channels_sub.add_parser("add", help="track channels (and sync them now)")
    add.add_argument("channels", nargs="+", help="@handle, channel id (UC...), or channel URL")
    add.add_argument("--max-videos", type=int, help="newest long-form videos per sync")
    add.add_argument("--max-shorts", type=int, help="newest shorts per sync (0 to skip shorts)")
    add.add_argument("--no-sync", action="store_true", help="don't queue a sync right away")
    add.set_defaults(func=cmd_channels_add)
    ls = channels_sub.add_parser("list", help="show tracked channels")
    ls.add_argument("--all", action="store_true", help="include untracked channels")
    ls.set_defaults(func=cmd_channels_list)
    rm = channels_sub.add_parser("remove", help="stop syncing channels (keeps their data)")
    rm.add_argument("channels", nargs="+")
    rm.set_defaults(func=cmd_channels_remove)

    sync = sub.add_parser("sync", help="queue a sync now (all tracked channels, or the ones named)")
    sync.add_argument("channels", nargs="*")
    sync.set_defaults(func=cmd_sync)

    videos = sub.add_parser("videos", help="fetch specific videos or shorts")
    videos_sub = videos.add_subparsers(dest="videos_command", required=True)
    vadd = videos_sub.add_parser("add", help="queue videos/shorts by URL or id")
    vadd.add_argument("videos", nargs="+")
    vadd.set_defaults(func=cmd_videos_add)

    sub.add_parser("status", help="transcript counts and rate-limit state").set_defaults(
        func=cmd_status
    )
    sub.add_parser("retry-failed", help="give failed transcripts another go").set_defaults(
        func=cmd_retry_failed
    )
    sub.add_parser(
        "unblock", help="end a block pause early (e.g. after switching IP or proxy)"
    ).set_defaults(func=cmd_unblock)

    export = sub.add_parser("export", help="write fetched transcripts to text files")
    export.add_argument("directory", nargs="?", default="transcripts")
    export.add_argument("--channel", help="only this channel")
    export.set_defaults(func=cmd_export)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
