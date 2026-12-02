"""
Redis缓存层：封装"短码 -> 长链接"这个映射的缓存读写

缓存是加速手段，不是数据来源：Redis 出故障时，这里的函数不会抛异常，
读失败当作未命中（调用方会去查数据库），写失败直接放弃。
只捕获 RedisError，不捕获其他异常，避免把代码 bug 也吞掉。
"""

import logging
import math
import os
import random
from datetime import datetime

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.redis_guard import guarded_redis
from app.models import as_utc

logger = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

# 超时：Redis 正常响应不到 1ms，这里留几十倍余量。
# 不设的话 redis-py 默认无限等待，Redis 变慢或不可达时请求会一直挂着、越积越多。
# 也不能设得太短：网络抖动、RDB 持久化 fork 时的短暂卡顿会被误判为故障。
# 初始值，第 3 天用监控里 Redis 调用的实际 P99 校准。
REDIS_SOCKET_TIMEOUT = 0.05          # 等待单个命令响应：50ms
REDIS_SOCKET_CONNECT_TIMEOUT = 0.1   # 建立连接（含域名解析）：100ms

redis_client = redis.from_url(
    REDIS_URL,
    decode_responses=True,
    socket_timeout=REDIS_SOCKET_TIMEOUT,
    socket_connect_timeout=REDIS_SOCKET_CONNECT_TIMEOUT,
)

# 缓存key的前缀，避免跟未来其他功能(比如限流、点击统计)用到的key搞混
CACHE_KEY_PREFIX = "shortlink:"

# 缓存 TTL 的两个作用：控制内存；给缓存和数据库的一致性兜底（不一致最多持续一个 TTL）。
CACHE_TTL_SECONDS = 24 * 3600
# 随机抖动：同一批写入的缓存不在同一时刻过期，避免缓存雪崩。
CACHE_TTL_JITTER_RATIO = 0.1

# 空值缓存（防缓存穿透）：查过数据库、确认“不存在”或“已过期”后，在同一个 key 上存一个标记。
# 长链接只能是 http/https 网址（见 CreateLinkRequest 的校验），所以标记不可能和真实数据撞上。
NOT_FOUND_MARKER = "__NOT_FOUND__"
GONE_MARKER = "__GONE__"
# 标记的 TTL 要短：
# 1. 不存在的短码有无限多个，TTL 长了会被大量垃圾 key 撑爆内存；
# 2. “不存在”可能变成“存在”（短码可以预测，可能先被访问、后被创建）。
NEGATIVE_CACHE_TTL_SECONDS = 60


def cache_ttl_seconds(expires_at: datetime | None, now: datetime) -> int | None:
    """
    这条链接在缓存里应该存活多少秒。

    取“24 小时 + 0~10% 随机抖动”和“链接剩余寿命”中较小的那个，
    保证缓存里的副本不会比链接本身活得久，否则链接过期后仍能从缓存跳转。
    剩余寿命不到 1 秒（或已经过期）时返回 None，表示不要缓存。
    """
    ttl = CACHE_TTL_SECONDS + random.randint(0, int(CACHE_TTL_SECONDS * CACHE_TTL_JITTER_RATIO))
    if expires_at is None:
        return ttl

    # 向下取整：宁可让缓存早一点点过期，也不能比链接晚
    remaining = math.floor((as_utc(expires_at) - now).total_seconds())
    if remaining < 1:
        return None
    return min(ttl, remaining)


async def get_cached_long_url(short_code: str) -> tuple[str | None, bool]:
    """
    查缓存，返回 (长链接, Redis 是否可用)。

    - 命中：(url, True)
    - 未命中：(None, True)
    - Redis 出错：(None, False)。调用方据此知道“刚才 Redis 已经失败了”，
      同一个请求里就不要再去回写缓存，否则要再白等一次超时。
    """
    try:
        async with guarded_redis("get"):
            value = await redis_client.get(CACHE_KEY_PREFIX + short_code)
        return value, True
    except RedisError as e:
        logger.warning("cache read failed, falling back to DB: %r", e)
        return None, False


async def set_negative_cache(short_code: str, marker: str) -> None:
    """缓存“不存在 / 已过期”的查询结果（尽力而为），TTL 60 秒"""
    await set_cached_long_url(short_code, marker, NEGATIVE_CACHE_TTL_SECONDS)


async def set_cached_long_url(short_code: str, long_url: str, ttl_seconds: int) -> None:
    """写入缓存（尽力而为），带过期时间：Redis 出错时只记日志，不影响调用方"""
    try:
        async with guarded_redis("set"):
            await redis_client.set(CACHE_KEY_PREFIX + short_code, long_url, ex=ttl_seconds)
    except RedisError as e:
        logger.warning("cache write failed, skipped: %r", e)