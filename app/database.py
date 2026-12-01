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

engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    pool_timeout=DB_POOL_TIMEOUT,
    connect_args={"command_timeout": DB_COMMAND_TIMEOUT},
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