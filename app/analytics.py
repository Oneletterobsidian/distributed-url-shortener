"""
点击分析：用 Redis HyperLogLog 统计短链接的独立访客数(去重点击量)
"""

import logging

from redis.exceptions import RedisError

from app.cache import redis_client

logger = logging.getLogger(__name__)

HLL_KEY_PREFIX = "hll:"


async def record_click(short_code: str, visitor_id: str) -> None:
    """
    记录一次点击，visitor_id用来判断是否为同一人(比如客户端IP)。

    统计是附属功能：Redis 出错时只记日志、丢掉这一次点击，不影响跳转。
    跳转接口通过 BackgroundTasks 在响应发出之后才调用它。
    """
    try:
        await redis_client.pfadd(HLL_KEY_PREFIX + short_code, visitor_id)
    except RedisError as e:
        logger.warning("record_click failed, click dropped: %r", e)


async def get_unique_visitor_count(short_code: str) -> int:
    """获取某个短链接的独立访客数估算值"""
    return await redis_client.pfcount(HLL_KEY_PREFIX + short_code)
