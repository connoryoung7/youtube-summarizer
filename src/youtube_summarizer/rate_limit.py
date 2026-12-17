"""Distributed rate limiting, block protection and data caps, shared by every worker through
Redis.

Celery's built-in ``rate_limit`` task option is enforced per worker process, so running
more workers would multiply the request rate. These primitives keep the limit global.
"""

import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import redis

_PERIODS = {"s": 1, "second": 1, "m": 60, "minute": 60, "h": 3600, "hour": 3600}


@dataclass(frozen=True)
class Rate:
    count: int
    period_seconds: float

    @property
    def interval_seconds(self) -> float:
        return self.period_seconds / self.count

    @classmethod
    def parse(cls, spec: str) -> "Rate":
        """Parse specs like "4/minute", "4/m", "5/s" or "200/hour"."""
        match = re.fullmatch(r"\s*(\d+)\s*/\s*([a-z]+)\s*", spec.lower())
        if not match or match.group(2) not in _PERIODS or int(match.group(1)) <= 0:
            raise ValueError(f"Invalid rate {spec!r}; expected e.g. '4/minute' or '5/s'")
        return cls(int(match.group(1)), _PERIODS[match.group(2)])


@dataclass(frozen=True)
class Reservation:
    granted: bool
    wait_seconds: float


# Reserves the next free slot on a shared timeline (a GCRA variant). Each caller gets its
# own slot and sleeps until then, so there is no polling and no thundering herd. The slot
# after this one is pushed out by the interval plus the caller's jitter, which keeps the
# gap between consecutive requests at or above the interval. Redis's clock is used, so
# worker clock skew doesn't matter.
_RESERVE_SCRIPT = """
local key = KEYS[1]
local interval_ms = tonumber(ARGV[1])
local max_wait_ms = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local slot = tonumber(redis.call('GET', key))
if not slot or slot < now then slot = now end
local wait = slot - now
if wait > max_wait_ms then
  return {0, wait}
end
local next_slot = slot + interval_ms
redis.call('SET', key, next_slot, 'PX', next_slot - now + 1000)
return {1, wait}
"""


class RateLimiter:
    def __init__(
        self,
        client: redis.Redis,
        name: str,
        rate: Rate,
        jitter_seconds: float = 0.0,
        max_wait_seconds: float = 300.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._client = client
        self._key = f"yts:ratelimit:{name}"
        self._rate = rate
        self._jitter = jitter_seconds
        self._max_wait = max_wait_seconds
        self._sleep = sleep
        self._script = client.register_script(_RESERVE_SCRIPT)

    def reserve(self) -> Reservation:
        """Claim the next free slot. If it is more than max_wait away nothing is claimed,
        and wait_seconds says how far out the next slot is."""
        interval = self._rate.interval_seconds + random.uniform(0, self._jitter)
        granted, wait_ms = self._script(
            keys=[self._key], args=[int(interval * 1000), int(self._max_wait * 1000)]
        )
        return Reservation(granted=bool(granted), wait_seconds=int(wait_ms) / 1000)

    def acquire(self) -> Reservation:
        """Reserve a slot and sleep until it arrives. Returns the reservation; check
        ``granted`` to see if the caller may proceed."""
        reservation = self.reserve()
        if reservation.granted and reservation.wait_seconds > 0:
            self._sleep(reservation.wait_seconds)
        return reservation

    def wait(self) -> None:
        """Block until this caller holds a slot, however long that takes."""
        while not (reservation := self.acquire()).granted:
            self._sleep(reservation.wait_seconds)


class CircuitBreaker:
    """Pauses a class of requests for everyone after the remote service pushes back.

    The first trip pauses for ``base_cooldown``; each further trip within ``strike_window``
    doubles the pause, capped at ``max_cooldown``. Workers that hit the same block while
    the breaker is already open don't add strikes.
    """

    def __init__(
        self,
        client: redis.Redis,
        name: str,
        base_cooldown_seconds: float,
        max_cooldown_seconds: float,
        strike_window_seconds: float = 24 * 3600,
    ):
        self._client = client
        self._open_key = f"yts:breaker:{name}:open"
        self._strikes_key = f"yts:breaker:{name}:strikes"
        self._base = base_cooldown_seconds
        self._max = max_cooldown_seconds
        self._window = strike_window_seconds

    def remaining_seconds(self) -> float:
        ttl_ms = self._client.pttl(self._open_key)
        return ttl_ms / 1000 if ttl_ms > 0 else 0.0

    def is_open(self) -> bool:
        return self.remaining_seconds() > 0

    def reason(self) -> str | None:
        value = self._client.get(self._open_key)
        return value.decode() if isinstance(value, bytes) else value

    def strikes(self) -> int:
        return int(self._client.get(self._strikes_key) or 0)

    def trip(self, reason: str) -> float:
        """Open the breaker. Returns the seconds until it closes."""
        # NX: only the first worker to see this block opens the breaker and counts a strike.
        if not self._client.set(self._open_key, reason, nx=True, px=int(self._base * 1000)):
            return self.remaining_seconds()
        strikes = self._client.incr(self._strikes_key)
        self._client.expire(self._strikes_key, int(self._window))
        cooldown = min(self._base * 2 ** (strikes - 1), self._max)
        self._client.pexpire(self._open_key, int(cooldown * 1000))
        return cooldown

    def reset(self) -> None:
        self._client.delete(self._open_key, self._strikes_key)


class DataCap:
    """A ceiling on the bytes a class of requests may transfer over any 30 days.

    Usage is counted in daily buckets (UTC, by Redis's clock). A window covers 31 of them, so
    a 30-day billing period lies inside one window whatever hour it starts, and its usage
    stays under the cap. Callers check before each request, so the cap can be overshot by at
    most one request per worker in flight.
    """

    WINDOW_DAYS = 31

    def __init__(
        self,
        client: redis.Redis,
        name: str,
        cap_bytes: int,
        today: Callable[[], date] | None = None,
    ):
        self._client = client
        self._prefix = f"yts:datacap:{name}:"
        self.cap_bytes = cap_bytes
        self._today = today or self._redis_today

    def _redis_today(self) -> date:
        seconds, _ = self._client.time()
        return datetime.fromtimestamp(seconds, UTC).date()

    def _key(self, day: date) -> str:
        return f"{self._prefix}{day.isoformat()}"

    def used_bytes(self) -> int:
        today = self._today()
        days = [today - timedelta(days=n) for n in range(self.WINDOW_DAYS)]
        return sum(int(v) for v in self._client.mget([self._key(d) for d in days]) if v)

    def is_reached(self) -> bool:
        return self.used_bytes() >= self.cap_bytes

    def record(self, nbytes: int) -> None:
        key = self._key(self._today())
        pipe = self._client.pipeline()
        pipe.incrby(key, nbytes)
        pipe.expire(key, (self.WINDOW_DAYS + 1) * 86400)
        pipe.execute()
