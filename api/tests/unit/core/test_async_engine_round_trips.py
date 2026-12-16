"""The async engine must not spend database round trips a chat does not need: the health check runs only on a
connection that has sat idle, and a session that only reads runs without a transaction."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import create_async_engine

from src.core import database


@pytest.fixture
def engine():
    return create_async_engine("postgresql+asyncpg://u:p@localhost/db")


def _listeners(engine):
    """The checkout/checkin/connect listeners the helper registered, called the way the pool calls them."""
    registered = {}
    with patch.object(event, "listen", lambda target, name, fn: registered.__setitem__(name, fn)):
        database.ping_only_idle_connections(engine, idle_seconds=5)
    return registered


def test_a_connection_used_a_moment_ago_is_handed_out_without_a_ping(engine):
    listeners = _listeners(engine)
    record = SimpleNamespace(info={})
    with patch.object(engine.sync_engine.dialect, "do_ping", MagicMock(return_value=True)) as ping:
        listeners["checkin"](None, record)
        listeners["checkout"](None, record, None)
    ping.assert_not_called()


def test_a_connection_just_opened_is_not_pinged(engine):
    listeners = _listeners(engine)
    record = SimpleNamespace(info={})
    with patch.object(engine.sync_engine.dialect, "do_ping", MagicMock(return_value=True)) as ping:
        listeners["connect"](None, record)
        listeners["checkout"](None, record, None)
    ping.assert_not_called()


def test_a_connection_idle_for_longer_is_pinged_before_use(engine):
    listeners = _listeners(engine)
    record = SimpleNamespace(info={})
    with (
        patch.object(engine.sync_engine.dialect, "do_ping", MagicMock(return_value=True)) as ping,
        patch.object(database.time, "monotonic", side_effect=[100.0, 106.0, 106.0]),
    ):
        listeners["checkin"](None, record)
        listeners["checkout"](None, record, None)
    ping.assert_called_once()


@pytest.mark.parametrize("ping", [MagicMock(return_value=False), MagicMock(side_effect=OSError("gone"))])
def test_an_idle_connection_that_does_not_answer_is_discarded(engine, ping):
    """DisconnectionError makes the pool drop the connection and hand out another."""
    listeners = _listeners(engine)
    with patch.object(engine.sync_engine.dialect, "do_ping", ping), pytest.raises(DisconnectionError):
        listeners["checkout"](None, SimpleNamespace(info={}), None)


def test_the_engine_pings_idle_connections_only(monkeypatch):
    monkeypatch.setattr(database.settings, "app_env", "production")
    with patch.object(database, "ping_only_idle_connections") as install:
        built = database.create_async_db_engine()
    assert built.pool._pre_ping is False  # the pool's ping on every checkout is replaced
    install.assert_called_once_with(built, database.settings.sqlalchemy_pool_pre_ping_idle_seconds)


def test_pinging_on_every_checkout_can_be_switched_back_on(monkeypatch):
    monkeypatch.setattr(database.settings, "app_env", "production")
    monkeypatch.setattr(database.settings, "sqlalchemy_pool_pre_ping_idle_seconds", 0)
    with patch.object(database, "ping_only_idle_connections") as install:
        built = database.create_async_db_engine()
    assert built.pool._pre_ping is True
    install.assert_not_called()


def test_read_sessions_run_in_autocommit_on_the_same_pool(monkeypatch, engine):
    monkeypatch.setattr(database, "_async_engine", engine)
    monkeypatch.setattr(database, "_async_read_session_factory", None)
    factory = database.get_async_read_session_factory()
    bind = factory.kw["bind"]
    assert bind.sync_engine.get_execution_options()["isolation_level"] == "AUTOCOMMIT"
    assert bind.sync_engine.pool is engine.sync_engine.pool
    assert database.get_async_read_session_factory() is factory


def test_the_idle_ping_is_a_single_round_trip(monkeypatch):
    """The dialect's ping wraps the empty statement in BEGIN/ROLLBACK, which only a pooler in front needs."""
    monkeypatch.setattr(database.settings, "pgbouncer_enabled", False)
    driver = MagicMock()
    dialect = MagicMock()
    with patch.object(database, "await_only") as awaited:
        assert database._ping(SimpleNamespace(driver_connection=driver), dialect) is True
    driver.fetchrow.assert_called_once_with(";", timeout=5)
    awaited.assert_called_once_with(driver.fetchrow.return_value)
    dialect.do_ping.assert_not_called()


def test_behind_a_pooler_the_dialects_own_ping_is_used(monkeypatch):
    monkeypatch.setattr(database.settings, "pgbouncer_enabled", True)
    dialect = MagicMock()
    connection = SimpleNamespace(driver_connection=MagicMock())
    assert database._ping(connection, dialect) is True
    dialect.do_ping.assert_called_once_with(connection)


class _Session:
    def __init__(self, calls, fail=False):
        self.calls, self.fail = calls, fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def execute(self, _statement):
        self.calls.append(1)
        if self.fail:
            raise OSError("database unreachable")


async def test_warming_opens_every_connection_the_pool_keeps(monkeypatch):
    calls = []
    monkeypatch.setattr(database, "get_async_engine", lambda: SimpleNamespace(pool=SimpleNamespace(size=lambda: 5)))
    monkeypatch.setattr(database, "get_async_read_session_factory", lambda: lambda: _Session(calls))
    assert await database.warm_async_pool() == 5
    assert len(calls) == 5


