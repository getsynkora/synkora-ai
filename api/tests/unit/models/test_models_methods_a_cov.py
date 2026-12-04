"""Unit tests for pure-Python helpers on SQLAlchemy models (no database required)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.models  # noqa: F401  (ensures every mapper is registered)
from src.models.agent import Agent
from src.models.agent_api_key import AgentApiKey
from src.models.agent_api_usage import AgentApiUsage
from src.models.agent_compute import AgentCompute
from src.models.agent_context_file import AgentContextFile
from src.models.agent_domain import AgentDomain
from src.models.agent_llm_config import AgentLLMConfig
from src.models.agent_output_config import AgentOutputConfig, AgentOutputDelivery, DeliveryStatus, OutputProvider
from src.models.agent_revenue import AgentRevenue, RevenueStatus
from src.models.agent_role import AgentRole
from src.models.agent_tool_call_log import AgentToolCallLog
from src.models.agent_widget import AgentWidget
from src.models.app import App, AppMode, AppStatus
from src.models.app_review import AppReview
from src.models.base import BaseModel
from src.models.conversation import Conversation, ConversationStatus
from src.models.credit_topup import CreditTopup, TopupStatus
from src.models.custom_tool import CustomTool
from src.models.database_connection import DatabaseConnection
from src.models.tenant import Account, Tenant

TENANT_ID = uuid.uuid4()
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _result(scalar=None, scalars=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = scalars or []
    return res


# --------------------------------------------------------------------------- base


class TestBaseModel:
    def test_tablename_generated_from_class_name(self):
        fake_cls = type("CamelCaseThing", (), {})
        assert BaseModel.__dict__["__tablename__"].fget(fake_cls) == "camel_case_things"

    def test_to_dict_converts_uuid_and_datetime_and_honours_exclude(self):
        tid = uuid.uuid4()
        tenant = Tenant(id=tid, name="Acme", created_at=NOW)
        data = tenant.to_dict(exclude={"name"})
        assert data["id"] == str(tid)
        assert data["created_at"] == NOW.isoformat()
        assert "name" not in data

    def test_update_from_dict_skips_protected_excluded_and_unknown(self):
        tid = uuid.uuid4()
        tenant = Tenant(id=tid, name="Acme")
        tenant.update_from_dict(
            {"id": uuid.uuid4(), "name": "New", "domain": "x.io", "no_such_attr": 1, "status": "HACKED"},
            exclude={"domain"},
        )
        assert tenant.id == tid
        assert tenant.name == "New"
        assert tenant.domain is None
        assert not hasattr(tenant, "no_such_attr") or tenant.__dict__.get("no_such_attr") is None
        assert tenant.status != "HACKED"

    def test_update_from_dict_without_exclude(self):
        tenant = Tenant(name="Acme")
        tenant.update_from_dict({"name": "Other"})
        assert tenant.name == "Other"

    def test_status_mixin_is_active(self):
        assert Tenant(status="ACTIVE").is_active is True
        assert Tenant(status="SUSPENDED").is_active is False

    def test_soft_delete_and_restore(self):
        conv = Conversation()
        assert conv.is_deleted is False
        user_id = uuid.uuid4()
        conv.soft_delete(user_id)
        assert conv.is_deleted is True
        assert conv.deleted_by == user_id
        conv.restore()
        assert conv.deleted_at is None
        assert conv.deleted_by is None

    def test_soft_delete_without_user(self):
        conv = Conversation()
        conv.soft_delete()
        assert conv.is_deleted is True
        assert conv.deleted_by is None

    def test_account_to_dict_never_exposes_password_hash(self):
        account = Account(email="a@b.c", password_hash="secret-hash")
        data = account.to_dict()
        assert "password_hash" not in data
        assert data["email"] == "a@b.c"


# --------------------------------------------------------------------------- agent


class TestAgent:
    def test_success_rate(self):
        assert Agent(execution_count=0, success_count=0).success_rate == 0.0
        assert Agent(execution_count=4, success_count=3).success_rate == 75.0

    def test_to_dict_strips_api_key_and_adds_success_rate(self):
        agent = Agent(agent_name="a", llm_config={"api_key": "sk-1", "model": "m"}, execution_count=2, success_count=1)
        data = agent.to_dict()
        assert data["llm_config"] == {"model": "m"}
        assert data["success_rate"] == 50.0
        # the original config is not mutated
        assert agent.llm_config["api_key"] == "sk-1"

    def test_to_dict_with_secrets_keeps_api_key(self):
        agent = Agent(agent_name="a", llm_config={"api_key": "sk-1"}, execution_count=0, success_count=0)
        data = agent.to_dict_with_secrets()
        assert data["llm_config"] == {"api_key": "sk-1"}
        assert data["success_rate"] == 0.0

    async def test_get_sub_agents_returns_list(self):
        sub = Agent(agent_name="sub")
        db = AsyncMock()
        db.execute.return_value = _result(scalars=[sub])
        agent = Agent(id=uuid.uuid4(), agent_name="root")

        assert await agent.get_sub_agents(db) == [sub]
        assert await agent.get_sub_agents(db, active_only=False) == [sub]
        assert db.execute.await_count == 2
        active_sql = str(db.execute.await_args_list[0].args[0])
        inactive_sql = str(db.execute.await_args_list[1].args[0])
        assert "is_active" in active_sql
        assert "is_active" not in inactive_sql.split("WHERE", 1)[1]

    async def test_find_agent_by_name_sub_agents_scope(self):
        sub = Agent(agent_name="helper")
        db = AsyncMock()
        db.execute.return_value = _result(scalars=[sub])
        agent = Agent(id=uuid.uuid4(), agent_name="root", transfer_scope="sub_agents")
        assert await agent.find_agent_by_name("helper", db) is sub
        assert await agent.find_agent_by_name("missing", db) is None

    async def test_find_agent_by_name_siblings_scope(self):
        sibling = Agent(agent_name="sib")
        parent = Agent(id=uuid.uuid4(), agent_name="parent")
        db = AsyncMock()
        db.execute.side_effect = [_result(scalar=parent), _result(scalars=[sibling])]
        agent = Agent(
            id=uuid.uuid4(), agent_name="me", transfer_scope="siblings", parent_agent_id=parent.id, tenant_id=TENANT_ID
        )
        assert await agent.find_agent_by_name("sib", db) is sibling

    async def test_find_agent_by_name_siblings_without_parent(self):
        db = AsyncMock()
        agent = Agent(id=uuid.uuid4(), agent_name="me", transfer_scope="siblings", parent_agent_id=None)
        assert await agent.find_agent_by_name("sib", db) is None
        db.execute.assert_not_awaited()

    async def test_find_agent_by_name_siblings_parent_missing(self):
        db = AsyncMock()
        db.execute.return_value = _result(scalar=None)
        agent = Agent(id=uuid.uuid4(), agent_name="me", transfer_scope="siblings", parent_agent_id=uuid.uuid4())
        assert await agent.find_agent_by_name("sib", db) is None

    async def test_find_agent_by_name_parent_scope_returns_parent(self):
        parent = Agent(id=uuid.uuid4(), agent_name="boss")
        db = AsyncMock()
        db.execute.return_value = _result(scalar=parent)
        agent = Agent(id=uuid.uuid4(), agent_name="me", transfer_scope="parent", parent_agent_id=parent.id)
        assert await agent.find_agent_by_name("boss", db) is parent

    async def test_find_agent_by_name_parent_scope_falls_back_to_siblings(self):
        parent = Agent(id=uuid.uuid4(), agent_name="boss")
        sibling = Agent(agent_name="sib")
        db = AsyncMock()
        db.execute.side_effect = [_result(scalar=parent), _result(scalars=[sibling])]
        agent = Agent(id=uuid.uuid4(), agent_name="me", transfer_scope="parent", parent_agent_id=parent.id)
        assert await agent.find_agent_by_name("sib", db) is sibling

    async def test_find_agent_by_name_parent_scope_no_parent_row(self):
        db = AsyncMock()
        db.execute.return_value = _result(scalar=None)
        agent = Agent(id=uuid.uuid4(), agent_name="me", transfer_scope="parent", parent_agent_id=uuid.uuid4())
        assert await agent.find_agent_by_name("x", db) is None

    async def test_find_agent_by_name_unknown_scope(self):
        agent = Agent(id=uuid.uuid4(), agent_name="me", transfer_scope="none")
        assert await agent.find_agent_by_name("x", AsyncMock()) is None

    async def test_get_root_agent_walks_up(self):
        root = Agent(id=uuid.uuid4(), agent_name="root", parent_agent_id=None)
        mid = Agent(id=uuid.uuid4(), agent_name="mid", parent_agent_id=root.id)
        leaf = Agent(id=uuid.uuid4(), agent_name="leaf", parent_agent_id=mid.id)
        db = AsyncMock()
        db.execute.side_effect = [_result(scalar=mid), _result(scalar=root)]
        assert await leaf.get_root_agent(db) is root

    async def test_get_root_agent_without_parent_returns_self(self):
        agent = Agent(id=uuid.uuid4(), agent_name="solo", parent_agent_id=None)
        assert await agent.get_root_agent(AsyncMock()) is agent

    async def test_get_root_agent_stops_when_parent_missing(self):
        leaf = Agent(id=uuid.uuid4(), agent_name="leaf", parent_agent_id=uuid.uuid4())
        db = AsyncMock()
        db.execute.return_value = _result(scalar=None)
        assert await leaf.get_root_agent(db) is leaf

    async def test_get_root_agent_breaks_on_cycle(self):
        a_id, b_id = uuid.uuid4(), uuid.uuid4()
        a = Agent(id=a_id, agent_name="a", parent_agent_id=b_id)
        b = Agent(id=b_id, agent_name="b", parent_agent_id=a_id)
        db = AsyncMock()
        db.execute.return_value = _result(scalar=b)
        assert await a.get_root_agent(db) is b
        assert db.execute.await_count == 1


# --------------------------------------------------------------------------- agent_* models


class TestAgentApiKey:
    def test_generate_api_key(self):
        full_key, prefix = AgentApiKey.generate_api_key()
        assert full_key.startswith("sk_live_")
        assert prefix == full_key[:20]
        assert AgentApiKey.generate_api_key()[0] != full_key

    def test_expiry_and_validity(self):
        assert AgentApiKey(expires_at=None).is_expired is False
        expired = AgentApiKey(expires_at=datetime.now(UTC) - timedelta(days=1), is_active=True)
        assert expired.is_expired is True
        assert expired.is_valid is False
        fresh = AgentApiKey(expires_at=datetime.now(UTC) + timedelta(days=1), is_active=True)
        assert fresh.is_valid is True
        assert AgentApiKey(expires_at=None, is_active=False).is_valid is False

    def test_update_last_used(self):
        key = AgentApiKey()
        before = datetime.now(UTC)
        key.update_last_used()
        assert key.last_used_at >= before

    def test_to_dict_defaults_and_hides_key(self):
        key = AgentApiKey(key_name="k", is_active=True)
        data = key.to_dict()
        assert "api_key" not in data
        assert data["permissions"] == ["chat"]
        assert data["allowed_ips"] == []
        assert data["allowed_origins"] == []
        assert data["key_metadata"] == {}
        assert data["is_expired"] is False
        assert data["is_valid"] is True

    def test_to_dict_keeps_explicit_values(self):
        key = AgentApiKey(
            permissions=["chat", "stream"],
            allowed_ips=["1.1.1.1"],
            allowed_origins=["https://a"],
            key_metadata={"a": 1},
        )
        data = key.to_dict(exclude={"key_name"})
        assert data["permissions"] == ["chat", "stream"]
        assert data["allowed_ips"] == ["1.1.1.1"]
        assert data["allowed_origins"] == ["https://a"]
        assert data["key_metadata"] == {"a": 1}
        assert "key_name" not in data


class TestAgentApiUsage:
    @pytest.mark.parametrize(
        ("status", "success", "error"),
        [(200, True, False), (299, True, False), (302, False, False), (500, False, True)],
    )
    def test_status_flags(self, status, success, error):
        usage = AgentApiUsage(status_code=status)
        assert usage.is_success is success
        assert usage.is_error is error

    def test_to_dict(self):
        data = AgentApiUsage(status_code=404).to_dict()
        assert data["request_metadata"] == {}
        assert data["is_success"] is False
        assert data["is_error"] is True
        assert AgentApiUsage(status_code=200, request_metadata={"a": 1}).to_dict()["request_metadata"] == {"a": 1}


class TestAgentCompute:
    def test_credentials_round_trip(self):
        compute = AgentCompute()
        assert compute.get_credentials() is None
        compute.set_credentials("ssh-private-key")
        assert compute.remote_credentials_encrypted != "ssh-private-key"
        assert compute.get_credentials() == "ssh-private-key"

    def test_to_dict_omits_raw_credentials(self):
        compute = AgentCompute(id=uuid.uuid4(), remote_host="h", last_connected_at=NOW, created_at=NOW)
        compute.set_credentials("pw")
        data = compute.to_dict()
        assert data["has_credentials"] is True
        assert data["remote_host"] == "h"
        assert data["last_connected_at"] == NOW.isoformat()
        assert data["updated_at"] is None
        assert "pw" not in str(data)


class TestAgentContextFile:
    def test_status_flags(self):
        assert AgentContextFile(extraction_status="COMPLETED").is_extraction_complete is True
        assert AgentContextFile(extraction_status="FAILED").is_extraction_failed is True
        assert AgentContextFile(extraction_status="PENDING").is_extraction_pending is True

    def test_file_extension_and_size(self):
        f = AgentContextFile(filename="Report.Final.PDF", file_size=3 * 1024 * 1024)
        assert f.file_extension == "pdf"
        assert f.file_size_mb == 3.0
        assert AgentContextFile(filename="README").file_extension == ""

    def test_to_dict_adds_computed_fields(self):
        f = AgentContextFile(filename="a.txt", file_size=1024 * 1024 // 2, extraction_status="PENDING")
        data = f.to_dict()
        assert data["file_extension"] == "txt"
        assert data["file_size_mb"] == 0.5
        assert data["is_extraction_complete"] is False
        assert data["is_extraction_failed"] is False
        assert data["is_extraction_pending"] is True


class TestAgentDomain:
    def test_public_url_custom_domain(self):
        base = {"subdomain": "bot.synkora.ai", "domain": "bot.acme.com", "is_custom_domain": True, "is_verified": True}
        assert AgentDomain(**base, ssl_enabled=True).public_url == "https://bot.acme.com"
        assert AgentDomain(**base, ssl_enabled=False).public_url == "http://bot.acme.com"

    def test_public_url_falls_back_to_subdomain(self):
        d = AgentDomain(subdomain="bot.synkora.ai", domain="bot.acme.com", is_custom_domain=True, is_verified=False)
        assert d.public_url == "https://bot.synkora.ai"

    def test_to_dict_includes_public_url(self):
        data = AgentDomain(subdomain="s.synkora.ai").to_dict()
        assert data["public_url"] == "https://s.synkora.ai"
        assert data["subdomain"] == "s.synkora.ai"


class TestAgentLLMConfig:
    def test_to_dict_hides_api_key_by_default(self):
        cfg = AgentLLMConfig(provider="openai", model_name="gpt", api_key="sk")
        assert "api_key" not in cfg.to_dict()
        assert cfg.to_dict(include_api_key=True)["api_key"] == "sk"

    def test_to_model_config_dict(self):
        cfg = AgentLLMConfig(provider="openai", model_name="gpt", api_key="sk", temperature=0.2, max_tokens=10)
        assert cfg.to_model_config_dict() == {
            "provider": "openai",
            "model_name": "gpt",
            "api_key": "sk",
            "temperature": 0.2,
            "max_tokens": 10,
            "top_p": None,
            "api_base": None,
            "additional_params": {},
        }


class TestAgentOutputConfig:
    def test_to_dict_without_stats(self):
        provider = next(iter(OutputProvider))
        cfg = AgentOutputConfig(id=uuid.uuid4(), name="out", provider=provider, created_at=NOW)
        data = cfg.to_dict()
        assert data["name"] == "out"
        assert data["provider"] == provider.value
        assert data["slack_bot_id"] is None
        assert data["created_at"] == NOW.isoformat()
        assert "stats" not in data

    def test_to_dict_with_stats(self):
        cfg = AgentOutputConfig(name="out")
        cfg.deliveries = [
            AgentOutputDelivery(status=DeliveryStatus.DELIVERED),
            AgentOutputDelivery(status=DeliveryStatus.DELIVERED),
            AgentOutputDelivery(status=DeliveryStatus.FAILED),
            AgentOutputDelivery(status=DeliveryStatus.PENDING),
        ]
        stats = cfg.to_dict(include_stats=True)["stats"]
        assert stats == {"total_deliveries": 4, "successful": 2, "failed": 1, "success_rate": 50.0}

    def test_to_dict_with_stats_no_deliveries(self):
        stats = AgentOutputConfig(name="out").to_dict(include_stats=True)["stats"]
        assert stats["total_deliveries"] == 0
        assert stats["success_rate"] == 0

    def test_delivery_to_dict(self):
        event_id = uuid.uuid4()
        delivery = AgentOutputDelivery(
            status=DeliveryStatus.FAILED, webhook_event_id=event_id, error_message="boom", delivered_at=NOW
        )
        data = delivery.to_dict()
        assert data["status"] == DeliveryStatus.FAILED.value
        assert data["webhook_event_id"] == str(event_id)
        assert data["error_message"] == "boom"
        assert data["delivered_at"] == NOW.isoformat()
        assert data["provider"] is None


class TestAgentRevenue:
    def test_status_helpers(self):
        rev = AgentRevenue(status=RevenueStatus.PENDING)
        assert rev.is_pending is True
        assert rev.is_paid is False
        rev.mark_as_paid("po_123")
        assert rev.is_paid is True
        assert rev.payout_reference == "po_123"
        rev.mark_as_failed("bank rejected")
        assert rev.status == RevenueStatus.FAILED
        assert rev.notes == "bank rejected"


class TestAgentRole:
    def test_render_system_prompt_defaults(self):
        role = AgentRole(system_prompt_template="P={project_name} D={project_description} X={unknown}")
        assert role.render_system_prompt() == "P=Unknown Project D=No description provided X={unknown}"

    def test_render_system_prompt_with_context_and_injection_guard(self):
        role = AgentRole(system_prompt_template="{project_name}|{extra}|{obj}|{project_name.__class__}")
        rendered = role.render_system_prompt(
            project_name="Apollo", project_description="d", additional_context={"extra": "E", "obj": object()}
        )
        assert rendered == "Apollo|E|{obj}|{project_name.__class__}"


class TestAgentToolCallLog:
    def test_table_definition(self):
        assert AgentToolCallLog.__tablename__ == "agent_tool_call_logs"
        cols = AgentToolCallLog.__table__.columns
        assert cols["tenant_id"].nullable is False
        assert cols["tool_name"].nullable is False
        assert cols["agent_id"].foreign_keys == set()
        index_names = {ix.name for ix in AgentToolCallLog.__table__.indexes}
        assert {"ix_tool_call_tenant_agent_created", "ix_tool_call_conversation_created"} <= index_names

    def test_instantiation(self):
        log = AgentToolCallLog(tenant_id=TENANT_ID, tool_name="search", tool_args={"q": "x"}, duration_ms=5)
        assert log.tool_name == "search"
        assert log.to_dict()["tool_args"] == {"q": "x"}


class TestAgentWidget:
    def test_generate_api_key(self):
        from src.services.agents.security import decrypt_value

        plain, encrypted, prefix = AgentWidget.generate_api_key()
        assert plain.startswith("swk_")
        assert prefix == plain[:20]
        assert encrypted != plain
        assert decrypt_value(encrypted) == plain

    def test_to_dict_defaults(self):
        data = AgentWidget(widget_name="w").to_dict()
        assert data["allowed_domains"] == []
        assert data["theme_config"] == {}

    def test_to_dict_keeps_values(self):
        data = AgentWidget(allowed_domains=["a.com"], theme_config={"c": "red"}).to_dict()
        assert data["allowed_domains"] == ["a.com"]
        assert data["theme_config"] == {"c": "red"}


# --------------------------------------------------------------------------- app / reviews / conversation


class TestApp:
    def _app(self, **kw):
        defaults = {"name": "app", "mode": next(iter(AppMode)), "status": AppStatus.ACTIVE}
        defaults.update(kw)
        return App(**defaults)

    def test_to_dict(self):
        app = self._app(model_config={"m": 1}, app_config={"a": 2}, created_at=NOW)
        data = app.to_dict()
        assert data["name"] == "app"
        assert data["status"] == AppStatus.ACTIVE.value
        assert data["created_at"] == NOW.isoformat()
        assert "model_config" not in data
        with_cfg = app.to_dict(include_config=True)
        assert with_cfg["model_config"] == {"m": 1}
        assert with_cfg["app_config"] == {"a": 2}

    def test_is_active_and_can_execute(self):
        assert self._app(model_config={"m": 1}).can_execute() is True
        assert self._app(model_config=None).can_execute() is False
        deleted = self._app(model_config={"m": 1}, deleted_at=NOW)
        assert deleted.is_active() is False
        assert deleted.can_execute() is False
        inactive_status = next(s for s in AppStatus if s != AppStatus.ACTIVE)
        assert self._app(status=inactive_status).is_active() is False


class TestAppReview:
    def test_to_dict_computed_fields(self):
        review = AppReview(rating=5, has_response=True, review_date=NOW, response_date=NOW)
        data = review.to_dict()
        assert data["is_positive"] is True
        assert data["is_negative"] is False
        assert data["has_developer_response"] is True
        assert data["review_date"] == NOW.isoformat()
        assert data["response_date"] == NOW.isoformat()

    def test_to_dict_negative_without_dates(self):
        data = AppReview(rating=1, has_response=False).to_dict()
        assert data["is_negative"] is True
        assert data["is_positive"] is False
        assert data["review_date"] is None

    def test_is_recent(self):
        assert AppReview(review_date=None).is_recent is False
        assert AppReview(review_date=datetime.now(UTC) - timedelta(days=2)).is_recent is True
        assert AppReview(review_date=datetime.now(UTC) - timedelta(days=45)).is_recent is False

    def test_needs_response(self):
        recent = datetime.now(UTC) - timedelta(days=1)
        assert AppReview(rating=2, has_response=False, review_date=recent).needs_response is True
        assert AppReview(rating=2, has_response=True, review_date=recent).needs_response is False
        assert AppReview(rating=5, has_response=False, review_date=recent).needs_response is False
        assert AppReview(rating=2, has_response=False, review_date=None).needs_response is False


class TestConversation:
    def test_to_dict_defaults(self):
        conv = Conversation(id=uuid.uuid4(), name="c", status=ConversationStatus.ACTIVE, message_count=0)
        data = conv.to_dict()
        assert data["name"] == "c"
        assert data["source"] == "web"
        assert data["status"] == ConversationStatus.ACTIVE.value
        assert data["account_id"] is None
        assert "messages" not in data
        assert "messages" not in conv.to_dict(include_messages=True)

    def test_to_dict_with_messages(self):
        conv = Conversation(status=ConversationStatus.ACTIVE, source="slack", account_id=uuid.uuid4(), closed_at=NOW)
        conv.messages = []
        fake_message = SimpleNamespace(to_dict=lambda: {"content": "hi"})
        # bypass relationship instrumentation: only the serialisation contract matters here
        object.__setattr__(conv, "__dict__", {**conv.__dict__, "messages": [fake_message]})
        data = conv.to_dict(include_messages=True)
        assert data["messages"] == [{"content": "hi"}]
        assert data["source"] == "slack"
        assert data["closed_at"] == NOW.isoformat()

    def test_is_active(self):
        assert Conversation(status=ConversationStatus.ACTIVE).is_active() is True
        assert Conversation(status=ConversationStatus.ACTIVE, deleted_at=NOW).is_active() is False
        other = next(s for s in ConversationStatus if s != ConversationStatus.ACTIVE)
        assert Conversation(status=other).is_active() is False


# --------------------------------------------------------------------------- billing / tools / db connections


class TestCreditTopup:
    def test_status_flags(self):
        assert CreditTopup(status=TopupStatus.COMPLETED).is_completed is True
        assert CreditTopup(status=TopupStatus.PENDING).is_pending is True
        assert CreditTopup(status=TopupStatus.FAILED).is_failed is True

    def test_price_per_credit(self):
        assert CreditTopup(credits=100, amount=Decimal("25.00")).price_per_credit == Decimal("0.25")
        assert CreditTopup(credits=0, amount=Decimal("25.00")).price_per_credit == Decimal("0")

    def test_mark_as_completed_stripe(self):
        topup = CreditTopup(status=TopupStatus.PENDING)
        topup.mark_as_completed(stripe_payment_intent_id="pi_1")
        assert topup.is_completed is True
        assert topup.stripe_payment_intent_id == "pi_1"
        assert topup.payment_provider == "stripe"
        assert topup.completed_at is not None

    def test_mark_as_completed_paddle(self):
        topup = CreditTopup(status=TopupStatus.PENDING)
        topup.mark_as_completed(paddle_transaction_id="txn_1")
        assert topup.paddle_transaction_id == "txn_1"
        assert topup.payment_provider == "paddle"

    def test_mark_as_failed(self):
        topup = CreditTopup(status=TopupStatus.PENDING)
        topup.mark_as_failed()
        assert topup.is_failed is True


class TestCustomTool:
    def test_to_dict_hides_auth_config(self):
        tool = CustomTool(name="t", auth_config={"token": "x"})
        assert "auth_config" not in tool.to_dict()
        assert tool.to_dict(include_auth=True)["auth_config"] == {"token": "x"}

    def test_get_operations_empty(self):
        assert CustomTool(openapi_schema=None).get_operations() == []
        assert CustomTool(openapi_schema={"info": {}}).get_operations() == []

    def test_get_operations_filters_http_methods(self):
        schema = {
            "paths": {
                "/pets": {
                    "get": {"operationId": "listPets", "summary": "List"},
                    "POST": {"operationId": "createPet"},
                    "parameters": [{"name": "x"}],
                }
            }
        }
        ops = CustomTool(openapi_schema=schema).get_operations()
        assert len(ops) == 2
        assert {op["path"] for op in ops} == {"/pets"}
        assert sorted(str(op["method"]).lower() for op in ops) == ["get", "post"]


class TestDatabaseConnection:
    def test_connection_params_encrypts_sensitive_keys(self):
        conn = DatabaseConnection()
        conn.connection_params = {
            "private_key": "PK",
            "service_account_json": {"type": "service_account"},
            "s3_secret_access_key": "",
            "region": "us-east-1",
        }
        raw = conn._connection_params_enc
        assert raw["private_key"].startswith("enc:")
        assert raw["service_account_json"].startswith("enc:")
        assert raw["s3_secret_access_key"] == ""
        assert raw["region"] == "us-east-1"
        assert conn.connection_params == {
            "private_key": "PK",
            "service_account_json": {"type": "service_account"},
            "s3_secret_access_key": "",
            "region": "us-east-1",
        }
        assert conn.get_safe_connection_params() == {"region": "us-east-1"}

    def test_connection_params_none_and_legacy_plaintext(self):
        conn = DatabaseConnection()
        conn.connection_params = None
        assert conn.connection_params == {}
        conn._connection_params_enc = {"private_key": "legacy-plain", "x": 1}
        assert conn.connection_params == {"private_key": "legacy-plain", "x": 1}

    def test_connection_params_decrypt_failure_raises(self):
        conn = DatabaseConnection()
        conn._connection_params_enc = {"private_key": "enc:not-a-valid-token"}
        with pytest.raises(RuntimeError, match="Credential decryption failed"):
            _ = conn.connection_params

    def test_connection_params_encrypt_failure_propagates(self, monkeypatch):
        import src.services.agents.security as security

        def boom(_value):
            raise ValueError("no key")

        monkeypatch.setattr(security, "encrypt_value", boom)
        conn = DatabaseConnection()
        with pytest.raises(ValueError, match="no key"):
            conn.connection_params = {"private_key": "PK"}

    def test_password_round_trip(self):
        conn = DatabaseConnection()
        conn.set_password("hunter2")
        assert conn.password_encrypted != "hunter2"
        assert conn.get_password() == "hunter2"

    def test_to_dict_excludes_secrets(self):
        conn = DatabaseConnection(name="db", database_type="POSTGRESQL", host="h", port=5432, last_tested_at=NOW)
        conn.set_password("hunter2")
        conn.connection_params = {"private_key": "PK", "sslmode": "require"}
        data = conn.to_dict()
        assert data["name"] == "db"
        assert data["type"] == "POSTGRESQL"
        assert data["connection_params"] == {"sslmode": "require"}
        assert data["last_tested_at"] == NOW.isoformat()
        assert "password_encrypted" not in data
        assert "hunter2" not in str(data)
