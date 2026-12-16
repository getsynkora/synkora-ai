"""
Database connection and session management.

This module provides SQLAlchemy database engine and session management
with connection pooling and proper lifecycle handling.

Supports both sync (psycopg2) and async (asyncpg) engines.
Sync engine is used by Celery tasks and legacy code paths.
Async engine is used by FastAPI controllers and hot-path services.
"""

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager

from sqlalchemy import MetaData, create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import NullPool, QueuePool
from sqlalchemy.util import await_only

from src.config import settings

logger = logging.getLogger(__name__)

# Naming convention for PostgreSQL indexes
POSTGRES_INDEXES_NAMING_CONVENTION = {
    "ix": "%(column_0_label)s_idx",
    "uq": "%(table_name)s_%(column_0_name)s_key",
    "ck": "%(table_name)s_%(constraint_name)s_check",
    "fk": "%(table_name)s_%(column_0_name)s_fkey",
    "pk": "%(table_name)s_pkey",
}

# Create metadata with naming convention
metadata = MetaData(naming_convention=POSTGRES_INDEXES_NAMING_CONVENTION)

# Create declarative base for models
Base = declarative_base(metadata=metadata)


def create_db_engine() -> Engine:
    """
    Create SQLAlchemy database engine with connection pooling.

    Returns:
        Engine: Configured SQLAlchemy engine

    Note:
        Uses QueuePool for production and NullPool for testing.
        Connection pooling parameters are configured via settings.
    """
    pool_class = NullPool if settings.app_env == "test" else QueuePool

    # Build engine kwargs based on pool class
    engine_kwargs = {
        "poolclass": pool_class,
        "echo": settings.sqlalchemy_echo,  # Log SQL based on config
        "future": True,  # Use SQLAlchemy 2.0 style
    }

    # Only add pool parameters for QueuePool
    if pool_class == QueuePool:
        engine_kwargs.update(settings.sqlalchemy_engine_options)

    engine = create_engine(settings.sqlalchemy_database_uri, **engine_kwargs)

    # Add event listeners for connection management
    @event.listens_for(engine, "connect")
    def receive_connect(dbapi_conn, _connection_record) -> None:  # type: ignore
        """Set connection parameters on connect."""
        # Set statement timeout to prevent long-running queries
        with dbapi_conn.cursor() as cursor:
            cursor.execute("SET statement_timeout = '30s'")

    return engine


# Create global engine instance
engine = create_db_engine()

# Create session factory
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)


# ---------------------------------------------------------------------------
# Async engine and session factory (asyncpg)
# ---------------------------------------------------------------------------

# Lazy-initialized async engine and session factory
# These are created on first use to ensure they're created in the correct event loop
_async_engine: AsyncEngine | None = None
_async_session_factory: async_sessionmaker[AsyncSession] | None = None
_async_read_session_factory: async_sessionmaker[AsyncSession] | None = None


