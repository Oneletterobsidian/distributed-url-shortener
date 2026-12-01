"""
测试缓存穿透的防护（#3）
- 查不到 / 已过期的短码，缓存一个 60 秒的标记，同一个短码再来不再查数据库
- 格式不对的短码直接 404，既不查缓存也不查数据库
"""

from datetime import datetime, timedelta, timezone

import pytest

import app.analytics as analytics_module
import app.cache as cache_module
import app.main as main_module
import app.models as models_module
import app.rate_limiter as rate_limiter_module
from app.cache import (
    CACHE_KEY_PREFIX,
    GONE_MARKER,
    NEGATIVE_CACHE_TTL_SECONDS,
    NOT_FOUND_MARKER,
)
from app.models import ShortLink
from app.snowflake import MAX_SHORT_CODE_LENGTH, base62_encode, is_valid_short_code

MISSING_CODE = "zzzzzzzzzz"   # 格式合法，但数据库里没有


async def insert_link(db, short_code, long_url="https://example.com/late", expires_at=None):
    db.add(ShortLink(short_code=short_code, long_url=long_url, expires_at=expires_at))
    await db.commit()


# ---------- 不存在：NOT_FOUND 标记 ----------

@pytest.mark.asyncio
async def test_missing_code_caches_not_found_marker_for_60s(client, fake_redis):
    response = await client.get(f"/{MISSING_CODE}", follow_redirects=False)
    assert response.status_code == 404

    key = CACHE_KEY_PREFIX + MISSING_CODE
    assert await fake_redis.get(key) == NOT_FOUND_MARKER
    assert 0 < await fake_redis.ttl(key) <= NEGATIVE_CACHE_TTL_SECONDS


@pytest.mark.asyncio
async def test_second_request_is_answered_from_marker_without_db(
    client, fake_redis, test_db_session
):
    """第一次 404 之后，即使数据库里出现了这个短码，60 秒内仍由标记直接回答，说明没有再查库"""
    await client.get(f"/{MISSING_CODE}", follow_redirects=False)
    await insert_link(test_db_session, MISSING_CODE)

    response = await client.get(f"/{MISSING_CODE}", follow_redirects=False)
    assert response.status_code == 404

    # 标记过期后（这里手动删掉），就能查到数据库里的新链接了
    await fake_redis.delete(CACHE_KEY_PREFIX + MISSING_CODE)
    response = await client.get(f"/{MISSING_CODE}", follow_redirects=False)
    assert response.status_code == 307


@pytest.mark.asyncio
async def test_creating_a_link_overwrites_its_not_found_marker(client, monkeypatch):
    """短码可以预测：先被访问（留下标记）、后被创建时，创建时的预热会覆盖掉标记"""
    fixed_id = 123_456_789_012
    monkeypatch.setattr(main_module.snowflake_generator, "next_id", lambda: fixed_id)
    short_code = base62_encode(fixed_id)

    assert (await client.get(f"/{short_code}", follow_redirects=False)).status_code == 404

    created = await client.post("/links", json={"long_url": "https://example.com/new"})
    assert created.json()["short_code"] == short_code

    response = await client.get(f"/{short_code}", follow_redirects=False)
    assert response.status_code == 307


# ---------- 已过期：GONE 标记 ----------

@pytest.mark.asyncio
async def test_expired_link_caches_gone_marker(client, fake_redis, test_db_session, monkeypatch):
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    await insert_link(test_db_session, "expiredCode", expires_at=past)

    assert (await client.get("/expiredCode", follow_redirects=False)).status_code == 410

    key = CACHE_KEY_PREFIX + "expiredCode"
    assert await fake_redis.get(key) == GONE_MARKER
    assert 0 < await fake_redis.ttl(key) <= NEGATIVE_CACHE_TTL_SECONDS

    # 第二次由标记直接回答：把数据库里的记录删掉也还是 410
    await test_db_session.delete(await test_db_session.get(ShortLink, "expiredCode"))
    await test_db_session.commit()
    assert (await client.get("/expiredCode", follow_redirects=False)).status_code == 410


# ---------- 短码格式校验 ----------

class RecordingRedis:
    """记录所有调用，用来断言“完全没有访问 Redis”"""

    def __init__(self, real):
        self._real = real
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self._real, name)

        async def wrapper(*args, **kwargs):
            self.calls.append(name)
            return await attr(*args, **kwargs)

        return wrapper


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["favicon.ico", "nonexistent-code", "abc!", "a" * (MAX_SHORT_CODE_LENGTH + 1)],
)
async def test_malformed_code_is_404_without_touching_redis(
    client, fake_redis, monkeypatch, path
):
    recorder = RecordingRedis(fake_redis)
    for module in (cache_module, rate_limiter_module, analytics_module):
        monkeypatch.setattr(module, "redis_client", recorder)

    response = await client.get(f"/{path}", follow_redirects=False)

    assert response.status_code == 404
    assert recorder.calls == []


def test_largest_snowflake_id_is_a_valid_short_code():
    largest = base62_encode((1 << 63) - 1)
    assert len(largest) == MAX_SHORT_CODE_LENGTH == 11
    assert is_valid_short_code(largest)


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [NOT_FOUND_MARKER, GONE_MARKER])
async def test_markers_cannot_be_submitted_as_long_urls(client, marker):
    """标记不可能和真实数据撞上：它们根本通不过长链接校验"""
    response = await client.post("/links", json={"long_url": marker})
    assert response.status_code == 422
