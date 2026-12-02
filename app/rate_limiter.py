"""
限流模块：令牌桶算法，用Redis Lua脚本保证"读取-计算-写入"的原子性

为什么不用简单的Python逻辑 + 多次Redis调用：
    多个请求(可能落在不同实例上)会产生竞态条件——
    两个请求都读到"桶里还有1个令牌"，各自计算、各自写回，
    后写的会覆盖先写的，导致令牌被"超发"。
    Lua脚本能保证这段逻辑在Redis内部一次性、不被打断地执行完。

时间取自 Redis 自己的时钟（redis.call('TIME')），而不是各个应用实例的时钟：
    多台机器的时钟总有偏差，NTP 校准时还可能跳变。如果由实例传入时间，
    时钟快的实例写入“未来的时间”后，别的实例算出的时间差为负、不补令牌（限得太严）；
    反过来又会凭空多补令牌（限得太松）。所有实例共用 Redis 这一个时钟，就没有这个问题。
    （当前部署 3 个实例在同一台机器上、共用时钟，这个问题不会出现，属于预防性修复。）
    Redis 5 起脚本按“执行效果”复制，在写数据前调用 TIME 这种不确定的命令是允许的。
"""

from app.cache import redis_client
from app.redis_guard import guarded_redis

# Lua脚本：令牌桶核心逻辑
# KEYS[1]  = 这个限流桶在Redis里的key
# ARGV[1]  = 桶的容量(capacity)
# ARGV[2]  = 令牌生成速率(每秒生成多少个)
TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])

-- 用 Redis 的时钟：TIME 返回 {秒, 微秒}，换算成毫秒
local t = redis.call("TIME")
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

-- 读取桶里现有的令牌数和上次更新时间，如果是第一次访问(key不存在)，
-- 就当作"桶是满的、上次更新时间就是现在"
local bucket = redis.call("HMGET", key, "tokens", "last_refill_time")
local tokens = tonumber(bucket[1])
local last_refill_time = tonumber(bucket[2])

if tokens == nil then
    tokens = capacity
    last_refill_time = now
end

-- 计算这段时间新生成的令牌数，累加后不能超过桶容量
local elapsed = math.max(0, now - last_refill_time)
local new_tokens = elapsed * refill_rate / 1000.0
tokens = math.min(capacity, tokens + new_tokens)

local allowed = 0
if tokens >= 1 then
    tokens = tokens - 1
    allowed = 1
end

-- 把最新的令牌数和时间戳写回去，设置一个过期时间(避免长期不用的key一直占内存)
redis.call("HMSET", key, "tokens", tokens, "last_refill_time", now)
redis.call("EXPIRE", key, 3600)

return allowed
"""

# 注册脚本：之后每次调用只发 40 位的 SHA1（EVALSHA），不再发整段脚本文本。
# Redis 本来就会按 SHA1 缓存编译结果，重复 EVAL 并不会重新编译；省下的是每次的网络传输和 SHA1 计算。
# 如果 Redis 重启、脚本缓存被清空，redis-py 收到 NOSCRIPT 后会自动重新加载脚本再执行。
_token_bucket_script = redis_client.register_script(TOKEN_BUCKET_LUA)


async def is_allowed(bucket_key: str, capacity: int, refill_rate: float) -> bool:
    """
    检查是否允许通过限流。

    bucket_key: 限流桶的唯一标识，比如按IP限流就用 "ratelimit:1.2.3.4"
    capacity: 桶的容量(最多能攒多少令牌，即能容忍的突发上限)
    refill_rate: 每秒生成多少个令牌(长期平均速率)
    """
    # 显式传入当前的 redis_client（测试里会被替换成 fakeredis）
    async with guarded_redis("evalsha"):
        result = await _token_bucket_script(
            keys=[bucket_key], args=[capacity, refill_rate], client=redis_client
        )
    return result == 1