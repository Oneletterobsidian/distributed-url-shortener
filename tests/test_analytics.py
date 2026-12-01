"""
测试近 30 天 UV（#7）：HLL 按天分 key，查询时多个 key 取并集
"""

from datetime import datetime, timedelta, timezone

import pytest

import app.analytics as analytics_module
from app.analytics import (
    HLL_DAY_KEY_TTL_SECONDS,
    UV_WINDOW_DAYS,
    day_key,
    get_unique_visitor_count,
    record_click,
)

TODAY = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def clock(fake_redis, monkeypatch):
    """可以拨动的“现在”，并把 analytics 模块接到 fakeredis 上"""
    monkeypatch.setattr(analytics_module, "redis_client", fake_redis)
    state = {"now": TODAY}
    monkeypatch.setattr(analytics_module, "utc_now", lambda: state["now"])

    def set_day(days_ago: int):
        state["now"] = TODAY - timedelta(days=days_ago)

    return set_day


@pytest.mark.asyncio
async def test_key_is_per_short_code_per_utc_day(clock, fake_redis):
    await record_click("abc123", "1.1.1.1")

    assert await fake_redis.exists("hll:abc123:20261201") == 1
    assert day_key("abc123", TODAY) == "hll:abc123:20261201"


@pytest.mark.asyncio
async def test_day_key_has_31_day_ttl(clock, fake_redis):
    await record_click("abc123", "1.1.1.1")

    ttl = await fake_redis.ttl("hll:abc123:20261201")
    assert HLL_DAY_KEY_TTL_SECONDS - 5 <= ttl <= HLL_DAY_KEY_TTL_SECONDS == 31 * 86400


@pytest.mark.asyncio
async def test_same_visitor_on_many_days_counts_once(clock):
    """同一个人连续 3 天来访：UV 是 1，而不是把每天的 UV 相加得到 3"""
    for days_ago in (2, 1, 0):
        clock(days_ago)
        await record_click("abc123", "1.1.1.1")

    clock(0)
    assert await get_unique_visitor_count("abc123") == 1


@pytest.mark.asyncio
async def test_different_visitors_on_different_days_are_all_counted(clock):
    for days_ago, ip in [(5, "1.1.1.1"), (3, "2.2.2.2"), (0, "3.3.3.3")]:
        clock(days_ago)
        await record_click("abc123", ip)

    clock(0)
    assert await get_unique_visitor_count("abc123") == 3


@pytest.mark.asyncio
async def test_window_is_today_plus_previous_29_days(clock):
    """第 29 天前的访问还在窗口内，第 30 天前的已经不在"""
    clock(UV_WINDOW_DAYS - 1)          # 29 天前：在窗口内
    await record_click("abc123", "inside")
    clock(UV_WINDOW_DAYS)              # 30 天前：窗口外
    await record_click("abc123", "outside")

    clock(0)
    assert await get_unique_visitor_count("abc123") == 1


@pytest.mark.asyncio
async def test_short_codes_are_counted_separately(clock):
    await record_click("aaa", "1.1.1.1")
    await record_click("bbb", "2.2.2.2")
    await record_click("bbb", "3.3.3.3")

    assert await get_unique_visitor_count("aaa") == 1
    assert await get_unique_visitor_count("bbb") == 2


@pytest.mark.asyncio
async def test_stats_endpoint_reports_30_day_window(client):
    created = await client.post("/links", json={"long_url": "https://example.com/s"})
    short_code = created.json()["short_code"]
    await client.get(f"/{short_code}", follow_redirects=False)

    stats = (await client.get(f"/links/{short_code}/stats")).json()

    assert stats == {"short_code": short_code, "unique_visitors_30d": 1, "window_days": 30}
