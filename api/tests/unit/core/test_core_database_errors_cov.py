"""Unit tests for src/core/database.py and src/core/errors.py."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.pool import NullPool, QueuePool

from src.core import database as mod
from src.core.errors import (
    APIError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
    safe_error_message,
)


def _settings(**overrides):
    base = {
        "app_env": "production",
        "sqlalchemy_echo": False,
        "sqlalchemy_engine_options": {"pool_size": 7, "max_overflow": 3},
        "sqlalchemy_async_engine_options": {"pool_size": 9, "connect_args": {"server_settings": {"jit": "off"}}},
        "sqlalchemy_database_uri": "postgresql://u:p@h/db",
        "sqlalchemy_async_database_uri": "postgresql+asyncpg://u:p@h/db",
        # Behind a pooler no statement listener is attached, so a stand-in engine is enough here; the listeners
        # themselves are covered in test_async_engine_round_trips.py.
        "pgbouncer_enabled": True,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _capture_listener():
    """Patch event.listens_for so the registered connect hook can be invoked directly."""
    captured = {}

    def listens_for(target, name):
        def decorator(fn):
            captured[name] = (target, fn)
            return fn

        return decorator

    return captured, patch.object(mod.event, "listens_for", side_effect=listens_for)


class TestCreateDbEngine:
    def test_production_uses_queue_pool_with_options(self):
        fake_engine = MagicMock(name="engine")
        captured, listens = _capture_listener()
        with (
            patch.object(mod, "settings", _settings()),
            patch.object(mod, "create_engine", return_value=fake_engine) as create,
            listens,
        ):
            assert mod.create_db_engine() is fake_engine
        create.assert_called_once_with(
            "postgresql://u:p@h/db", poolclass=QueuePool, echo=False, future=True, pool_size=7, max_overflow=3
        )
        assert captured["connect"][0] is fake_engine

    def test_test_env_uses_null_pool_without_pool_options(self):
        _captured, listens = _capture_listener()
        with (
            patch.object(mod, "settings", _settings(app_env="test", sqlalchemy_echo=True)),
            patch.object(mod, "create_engine", return_value=MagicMock()) as create,
            listens,
        ):
            mod.create_db_engine()
        create.assert_called_once_with("postgresql://u:p@h/db", poolclass=NullPool, echo=True, future=True)

    def test_connect_listener_sets_statement_timeout(self):
        captured, listens = _capture_listener()
        with (
            patch.object(mod, "settings", _settings()),
            patch.object(mod, "create_engine", return_value=MagicMock()),
            listens,
        ):
            mod.create_db_engine()
        dbapi_conn = MagicMock()
        cursor = dbapi_conn.cursor.return_value.__enter__.return_value
        captured["connect"][1](dbapi_conn, MagicMock())
        cursor.execute.assert_called_once_with("SET statement_timeout = '30s'")


class TestCreateAsyncDbEngine:
    def test_production_merges_server_settings(self):
        settings = _settings()
        with (
            patch.object(mod, "settings", settings),
            patch.object(mod, "create_async_engine", return_value="async-engine") as create,
        ):
            assert mod.create_async_db_engine() == "async-engine"
        create.assert_called_once_with(
            "postgresql+asyncpg://u:p@h/db",
            echo=False,
            pool_size=9,
            connect_args={"server_settings": {"jit": "off", "statement_timeout": "30000"}},
        )
        # The settings' own option dict keeps its connect_args key (only a copy is popped)
        assert "connect_args" in settings.sqlalchemy_async_engine_options

    def test_production_without_connect_args(self):
        with (
            patch.object(mod, "settings", _settings(sqlalchemy_async_engine_options={"pool_size": 2})),
            patch.object(mod, "create_async_engine") as create,
        ):
            mod.create_async_db_engine()
        assert create.call_args.kwargs["connect_args"] == {"server_settings": {"statement_timeout": "30000"}}

    def test_existing_statement_timeout_is_kept(self):
        opts = {"connect_args": {"server_settings": {"statement_timeout": "5000"}}}
        with (
            patch.object(mod, "settings", _settings(sqlalchemy_async_engine_options=opts)),
            patch.object(mod, "create_async_engine") as create,
        ):
            mod.create_async_db_engine()
        assert create.call_args.kwargs["connect_args"]["server_settings"]["statement_timeout"] == "5000"

    def test_test_env_uses_null_pool(self):
        with (
            patch.object(mod, "settings", _settings(app_env="test")),
            patch.object(mod, "create_async_engine") as create,
        ):
            mod.create_async_db_engine()
        create.assert_called_once_with("postgresql+asyncpg://u:p@h/db", echo=False, poolclass=NullPool)


class TestAsyncEngineLifecycle:
    def test_reset_async_engine(self, monkeypatch):
        monkeypatch.setattr(mod, "_async_engine", MagicMock())
        monkeypatch.setattr(mod, "_async_session_factory", MagicMock())
        mod.reset_async_engine()
        assert mod._async_engine is None
        assert mod._async_session_factory is None

    def test_get_async_engine_and_factory_are_lazy_singletons(self, monkeypatch):
        monkeypatch.setattr(mod, "_async_engine", None)
        monkeypatch.setattr(mod, "_async_session_factory", None)
        fake_engine = MagicMock(name="async_engine")
        with (
            patch.object(mod, "create_async_db_engine", return_value=fake_engine) as create,
            patch.object(mod, "async_sessionmaker", return_value="factory") as maker,
        ):
            assert mod.get_async_session_factory() == "factory"
            assert mod.get_async_session_factory() == "factory"
            assert mod.get_async_engine() is fake_engine
        create.assert_called_once_with()
        maker.assert_called_once_with(bind=fake_engine, class_=mod.AsyncSession, expire_on_commit=False)

    def test_create_celery_async_session_builds_fresh_null_pool_engine(self):
        with (
            patch.object(mod, "settings", _settings(sqlalchemy_echo=True)),
            patch.object(mod, "create_async_engine", return_value="celery-engine") as create,
            patch.object(mod, "async_sessionmaker", return_value="celery-factory") as maker,
        ):
            assert mod.create_celery_async_session() == "celery-factory"
        create.assert_called_once_with("postgresql+asyncpg://u:p@h/db", echo=True, poolclass=NullPool)
        maker.assert_called_once_with(
            bind="celery-engine", class_=mod.AsyncSession, expire_on_commit=False, autoflush=False
        )

    async def test_close_async_db_disposes_and_clears(self, monkeypatch):
        fake_engine = MagicMock()
        fake_engine.dispose = AsyncMock()
        monkeypatch.setattr(mod, "_async_engine", fake_engine)
        monkeypatch.setattr(mod, "_async_session_factory", MagicMock())
        await mod.close_async_db()
        fake_engine.dispose.assert_awaited_once()
        assert mod._async_engine is None
        assert mod._async_session_factory is None

    async def test_close_async_db_noop_without_engine(self, monkeypatch):
        sentinel = MagicMock()
        monkeypatch.setattr(mod, "_async_engine", None)
        monkeypatch.setattr(mod, "_async_session_factory", sentinel)
        await mod.close_async_db()
        assert mod._async_session_factory is sentinel


def _session():
    session = MagicMock()
    session.rollback = AsyncMock()
    session.close = AsyncMock()
    return session


class TestGetAsyncDb:
    async def test_yields_session_and_closes(self):
        session = _session()
        with patch.object(mod, "get_async_session_factory", return_value=lambda: session):
            gen = mod.get_async_db()
            assert await gen.__anext__() is session
            with pytest.raises(StopAsyncIteration):
                await gen.__anext__()
        session.close.assert_awaited_once()
        session.rollback.assert_not_awaited()

    async def test_cancelled_rolls_back_and_reraises(self):
        session = _session()
        with patch.object(mod, "get_async_session_factory", return_value=lambda: session):
            gen = mod.get_async_db()
            await gen.__anext__()
            with pytest.raises(asyncio.CancelledError):
                await gen.athrow(asyncio.CancelledError())
        session.rollback.assert_awaited_once()
        session.close.assert_awaited_once()

    async def test_cancelled_with_failing_rollback_still_reraises_cancel(self):
        session = _session()
        session.rollback.side_effect = RuntimeError("connection gone")
        with patch.object(mod, "get_async_session_factory", return_value=lambda: session):
            gen = mod.get_async_db()
            await gen.__anext__()
            with pytest.raises(asyncio.CancelledError):
                await gen.athrow(asyncio.CancelledError())
        session.close.assert_awaited_once()

    async def test_other_exception_propagates_without_rollback(self):
        session = _session()
        with patch.object(mod, "get_async_session_factory", return_value=lambda: session):
            gen = mod.get_async_db()
            await gen.__anext__()
            with pytest.raises(ValueError, match="bad"):
                await gen.athrow(ValueError("bad"))
        session.rollback.assert_not_awaited()
        session.close.assert_awaited_once()

    async def test_close_cancelled_falls_back_to_forced_close(self):
        session = _session()
        session.close.side_effect = [asyncio.CancelledError(), None]
        with patch.object(mod, "get_async_session_factory", return_value=lambda: session):
            gen = mod.get_async_db()
            await gen.__anext__()
            with pytest.raises(StopAsyncIteration):
                await gen.__anext__()
        assert session.close.await_count == 2

    async def test_close_cancelled_and_forced_close_fails_is_swallowed(self):
        session = _session()
        session.close.side_effect = [asyncio.CancelledError(), RuntimeError("still broken")]
        with patch.object(mod, "get_async_session_factory", return_value=lambda: session):
            gen = mod.get_async_db()
            await gen.__anext__()
            with pytest.raises(StopAsyncIteration):
                await gen.__anext__()
        assert session.close.await_count == 2

    async def test_close_error_is_logged_not_raised(self):
        session = _session()
        session.close.side_effect = RuntimeError("close failed")
        with (
            patch.object(mod, "get_async_session_factory", return_value=lambda: session),
            patch("logging.debug") as debug,
        ):
            gen = mod.get_async_db()
            await gen.__anext__()
            with pytest.raises(StopAsyncIteration):
                await gen.__anext__()
        debug.assert_called_once()
        assert "close failed" in debug.call_args.args[0]


class TestSyncSessions:
    def test_get_db_closes_session(self):
        session = MagicMock()
        with patch.object(mod, "SessionLocal", return_value=session):
            gen = mod.get_db()
            assert next(gen) is session
            session.close.assert_not_called()
            with pytest.raises(StopIteration):
                next(gen)
        session.close.assert_called_once()

    def test_get_db_closes_on_error(self):
        session = MagicMock()
        with patch.object(mod, "SessionLocal", return_value=session):
            gen = mod.get_db()
            next(gen)
            with pytest.raises(KeyError):
                gen.throw(KeyError("x"))
        session.close.assert_called_once()

    def test_get_db_context_commits(self):
        session = MagicMock()
        with patch.object(mod, "SessionLocal", return_value=session), mod.get_db_context() as db:
            assert db is session
        session.commit.assert_called_once()
        session.rollback.assert_not_called()
        session.close.assert_called_once()

    def test_get_db_context_rolls_back_on_error(self):
        session = MagicMock()
        with (
            patch.object(mod, "SessionLocal", return_value=session),
            pytest.raises(ValueError, match="boom"),
            mod.get_db_context(),
        ):
            raise ValueError("boom")
        session.commit.assert_not_called()
        session.rollback.assert_called_once()
        session.close.assert_called_once()

    def test_init_drop_close(self):
        fake_engine = MagicMock()
        with (
            patch.object(mod, "engine", fake_engine),
            patch.object(mod.Base.metadata, "create_all") as create_all,
            patch.object(mod.Base.metadata, "drop_all") as drop_all,
        ):
            mod.init_db()
            mod.drop_db()
            mod.close_db()
        create_all.assert_called_once_with(bind=fake_engine)
        drop_all.assert_called_once_with(bind=fake_engine)
        fake_engine.dispose.assert_called_once_with()


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------


class TestErrors:
    def test_defaults(self):
        err = APIError()
        assert str(err) == "Internal server error"
        assert err.details == {}
        assert err.to_dict() == {"error": {"code": "internal_error", "message": "Internal server error", "status": 500}}

    def test_custom_message_code_and_details(self):
        err = BadRequestError("Nope", error_code="custom_code", details={"field": "name"})
        assert str(err) == "Nope"
        assert err.to_dict() == {
            "error": {"code": "custom_code", "message": "Nope", "status": 400, "details": {"field": "name"}}
        }
        # Class-level defaults are untouched by instance overrides
        assert BadRequestError.error_code == "bad_request"
        assert BadRequestError.message == "Bad request"

    def test_subclass_hierarchy(self):
        assert PermissionDeniedError().to_dict()["error"] == {
            "code": "permission_denied",
            "message": "Permission denied",
            "status": 403,
        }
        assert ValidationError().code == 400
        assert NotFoundError().to_dict()["error"]["status"] == 404

    def test_safe_error_message_development_includes_type(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        assert safe_error_message(KeyError("secret"), "Failed", include_type=True) == "Failed (KeyError)"

    def test_safe_error_message_development_without_type(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        assert safe_error_message(KeyError("secret"), "Failed") == "Failed"

    def test_safe_error_message_production_hides_type(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        assert safe_error_message(KeyError("secret"), include_type=True) == "An unexpected error occurred"