def create_async_db_engine() -> AsyncEngine:
    """
    Create async SQLAlchemy database engine with connection pooling.

    Returns:
        AsyncEngine: Configured async SQLAlchemy engine

    Note:
        Async engines use the internal AsyncAdaptedQueuePool automatically.
        NullPool is used for testing to avoid connection pooling issues.
    """
    # For async engines, we don't specify a pool class unless using NullPool
    # SQLAlchemy automatically uses AsyncAdaptedQueuePool for async engines
    engine_kwargs: dict = {
        "echo": settings.sqlalchemy_echo,
    }

    if settings.app_env == "test":
        engine_kwargs["poolclass"] = NullPool
    else:
        # Add pool parameters (SQLAlchemy will use AsyncAdaptedQueuePool internally)
        async_options = settings.sqlalchemy_async_engine_options.copy()
        # Remove connect_args that might cause issues and handle separately
        connect_args = async_options.pop("connect_args", {})
        engine_kwargs.update(async_options)
        # Merge server_settings to set per-statement timeout via asyncpg session params.
        # statement_timeout value must be a string in milliseconds for PostgreSQL.
        server_settings = connect_args.get("server_settings", {})
        server_settings.setdefault("statement_timeout", "30000")
        connect_args["server_settings"] = server_settings
        engine_kwargs["connect_args"] = connect_args

    # The pool's own pre-ping runs on every checkout. Replace it with one that skips connections used a moment ago.
    ping_idle_only = bool(engine_kwargs.get("pool_pre_ping")) and settings.sqlalchemy_pool_pre_ping_idle_seconds > 0
    if ping_idle_only:
        engine_kwargs["pool_pre_ping"] = False
    async_engine = create_async_engine(settings.sqlalchemy_async_database_uri, **engine_kwargs)
    if engine_kwargs.get("poolclass") is not NullPool and not settings.pgbouncer_enabled:
        event.listen(async_engine.sync_engine, "before_cursor_execute", _remember_statement)
    if ping_idle_only:
        ping_only_idle_connections(async_engine, settings.sqlalchemy_pool_pre_ping_idle_seconds)
    return async_engine


def ping_only_idle_connections(async_engine: AsyncEngine, idle_seconds: float) -> None:
    """Check a pooled connection before use only when it has sat unused for ``idle_seconds``.

    A connection that answered a query moments ago is alive; one that has been idle may have been dropped by the
    server or a load balancer, and is pinged. A failed ping discards it and the pool hands out another, exactly
    as the built-in pre-ping does.
    """
    sync_engine = async_engine.sync_engine
    dialect = sync_engine.dialect

    def _mark_used(dbapi_connection, connection_record) -> None:  # noqa: ARG001
        connection_record.info["last_used"] = time.monotonic()

    def _ping_if_idle(dbapi_connection, connection_record, connection_proxy) -> None:  # noqa: ARG001
        last_used = connection_record.info.get("last_used")
        if last_used is not None and time.monotonic() - last_used < idle_seconds:
            return
        try:
            alive = _ping(dbapi_connection, dialect)
        except Exception:
            alive = False
        if not alive:
            raise DisconnectionError("pooled connection did not answer a ping")
        connection_record.info["last_used"] = time.monotonic()

    event.listen(sync_engine, "connect", _mark_used)  # a connection just opened needs no ping
    event.listen(sync_engine, "checkin", _mark_used)
    event.listen(sync_engine, "checkout", _ping_if_idle)


# The driver prepares each statement the first time a connection runs it: one extra round trip per statement, per
# connection. A chat runs about twenty, so a chat on a connection that has not served one before (a new process, a
# burst reaching deeper into the pool, or a connection replaced after pool_recycle) made twice the round trips.
# The statements requests actually run are remembered here and prepared on idle connections by the pool warm-up.
_HOT_STATEMENT_LIMIT = 64
_PREPARABLE = ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH")
_hot_statements: OrderedDict[str, None] = OrderedDict()


