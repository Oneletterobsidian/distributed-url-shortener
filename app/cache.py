"""
Redis缓存层：封装"短码 -> 长链接"这个映射的缓存读写

缓存是加速手段，不是数据来源：Redis 出故障时，这里的函数不会抛异常，
读失败当作未命中（调用方会去查数据库），写失败直接放弃。
只捕获 RedisError，不捕获其他异常，避免把代码 bug 也吞掉。
"""

import logging
import os

import redis.asyncio as redis
from redis.exceptions import RedisError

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


async def get_cached_long_url(short_code: str) -> tuple[str | None, bool]:
    """
    查缓存，返回 (长链接, Redis 是否可用)。

    - 命中：(url, True)
    - 未命中：(None, True)
    - Redis 出错：(None, False)。调用方据此知道“刚才 Redis 已经失败了”，
      同一个请求里就不要再去回写缓存，否则要再白等一次超时。
    """
    try:
        return await redis_client.get(CACHE_KEY_PREFIX + short_code), True
    except RedisError as e:
        logger.warning("cache read failed, falling back to DB: %r", e)
        return None, False


async def set_cached_long_url(short_code: str, long_url: str) -> None:
    """写入缓存（尽力而为）：Redis 出错时只记日志，不影响调用方"""
    try:
        await redis_client.set(CACHE_KEY_PREFIX + short_code, long_url)
    except RedisError as e:
        logger.warning("cache write failed, skipped: %r", e)