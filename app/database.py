"""
数据库连接管理：引擎、异步Session、declarative Base
"""

import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@postgres:5432/urlshortener"
)

# 超时：默认情况下，单条 SQL 没有执行时间上限，连接池满了要等 30 秒才报错。
# 数据库变慢时，请求会长时间占着连接和并发名额，最后拖垮整个实例。
DB_COMMAND_TIMEOUT = 2   # 单条 SQL 最多执行 2 秒（asyncpg 的 command_timeout）
DB_POOL_TIMEOUT = 3      # 连接池满时，最多等 3 秒拿到连接
# 建立一条新连接最多 3 秒（asyncpg 的 timeout，默认 60 秒）。
# 故障注入 S1 实测：Redis 宕机引发的域名解析风暴占满线程池后，新建数据库连接卡在域名解析上，
# 请求在应用里挂了 60 秒，Nginx 随即把所有实例判为不可用。有了这个上限，最多卡 3 秒就失败。
DB_CONNECT_TIMEOUT = 3

engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    pool_timeout=DB_POOL_TIMEOUT,
    # 从连接池取出连接时先检查它是否还活着。故障注入 S5 实测：数据库重启后，
    # 第一个请求拿到的是已经断开的旧连接，直接失败（"connection is closed"）。
    # 代价是每次取连接多一次很轻的往返，只发生在需要查库的请求上（缓存未命中、创建、详情）。
    pool_pre_ping=True,
    connect_args={"command_timeout": DB_COMMAND_TIMEOUT, "timeout": DB_CONNECT_TIMEOUT},
)

AsyncSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


async def get_db():
    """FastAPI依赖注入用：每个请求拿到一个独立的session，请求结束自动关闭"""
    async with AsyncSessionLocal() as session:
        yield session