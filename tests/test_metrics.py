"""
测试 Prometheus 指标（第 3 天）

指标注册在进程级的全局注册表里，会在测试之间累积，所以每个测试都比较“前后差值”。
"""

import pytest
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError, ResponseError, TimeoutError

import app.analytics as analytics_module
import app.cache as cache_module
import app.rate_limiter as rate_limiter_module


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


class FailingRedis:
    """指定的方法抛指定的异常，其余转给 fakeredis"""

    def __init__(self, real, fail, exc):
        self._real, self._fail, self._exc = real, set(fail), exc

    def __getattr__(self, name):
        attr = getattr(self._real, name)

        async def wrapper(*args, **kwargs):
            if name in self._fail:
                raise self._exc
            return await attr(*args, **kwargs)

        return wrapper


def install(monkeypatch, client):
    for module in (cache_module, rate_limiter_module, analytics_module):
        monkeypatch.setattr(module, "redis_client", client)


async def create(client, url="https://example.com/m"):
    response = await client.post("/links", json={"long_url": url})
    assert response.status_code == 201
    return response.json()["short_code"]


# ---------- /metrics 接口 ----------

@pytest.mark.asyncio
async def test_metrics_endpoint_exposes_prometheus_text(client):
    response = await client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    for name in ("http_requests_total", "cache_lookups_total", "redis_command_duration_seconds"):
        assert name in response.text


@pytest.mark.asyncio
async def test_metrics_path_is_not_treated_as_a_short_code(client):
    """'metrics' 是合法的短码格式，但必须由 /metrics 路由处理，不能去查缓存"""
    before = sum(sample("cache_lookups_total", result=r) for r in ("hit", "miss", "error"))
    await client.get("/metrics")
    after = sum(sample("cache_lookups_total", result=r) for r in ("hit", "miss", "error"))
    assert after == before


# ---------- HTTP 请求指标 ----------

@pytest.mark.asyncio
async def test_route_label_uses_template_not_real_path(client):
    """route 标签必须是模板，否则每个短码一条时间序列（标签基数爆炸）"""
    short_code = await create(client)
    labels = dict(method="GET", route="/{short_code}", status="307")
    before = sample("http_requests_total", **labels)

    await client.get(f"/{short_code}", follow_redirects=False)

    assert sample("http_requests_total", **labels) == before + 1
    assert sample("http_requests_total", method="GET", route=f"/{short_code}", status="307") == 0


@pytest.mark.asyncio
async def test_request_latency_is_recorded(client):
    labels = dict(method="POST", route="/links")
    before = sample("http_request_duration_seconds_count", **labels)

    await create(client)

    assert sample("http_request_duration_seconds_count", **labels) == before + 1


@pytest.mark.asyncio
async def test_unmatched_path_gets_a_fixed_label(client):
    before = sample("http_requests_total", method="GET", route="unmatched", status="404")
    await client.get("/a/b/c/d")
    assert sample("http_requests_total", method="GET", route="unmatched", status="404") == before + 1


# ---------- 缓存命中 ----------

@pytest.mark.asyncio
async def test_cache_hit_miss_and_marker_are_counted(client, fake_redis):
    short_code = await create(client)          # 创建时预热，第一次访问就是命中
    hit, miss, marker = (sample("cache_lookups_total", result=r)
                         for r in ("hit", "miss", "not_found_marker"))

    await client.get(f"/{short_code}", follow_redirects=False)            # 命中
    await fake_redis.delete(f"shortlink:{short_code}")
    await client.get(f"/{short_code}", follow_redirects=False)            # 未命中，回填
    await client.get("/zzzzzzzzzz", follow_redirects=False)               # 未命中，写入标记
    await client.get("/zzzzzzzzzz", follow_redirects=False)               # 命中标记

    assert sample("cache_lookups_total", result="hit") == hit + 1
    assert sample("cache_lookups_total", result="miss") == miss + 2
    assert sample("cache_lookups_total", result="not_found_marker") == marker + 1


@pytest.mark.asyncio
async def test_cache_error_is_counted_separately_from_miss(client, fake_redis, monkeypatch):
    short_code = await create(client)
    before = sample("cache_lookups_total", result="error")

    install(monkeypatch, FailingRedis(fake_redis, {"get"}, TimeoutError("slow")))
    response = await client.get(f"/{short_code}", follow_redirects=False)

    assert response.status_code == 307
    assert sample("cache_lookups_total", result="error") == before + 1


# ---------- Redis 命令 ----------

@pytest.mark.asyncio
async def test_redis_command_latency_is_recorded(client):
    before = sample("redis_command_duration_seconds_count", command="evalsha")
    await create(client)
    assert sample("redis_command_duration_seconds_count", command="evalsha") == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc, kind",
    [(TimeoutError("slow"), "timeout"), (ConnectionError("down"), "connection")],
)
async def test_redis_errors_are_classified(client, fake_redis, monkeypatch, exc, kind):
    short_code = await create(client)
    before = sample("redis_errors_total", command="get", kind=kind)

    install(monkeypatch, FailingRedis(fake_redis, {"get"}, exc))
    await client.get(f"/{short_code}", follow_redirects=False)

    assert sample("redis_errors_total", command="get", kind=kind) == before + 1


# ---------- 限流决策 ----------

@pytest.mark.asyncio
async def test_rate_limit_decisions_are_counted(client):
    allowed = sample("rate_limit_decisions_total", result="allowed")
    rejected = sample("rate_limit_decisions_total", result="rejected")

    for i in range(6):   # 容量 5：前 5 次放行，第 6 次拒绝
        await client.post("/links", json={"long_url": f"https://example.com/r{i}"})

    assert sample("rate_limit_decisions_total", result="allowed") == allowed + 5
    assert sample("rate_limit_decisions_total", result="rejected") == rejected + 1


@pytest.mark.asyncio
async def test_fail_open_is_counted(client, fake_redis, monkeypatch):
    before = sample("rate_limit_decisions_total", result="fail_open")
    errors = sample("redis_errors_total", command="evalsha", kind="connection")

    install(monkeypatch, FailingRedis(fake_redis, {"evalsha", "script_load"}, ConnectionError("down")))
    response = await client.post("/links", json={"long_url": "https://example.com/fo"})

    assert response.status_code == 201
    assert sample("rate_limit_decisions_total", result="fail_open") == before + 1
    assert sample("redis_errors_total", command="evalsha", kind="connection") == errors + 1


@pytest.mark.asyncio
async def test_command_error_is_classified_as_response(client, fake_redis, monkeypatch):
    """脚本出错（ResponseError）记为 response 类错误，而且不放行"""
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    before = sample("redis_errors_total", command="evalsha", kind="response")
    fail_open = sample("rate_limit_decisions_total", result="fail_open")
    install(monkeypatch, FailingRedis(fake_redis, {"evalsha"}, ResponseError("script bug")))

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw:
        response = await raw.post("/links", json={"long_url": "https://example.com/rb"})

    assert response.status_code == 500
    assert sample("redis_errors_total", command="evalsha", kind="response") == before + 1
    assert sample("rate_limit_decisions_total", result="fail_open") == fail_open
