"""
测试链接有效期和缓存 TTL（#2）
- 创建时可以设置 expires_in_seconds，范围 1 秒 ~ 10 年
- 过期的链接返回 410
- 缓存 TTL = min(24 小时 + 0~10% 抖动, 链接剩余寿命)
"""

from datetime import datetime, timedelta, timezone

import pytest

import app.models as models_module
from app.cache import CACHE_KEY_PREFIX, CACHE_TTL_JITTER_RATIO, CACHE_TTL_SECONDS, GONE_MARKER
from app.main import MAX_EXPIRES_IN_SECONDS

MAX_JITTERED_TTL = CACHE_TTL_SECONDS * (1 + CACHE_TTL_JITTER_RATIO)


async def create(client, **extra):
    response = await client.post(
        "/links", json={"long_url": "https://example.com/x", **extra}
    )
    return response


# ---------- 参数校验 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", [0, -5, MAX_EXPIRES_IN_SECONDS + 1, "abc", 1.5]
)
async def test_invalid_expires_in_seconds_is_rejected(client, value):
    response = await create(client, expires_in_seconds=value)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_link_without_expiry_never_expires(client):
    response = await create(client)
    assert response.status_code == 201
    assert response.json()["expires_at"] is None


@pytest.mark.asyncio
async def test_expires_at_is_set_from_expires_in_seconds(client):
    before = datetime.now(timezone.utc)
    response = await create(client, expires_in_seconds=3600)
    after = datetime.now(timezone.utc)

    expires_at = datetime.fromisoformat(response.json()["expires_at"])
    assert before + timedelta(seconds=3600) <= expires_at <= after + timedelta(seconds=3600)


# ---------- 缓存 TTL ----------

@pytest.mark.asyncio
async def test_cache_ttl_is_24h_plus_jitter_without_expiry(client, fake_redis):
    short_code = (await create(client)).json()["short_code"]

    ttl = await fake_redis.ttl(CACHE_KEY_PREFIX + short_code)
    assert CACHE_TTL_SECONDS - 1 <= ttl <= MAX_JITTERED_TTL


@pytest.mark.asyncio
async def test_cache_never_outlives_the_link(client, fake_redis):
    """链接还剩 100 秒，缓存的 TTL 就不能超过 100 秒"""
    short_code = (await create(client, expires_in_seconds=100)).json()["short_code"]

    ttl = await fake_redis.ttl(CACHE_KEY_PREFIX + short_code)
    assert 0 < ttl <= 100


@pytest.mark.asyncio
async def test_cache_refill_from_db_also_respects_remaining_life(client, fake_redis):
    """缓存过期后从数据库回填时，TTL 同样按剩余寿命计算"""
    short_code = (await create(client, expires_in_seconds=100)).json()["short_code"]
    await fake_redis.delete(CACHE_KEY_PREFIX + short_code)

    response = await client.get(f"/{short_code}", follow_redirects=False)
    assert response.status_code == 307

    ttl = await fake_redis.ttl(CACHE_KEY_PREFIX + short_code)
    assert 0 < ttl <= 100


# ---------- 过期后返回 410 ----------

@pytest.mark.asyncio
async def test_expired_link_returns_410(client, fake_redis, monkeypatch):
    short_code = (await create(client, expires_in_seconds=60)).json()["short_code"]

    # 缓存的 TTL 不超过 60 秒，到期时 Redis 会自己删掉；fakeredis 不会自动流逝时间，这里手动删掉
    await fake_redis.delete(CACHE_KEY_PREFIX + short_code)
    # 让“现在”变成 2 分钟以后
    future = datetime.now(timezone.utc) + timedelta(minutes=2)
    monkeypatch.setattr(models_module, "utc_now", lambda: future)

    response = await client.get(f"/{short_code}", follow_redirects=False)

    assert response.status_code == 410
    # 过期的链接不能把长链接写回缓存，只能留下“已过期”标记（#3）
    assert await fake_redis.get(CACHE_KEY_PREFIX + short_code) == GONE_MARKER


@pytest.mark.asyncio
async def test_link_still_works_before_expiry(client, fake_redis, monkeypatch):
    short_code = (await create(client, expires_in_seconds=600)).json()["short_code"]
    await fake_redis.delete(CACHE_KEY_PREFIX + short_code)

    soon = datetime.now(timezone.utc) + timedelta(minutes=5)
    monkeypatch.setattr(models_module, "utc_now", lambda: soon)

    response = await client.get(f"/{short_code}", follow_redirects=False)
    assert response.status_code == 307
