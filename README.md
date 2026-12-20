# youtube-summarizer

Pulls the newest videos and shorts from the YouTube channels you track, or specific videos
you name, and downloads their transcripts into Postgres. The work runs on a Celery queue,
and transcript requests are rate limited across all workers so YouTube doesn't block you.
Other applications read the transcripts, and add channels, through an HTTP API.

## Quick start (Docker)

```sh
cp .env.example .env            # then set YOUTUBE_API_KEY
docker compose up -d --build    # postgres, redis, two workers, the scheduler, Flower, the API

docker compose run --rm cli channels add @thatpickleballguy @Richard_pickleball \
    @Ryanfupickleball @pickleballplaybook @johncincolapickleball
docker compose run --rm cli status
docker compose logs -f transcript-worker
```

## Running on the host

Needs Postgres and Redis running locally (the URLs in `.env`). The ones from
`docker compose up -d postgres redis` work: Docker publishes them on localhost only, so
nothing outside the machine can connect to them.

```sh
uv sync
uv run youtube-summarizer init-db
uv run celery -A youtube_summarizer.celery_app worker --queues=default --concurrency=2 --loglevel=INFO
uv run celery -A youtube_summarizer.celery_app worker --queues=transcripts --concurrency=1 --loglevel=INFO --hostname=transcripts@%h
uv run celery -A youtube_summarizer.celery_app beat --loglevel=INFO
uv run celery -A youtube_summarizer.celery_app flower \
    --tasks_columns=name,args,state,result,received,runtime,worker
uv run uvicorn youtube_summarizer.api:app --port 8000
```

`init-db` is safe to re-run, and adds any index a newer version needs to an existing
database.

## Monitoring with Flower

