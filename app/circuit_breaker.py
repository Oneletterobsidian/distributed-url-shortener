"""
熔断器（Circuit Breaker）：依赖持续失败时，在一段时间内不再调用它，直接走降级逻辑。

为什么需要（故障注入 S1 的实测）：Redis 容器停掉后，每个请求都去试一次 Redis，
每次都要解析一个已经不存在的域名。100ms 的连接超时只是让请求不再等待，后台线程会卡约 3.3 秒，
asyncio 用来做域名解析的线程池（20 个线程）很快被占满；数据库建连也要解析域名，于是被拖住，
最终 Nginx 把所有实例都标记为不可用，出现约 10 秒的全面 502。
熔断器让 Redis 挂掉后几乎不再发起连接，从源头消除这场“域名解析风暴”，降级请求也不用再白等 100ms。

三种状态：
- CLOSED（关闭，正常）：照常调用，并统计最近一段时间的成功和失败。
- OPEN（打开，熔断）：失败比例超过阈值后进入，期间所有调用直接被拒绝（调用方走降级）。
- HALF_OPEN（半开，试探）：熔断一段时间后，只放 1 个请求去试探；成功就关闭，失败就重新打开。

设计取舍：
- 只统计“连不上、等不到”（连接错误、超时）。命令错误（如脚本 bug）说明 Redis 正常回复了，不算失败。
- 按失败比例判断，并要求最少调用次数：过载时约 0.04% 的超时、灰色故障时约 3.6% 的失败都不会触发熔断，
  只有 Redis 基本不可用时才熔断。误判熔断的代价是一段时间内所有请求都绕过缓存，所以阈值定得保守（50%）。
- 状态只保存在每个实例的进程里，各实例独立判断，不需要共享。
- 时钟可以注入，测试时可以“快进时间”。
"""

import time
from collections import deque

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_ratio: float = 0.5,     # 窗口内失败比例达到 50% 就熔断
        min_calls: int = 20,            # 窗口内至少要有这么多次调用才判断，避免样本太少时误判
        window_seconds: int = 10,       # 统计最近 10 秒（按秒分桶滚动）
        open_seconds: float = 5.0,      # 熔断 5 秒后进入半开试探
        clock=time.monotonic,
    ):
        self.name = name
        self.failure_ratio = failure_ratio
        self.min_calls = min_calls
        self.window_seconds = window_seconds
        self.open_seconds = open_seconds
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        self.state = CLOSED
        self._buckets: deque = deque()   # 每个元素：[秒, 成功数, 失败数]
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._probe_started_at = 0.0

    # ---------- 对外接口 ----------

    def allow(self) -> bool:
        """这次调用能不能真的去访问 Redis"""
        if self.state == CLOSED:
            return True
        if self.state == OPEN:
            if self.clock() - self._opened_at < self.open_seconds:
                return False
            self.state = HALF_OPEN
            self._probe_in_flight = False
        # HALF_OPEN：同一时间只放 1 个试探请求。
        # 如果试探请求迟迟没有结果（比如被取消了），超过 open_seconds 就允许再放一个，避免永远卡在半开。
        if self._probe_in_flight and self.clock() - self._probe_started_at < self.open_seconds:
            return False
        self._probe_in_flight = True
        self._probe_started_at = self.clock()
        return True

    def record_success(self) -> None:
        if self.state == HALF_OPEN:
            self.reset()             # 试探成功：恢复正常，重新开始统计
            return
        self._add(success=True)

    def record_failure(self) -> None:
        if self.state == HALF_OPEN:
            self._trip()             # 试探失败：重新熔断
            return
        self._add(success=False)
        successes, failures = self._totals()
        calls = successes + failures
        if calls >= self.min_calls and failures / calls >= self.failure_ratio:
            self._trip()

    # ---------- 内部 ----------

    def _trip(self) -> None:
        self.state = OPEN
        self._opened_at = self.clock()
        self._probe_in_flight = False
        self._buckets.clear()

    def _add(self, success: bool) -> None:
        now = int(self.clock())
        if not self._buckets or self._buckets[-1][0] != now:
            self._buckets.append([now, 0, 0])
        bucket = self._buckets[-1]
        bucket[1 if success else 2] += 1
        while self._buckets and self._buckets[0][0] <= now - self.window_seconds:
            self._buckets.popleft()

    def _totals(self) -> tuple[int, int]:
        now = int(self.clock())
        s = f = 0
        for second, ok, bad in self._buckets:
            if second > now - self.window_seconds:
                s += ok
                f += bad
        return s, f
