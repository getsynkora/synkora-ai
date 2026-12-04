"""Unit tests for src/router_registry.py."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src import router_registry as rr
from src.router_registry import RouteConfig, register_all_routers


def test_route_config_defaults():
    config = RouteConfig(module="src.controllers.x")
    assert config.attribute == "router"
    assert config.prefix == ""
    assert config.tags == []
    assert RouteConfig(module="a").tags is not config.tags


def test_registry_entries_are_well_formed():
    assert len(rr.ROUTER_REGISTRY) > 50
    for config in rr.ROUTER_REGISTRY:
        assert isinstance(config, RouteConfig)
        assert config.module.startswith("src.")
        assert config.attribute
        assert config.prefix == "" or config.prefix.startswith("/")


def test_register_all_routers_passes_prefix_and_tags_only_when_set():
    plain_router, tagged_router = object(), object()
    modules = {
        "fake.plain": SimpleNamespace(router=plain_router),
        "fake.tagged": SimpleNamespace(public_router=tagged_router),
    }
    registry = [
        RouteConfig(module="fake.plain"),
        RouteConfig(module="fake.tagged", attribute="public_router", prefix="/api/v1/x", tags=["x"]),
    ]
    app = MagicMock()
    with (
        patch.object(rr, "ROUTER_REGISTRY", registry),
        patch.object(rr.importlib, "import_module", side_effect=lambda name: modules[name]) as import_module,
    ):
        register_all_routers(app)
    assert [c.args[0] for c in import_module.call_args_list] == ["fake.plain", "fake.tagged"]
    assert app.include_router.call_count == 2
    first, second = app.include_router.call_args_list
    assert first.args == (plain_router,)
    assert first.kwargs == {}
    assert second.args == (tagged_router,)
    assert second.kwargs == {"prefix": "/api/v1/x", "tags": ["x"]}


def test_register_all_routers_reraises_import_errors():
    app = MagicMock()
    with (
        patch.object(rr, "ROUTER_REGISTRY", [RouteConfig(module="fake.missing")]),
        patch.object(rr.importlib, "import_module", side_effect=ImportError("no module")),
    ):
        with pytest.raises(ImportError, match="no module"):
            register_all_routers(app)
    app.include_router.assert_not_called()


def test_register_all_routers_reraises_missing_attribute():
    app = MagicMock()
    with (
        patch.object(rr, "ROUTER_REGISTRY", [RouteConfig(module="fake.mod", attribute="nope")]),
        patch.object(rr.importlib, "import_module", return_value=SimpleNamespace(router=object())),
    ):
        with pytest.raises(AttributeError):
            register_all_routers(app)
    app.include_router.assert_not_called()
