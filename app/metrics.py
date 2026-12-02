"""
Prometheus 指标：每个 api 实例在 /metrics 暴露，由 Prometheus 定时拉取（pull 模式）。

设计要点：
- route 标签用路由模板（如 "/{short_code}"），而不是真实路径（如 "/8XAcAq2Uxi"）。
  否则每个短码都会生成一条新的时间序列，Prometheus 内存会被撑爆（标签基数爆炸）。
- 延迟用直方图（Histogram）而不是 Summary：直方图的桶可以在 Prometheus 里跨实例合并后再算分位数；
  各实例自己算好的 P99 不能直接取平均。
- 每个 api 实例只有一个 uvicorn 进程，用默认的进程内注册表即可；
  如果以后改成多个 worker 进程，需要 prometheus_client 的多进程模式。
"""

import time
from contextlib import asynccontextmanager

from prometheus_client import Counter, Histogram
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP 请求数",
    ["method", "route", "status"],
)

HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "route"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

# 跳转接口读缓存的结果：hit / miss / not_found_marker / gone_marker / error
CACHE_LOOKUPS = Counter(
    "cache_lookups_total",
    "跳转时读缓存的结果",
    ["result"],
)

# Redis 单次命令耗时。桶从 0.1ms 开始、在 50ms / 100ms 附近较密，用来校准 50ms 的命令超时
REDIS_LATENCY = Histogram(
    "redis_command_duration_seconds",
    "Redis 单次命令耗时（秒），包括超时失败的调用",
    ["command"],
    buckets=(0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01,
             0.025, 0.04, 0.05, 0.075, 0.1, 0.25),
)

# kind: timeout（等不到）/ connection（连不上）/ response（命令本身出错）
REDIS_ERRORS = Counter(
    "redis_errors_total",
    "Redis 命令失败次数",
    ["command", "kind"],
)

# 创建接口的限流结果：allowed / rejected / fail_open（Redis 不可用时放行）
RATE_LIMIT_DECISIONS = Counter(
    "rate_limit_decisions_total",
    "限流器的决策",
    ["result"],
)


def redis_error_kind(error: RedisError) -> str:
    if isinstance(error, RedisTimeoutError):
        return "timeout"
    if isinstance(error, RedisConnectionError):
        return "connection"
    return "response"


@asynccontextmanager
async def observe_redis(command: str):
    """给一次 Redis 调用计时；失败时按类型计数，然后照常把异常抛给调用方处理"""
    start = time.perf_counter()
    try:
        yield
    except RedisError as e:
        REDIS_ERRORS.labels(command=command, kind=redis_error_kind(e)).inc()
        raise
    finally:
        REDIS_LATENCY.labels(command=command).observe(time.perf_counter() - start)


class MetricsMiddleware:
    """
    纯 ASGI 中间件：统计每个请求的数量和耗时。
    不用 Starlette 的 BaseHTTPMiddleware，因为它会给每个请求多包一层、有可见的性能开销。
    """

    def __init__(self, app, skip_paths=("/metrics",)):
        self.app = app
        self.skip_paths = set(skip_paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.skip_paths:
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        status = {"code": 500}  # 应用中途抛异常、没有发出响应头时，按 500 计

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # FastAPI 匹配到路由后会把路由对象写进 scope，用它的模板作为标签
            route = scope.get("route")
            route_label = getattr(route, "path", None) or "unmatched"
            method = scope["method"]
            HTTP_REQUESTS.labels(method=method, route=route_label, status=str(status["code"])).inc()
            HTTP_LATENCY.labels(method=method, route=route_label).observe(time.perf_counter() - start)
