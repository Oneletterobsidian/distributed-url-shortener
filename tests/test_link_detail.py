"""
测试短链接详情接口 GET /links/{short_code}（#13）
- 创建接口的 Location 头指向这里
- 直接查数据库、不走缓存
- 已过期的链接照常返回 200，并标记 is_expired
"""

from datetime import datetime, timedelta, timezone

import pytest
from redis.exceptions import ConnectionError

import app.analytics as analytics_module
import app.cache as cache_module
import app.models as models_module
import app.rate_limiter as rate_limiter_module
from app.cache import CACHE_KEY_PREFIX
from app.main import PUBLIC_BASE_URL


async def create(client, **extra):
    response = await client.post("/links", json={"long_url": "https://example.com/d", **extra})
    assert response.status_code == 201
    return response


@pytest.mark.asyncio
async def test_location_header_points_to_working_detail_endpoint(client):
    created = await create(client)
    short_code = created.json()["short_code"]

    detail = await client.get(created.headers["location"])

    assert detail.status_code == 200
    data = detail.json()
    assert data["short_code"] == short_code
    assert data["short_url"] == f"{PUBLIC_BASE_URL}/{short_code}"
    assert data["long_url"] == "https://example.com/d"
    assert data["expires_at"] is None
    assert data["is_expired"] is False
    # created_at 是带时区的 ISO 时间，并且就是刚才
    created_at = datetime.fromisoformat(data["created_at"])
    assert abs(datetime.now(timezone.utc) - created_at) < timedelta(minutes=1)
    # 内部信息不暴露
    assert "created_by_instance" not in data


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["zzzzzzzzzz", "bad-code!", "a" * 12])
async def test_unknown_or_malformed_code_is_404(client, code):
    response = await client.get(f"/links/{code}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_expired_link_detail_is_200_with_is_expired(client, fake_redis, monkeypatch):
    short_code = (await create(client, expires_in_seconds=60)).json()["short_code"]

    future = datetime.now(timezone.utc) + timedelta(minutes=2)
    monkeypatch.setattr(models_module, "utc_now", lambda: future)

    detail = await client.get(f"/links/{short_code}")
    assert detail.status_code == 200
    assert detail.json()["is_expired"] is True
    assert detail.json()["expires_at"] is not None

    # 同一个链接，跳转接口返回 410：“不能跳转”是跳转接口的语义。
    # 缓存 TTL 不超过 60 秒，真实环境里到期会自己消失；fakeredis 不会随“拨快的时间”过期，这里手动删掉
    await fake_redis.delete(CACHE_KEY_PREFIX + short_code)
    redirect = await client.get(f"/{short_code}", follow_redirects=False)
    assert redirect.status_code == 410


class DeadRedis:
    """任何调用都抛连接错误"""

    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise ConnectionError("down")

        return fail


@pytest.mark.asyncio
async def test_detail_reads_db_only_and_works_without_redis(client, monkeypatch):
    """详情接口直接查数据库：Redis 不可用也能正常返回"""
    short_code = (await create(client)).json()["short_code"]

    for module in (cache_module, rate_limiter_module, analytics_module):
        monkeypatch.setattr(module, "redis_client", DeadRedis())

    detail = await client.get(f"/links/{short_code}")
    assert detail.status_code == 200


@pytest.mark.asyncio
async def test_viewing_detail_does_not_count_as_a_click(client):
    """查看详情不是访问短链，不应计入 UV"""
    short_code = (await create(client)).json()["short_code"]

    await client.get(f"/links/{short_code}")
    stats = await client.get(f"/links/{short_code}/stats")

    assert stats.json()["unique_visitors_30d"] == 0