async def test_a_large_pool_is_not_held_open_in_full(monkeypatch):
    """pool_size is headroom for bursts; every process holding all of it open exhausts the database's connections."""
    calls = []
    monkeypatch.setattr(database, "get_async_engine", lambda: SimpleNamespace(pool=SimpleNamespace(size=lambda: 30)))
    monkeypatch.setattr(database, "get_async_read_session_factory", lambda: lambda: _Session(calls))
    assert await database.warm_async_pool() == 5
    assert len(calls) == 5


async def test_warming_never_raises_when_the_database_is_unreachable(monkeypatch):
    calls = []
    monkeypatch.setattr(database, "get_async_engine", lambda: SimpleNamespace(pool=SimpleNamespace(size=lambda: 3)))
    monkeypatch.setattr(database, "get_async_read_session_factory", lambda: lambda: _Session(calls, fail=True))
    assert await database.warm_async_pool() == 0


async def test_a_pool_that_keeps_no_connections_is_not_warmed(monkeypatch):
    monkeypatch.setattr(database, "get_async_engine", lambda: SimpleNamespace(pool=SimpleNamespace()))  # NullPool
    assert await database.warm_async_pool() == 0


async def test_the_pool_is_only_re_warmed_while_no_request_is_using_it(monkeypatch):
    import asyncio

    busy = {"out": 1}
    warmed = []

    async def warm():
        warmed.append(1)

    monkeypatch.setattr(
        database, "get_async_engine", lambda: SimpleNamespace(pool=SimpleNamespace(checkedout=lambda: busy["out"]))
    )
    monkeypatch.setattr(database, "warm_async_pool", warm)
    task = asyncio.create_task(database.keep_async_pool_warm(interval_seconds=0.01))
    await asyncio.sleep(0.05)
    assert warmed == []
    busy["out"] = 0
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert warmed


@pytest.fixture
def hot_statements(monkeypatch):
    from collections import OrderedDict

    statements = OrderedDict()
    monkeypatch.setattr(database, "_hot_statements", statements)
    return statements


def _run(statement, executemany=False):
    database._remember_statement(None, None, statement, (), None, executemany)


def test_statements_requests_run_are_remembered_most_recent_last(hot_statements):
    _run("SELECT a")
    _run("UPDATE b SET x = $1")
    _run("SELECT a")
    assert list(hot_statements) == ["UPDATE b SET x = $1", "SELECT a"]


def test_only_single_data_statements_are_remembered_and_the_list_is_bounded(hot_statements, monkeypatch):
    _run("SET statement_timeout = 1")
    _run("INSERT INTO t VALUES ($1)", executemany=True)
    _run("SELECT " + "x" * 9000)
    assert not hot_statements
    monkeypatch.setattr(database, "_HOT_STATEMENT_LIMIT", 2)
    for name in ("a", "b", "c"):
        _run(f"SELECT {name}")
    assert list(hot_statements) == ["SELECT b", "SELECT c"]


def _session_on(adapted):
    from unittest.mock import AsyncMock

    connection = SimpleNamespace(get_raw_connection=AsyncMock(return_value=SimpleNamespace(dbapi_connection=adapted)))
    return SimpleNamespace(connection=AsyncMock(return_value=connection))


async def test_an_idle_connection_prepares_only_the_statements_it_has_not_seen(hot_statements):
    from unittest.mock import AsyncMock

    hot_statements.update({"SELECT a": None, "SELECT b": None})
    adapted = SimpleNamespace(
        _prepare=AsyncMock(), _prepared_statement_cache={"SELECT a": object()}, _invalidate_schema_cache_asof=7
    )
    assert await database._prepare_hot_statements(_session_on(adapted)) == 1
    adapted._prepare.assert_awaited_once_with("SELECT b", 7)


async def test_a_driver_without_a_statement_cache_is_left_alone(hot_statements):
    hot_statements["SELECT a"] = None
    assert await database._prepare_hot_statements(_session_on(SimpleNamespace())) == 0


async def test_a_statement_that_cannot_be_prepared_does_not_fail_the_warm_up(monkeypatch, hot_statements):
    """For example a table dropped by a migration since the statement was remembered."""
    from unittest.mock import AsyncMock

    calls = []
    monkeypatch.setattr(database, "get_async_engine", lambda: SimpleNamespace(pool=SimpleNamespace(size=lambda: 2)))
    monkeypatch.setattr(database, "get_async_read_session_factory", lambda: lambda: _Session(calls))
    monkeypatch.setattr(database, "_prepare_hot_statements", AsyncMock(side_effect=RuntimeError("no such table")))
    assert await database.warm_async_pool() == 2


def test_the_engine_remembers_statements_unless_a_pooler_is_in_front(monkeypatch):
    monkeypatch.setattr(database.settings, "app_env", "production")
    monkeypatch.setattr(database.settings, "pgbouncer_enabled", False)
    built = database.create_async_db_engine()
    assert event.contains(built.sync_engine, "before_cursor_execute", database._remember_statement)

    monkeypatch.setattr(database.settings, "pgbouncer_enabled", True)
    built = database.create_async_db_engine()
    assert not event.contains(built.sync_engine, "before_cursor_execute", database._remember_statement)
