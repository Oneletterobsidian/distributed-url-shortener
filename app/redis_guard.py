"""
所有 Redis 调用的统一入口：熔断器 + 指标。

用法：
    async with guarded_redis("get"):
        value = await redis_client.get(key)

- 熔断器打开时，在真正访问 Redis 之前就抛出 CircuitOpenError。
  它是 redis 的 ConnectionError 的子类，所以调用方现有的降级逻辑（读缓存当未命中、
  限流 Fail-Open、记点击失败只记日志）不用改，直接生效，而且不再白等 100ms 的超时。
- 被熔断拒绝的调用记为 redis_errors_total{kind="circuit_open"}，
  这样熔断期间“Redis 失败比例”仍然接近 100%，告警不会因为熔断而误以为恢复了。
"""

import time
from contextlib import asynccontextmanager

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.circuit_breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker
from app.metrics import REDIS_CIRCUIT_STATE, REDIS_ERRORS, REDIS_LATENCY, redis_error_kind

STATE_VALUE = {CLOSED: 0, OPEN: 1, HALF_OPEN: 2}

# 每个 api 实例（进程）一个熔断器，各自独立判断
redis_breaker = CircuitBreaker("redis")


class CircuitOpenError(RedisConnectionError):
    """熔断器打开，本次调用没有访问 Redis"""


def _publish_state() -> None:
    REDIS_CIRCUIT_STATE.set(STATE_VALUE[redis_breaker.state])


@asynccontextmanager
async def guarded_redis(command: str):
    if not redis_breaker.allow():
        REDIS_ERRORS.labels(command=command, kind="circuit_open").inc()
        REDIS_LATENCY.labels(command=command).observe(0.0)
        _publish_state()
        raise CircuitOpenError(f"circuit open, skipped redis {command}")

    start = time.perf_counter()
    try:
        yield
    except (RedisConnectionError, RedisTimeoutError) as e:
        REDIS_ERRORS.labels(command=command, kind=redis_error_kind(e)).inc()
        redis_breaker.record_failure()
        raise
    except RedisError as e:
        # 命令本身出错（如脚本 bug）：Redis 是正常回复的，对熔断器来说算成功
        REDIS_ERRORS.labels(command=command, kind=redis_error_kind(e)).inc()
        redis_breaker.record_success()
        raise
    else:
        redis_breaker.record_success()
    finally:
        REDIS_LATENCY.labels(command=command).observe(time.perf_counter() - start)
        _publish_state()
