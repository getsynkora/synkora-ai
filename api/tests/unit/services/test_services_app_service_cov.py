"""Unit tests for AppService (DB session mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.errors import NotFoundError
from src.services.app_service import AppService


def _db(scalar=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


async def test_get_paginate_apps_defaults():
    apps = [MagicMock(), MagicMock()]
    db = _db(items=apps)

    result = await AppService(db).get_paginate_apps("tenant-1", {})

    assert result == apps
    compiled = db.execute.await_args.args[0].compile()
    params = list(compiled.params.values())
    assert "tenant-1" in params
    assert 20 in params
    assert 0 in params
    assert "LIKE" not in str(compiled).upper()


async def test_get_paginate_apps_filters_and_escapes_name():
    db = _db(items=[])

    result = await AppService(db).get_paginate_apps(
        "tenant-1", {"mode": "chat", "name": "a%b_c\\d", "page": 3, "limit": 5}
    )

    assert result == []
    compiled = db.execute.await_args.args[0].compile()
    params = list(compiled.params.values())
    assert "chat" in params
    assert "%a\\%b\\_c\\\\d%" in params
    assert 5 in params
    assert 10 in params
    assert "ESCAPE" in str(compiled).upper()


async def test_get_paginate_apps_truncates_long_name():
    db = _db(items=[])
    await AppService(db).get_paginate_apps("t", {"name": "x" * 50})
    params = list(db.execute.await_args.args[0].compile().params.values())
    assert "%" + "x" * 30 + "%" in params


async def test_get_app_found():
    app = MagicMock()
    db = _db(scalar=app)
    assert await AppService(db).get_app("app-1", "tenant-1") is app
    params = list(db.execute.await_args.args[0].compile().params.values())
    assert "app-1" in params
    assert "tenant-1" in params


async def test_get_app_not_found():
    with pytest.raises(NotFoundError, match="App not found"):
        await AppService(_db(scalar=None)).get_app("app-1", "tenant-1")


async def test_update_app_only_changes_given_fields():
    db = _db()
    app = SimpleNamespace(name="old", description="old-d", icon="old-i", icon_background="old-bg")

    result = await AppService(db).update_app(app, {"name": "new", "icon_background": "#fff"})

    assert result is app
    assert app.name == "new"
    assert app.description == "old-d"
    assert app.icon == "old-i"
    assert app.icon_background == "#fff"
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(app)


async def test_update_app_all_fields():
    db = _db()
    app = SimpleNamespace(name="old", description="old-d", icon="old-i", icon_background="old-bg")
    await AppService(db).update_app(app, {"name": "n", "description": "d", "icon": "i", "icon_background": "b"})
    assert (app.name, app.description, app.icon, app.icon_background) == ("n", "d", "i", "b")
