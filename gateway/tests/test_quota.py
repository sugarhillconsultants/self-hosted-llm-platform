import asyncio
import shutil
import socket
import subprocess
import time

import fakeredis
import pytest

from app.policy import Quota
from app.quota import MemoryStore, QuotaExceeded, QuotaManager, QuotaTooSmall, RedisStore


class Clock:
    def __init__(self, t=1_800_000_000.0):  # a minute boundary: 1_800_000_000 % 60 == 0
        self.t = t

    def __call__(self):
        return self.t


def run(coro):
    return asyncio.run(coro)


Q = Quota(tokens_per_minute=1000, tokens_per_day=2500)


def test_reserve_within_quota_reports_remaining():
    qm = QuotaManager(MemoryStore(), clock=Clock())
    res = run(qm.reserve("c", Q, 300))
    assert res.remaining == {"minute": 700, "day": 2200}


def test_exceeding_minute_quota_raises_with_retry_after_to_window_end():
    clock = Clock()
    qm = QuotaManager(MemoryStore(clock), clock=clock)
    run(qm.reserve("c", Q, 900))
    clock.t += 20
    with pytest.raises(QuotaExceeded) as exc:
        run(qm.reserve("c", Q, 200))
    assert exc.value.window == "minute"
    assert exc.value.retry_after_s == 40


def test_rejected_reservation_is_rolled_back():
    clock = Clock()
    qm = QuotaManager(MemoryStore(clock), clock=clock)
    run(qm.reserve("c", Q, 900))
    with pytest.raises(QuotaExceeded):
        run(qm.reserve("c", Q, 200))
    # The refused 200 must not count: 100 more still fits.
    assert run(qm.reserve("c", Q, 100)).remaining["minute"] == 0


def test_new_minute_resets_minute_but_not_day():
    clock = Clock()
    qm = QuotaManager(MemoryStore(clock), clock=clock)
    for _ in range(2):
        run(qm.reserve("c", Q, 1000))
        clock.t += 60
    with pytest.raises(QuotaExceeded) as exc:
        run(qm.reserve("c", Q, 600))  # 2000 + 600 > 2500/day
    assert exc.value.window == "day"


def test_settle_replaces_reservation_with_real_usage():
    clock = Clock()
    qm = QuotaManager(MemoryStore(clock), clock=clock)
    res = run(qm.reserve("c", Q, 800))  # e.g. max_tokens 800
    run(qm.settle(res, 50))  # the answer was short
    assert run(qm.reserve("c", Q, 900)).remaining["minute"] == 50


def test_failure_refunds_everything():
    clock = Clock()
    qm = QuotaManager(MemoryStore(clock), clock=clock)
    run(qm.settle(run(qm.reserve("c", Q, 1000)), 0))
    assert run(qm.reserve("c", Q, 1000)).remaining["minute"] == 0


def test_concurrent_reservations_cannot_overspend():
    async def go():
        qm = QuotaManager(MemoryStore())
        results = await asyncio.gather(
            *(qm.reserve("c", Quota(tokens_per_minute=1000), 300) for _ in range(10)), return_exceptions=True
        )
        return sum(not isinstance(r, Exception) for r in results)
    assert run(go()) == 3


def test_clients_are_independent():
    qm = QuotaManager(MemoryStore(), clock=Clock())
    run(qm.reserve("a", Q, 1000))
    run(qm.reserve("b", Q, 1000))


def test_request_bigger_than_the_window_is_too_small_not_exceeded():
    qm = QuotaManager(MemoryStore(), clock=Clock())
    with pytest.raises(QuotaTooSmall):
        run(qm.reserve("c", Q, 1001))


def test_no_quota_means_no_limit():
    qm = QuotaManager(MemoryStore(), clock=Clock())
    assert run(qm.reserve("c", Quota(), 10**9)).remaining == {}


class BrokenStore:
    async def incr(self, *a):
        raise ConnectionError("redis down")

    async def aclose(self):
        pass


def test_store_outage_fails_open():
    qm = QuotaManager(BrokenStore(), clock=Clock())
    res = run(qm.reserve("c", Q, 10**6 // 1000))  # would exceed nothing anyway
    assert res.remaining == {}
    run(qm.settle(res, 5))  # and settling a fail-open reservation is a no-op


def test_store_outage_fails_open_even_when_over_quota():
    qm = QuotaManager(BrokenStore(), clock=Clock())
    for _ in range(5):
        run(qm.reserve("c", Q, 900))


# --- the Redis store: fakeredis, then a real redis-server if this machine has one


def _redis_quota_flow(store):
    clock = Clock()
    qm = QuotaManager(store, clock=clock)

    async def go():
        res = await qm.reserve("c", Q, 900)
        with pytest.raises(QuotaExceeded):
            await qm.reserve("c", Q, 200)
        await qm.settle(res, 100)
        ok = await qm.reserve("c", Q, 900)
        assert ok.remaining["minute"] == 0
        await qm.aclose()
    asyncio.run(go())


def test_redis_store_with_fakeredis():
    _redis_quota_flow(RedisStore(client=fakeredis.FakeAsyncRedis()))


@pytest.fixture
def real_redis():
    exe = shutil.which("redis-server")
    if not exe:
        pytest.skip("no redis-server on this machine")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([exe, "--port", str(port), "--save", "", "--appendonly", "no"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    yield f"redis://127.0.0.1:{port}/0"
    proc.terminate()
    proc.wait()


def test_redis_store_with_real_redis(real_redis):
    _redis_quota_flow(RedisStore(real_redis))


def test_redis_keys_expire(real_redis):
    import redis

    async def go():
        store = RedisStore(real_redis)
        await store.incr("k", 5, 120)
        await store.incr("k", 5, 9999)  # NX: the first writer's expiry stands
        await store.aclose()
    asyncio.run(go())
    ttl = redis.from_url(real_redis).ttl("k")
    assert 0 < ttl <= 120


def test_unreachable_redis_fails_open_quickly():
    # Nothing listens on port 1: must fail within the 0.5 s timeouts, and allow.
    qm = QuotaManager(RedisStore("redis://127.0.0.1:1/0"), clock=Clock())
    t = time.monotonic()
    res = run(qm.reserve("c", Q, 100))
    assert res.remaining == {}
    assert time.monotonic() - t < 2
