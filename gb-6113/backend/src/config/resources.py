from redis import Redis
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from .settings import DATABASE_URL, REDIS_URL

if DATABASE_URL.startswith("sqlite"):
    options = {
        "pool_pre_ping": True,
        "connect_args": {"check_same_thread": False, "timeout": 30},
    }
    is_memory = DATABASE_URL == "sqlite://" or ":memory:" in DATABASE_URL
    if is_memory:
        # Test/embedded in-memory databases need one shared connection so the
        # schema created by setup_schema is visible to worker sessions.
        options["poolclass"] = StaticPool
    engine = create_engine(DATABASE_URL, **options)
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
cache = Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=3)
