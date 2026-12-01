"""
测试 Redis 故障时的降级行为（P0：#4、#6、#9、N1）

用 FlakyRedis 包住 fakeredis：指定的方法一被调用就抛出指定的异常，
其余方法照常转给 fakeredis。同时记录每次调用，方便断言“有没有再去碰 Redis”。
"""

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError, ResponseError, TimeoutError

import app.analytics as analytics_module
import app.cache as cache_module
import app.rate_limiter as rate_limiter_module
from app.main import app

ALL_METHODS = ("get", "set", "pfadd", "pfcount", "evalsha", "script_load")


class FlakyRedis:
    def __init__(self, real, fail_methods, exc):
        self._real = real
        self._fail = set(fail_methods)
        self._exc = exc
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if not callable(attr):
            return attr

        async def wrapper(*args, **kwargs):
            self.calls.append(name)
            if name in self._fail:
                raise self._exc
            return await attr(*args, **kwargs)

        return wrapper


def install(monkeypatch, redis_client):
    """把三个模块里的 redis_client 都换成指定的客户端"""
    for module in (cache_module, rate_limiter_module, analytics_module):
        monkeypatch.setattr(module, "redis_client", redis_client)


async def create_link(client, long_url="https://www.anthropic.com"):
    response = await client.post("/links", json={"long_url": long_url})
    assert response.status_code == 201
    return response.json()["short_code"]


# ---------- 跳转（#4）----------

@pytest.mark.asyncio
async def test_redirect_falls_back_to_db_when_redis_down(client, fake_redis, monkeypatch):
    """Redis 连不上时，存在的短链照样跳转（走数据库）"""
    short_code = await create_link(client)

    install(monkeypatch, FlakyRedis(fake_redis, ALL_METHODS, ConnectionError("down")))
    response = await client.get(f"/{short_code}", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "https://www.anthropic.com"


@pytest.mark.asyncio
async def test_redirect_missing_code_is_404_when_redis_down(client, fake_redis, monkeypatch):
    """Redis 连不上时，不存在的短码仍然是 404，而不是 500"""
    install(monkeypatch, FlakyRedis(fake_redis, ALL_METHODS, TimeoutError("slow")))
    response = await client.get("/doesNotExist", follow_redirects=False)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_redirect_does_not_touch_redis_again_after_read_failed(
    client, fake_redis, monkeypatch
):
    """读缓存已经失败的请求，不再回写缓存、不再记点击（避免白等第二次超时）"""
    short_code = await create_link(client)

    flaky = FlakyRedis(fake_redis, ALL_METHODS, TimeoutError("slow"))
    install(monkeypatch, flaky)
    await client.get(f"/{short_code}", follow_redirects=False)

    assert flaky.calls == ["get"]


@pytest.mark.asyncio
async def test_click_failure_does_not_break_redirect(client, fake_redis, monkeypatch):
    """缓存正常、只有记点击失败时，跳转不受影响"""
    short_code = await create_link(client)

    install(monkeypatch, FlakyRedis(fake_redis, ["pfadd"], ConnectionError("down")))
    response = await client.get(f"/{short_code}", follow_redirects=False)

    assert response.status_code == 307


@pytest.mark.asyncio
async def test_click_is_recorded_in_background(client):
    """Redis 正常时，后台任务确实记下了点击"""
    short_code = await create_link(client)

    await client.get(f"/{short_code}", follow_redirects=False)
    stats = await client.get(f"/links/{short_code}/stats")

    assert stats.json()["unique_visitors_30d"] == 1


# ---------- 创建（#9、N1）----------

@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [ConnectionError("down"), TimeoutError("slow")])
async def test_create_fails_open_when_redis_unreachable(client, fake_redis, monkeypatch, exc):
    """限流器连不上或超时：放行，创建成功，并且不再去写缓存"""
    flaky = FlakyRedis(fake_redis, ALL_METHODS, exc)
    install(monkeypatch, flaky)

    response = await client.post("/links", json={"long_url": "https://example.com/a"})

    assert response.status_code == 201
    assert flaky.calls == ["evalsha"]


@pytest.mark.asyncio
async def test_link_created_during_outage_redirects_after_recovery(
    client, fake_redis, monkeypatch
):
    """宕机期间创建的链接没进缓存，恢复后第一次访问从数据库读取"""
    install(monkeypatch, FlakyRedis(fake_redis, ALL_METHODS, ConnectionError("down")))
    short_code = await create_link(client, "https://example.com/during-outage")

    install(monkeypatch, fake_redis)  # Redis 恢复
    response = await client.get(f"/{short_code}", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "https://example.com/during-outage"


@pytest.mark.asyncio
async def test_create_does_not_fail_open_on_redis_command_error(
    client, fake_redis, monkeypatch
):
    """
    命令本身出错（比如 Lua 脚本 bug）不是“Redis 不可用”，不能放行，
    要返回 500 让问题暴露出来，否则限流器会悄悄失效。
    """
    install(monkeypatch, FlakyRedis(fake_redis, ["evalsha"], ResponseError("script bug")))

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw_client:
        response = await raw_client.post("/links", json={"long_url": "https://example.com/b"})

    assert response.status_code == 500
