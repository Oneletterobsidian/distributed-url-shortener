"""
测试熔断器（故障注入后的修复）

单元测试用可以“快进”的假时钟；集成测试用一直抛连接错误的假 Redis，
验证熔断后请求不再访问 Redis，而且仍然走原来的降级逻辑。
"""

import pytest
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError, ResponseError

import app.analytics as analytics_module
import app.cache as cache_module
import app.rate_limiter as rate_limiter_module
from app.circuit_breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker
from app.redis_guard import redis_breaker


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make(clock, **kw):
    params = dict(failure_ratio=0.5, min_calls=10, window_seconds=10, open_seconds=5, clock=clock)
    params.update(kw)
    return CircuitBreaker("test", **params)


# ---------- 状态机 ----------

def test_stays_closed_below_min_calls():
    """样本太少不判断：9 次全失败也不熔断"""
    b = make(FakeClock())
    for _ in range(9):
        b.record_failure()
    assert b.state == CLOSED


def test_opens_when_failure_ratio_reached():
    b = make(FakeClock())
    for _ in range(5):
        b.record_success()
    for _ in range(5):
        b.record_failure()      # 10 次里失败 5 次 = 50%
    assert b.state == OPEN
    assert b.allow() is False


def test_low_failure_ratio_does_not_open():
    """灰色故障那种几个百分点的失败率不会熔断（故障注入 S3 实测约 3.6%）"""
    b = make(FakeClock())
    for i in range(100):
        b.record_failure() if i % 25 == 0 else b.record_success()   # 4%
    assert b.state == CLOSED


def test_old_failures_slide_out_of_the_window():
    clock = FakeClock()
    b = make(clock)
    for _ in range(9):
        b.record_failure()
    clock.advance(11)           # 超出 10 秒窗口
    b.record_failure()
    assert b.state == CLOSED


def test_half_open_after_open_seconds_allows_one_probe():
    clock = FakeClock()
    b = make(clock)
    for _ in range(10):
        b.record_failure()
    assert b.allow() is False
    clock.advance(5)
    assert b.allow() is True     # 放 1 个试探请求
    assert b.state == HALF_OPEN
    assert b.allow() is False    # 试探还没结束，其他请求继续被拒绝


def test_successful_probe_closes():
    clock = FakeClock()
    b = make(clock)
    for _ in range(10):
        b.record_failure()
    clock.advance(5)
    b.allow()
    b.record_success()
    assert b.state == CLOSED
    assert b.allow() is True


def test_failed_probe_reopens():
    clock = FakeClock()
    b = make(clock)
    for _ in range(10):
        b.record_failure()
    clock.advance(5)
    b.allow()
    b.record_failure()
    assert b.state == OPEN
    assert b.allow() is False
    clock.advance(5)
    assert b.allow() is True     # 再过 5 秒又可以试探


def test_stuck_probe_is_replaced_after_open_seconds():
    """试探请求没有结果（比如被取消），不能永远卡在半开"""
    clock = FakeClock()
    b = make(clock)
    for _ in range(10):
        b.record_failure()
    clock.advance(5)
    assert b.allow() is True
    clock.advance(5)
    assert b.allow() is True


# ---------- 接入应用后 ----------

class CountingDeadRedis:
    """所有命令都抛连接错误，并记录真正被调用了多少次"""

    def __init__(self, real):
        self._real = real
        self.calls = 0

    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            self.calls += 1
            raise ConnectionError("down")

        return fail


def install(monkeypatch, client):
    for module in (cache_module, rate_limiter_module, analytics_module):
        monkeypatch.setattr(module, "redis_client", client)


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.mark.asyncio
async def test_open_circuit_stops_calling_redis_but_still_degrades(client, fake_redis, monkeypatch):
    created = await client.post("/links", json={"long_url": "https://example.com/cb"})
    short_code = created.json()["short_code"]

    dead = CountingDeadRedis(fake_redis)
    install(monkeypatch, dead)

    # 每次跳转读缓存失败 1 次；20 次之后达到最少调用次数且失败率 100%，熔断
    for _ in range(redis_breaker.min_calls):
        assert (await client.get(f"/{short_code}", follow_redirects=False)).status_code == 307
    assert redis_breaker.state == OPEN
    calls_when_opened = dead.calls
    skipped_before = sample("redis_errors_total", command="get", kind="circuit_open")

    # 熔断后：照常 307（走数据库），但完全不再访问 Redis
    for _ in range(10):
        response = await client.get(f"/{short_code}", follow_redirects=False)
        assert response.status_code == 307
    assert dead.calls == calls_when_opened
    assert sample("redis_errors_total", command="get", kind="circuit_open") == skipped_before + 10


@pytest.mark.asyncio
async def test_open_circuit_fails_open_for_create(client, fake_redis, monkeypatch):
    install(monkeypatch, CountingDeadRedis(fake_redis))
    for _ in range(redis_breaker.min_calls):
        redis_breaker.record_failure()
    assert redis_breaker.state == OPEN

    before = sample("rate_limit_decisions_total", result="fail_open")
    response = await client.post("/links", json={"long_url": "https://example.com/cb2"})

    assert response.status_code == 201
    assert sample("rate_limit_decisions_total", result="fail_open") == before + 1


@pytest.mark.asyncio
async def test_command_errors_do_not_open_the_circuit(client, fake_redis, monkeypatch):
    """脚本出错说明 Redis 回复了，不算熔断器的失败"""

    class ScriptBug:
        def __getattr__(self, name):
            attr = getattr(fake_redis, name)

            async def wrapper(*args, **kwargs):
                if name == "evalsha":
                    raise ResponseError("script bug")
                return await attr(*args, **kwargs)

            return wrapper

    from httpx import ASGITransport, AsyncClient
    from app.main import app

    install(monkeypatch, ScriptBug())
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw:
        for i in range(redis_breaker.min_calls + 5):
            await raw.post("/links", json={"long_url": f"https://example.com/sb{i}"})

    assert redis_breaker.state == CLOSED


@pytest.mark.asyncio
async def test_circuit_state_gauge_is_exported(client, fake_redis, monkeypatch):
    install(monkeypatch, CountingDeadRedis(fake_redis))
    for _ in range(redis_breaker.min_calls):
        await client.get("/zzzzzzzzzz", follow_redirects=False)
    assert sample("redis_circuit_state") == 1.0
