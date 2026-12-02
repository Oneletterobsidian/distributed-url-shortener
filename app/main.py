"""
分布式短链接服务 - 入口文件
第1步：环境搭建 ✅
第2步：数据模型设计 ✅
第3步：短码生成算法 ✅
"""
from app.cache import (
    GONE_MARKER,
    NOT_FOUND_MARKER,
    cache_ttl_seconds,
    get_cached_long_url,
    set_cached_long_url,
    set_negative_cache,
)

import logging
import os
from datetime import timedelta
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.metrics import (
    CACHE_LOOKUPS,
    RATE_LIMIT_DECISIONS,
    MetricsMiddleware,
)
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import Base, engine, get_db
from app import cache as cache_module
from app import models  # noqa: F401  确保models注册进Base.metadata
from app.snowflake import SnowflakeGenerator, base62_encode, is_valid_short_code
from sqlalchemy.exc import IntegrityError

from fastapi import Request, Response
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from app.rate_limiter import is_allowed

from app.analytics import UV_WINDOW_DAYS, record_click, get_unique_visitor_count

# 限流参数从环境变量读取（12-Factor：配置与代码分离），只在启动时读一次，改了要重启。
# 默认值就是线上的值；压测创建接口时临时调大，避免测成“限流器的速度”。
RATE_LIMIT_CAPACITY = int(os.getenv("RATE_LIMIT_CAPACITY", "5"))            # 桶容量：最多允许5个突发请求
RATE_LIMIT_REFILL_RATE = float(os.getenv("RATE_LIMIT_REFILL_RATE", "1"))    # 每秒生成1个令牌(长期平均限速:1次/秒)

logger = logging.getLogger(__name__)

INSTANCE_ID = os.getenv("INSTANCE_ID", "unknown")

# 对外的访问地址，用来拼出完整的短链接。显式配置，而不是从请求的 Host 头推断：
# 服务前面通常还有 Nginx / CDN，应用自己推断不可靠（我们的 Nginx 转发的 Host 就不带端口）；
# 而且 Host 头由客户端提交，用它拼链接有 Host 头注入的风险。
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")

# 把INSTANCE_ID(字符串"1"/"2"/"3")转成整数当作雪花算法的机器ID
# 如果不是纯数字(比如本地不通过docker-compose直接跑的情况)，兜底用0
MACHINE_ID = int(INSTANCE_ID) if INSTANCE_ID.isdigit() else 0

# 每个实例只需要一个生成器，整个进程生命周期内复用同一个
snowflake_generator = SnowflakeGenerator(machine_id=MACHINE_ID)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        try:
            await conn.run_sync(Base.metadata.create_all)
        except IntegrityError:
            # 多个实例同时尝试建表时，只有一个能成功，
            # 其他实例会撞上"表已存在"的竞态错误，这里直接忽略
            pass
    yield

app = FastAPI(title="Distributed URL Shortener", version="0.3.0", lifespan=lifespan)
app.add_middleware(MetricsMiddleware)


@app.get("/metrics", include_in_schema=False)
async def metrics():
    """
    Prometheus 拉取指标的接口。必须注册在 "/{short_code}" 之前：
    "metrics" 本身就是合法的短码格式，否则会被当成短码去查。
    对外由 Nginx 屏蔽，只供内部的 Prometheus 访问。
    """
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

MAX_LONG_URL_LENGTH = 2048   # 业界常用上限，不是标准规定
ALLOWED_URL_SCHEMES = {"http", "https"}

# 链接有效期的范围。设上限是为了防止传入极大的数，算过期时间时溢出报错。
MIN_EXPIRES_IN_SECONDS = 1
MAX_EXPIRES_IN_SECONDS = 10 * 365 * 24 * 3600   # 10 年


class CreateLinkRequest(BaseModel):
    long_url: str = Field(max_length=MAX_LONG_URL_LENGTH)
    # 可选：链接从创建起多少秒后失效。不传就永久有效。
    expires_in_seconds: int | None = Field(
        default=None, ge=MIN_EXPIRES_IN_SECONDS, le=MAX_EXPIRES_IN_SECONDS
    )

    @field_validator("long_url")
    @classmethod
    def must_be_absolute_http_url(cls, value: str) -> str:
        """
        只接受带域名的 http / https 绝对地址，校验不合格时 FastAPI 返回 422。
        - 协议用白名单：javascript:、data:、file: 这类地址一旦被前端渲染成链接，可能导致 XSS。
        - 必须带域名："abc" 这种相对地址会跳回我们自己的域名；空字符串会形成重定向循环。
        - 校验通过后按原样返回，不做规范化，存进数据库的就是用户提交的原文。
        - 只检查格式，不去访问这个网址：那样会有 SSRF 风险，而且又慢又不可靠。
        """
        try:
            parts = urlsplit(value)
        except ValueError:
            raise ValueError("long_url 不是合法的网址")
        if parts.scheme.lower() not in ALLOWED_URL_SCHEMES:
            raise ValueError("long_url 只支持 http 和 https")
        if not parts.hostname:
            raise ValueError("long_url 必须包含域名")
        return value

