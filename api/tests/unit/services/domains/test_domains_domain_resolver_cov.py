"""Unit tests for DomainResolver."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.services.domains.domain_resolver import DomainResolver


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def resolver(db):
    return DomainResolver(db)


def _agent(**overrides):
    values = {"agent_name": "Helper", "slug": "helper", "avatar": None, "description": None}
    values.update(overrides)
    return SimpleNamespace(**values)


class TestResolveAgentFromDomain:
    async def test_custom_domain_hit(self, resolver, db):
        agent = _agent()
        db.execute.return_value = _result(agent)
        assert await resolver.resolve_agent_from_domain("chat.example.com") is agent
        assert db.execute.await_count == 1

    async def test_falls_back_to_subdomain(self, resolver, db):
        agent = _agent()
        db.execute.side_effect = [_result(None), _result(agent)]
        assert await resolver.resolve_agent_from_domain("helper.synkora.ai") is agent
        assert db.execute.await_count == 2

    async def test_not_found(self, resolver, db):
        db.execute.side_effect = [_result(None), _result(None)]
        assert await resolver.resolve_agent_from_domain("nobody.synkora.ai") is None

    async def test_unexpected_error_returns_none(self, resolver):
        resolver._resolve_custom_domain = AsyncMock(side_effect=RuntimeError("boom"))
        assert await resolver.resolve_agent_from_domain("x.y") is None


class TestResolveAgentBySlug:
    async def test_found(self, resolver, db):
        agent = _agent()
        db.execute.return_value = _result(agent)
        assert await resolver.resolve_agent_by_slug("helper") is agent

    async def test_missing(self, resolver, db):
        db.execute.return_value = _result(None)
        assert await resolver.resolve_agent_by_slug("helper") is None

    async def test_db_error(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await resolver.resolve_agent_by_slug("helper") is None


class TestPrivateResolvers:
    async def test_custom_domain_db_error(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await resolver._resolve_custom_domain("chat.example.com") is None

    async def test_custom_domain_missing(self, resolver, db):
        db.execute.return_value = _result(None)
        assert await resolver._resolve_custom_domain("chat.example.com") is None

    async def test_subdomain_requires_two_parts(self, resolver, db):
        assert await resolver._resolve_subdomain("localhost") is None
        db.execute.assert_not_awaited()

    async def test_subdomain_db_error(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await resolver._resolve_subdomain("a.b.c") is None


class TestGetChatConfig:
    async def test_agent_missing_returns_fallback(self, resolver, db):
        db.execute.return_value = _result(None)
        config = await resolver.get_chat_config(str(uuid4()))
        assert config["page_title"] == "AI Chat Assistant"

    async def test_agent_defaults_without_domain(self, resolver, db):
        db.execute.return_value = _result(_agent(avatar="http://a/b.png", description="Desc"))
        config = await resolver.get_chat_config(str(uuid4()))
        assert config["page_title"] == "Helper"
        assert config["logo_url"] == "http://a/b.png"
        assert config["description"] == "Desc"
        assert config["meta_description"] == "Desc"
        assert "Helper" in config["welcome_message"]

    async def test_agent_defaults_use_empty_strings_for_missing_fields(self, resolver, db):
        db.execute.return_value = _result(_agent())
        config = await resolver.get_chat_config(str(uuid4()))
        assert config["logo_url"] == ""
        assert config["description"] == ""

    async def test_domain_specific_config_wins(self, resolver, db):
        domain_cfg = {"page_title": "Custom"}
        db.execute.side_effect = [_result(_agent()), _result(SimpleNamespace(chat_page_config=domain_cfg))]
        assert await resolver.get_chat_config(str(uuid4()), "chat.example.com") is domain_cfg

    async def test_domain_without_config_falls_back_to_agent(self, resolver, db):
        db.execute.side_effect = [_result(_agent()), _result(None), _result(None)]
        config = await resolver.get_chat_config(str(uuid4()), "chat.example.com")
        assert config["page_title"] == "Helper"

    async def test_error_returns_fallback(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        config = await resolver.get_chat_config(str(uuid4()))
        assert config["page_title"] == "AI Chat Assistant"
        assert config["show_branding"] is True


class TestGetDomainConfig:
    async def test_subdomain_match(self, resolver, db):
        sub_cfg = {"page_title": "Sub"}
        db.execute.side_effect = [
            _result(SimpleNamespace(chat_page_config=None)),
            _result(SimpleNamespace(chat_page_config=sub_cfg)),
        ]
        assert await resolver._get_domain_config("aid", "helper.synkora.ai") is sub_cfg

    async def test_no_match(self, resolver, db):
        db.execute.side_effect = [_result(None), _result(SimpleNamespace(chat_page_config={}))]
        assert await resolver._get_domain_config("aid", "helper.synkora.ai") is None

    async def test_error(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await resolver._get_domain_config("aid", "helper.synkora.ai") is None


class TestPortalResolution:
    async def test_portal_found(self, resolver, db):
        tenant_id = uuid4()
        portal = SimpleNamespace(tenant_id=tenant_id)
        db.execute.return_value = _result(portal)
        assert await resolver.resolve_portal_from_domain("ai.acme.com") is portal
        assert await resolver.resolve_portal_tenant_id("ai.acme.com") == tenant_id

    async def test_portal_missing(self, resolver, db):
        db.execute.return_value = _result(None)
        assert await resolver.resolve_portal_from_domain("ai.acme.com") is None
        assert await resolver.resolve_portal_tenant_id("ai.acme.com") is None

    async def test_portal_error(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await resolver.resolve_portal_from_domain("ai.acme.com") is None


class TestIsDomainAvailable:
    async def test_available(self, resolver, db):
        db.execute.return_value = _result(None)
        assert await resolver.is_domain_available("new.example.com") is True

    async def test_taken(self, resolver, db):
        db.execute.return_value = _result(SimpleNamespace())
        assert await resolver.is_domain_available("taken.example.com") is False

    async def test_error_is_treated_as_unavailable(self, resolver, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await resolver.is_domain_available("x.example.com") is False
