"""
点击分析：用 Redis HyperLogLog 统计短链接的独立访客数(去重点击量)

按天分 key：hll:{短码}:{YYYYMMDD}（UTC 日期），每个 key 保留 31 天。
统计“近 30 天 UV”时，用 PFCOUNT 一次传入最近 30 天的 key：
Redis 会先把这些 HLL 合并（取并集）再估算，所以同一个访客在多天出现只算一次。
不能把每天的 UV 直接相加——那样同一个人每天都来会被算 30 次。

HLL 是 UV 数据的唯一来源（ClickEvent 表预留未接入），所以 key 必须有 TTL：
原来一个短码一个 key、永不过期，统计的是“全部历史”，而且内存只增不减。
"""

import logging
from datetime import datetime, timedelta

from redis.exceptions import RedisError

from app.cache import redis_client
from app.redis_guard import guarded_redis
from app.models import utc_now

logger = logging.getLogger(__name__)

HLL_KEY_PREFIX = "hll:"
UV_WINDOW_DAYS = 30
# 比统计窗口多留 1 天，作为跨日缓冲：今天写入的 key，30 天后仍在窗口内时不能已经过期
HLL_DAY_KEY_TTL_SECONDS = (UV_WINDOW_DAYS + 1) * 24 * 3600


def day_key(short_code: str, day: datetime) -> str:
    return f"{HLL_KEY_PREFIX}{short_code}:{day.strftime('%Y%m%d')}"


def window_keys(short_code: str, now: datetime) -> list[str]:
    """今天以及之前 29 天，共 30 个按天的 key（UTC）"""
    return [day_key(short_code, now - timedelta(days=i)) for i in range(UV_WINDOW_DAYS)]


async def record_click(short_code: str, visitor_id: str) -> None:
    """
    记录一次点击，visitor_id用来判断是否为同一人(比如客户端IP)。

    统计是附属功能：Redis 出错时只记日志、丢掉这一次点击，不影响跳转。
    跳转接口通过 BackgroundTasks 在响应发出之后才调用它，所以这里两次往返不影响跳转耗时。
    """
    key = day_key(short_code, utc_now())
    try:
        async with guarded_redis("pfadd"):
            await redis_client.pfadd(key, visitor_id)
        async with guarded_redis("expire"):
            await redis_client.expire(key, HLL_DAY_KEY_TTL_SECONDS)
    except RedisError as e:
        logger.warning("record_click failed, click dropped: %r", e)


async def get_unique_visitor_count(short_code: str) -> int:
    """近 30 天的独立访客数估算值（多个 key 取并集后估算，误差约 0.81%）"""
    async with guarded_redis("pfcount"):
        return await redis_client.pfcount(*window_keys(short_code, utc_now()))