def get_client_ip(request: Request) -> str:
    """反向代理后面取真实客户端 IP，取不到则退回连接对端 IP"""
    return request.headers.get("x-real-ip") or request.client.host

@app.get("/health")
async def health_check():
    status = {"instance": INSTANCE_ID, "api": "ok", "postgres": "unknown", "redis": "unknown"}

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        status["postgres"] = "ok"
    except Exception as e:
        status["postgres"] = f"error: {e}"

    # 复用全局的 redis_client：检查的是真正处理请求的那个连接池，并继承它的 50ms / 100ms 超时。
    # 原来每次都新建一个客户端，既要重新握手建连，又没有超时，Redis 卡住时 /health 也会一直卡住。
    try:
        await cache_module.redis_client.ping()
        status["redis"] = "ok"
    except Exception as e:
        status["redis"] = f"error: {e}"

    return status


@app.get("/")
async def root():
    return {"message": "Distributed URL Shortener - Step 3 完成", "instance": INSTANCE_ID}


@app.post("/links", status_code=201)
async def create_short_link(
    payload: CreateLinkRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """创建一个新的短链接"""
    client_ip = get_client_ip(request)
    bucket_key = f"ratelimit:{client_ip}"

    # 限流器故障时的策略：Fail-Open（放行）。
    # 限流是保护手段，不是核心功能；为了它出故障就让所有人都无法创建，代价太大。
    # 代价是 Redis 宕机期间创建接口没有限流。
    # 这个策略放在调用处而不是限流器内部，因为它是按接口决定的：
    # 将来的登录、发短信验证码这类接口，被滥用的代价更大，应该选 Fail-Closed。
    # 只对“连不上、等不到”放行。脚本 bug 这类命令错误（ResponseError）照常抛出、返回 500，
    # 否则限流器会悄悄地对所有请求放行，却没有人发现。
    redis_ok = True
    try:
        allowed = await is_allowed(
            bucket_key, RATE_LIMIT_CAPACITY, RATE_LIMIT_REFILL_RATE
        )
    except (RedisConnectionError, RedisTimeoutError) as e:
        logger.warning("rate limiter unavailable, failing open: %r", e)
        allowed = True
        redis_ok = False

    if not redis_ok:
        RATE_LIMIT_DECISIONS.labels(result="fail_open").inc()
    elif allowed:
        RATE_LIMIT_DECISIONS.labels(result="allowed").inc()
    else:
        RATE_LIMIT_DECISIONS.labels(result="rejected").inc()
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")

    snowflake_id = snowflake_generator.next_id()
    short_code = base62_encode(snowflake_id)

    now = models.utc_now()
    expires_at = (
        now + timedelta(seconds=payload.expires_in_seconds)
        if payload.expires_in_seconds is not None
        else None
    )

    link = models.ShortLink(
        short_code=short_code,
        long_url=payload.long_url,
        created_by_instance=INSTANCE_ID,
        expires_at=expires_at,
    )
    db.add(link)
    await db.commit()

    # 预热缓存（尽力而为）。限流时 Redis 已经连不上，就不再白等一次超时；
    # 这条链接第一次被访问时会从数据库读取，再写进缓存。
    if redis_ok:
        ttl = cache_ttl_seconds(expires_at, now)
        if ttl is not None:
            await set_cached_long_url(short_code, payload.long_url, ttl)

    # REST：创建成功返回 201 Created，并用 Location 头告诉客户端新资源在哪里（详情接口）。
    # 不返回 created_by_instance：哪个实例处理了请求是内部信息，不该暴露给客户端（数据库里仍然保留）。
    response.headers["Location"] = f"/links/{short_code}"
    return {
        "short_code": short_code,
        "long_url": payload.long_url,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }

@app.get("/links/{short_code}")
async def get_link_detail(short_code: str, db: AsyncSession = Depends(get_db)):
    """
    短链接详情（创建接口的 Location 头指向这里），给程序、管理界面或预览功能用。
    直接查数据库、不走缓存：访问量低，而且要返回 created_at 等缓存里没有的字段。
    已过期的链接照常返回 200，并标记 is_expired：资源记录本身还在，只是不能再用来跳转
    （“不能跳转”的 410 是跳转接口的语义）。
    """
    if not is_valid_short_code(short_code):
        raise HTTPException(status_code=404, detail="短链接不存在")

    link = await db.get(models.ShortLink, short_code)
    if link is None:
        raise HTTPException(status_code=404, detail="短链接不存在")

    expires_at = models.as_utc(link.expires_at) if link.expires_at else None
    return {
        "short_code": link.short_code,
        "short_url": f"{PUBLIC_BASE_URL}/{link.short_code}",
        "long_url": link.long_url,
        "created_at": models.as_utc(link.created_at).isoformat(),
        "expires_at": expires_at.isoformat() if expires_at else None,
        "is_expired": expires_at is not None and expires_at <= models.utc_now(),
    }


@app.get("/links/{short_code}/stats")
async def get_link_stats(short_code: str):
    """
    查询某个短链接近 30 天的独立访客数（HyperLogLog 估算值，误差约 0.81%）。
    字段名带上统计窗口，避免被误读成“全部历史的 UV”。
    """
    unique_visitors = await get_unique_visitor_count(short_code)
    return {
        "short_code": short_code,
        "unique_visitors_30d": unique_visitors,
        "window_days": UV_WINDOW_DAYS,
    }

# 注意：这个路由必须放在文件最后，因为它会匹配"任何路径"，
# 如果放在/health、/之前，会抢先把这些请求当成short_code处理
@app.get("/{short_code}")
async def redirect_to_long_url(
    short_code: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """
    访问短链接，自动跳转到对应的长链接。

    跳转是核心功能，缓存和统计是附属功能：Redis 出故障时，
    读缓存失败当作未命中去查数据库，写缓存和记录点击失败都只记日志。
    记录点击放到后台，在响应发出之后才执行，不占用跳转的耗时。
    如果这次读缓存时 Redis 已经出错，后面就不再碰 Redis（不回写缓存、不记点击），
    避免同一个请求为同一个故障白等两次超时。
    """
    # 格式不对的短码一定不存在：直接 404，不查缓存也不查数据库（挡掉一部分缓存穿透）
    if not is_valid_short_code(short_code):
        raise HTTPException(status_code=404, detail="短链接不存在")

    visitor_id = get_client_ip(request)

    # 先查缓存（Redis 出错时 cached_url 为 None，等同于未命中）
    cached_url, redis_ok = await get_cached_long_url(short_code)
    if cached_url == NOT_FOUND_MARKER:
        CACHE_LOOKUPS.labels(result="not_found_marker").inc()
        raise HTTPException(status_code=404, detail="短链接不存在")
    if cached_url == GONE_MARKER:
        CACHE_LOOKUPS.labels(result="gone_marker").inc()
        raise HTTPException(status_code=410, detail="短链接已过期")
    if cached_url is not None:
        CACHE_LOOKUPS.labels(result="hit").inc()
        background_tasks.add_task(record_click, short_code, visitor_id)
        return RedirectResponse(url=cached_url, status_code=307)
    CACHE_LOOKUPS.labels(result="miss" if redis_ok else "error").inc()

    # 缓存未命中，查数据库
    result = await db.execute(
        select(models.ShortLink).where(models.ShortLink.short_code == short_code)
    )
    link = result.scalar_one_or_none()

    # 查过数据库、确认不存在或已过期：缓存一个 60 秒的标记，同一个短码再来就不用查库（防缓存穿透）
    if link is None:
        if redis_ok:
            await set_negative_cache(short_code, NOT_FOUND_MARKER)
        raise HTTPException(status_code=404, detail="短链接不存在")

    # 过期检查：缓存里的副本不会比链接活得久（TTL 取了较小值），
    # 所以缓存命中的一定没过期；真正需要检查的是查数据库这条路径。
    now = models.utc_now()
    if link.expires_at is not None and models.as_utc(link.expires_at) <= now:
        if redis_ok:
            await set_negative_cache(short_code, GONE_MARKER)
        raise HTTPException(status_code=410, detail="短链接已过期")

    if redis_ok:
        ttl = cache_ttl_seconds(link.expires_at, now)
        if ttl is not None:
            await set_cached_long_url(short_code, link.long_url, ttl)
        background_tasks.add_task(record_click, short_code, visitor_id)

    return RedirectResponse(url=link.long_url, status_code=307)

