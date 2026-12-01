"""
测试限流模块——用fakeredis代替真实Redis，验证令牌桶逻辑本身对不对
"""

import asyncio
import time as _time

import pytest

import app.rate_limiter as rate_limiter_module


@pytest.mark.asyncio
async def test_allows_requests_within_capacity(fake_redis, monkeypatch):
    """在桶容量范围内的请求，应该都被允许"""
    # 猴子补丁：把rate_limiter模块里的redis_client，临时换成fake_redis
    monkeypatch.setattr(rate_limiter_module, "redis_client", fake_redis)

    for _ in range(5):  # capacity=5
        allowed = await rate_limiter_module.is_allowed(
            "test-bucket", capacity=5, refill_rate=1
        )
        assert allowed is True


@pytest.mark.asyncio
async def test_rejects_requests_beyond_capacity(fake_redis, monkeypatch):
    """超过桶容量的突发请求，应该被拒绝"""
    monkeypatch.setattr(rate_limiter_module, "redis_client", fake_redis)

    # 先把5个令牌全部用完
    for _ in range(5):
        await rate_limiter_module.is_allowed("test-bucket-2", capacity=5, refill_rate=1)

    # 第6个请求，紧接着发生(几乎没有时间间隔，令牌来不及回血)
    allowed = await rate_limiter_module.is_allowed(
        "test-bucket-2", capacity=5, refill_rate=1
    )
    assert allowed is False


@pytest.mark.asyncio
async def test_tokens_refill_over_time(fake_redis, monkeypatch):
    """令牌用完后，等待一段时间会按速率补回来（惰性补充）"""
    monkeypatch.setattr(rate_limiter_module, "redis_client", fake_redis)

    # 每秒补 10 个，测试只需要等很短的时间
    for _ in range(2):
        assert await rate_limiter_module.is_allowed("refill", capacity=2, refill_rate=10)
    assert await rate_limiter_module.is_allowed("refill", capacity=2, refill_rate=10) is False

    await asyncio.sleep(0.25)   # 0.25 秒 × 10 个/秒 = 2.5 个，至少补回 1 个

    assert await rate_limiter_module.is_allowed("refill", capacity=2, refill_rate=10) is True


@pytest.mark.asyncio
async def test_refill_never_exceeds_capacity(fake_redis, monkeypatch):
    """闲置很久，桶里最多也只有 capacity 个令牌，突发上限不会因为闲置而变大"""
    monkeypatch.setattr(rate_limiter_module, "redis_client", fake_redis)

    assert await rate_limiter_module.is_allowed("cap", capacity=2, refill_rate=100)
    await asyncio.sleep(0.2)    # 理论上能补 20 个，但上限是 2

    results = [
        await rate_limiter_module.is_allowed("cap", capacity=2, refill_rate=100)
        for _ in range(3)
    ]
    assert results == [True, True, False]


@pytest.mark.asyncio
async def test_app_clock_skew_does_not_refill_tokens(fake_redis, monkeypatch):
    """
    N3：时间由 Redis 提供。即使应用服务器的时钟快了 1 小时，
    也不会凭空补令牌（旧代码由应用传入时间，这里会被放行）。
    """
    monkeypatch.setattr(rate_limiter_module, "redis_client", fake_redis)

    for _ in range(5):
        await rate_limiter_module.is_allowed("skew", capacity=5, refill_rate=1)

    class SkewedClock:
        @staticmethod
        def time():
            return _time.time() + 3600

    # 新代码根本不读应用时钟，所以这里不存在 time 属性也没关系
    monkeypatch.setattr(rate_limiter_module, "time", SkewedClock, raising=False)

    assert await rate_limiter_module.is_allowed("skew", capacity=5, refill_rate=1) is False