[Flower](https://flower.readthedocs.io/) shows the job queue live at
<http://localhost:5555>:

- **Tasks** lists each task with its arguments and result. For `fetch_transcript` the
  argument is the video id and the result is the outcome: `fetched`, `unavailable`,
  `deferred`, `blocked`, `failed` or `skipped`. A deferred video still shows as
  `SUCCESS`, because the task itself finished; the video stays pending and is retried later.
- **Broker** shows how many tasks are waiting in the `default` and `transcripts` queues.
  A queue is listed only while a worker is consuming it; `status` always shows the
  transcript backlog.
- **Workers** shows each worker's queues, concurrency and the tasks it's running.

Flower keeps its task history in memory, so a restart clears it. Postgres remains the
record of every video's transcript state, which `status` summarizes.

Flower can also revoke tasks and shut workers down, so Docker publishes it on localhost
only. To add a password, set `FLOWER_BASIC_AUTH=user:password` in `.env` for Docker, or
pass `--basic_auth=user:password` when running it on the host.

To open it from another machine, forward the port instead of publishing it more widely:

- **Tailscale** on the server: `tailscale serve --bg 5555` serves it to your tailnet only,
  at `https://<server>.<tailnet>.ts.net`, and keeps doing so after reboots. Your tailnet
  needs HTTPS certificates turned on; the command offers to do that. Stop it with
  `tailscale serve --https=443 off`.
- **SSH**: `ssh -L 5555:localhost:5555 you@server`, then open <http://localhost:5555>.

## The HTTP API

Other applications use an HTTP API at <http://localhost:8000>, not the database. It's
documented at <http://localhost:8000/docs>.

### Reading transcripts

`GET /v1/transcripts` returns fetched transcripts:

```sh
curl 'http://localhost:8000/v1/transcripts?limit=50'
curl 'http://localhost:8000/v1/transcripts?after=<next_cursor>'
```

- **Order.** Each page holds fetched transcripts in the order they were saved, oldest
  first, along with their video's and channel's metadata. Each transcript includes its
  timed `segments`.
- **Staying in sync.** Store the last `next_cursor` and poll with it. Only transcripts
  saved since then come back, and when nothing is new the cursor doesn't change.
  `has_more` means the next page is ready now.
- **Re-fetched transcripts come back again,** for example when a creator's captions
  replace auto-generated ones. Replace what you hold for that video; don't append to it.
- **Nothing is skipped.** A transcript is served about a minute after it's saved, so one
  whose save commits late can't land behind a cursor already handed out.

### Adding a channel

`POST /v1/channels` tracks a channel, like `channels add --no-sync`. The next scheduled
sync picks it up, or run `sync @handle` to sync it sooner. The limits are optional: leave
them out to use the defaults for a new channel or keep an existing channel's.

```sh
curl -X POST http://localhost:8000/v1/channels -H 'Content-Type: application/json' \
    -d '{"channel": "@thatpickleballguy", "max_videos": 10, "max_shorts": 0}'
```

`channel` takes the same references as the CLI. A channel YouTube doesn't know returns
404. Adding a channel that's already stored tracks it again and changes only the limits
you send.

### The contract and access

`openapi.json` is the contract. A test fails whenever the API stops matching it.
Changes that add fields are backward compatible; regenerate the file with
`UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/test_api.py`. Renaming or removing a field
breaks clients, so it belongs under `/v2`.

The API has no authentication, so Docker publishes it on localhost only. Anything that
can reach it can add channels, which spends YouTube Data API quota and, as their videos
sync, proxy data. Another compose project reaches it over the `youtube-summarizer-api`
network, at `http://youtube-summarizer-api:8000`. Only the API is on that network, so
Postgres and Redis stay out of reach:

```yaml
services:
  your-service:
    networks: [default, youtube-summarizer-api]
networks:
  youtube-summarizer-api:
    external: true
```

## Commands

| Command | What it does |
| --- | --- |
| `channels add @handle ... [--max-videos N] [--max-shorts N]` | Track channels and sync them now. Takes `@handle`, a `UC...` id, or a channel URL. `--max-shorts 0` skips shorts. |
| `channels list [--all]` | Tracked channels, their limits, and when they last synced. |
| `channels remove @handle` | Stop syncing a channel. Its data is kept. |
| `sync [@handle ...]` | Sync now rather than waiting for the schedule (every 6h by default). |
| `videos add URL-or-id ...` | Fetch specific videos or shorts from any channel. |
| `status` | Transcript counts, queue length, whether fetching is paused, and proxy data used. |
| `export [dir] [--channel @handle]` | Write transcripts as text files, one folder per channel. |
| `retry-failed` | Give videos that failed every attempt another set of attempts. |
| `unblock` | End a block pause early, e.g. after switching proxy. |

Run these as `uv run youtube-summarizer <command>`, or with Docker as
`docker compose run --rm cli <command>`.

## How it avoids getting blocked

Videos are discovered through the **YouTube Data API**. It's quota-based, with 10,000
units a day, and a sync costs about 3 units per channel, so blocking isn't a concern there.
Each channel's `UULF` and `UUSH` playlists are read to tell long-form videos from shorts
exactly.

Transcripts come from YouTube's **web endpoints** through `youtube-transcript-api`. These
are the requests that get IPs blocked, so they're handled carefully:

- **One shared rate limit.** Every transcript request reserves the next slot on a
  timeline kept in Redis (`TRANSCRIPT_RATE_LIMIT`, default 4/minute). Each gap also gets
  0–5 seconds of random jitter. Adding workers doesn't raise the rate. Celery's own
  `rate_limit` option is per worker, which is why it isn't used.
- **A circuit breaker.** When YouTube answers with a 429, a captcha, or a bot check, all
  transcript fetching pauses for 30 minutes. A repeat within 24 hours doubles the pause,
  up to 6 hours. Tasks that start during a pause leave their video pending without
  touching YouTube.
- **No retry storms.** Nothing is retried straight away. A video that hits a transient
  error is retried after 15 minutes, then 30, then 1 hour, and so on, up to 5 attempts. A
  sweep every 15 minutes queues whatever is due, a batch at a time.
- **New uploads are rechecked.** Auto-generated captions can take hours to appear, so a
  video under a day old with no transcript is checked again at 2, 6, 12 and 24 hours old
  before it's marked `unavailable`.

Rate limiting helps on home and office connections. **Cloud server IPs (AWS, GCP, Azure,
...) are often blocked outright, however slowly you go.** If you deploy to one, send
transcript requests through a rotating residential proxy. Datacenter proxies are blocked
just like cloud IPs.

```sh
# Webshare's rotating endpoint: your proxy username with -rotate on the end
TRANSCRIPT_PROXY_URL=http://USERNAME-rotate:PASSWORD@p.webshare.io:80
TRANSCRIPT_PROXY_ROTATING=true
TRANSCRIPT_PROXY_DATA_CAP_MB=900                          # e.g. for a 1 GB plan
```

- **`TRANSCRIPT_PROXY_ROTATING=true`** opens a new connection for every request, so each
  request gets a new IP. A blocked fetch is retried up to 3 times through fresh IPs, and
  only a fetch blocked every time pauses transcript fetching.
- **`TRANSCRIPT_PROXY_DATA_CAP_MB`** is a hard limit on proxy data over any 30 days, so a
  plan priced by the GB can't run over. Every proxied request is counted in Redis, and once
  the limit is reached no further request is sent. Videos stay `pending` and are fetched
  again once older usage ages out of the 30 days. `status` shows usage so far.
  - The count includes TLS and proxy overhead and errs high; it was about 3–5% above the
    traffic a local test proxy actually carried.
  - Each worker can overshoot by the request it has in flight, at most about 0.4 MB.

A transcript fetch moves about 0.4 MB, so 1 GB covers roughly 2,500 fetches.

## Where things are stored

- `channels`: tracked channels and how many recent videos and shorts to pull from each.
- `videos`: metadata, plus `transcript_status` (`pending`, `fetched`, `unavailable` or
  `failed`) and the last error.
- `transcripts`: the full text, plus `segments` (JSON with each line's start time and
  duration), the language, and whether the captions were auto-generated.

Transcripts are taken in the languages in `TRANSCRIPT_LANGUAGES`, preferring
creator-provided captions over auto-generated ones. A video with none in those languages
gets whatever language it has.

## Tests

```sh
uv run pytest                    # unit tests
TEST_REDIS_URL=redis://localhost:6379/15 \
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/youtube \
uv run pytest                    # plus the rate limiter, breaker and SQL against real services
```

Pointing the tests at a shared Redis or Postgres is safe: they use unique keys and a
throwaway schema.
