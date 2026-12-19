import threading
import time
from datetime import date

import pytest

from youtube_summarizer.rate_limit import CircuitBreaker, DataCap, Rate, RateLimiter

# Real time passes between reservations, so expected waits shrink by a few milliseconds.
TOLERANCE = 0.05


@pytest.fixture
def make_limiter(redis_client, unique_name):
    created = []

    def _make(rate: str, **kwargs) -> RateLimiter:
        limiter = RateLimiter(redis_client, unique_name, Rate.parse(rate), **kwargs)
        created.append(limiter)
        return limiter

    yield _make
    redis_client.delete(f"yts:ratelimit:{unique_name}")


def test_reservations_are_spaced_by_the_interval(make_limiter):
    limiter = make_limiter("10/s")
    waits = [limiter.reserve().wait_seconds for _ in range(4)]
    assert waits == pytest.approx([0, 0.1, 0.2, 0.3], abs=TOLERANCE)


def test_a_slot_too_far_away_is_refused_and_not_consumed(make_limiter):
    limiter = make_limiter("1/minute", max_wait_seconds=30)
    assert limiter.reserve().granted
    refused = [limiter.reserve() for _ in range(2)]
    assert [r.granted for r in refused] == [False, False]
    # Refusals don't push the next slot further out.
    assert [r.wait_seconds for r in refused] == pytest.approx([60, 60], abs=TOLERANCE)


def test_jitter_only_ever_lengthens_the_gap(make_limiter):
    limiter = make_limiter("1/s", jitter_seconds=1.0)
    limiter.reserve()
    second = limiter.reserve().wait_seconds
    assert 1.0 - TOLERANCE <= second <= 2.0


def test_acquire_sleeps_until_the_slot(make_limiter):
    slept = []
    limiter = make_limiter("2/s", sleep=slept.append)
    limiter.acquire()
    limiter.acquire()
    assert slept == [pytest.approx(0.5, abs=TOLERANCE)]


def test_concurrent_callers_each_get_their_own_slot(make_limiter):
    limiter = make_limiter("10/s")
    waits = []
    lock = threading.Lock()

    def reserve():
        wait = limiter.reserve().wait_seconds
        with lock:
            waits.append(wait)

    threads = [threading.Thread(target=reserve) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Every caller lands in a distinct slot, 100ms apart, whatever order they ran in.
    assert sorted(waits) == pytest.approx([i * 0.1 for i in range(8)], abs=TOLERANCE)


def test_the_timeline_resets_once_idle(make_limiter):
    limiter = make_limiter("20/s")
    limiter.reserve()
    limiter.reserve()
    time.sleep(0.15)
    assert limiter.reserve().wait_seconds == 0


@pytest.fixture
def breaker(redis_client, unique_name):
    breaker = CircuitBreaker(
        redis_client, unique_name, base_cooldown_seconds=0.2, max_cooldown_seconds=0.5
    )
    yield breaker
    breaker.reset()


def test_breaker_starts_closed(breaker):
    assert not breaker.is_open()
    assert breaker.remaining_seconds() == 0
    assert breaker.strikes() == 0


def test_breaker_trip_opens_it_with_the_reason(breaker):
    assert breaker.trip("IpBlocked: 429") == pytest.approx(0.2)
    assert breaker.is_open()
    assert breaker.reason() == "IpBlocked: 429"
    assert 0 < breaker.remaining_seconds() <= 0.2


def test_breaker_trips_while_open_count_once(breaker):
    breaker.trip("first worker")
    breaker.trip("second worker")
    assert breaker.strikes() == 1
    assert breaker.reason() == "first worker"


def test_breaker_cooldown_doubles_and_caps(breaker):
    cooldowns = []
    for _ in range(3):
        cooldowns.append(breaker.trip("blocked"))
        time.sleep(cooldowns[-1] + 0.05)
        assert not breaker.is_open()
    assert cooldowns == pytest.approx([0.2, 0.4, 0.5])
    assert breaker.strikes() == 3


def test_breaker_reset_clears_everything(breaker):
    breaker.trip("blocked")
    breaker.reset()
    assert not breaker.is_open()
    assert breaker.strikes() == 0


@pytest.fixture
def make_cap(redis_client, unique_name):
    def _make(cap_bytes: int, today=None) -> DataCap:
        return DataCap(redis_client, unique_name, cap_bytes, today=today)

    yield _make
    # Usage keys live for a month, so don't leave them behind on a shared Redis.
    for key in redis_client.scan_iter(f"yts:datacap:{unique_name}:*"):
        redis_client.delete(key)


def test_data_cap_adds_up_usage_until_reached(make_cap):
    cap = make_cap(1000)  # buckets by Redis's own clock
    cap.record(400)
    assert cap.used_bytes() == 400
    assert not cap.is_reached()
    cap.record(600)
    assert cap.used_bytes() == 1000
    assert cap.is_reached()


def test_data_cap_window_covers_any_30_day_period(make_cap):
    clock = {"today": date(2026, 12, 1)}
    cap = make_cap(1000, today=lambda: clock["today"])
    cap.record(1000)
    clock["today"] = date(2026, 12, 31)  # a billing period that began late on Dec 1 runs to here
    assert cap.is_reached()
    clock["today"] = date(2027, 1, 1)
    assert cap.used_bytes() == 0
    assert not cap.is_reached()


def test_data_cap_sums_usage_across_days(make_cap):
    clock = {"today": date(2026, 12, 1)}
    cap = make_cap(1000, today=lambda: clock["today"])
    for day in (1, 10, 20):
        clock["today"] = date(2026, 12, day)
        cap.record(300)
    assert cap.used_bytes() == 900
    clock["today"] = date(2027, 1, 2)  # the Dec 1 usage has aged out
    assert cap.used_bytes() == 600
