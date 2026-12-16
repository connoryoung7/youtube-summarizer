from celery import Celery
from kombu import Queue

from youtube_summarizer.config import get_settings

DEFAULT_QUEUE = "default"
# Transcript fetches get their own queue so their worker can run at concurrency 1: the
# requests are spaced out by the shared rate limiter anyway, and a single slow lane
# keeps the Data API work (channel syncs) from waiting behind a long transcript backlog.
TRANSCRIPT_QUEUE = "transcripts"

settings = get_settings()

app = Celery("youtube_summarizer", broker=settings.redis_url, include=["youtube_summarizer.tasks"])
app.conf.update(
    task_default_queue=DEFAULT_QUEUE,
    # Each queue needs its own routing key: Celery gives a Queue declared without one the
    # default key, which would bind both queues alike and deliver every task to both.
    task_queues=(
        Queue(DEFAULT_QUEUE, routing_key=DEFAULT_QUEUE),
        Queue(TRANSCRIPT_QUEUE, routing_key=TRANSCRIPT_QUEUE),
    ),
    task_routes={"youtube_summarizer.tasks.fetch_transcript": {"queue": TRANSCRIPT_QUEUE}},
    # Take one task at a time and acknowledge it only once it's done, so tasks held by a
    # worker that dies go back on the queue instead of being lost.
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_ignore_result=True,
    # Task events are what Flower displays. Workers report each task as it's received,
    # started and finished; the sender reports it as sent, so tasks still waiting in a
    # queue show up too. With no Flower listening, the events are simply dropped.
    worker_send_task_events=True,
    task_send_sent_event=True,
    broker_connection_retry_on_startup=True,
    # Unacknowledged tasks are redelivered after this long, so it must exceed the
    # longest task plus any retry countdown.
    broker_transport_options={"visibility_timeout": 2 * 3600},
    timezone="UTC",
    beat_schedule={
        "sync-all-channels": {
            "task": "youtube_summarizer.tasks.sync_all_channels",
            "schedule": settings.sync_interval_minutes * 60,
        },
        "enqueue-pending-transcripts": {
            "task": "youtube_summarizer.tasks.enqueue_pending_transcripts",
            "schedule": settings.pending_sweep_interval_minutes * 60,
        },
    },
)