def _remember_statement(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ARG001
    # Preparing only parses a statement, so writes are safe to prepare ahead of use as well.
    if executemany or len(statement) > 8000 or not statement.startswith(_PREPARABLE):
        return
    _hot_statements[statement] = None
    _hot_statements.move_to_end(statement)
    while len(_hot_statements) > _HOT_STATEMENT_LIMIT:
        _hot_statements.popitem(last=False)


async def _prepare_hot_statements(session: AsyncSession) -> int:
    """Prepare, on this session's connection, the remembered statements it has not prepared yet."""
    if not _hot_statements:
        return 0
    raw = await (await session.connection()).get_raw_connection()
    adapted = raw.dbapi_connection
    # SQLAlchemy keeps its prepared statements per connection in the asyncpg adapter; there is no public call to
    # fill that cache, so without these attributes (another driver or a changed adapter) this does nothing.
    prepare = getattr(adapted, "_prepare", None)
    cache = getattr(adapted, "_prepared_statement_cache", None)
    if prepare is None or cache is None:
        return 0
    asof = getattr(adapted, "_invalidate_schema_cache_asof", 0)
    prepared = 0
    for statement in list(_hot_statements):
        if statement not in cache:
            await prepare(statement, asof)
            prepared += 1
    return prepared


def _ping(dbapi_connection, dialect) -> bool:
    """One round trip to the server. The dialect's own ping wraps it in BEGIN/ROLLBACK (three round trips), which
    only a transaction-mode PgBouncer needs."""
    driver_connection = getattr(dbapi_connection, "driver_connection", None)
    if settings.pgbouncer_enabled or not hasattr(driver_connection, "fetchrow"):
        return bool(dialect.do_ping(dbapi_connection))
    await_only(driver_connection.fetchrow(";", timeout=5))
    return True


# How many connections each process opens ahead of use and keeps warm; the rest of the pool opens on demand.
_WARM_CONNECTIONS = 5


async def warm_async_pool() -> int:
    """
    Open the pool's connections ahead of the requests that need them. Returns how many answered.

    Opening one costs several round trips to the database; a request that finds the pool empty, or holding only
    connections past ``pool_recycle``, would pay that itself. Each connection is checked out once and asked a
    trivial query, which also replaces any that are too old or no longer answer.
    """
    pool = get_async_engine().pool
    size = pool.size() if hasattr(pool, "size") else 0
    if size <= 0:  # NullPool (tests): nothing is kept
        return 0
    # A large pool is headroom for bursts, not a number of connections to hold open: with pool_size=30, two pods
    # and two workers each, warming all of it kept 120 connections open on the database at all times.
    size = min(size, _WARM_CONNECTIONS)

    async def _one() -> bool:
        try:
            async with get_async_read_session_factory()() as session:
                await session.execute(text("SELECT 1"))
                try:
                    await _prepare_hot_statements(session)
                except Exception as e:  # noqa: BLE001 - the connection still works; requests prepare as before
                    logger.debug("Could not prepare statements ahead of use: %s", type(e).__name__)
            return True
        except Exception:  # noqa: BLE001 - warming is best effort; requests report real failures
            return False

    return sum(await asyncio.gather(*(_one() for _ in range(size))))


async def keep_async_pool_warm(interval_seconds: float = 60.0) -> None:
    """Re-warm the pool every ``interval_seconds`` while no request is using it, so a chat after a quiet hour
    does not open or replace connections itself."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            if get_async_engine().pool.checkedout() == 0:
                await warm_async_pool()
        except Exception as e:  # noqa: BLE001
            logger.debug("Pool warm-up skipped: %s", type(e).__name__)


def reset_async_engine() -> None:
    """
    Reset the async engine and session factory.

    This should be called between tests to ensure a fresh engine is created
    for each test's event loop.
    """
    global _async_engine, _async_session_factory, _async_read_session_factory
    _async_engine = None
    _async_session_factory = None
    _async_read_session_factory = None


def get_async_engine() -> AsyncEngine:
    """
    Get or create the async engine (lazy initialization).

    Returns:
        AsyncEngine: The global async engine instance
    """
    global _async_engine
    if _async_engine is None:
        _async_engine = create_async_db_engine()
    return _async_engine


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    """
    Get or create the async session factory (lazy initialization).

    Returns:
        async_sessionmaker: The global async session factory
    """
    global _async_session_factory
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            bind=get_async_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _async_session_factory


def get_async_read_session_factory() -> async_sessionmaker[AsyncSession]:
    """
    Session factory for a short session that only reads.

    Its connection runs in autocommit, so a lone SELECT is one round trip to the database rather than three
    (BEGIN, the SELECT, COMMIT). The connections come from the same pool as every other session. Not for writes:
    each statement would commit on its own.
    """
    global _async_read_session_factory
    if _async_read_session_factory is None:
        _async_read_session_factory = async_sessionmaker(
            bind=get_async_engine().execution_options(isolation_level="AUTOCOMMIT"),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _async_read_session_factory


def create_celery_async_session() -> async_sessionmaker[AsyncSession]:
    """
    Create a fresh async session factory for Celery tasks.

    Unlike get_async_session_factory(), this creates a NEW engine every time
    with NullPool. This is necessary because each asyncio.run() in a Celery
    task creates a new event loop, and cached engines/pools are bound to the
    old (closed) loop, causing 'Event loop is closed' errors.

    Usage in Celery tasks:
        async def _do_work():
            async_session_factory = create_celery_async_session()
            async with async_session_factory() as db:
                ...

        asyncio.run(_do_work())
    """
    celery_engine = create_async_engine(
        settings.sqlalchemy_async_database_uri,
        echo=settings.sqlalchemy_echo,
        poolclass=NullPool,  # No connection caching - avoids stale loop references
    )
    return async_sessionmaker(
        bind=celery_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,  # Prevent autoflush during tool-triggered SELECTs
    )


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Get async database session with automatic cleanup.

    Yields:
        AsyncSession: SQLAlchemy async database session

    Note:
        Use this as a FastAPI dependency for async controllers:
        ``db: AsyncSession = Depends(get_async_db)``

    Handles CancelledError gracefully to prevent noisy errors when
    requests are cancelled (e.g., client disconnect, middleware timeout).
    """
    import asyncio
    import logging

    factory = get_async_session_factory()
    session = factory()
    try:
        yield session
    except asyncio.CancelledError:
        # Request was cancelled - rollback and close gracefully
        try:
            await asyncio.shield(session.rollback())
        except Exception:
            pass  # Ignore errors during cleanup
        raise
    finally:
        try:
            # Shield the close operation from cancellation
            await asyncio.shield(session.close())
        except asyncio.CancelledError:
            # If cancelled during close, force close without waiting
            try:
                await asyncio.wait_for(session.close(), timeout=1.0)
            except Exception:
                pass  # Connection will be cleaned up by pool
        except Exception as e:
            # Log unexpected errors but don't fail
            logging.debug(f"Session cleanup error (safe to ignore): {e}")


def get_db() -> Generator[Session, None, None]:
    """
    Get database session with automatic cleanup.

    Yields:
        Session: SQLAlchemy database session

    Example:
        ```python
        def get_user(user_id: str) -> User:
            db = next(get_db())
            try:
                return db.query(User).filter(User.id == user_id).first()
            finally:
                db.close()
        ```

    Note:
        This is a generator function that ensures the session is
        properly closed even if an exception occurs.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def get_db_context() -> Generator[Session, None, None]:
    """
    Get database session as context manager.

    Yields:
        Session: SQLAlchemy database session

    Example:
        ```python
        with get_db_context() as db:
            user = db.query(User).filter(User.id == user_id).first()
        ```

    Note:
        Automatically commits on success and rolls back on exception.
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db() -> None:
    """
    Initialize database by creating all tables.

    Note:
        This should only be used in development/testing.
        In production, use Alembic migrations instead.
    """
    Base.metadata.create_all(bind=engine)


def drop_db() -> None:
    """
    Drop all database tables.

    Warning:
        This will delete all data! Only use in testing.
    """
    Base.metadata.drop_all(bind=engine)


def close_db() -> None:
    """
    Close sync database engine and dispose of connection pool.

    Note:
        Call this when shutting down the application.
        For async engine disposal, use close_async_db().
    """
    engine.dispose()


async def close_async_db() -> None:
    """
    Close async database engine and dispose of connection pool.

    Note:
        Call this when shutting down the application.
        Must be called from an async context.
    """
    global _async_engine, _async_session_factory, _async_read_session_factory
    if _async_engine is not None:
        await _async_engine.dispose()
        _async_engine = None
        _async_session_factory = None
        _async_read_session_factory = None
