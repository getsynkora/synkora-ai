"""Regression tests: data sources, Paddle webhooks, agent database tools and e-mail output templates."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.controllers.data_sources as ds_module
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models import DeliveryStatus, OutputProvider
from src.models.data_source import DataSourceStatus, DataSourceType
from src.models.database_connection import DatabaseConnectionType
from src.models.tenant_subscription import SubscriptionStatus, TenantSubscription
from src.services.agent_output_service import AgentOutputService, EmailOutputProvider
from src.services.agents import adk_tools
from src.services.agents.adk_tools import ADKToolRegistry
from src.services.agents.internal_tools import database_tools, elasticsearch_tools
from src.services.agents.internal_tools import platform_tools as pt
from src.services.billing import paddle_service as paddle_mod
from src.services.billing.paddle_service import PaddleService
from src.services.data_sources.config_secrets import ConfigSecretError, merge_config_update
from src.services.email.email_template_apply_service import resolve_agent_email_template
from src.tasks import analysis_tasks
from src.tasks import database_tasks as dbt

pytestmark = pytest.mark.unit

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
CONN_ID = str(uuid.uuid4())
OTHER_CONN_ID = str(uuid.uuid4())


def _sql(statement) -> str:
    return str(statement.compile(compile_kwargs={"literal_binds": True}))


# ---------------------------------------------------------------------------
# Data source: a host change must not keep a stored OAuth / linked-app token
# ---------------------------------------------------------------------------


class TestDataSourceHostChangeKeepsNoToken:
    def test_endpoint_change_with_an_external_credential_is_refused(self):
        stored = {"base_url": "https://gitlab.corp.example", "projects": ["a"]}
        with pytest.raises(ConfigSecretError, match="endpoint cannot be changed"):
            merge_config_update(stored, {"base_url": "https://attacker.example"}, has_external_credential=True)
        # Dropping the field moves the connector to its default host, which is a change too.
        with pytest.raises(ConfigSecretError):
            merge_config_update(stored, {"projects": ["a"]}, has_external_credential=True)

    def test_other_config_changes_with_an_external_credential_still_work(self):
        stored = {"base_url": "https://gitlab.corp.example", "projects": ["a"]}
        merged = merge_config_update(
            stored, {"base_url": "https://gitlab.corp.example", "projects": ["a", "b"]}, has_external_credential=True
        )
        assert merged == {"base_url": "https://gitlab.corp.example", "projects": ["a", "b"]}

    def test_endpoint_change_without_any_stored_credential_is_allowed(self):
        merged = merge_config_update({"base_url": "https://old.example"}, {"base_url": "https://new.example"})
        assert merged == {"base_url": "https://new.example"}

    @pytest.fixture
    def client(self):
        app = FastAPI()
        app.include_router(ds_module.router)
        db = AsyncMock()
        db.add = MagicMock()

        async def mock_db():
            yield db

        app.dependency_overrides[get_async_db] = mock_db
        app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
        app.dependency_overrides[ds_module._require_admin] = lambda: None
        app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
        return TestClient(app), db

    def _data_source(self, **credential):
        ds = MagicMock()
        ds.id = 7
        ds.tenant_id = TENANT_ID
        ds.knowledge_base_id = 1
        ds.name = "GitLab"
        ds.type = DataSourceType.GITLAB
        ds.status = DataSourceStatus.ACTIVE
        ds.config = {"base_url": "https://gitlab.corp.example"}
        ds.sync_enabled = True
        ds.last_sync_at = None
        ds.last_error = None
        ds.total_documents = 0
        ds.created_at = ds.updated_at = datetime.now(UTC)
        ds.oauth_app = None
        ds.oauth_app_id = None
        ds.slack_bot_id = None
        ds.access_token_encrypted = None
        ds.refresh_token_encrypted = None
        for key, value in credential.items():
            setattr(ds, key, value)
        return ds

    @pytest.mark.parametrize(
        "credential",
        [{"oauth_app_id": 5}, {"access_token_encrypted": "gAAAAA-token"}, {"slack_bot_id": uuid.uuid4()}],
    )
    def test_update_cannot_repoint_a_source_that_holds_a_token(self, client, credential):
        """A tenant admin repoints an OAuth-connected source at their own host; test-connection then sends the token."""
        http, db = client
        ds = self._data_source(**credential)
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=ds))

        with patch.object(ds_module, "_require_allowed_endpoint", AsyncMock()):
            response = http.put("/data-sources/7", json={"config": {"base_url": "https://attacker.example"}})

        assert response.status_code == 400
        assert "endpoint cannot be changed" in response.json()["detail"]
        assert ds.config == {"base_url": "https://gitlab.corp.example"}
        db.commit.assert_not_awaited()

    def test_update_of_other_fields_on_an_oauth_source_still_works(self, client):
        http, db = client
        ds = self._data_source(oauth_app_id=5)
        db.execute.return_value = MagicMock(
            scalar_one_or_none=MagicMock(return_value=ds), scalar_one=MagicMock(return_value=ds)
        )

        with patch.object(ds_module, "_require_allowed_endpoint", AsyncMock()):
            response = http.put(
                "/data-sources/7", json={"config": {"base_url": "https://gitlab.corp.example", "projects": ["x"]}}
            )

        assert response.status_code == 200
        assert ds.config == {"base_url": "https://gitlab.corp.example", "projects": ["x"]}
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# Paddle: the tenant comes from what the server stored, not from custom_data
# ---------------------------------------------------------------------------


class _BillingDb:
    """In-memory stand-in that answers the webhook's lookups from a list of subscription rows."""

    def __init__(self, rows, plans):
        self.rows = rows
        self.plans = plans  # price id -> plan
        self.added = []
        self.commit = AsyncMock()
        self.refresh = AsyncMock()

    def add(self, obj):
        self.added.append(obj)

    async def execute(self, statement):
        sql = _sql(statement)
        where = sql.split("WHERE", 1)[1]
        result = MagicMock()
        if "FROM subscription_plans" in sql:
            matches = [plan for price, plan in self.plans.items() if f"'{price}'" in where]
        elif "paddle_subscription_id" in where:
            matches = [r for r in self.rows if r.paddle_subscription_id and f"'{r.paddle_subscription_id}'" in where]
        elif "paddle_customer_id" in where:
            matches = [r for r in self.rows if r.paddle_customer_id and f"'{r.paddle_customer_id}'" in where]
        else:
            matches = [r for r in self.rows if str(r.tenant_id) in where or r.tenant_id.hex in where]
        result.scalar_one_or_none.return_value = matches[0] if matches else None
        result.scalars.return_value.all.return_value = matches
        return result


def _row(tenant_id, plan_id, **kw):
    defaults = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "plan_id": plan_id,
        "status": SubscriptionStatus.ACTIVE,
        "payment_provider": "paddle",
        "paddle_subscription_id": None,
        "paddle_customer_id": None,
        "cancel_at_period_end": False,
        "cancelled_at": None,
        "current_period_start": "start",
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestPaddleTenantBinding:
    CHEAP = SimpleNamespace(id=uuid.uuid4())
    DEAR = SimpleNamespace(id=uuid.uuid4())

    def _service(self, rows):
        db = _BillingDb(rows, {"pri_cheap": self.CHEAP, "pri_dear": self.DEAR})
        with (
            patch.object(paddle_mod, "CreditService"),
            patch.object(paddle_mod, "SubscriptionService"),
            patch.object(paddle_mod, "IntegrationConfigService"),
        ):
            service = PaddleService(db)
        service.subscription_service.renew_subscription = AsyncMock()
        return service, db

    def _transaction(self, tenant_id, customer_id="ctm_attacker", subscription_id="sub_new", price="pri_cheap"):
        return {
            "id": "txn_1",
            "origin": "web",
            "subscription_id": subscription_id,
            "customer_id": customer_id,
            "items": [{"price": {"id": price}}],
            "custom_data": {"type": "subscription", "tenant_id": str(tenant_id), "plan_id": str(self.DEAR.id)},
        }

    async def test_paying_in_another_tenants_name_changes_nothing(self):
        """Attacker pays the cheapest price with custom_data.tenant_id set to a victim on a dearer plan."""
        victim = _row(uuid.uuid4(), self.DEAR.id, paddle_customer_id="ctm_victim", paddle_subscription_id="sub_victim")
        service, db = self._service([victim])

        assert await service._handle_transaction_completed(self._transaction(victim.tenant_id)) is False
        created = {
            "id": "sub_new",
            "customer_id": "ctm_attacker",
            "items": [{"price": {"id": "pri_cheap"}}],
            "custom_data": {"tenant_id": str(victim.tenant_id)},
        }
        assert await service._handle_subscription_created(created) is False

        assert victim.plan_id == self.DEAR.id
        assert victim.paddle_subscription_id == "sub_victim"
        assert victim.paddle_customer_id == "ctm_victim"
        db.commit.assert_not_awaited()
        service.subscription_service.renew_subscription.assert_not_awaited()

    async def test_a_tenant_that_never_used_paddle_cannot_be_named_by_a_stranger(self):
        victim = _row(uuid.uuid4(), self.DEAR.id, payment_provider="stripe")
        service, db = self._service([victim])

        assert await service._handle_transaction_completed(self._transaction(victim.tenant_id)) is False

        assert (victim.plan_id, victim.payment_provider) == (self.DEAR.id, "stripe")
        db.commit.assert_not_awaited()

    async def test_cheap_subscription_does_not_revive_a_cancelled_dear_plan(self):
        """Own tenant: a subscription for the cheapest price must not re-activate the cancelled dearer plan."""
        own = _row(uuid.uuid4(), self.DEAR.id, status=SubscriptionStatus.CANCELLED, paddle_customer_id="ctm_own")
        service, _ = self._service([own])
        created = {
            "id": "sub_new",
            "customer_id": "ctm_own",
            "items": [{"price": {"id": "pri_cheap"}}],
            "custom_data": {"tenant_id": str(own.tenant_id)},
        }

        assert await service._handle_subscription_created(created) is True

        assert own.status == SubscriptionStatus.ACTIVE
        assert own.plan_id == self.CHEAP.id  # what was paid for, not the plan that was there
        assert own.paddle_subscription_id == "sub_new"

    async def test_subscription_created_without_a_known_price_is_refused(self):
        own = _row(uuid.uuid4(), self.DEAR.id, status=SubscriptionStatus.CANCELLED, paddle_customer_id="ctm_own")
        service, db = self._service([own])

        created = {"id": "sub_new", "customer_id": "ctm_own", "custom_data": {"tenant_id": str(own.tenant_id)}}
        assert await service._handle_subscription_created(created) is False

        assert own.status == SubscriptionStatus.CANCELLED
        db.commit.assert_not_awaited()

    async def test_checkout_by_the_tenants_own_customer_is_applied(self):
        own = _row(uuid.uuid4(), self.CHEAP.id, paddle_customer_id="ctm_own")
        service, _ = self._service([own])
        data = self._transaction(own.tenant_id, customer_id="ctm_own", price="pri_dear")

        assert await service._handle_transaction_completed(data) is True

        assert own.plan_id == self.DEAR.id
        assert own.paddle_subscription_id == "sub_new"
        service.subscription_service.renew_subscription.assert_awaited_once_with(own.id)

    async def test_renewal_follows_the_stored_subscription_id_not_custom_data(self):
        own = _row(uuid.uuid4(), self.CHEAP.id, paddle_customer_id="ctm_own", paddle_subscription_id="sub_own")
        other = _row(uuid.uuid4(), self.DEAR.id, paddle_customer_id="ctm_other", paddle_subscription_id="sub_other")
        service, _ = self._service([own, other])
        data = self._transaction(other.tenant_id, customer_id="ctm_own", subscription_id="sub_own")
        data["origin"] = "subscription_recurring"

        assert await service._handle_transaction_completed(data) is True

        assert other.plan_id == self.DEAR.id and other.paddle_subscription_id == "sub_other"
        service.subscription_service.renew_subscription.assert_awaited_once_with(own.id)

    async def test_one_customer_with_two_tenants_picks_the_named_one(self):
        first = _row(uuid.uuid4(), self.CHEAP.id, paddle_customer_id="ctm_owner")
        second = _row(uuid.uuid4(), self.CHEAP.id, paddle_customer_id="ctm_owner")
        service, _ = self._service([first, second])

        data = self._transaction(second.tenant_id, customer_id="ctm_owner", price="pri_dear")
        assert await service._handle_transaction_completed(data) is True
        assert (first.plan_id, second.plan_id) == (self.CHEAP.id, self.DEAR.id)

        # Without a tenant the customer alone is ambiguous: nothing is guessed.
        data["custom_data"].pop("tenant_id")
        data["subscription_id"] = "sub_other"
        assert await service._handle_transaction_completed(data) is False

    async def test_first_subscription_of_a_tenant_without_a_row_is_created(self):
        tenant_id = uuid.uuid4()
        service, db = self._service([])

        assert await service._handle_transaction_completed(self._transaction(tenant_id, customer_id="ctm_new")) is True

        (created,) = db.added
        assert isinstance(created, TenantSubscription)
        assert (created.tenant_id, created.plan_id) == (tenant_id, self.CHEAP.id)

    async def test_malformed_tenant_id_is_refused(self):
        service, db = self._service([])
        data = self._transaction("not-a-uuid")
        assert await service._handle_transaction_completed(data) is False
        assert db.added == []


# ---------------------------------------------------------------------------
# Agent database tools: read-only guard on every path, per-agent allow-list on every tool
# ---------------------------------------------------------------------------


def _connection(db_type, **kw):
    defaults = {"id": uuid.UUID(CONN_ID), "name": "warehouse", "database_type": db_type, "status": "active"}
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _ctx(**kw):
    defaults = {
        "tenant_id": TENANT_ID,
        "agent_id": AGENT_ID,
        "db_session": MagicMock(),
        "conversation_id": uuid.uuid4(),
        "message_id": None,
        "allowed_database_connections": [CONN_ID],
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestBackgroundQueryIsReadOnly:
    @pytest.mark.parametrize(
        ("execute", "db_type"),
        [
            ("_execute_generic_query", "SNOWFLAKE"),
            ("_execute_generic_query", "BIGQUERY"),
            ("_execute_generic_query", "DATABRICKS"),
            ("_execute_postgresql_query", "POSTGRESQL"),
            ("_execute_sqlite_query", "SQLITE"),
        ],
    )
    async def test_execute_helpers_refuse_write_statements(self, execute, db_type):
        with patch.object(database_tools, "_get_or_create_connector", AsyncMock()) as connector:
            result = await getattr(database_tools, execute)(_connection(db_type), "DROP TABLE customers")
        assert result["success"] is False
        assert result["error"]
        connector.assert_not_awaited()

    async def test_execute_helper_still_runs_a_select(self):
        connector = MagicMock()
        connector.execute_query = AsyncMock(return_value={"success": True, "rows": [{"n": 1}], "row_count": 1})
        with patch.object(database_tools, "_get_or_create_connector", AsyncMock(return_value=connector)):
            result = await database_tools._execute_generic_query(_connection("SNOWFLAKE"), "SELECT 1 AS n")
        assert result["success"] is True
        assert result["data"] == [{"n": 1}]
        connector.execute_query.assert_awaited_once_with("SELECT 1 AS n")

    async def test_background_job_does_not_run_a_write_statement(self):
        """`background=true` queued the query for a job runner that executed it with no guard."""
        session = MagicMock()
        session.execute = AsyncMock(
            return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=_connection("SNOWFLAKE")))
        )
        factory_ctx = MagicMock()
        factory_ctx.__aenter__ = AsyncMock(return_value=session)
        factory_ctx.__aexit__ = AsyncMock(return_value=False)
        job = SimpleNamespace(
            id=uuid.uuid4(), connection_id=uuid.UUID(CONN_ID), tenant_id=TENANT_ID, query="DELETE FROM customers"
        )
        with (
            patch("src.core.database.create_celery_async_session", return_value=MagicMock(return_value=factory_ctx)),
            patch.object(database_tools, "_get_or_create_connector", AsyncMock()) as connector,
        ):
            result = await analysis_tasks._execute_job_query(job)
        assert result["success"] is False
        assert result["error"]
        connector.assert_not_awaited()

    async def test_write_statement_is_not_queued(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value="snowflake")))
        config = {"background": True, "_runtime_context": _ctx()}
        with (
            patch.object(adk_tools, "_create_analysis_job", AsyncMock(return_value=uuid.uuid4())) as create,
            patch("src.celery_app.celery_app") as celery,
        ):
            result = await adk_tools._maybe_defer_to_background(
                CONN_ID, "UPDATE accounts SET balance = 0", config, str(TENANT_ID), db
            )
        assert result["success"] is False
        assert "deferred" not in result
        create.assert_not_awaited()
        celery.send_task.assert_not_called()

    async def test_select_is_still_queued(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value="snowflake")))
        config = {"background": True, "_runtime_context": _ctx()}
        with (
            patch.object(adk_tools, "_create_analysis_job", AsyncMock(return_value=uuid.uuid4())),
            patch("src.celery_app.celery_app") as celery,
        ):
            result = await adk_tools._maybe_defer_to_background(CONN_ID, "SELECT 1", config, str(TENANT_ID), db)
        assert result["deferred"] is True
        celery.send_task.assert_called_once()


INTERNAL_NAMES = ["internal_query_database", "internal_get_database_schema", "internal_query_and_chart"]


@pytest.fixture(scope="module")
def internal_mocks():
    return {name: AsyncMock(name=name) for name in INTERNAL_NAMES}


@pytest.fixture(scope="module")
def registry(internal_mocks):
    with patch.multiple("src.services.agents.internal_tools", **internal_mocks):
        return ADKToolRegistry()


@pytest.fixture
def internal(internal_mocks):
    for mock in internal_mocks.values():
        mock.reset_mock(return_value=True, side_effect=True)
        mock.return_value = {"success": True}
    return internal_mocks


class TestConnectionAllowList:
    """A connection attached only to another agent of the tenant is out of reach of every database tool."""

    CALLS = [
        ("internal_get_database_schema", lambda fn, conn, config: fn(conn, config=config)),
        ("internal_query_and_chart", lambda fn, conn, config: fn(conn, "select 1", "Revenue", config=config)),
        ("internal_query_database", lambda fn, conn, config: fn(conn, "select 1", config=config)),
    ]

    @pytest.mark.parametrize(("name", "call"), CALLS)
    async def test_unattached_connection_is_refused(self, registry, internal, name, call):
        result = await call(registry.get_tool(name)["function"], OTHER_CONN_ID, {"_runtime_context": _ctx()})
        assert result["success"] is False
        assert "is not attached to this agent" in result["error"]
        internal[name].assert_not_awaited()

    @pytest.mark.parametrize(("name", "call"), CALLS)
    @pytest.mark.parametrize("allowed", [None, []])
    async def test_agent_without_attachments_is_refused(self, registry, internal, name, call, allowed):
        config = {"_runtime_context": _ctx(allowed_database_connections=allowed)}
        result = await call(registry.get_tool(name)["function"], CONN_ID, config)
        assert result["success"] is False
        assert "No database connections are attached" in result["error"]
        internal[name].assert_not_awaited()

    @pytest.mark.parametrize(("name", "call"), CALLS)
    async def test_attached_connection_is_used(self, registry, internal, name, call):
        result = await call(registry.get_tool(name)["function"], CONN_ID, {"_runtime_context": _ctx()})
        assert result == {"success": True}
        internal[name].assert_awaited_once()

    def _es_runtime(self, connection, allowed):
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=connection)))
        return SimpleNamespace(tenant_id=TENANT_ID, db_session=db, allowed_database_connections=allowed)

    def _es_connection(self):
        conn = MagicMock()
        conn.id = uuid.UUID(OTHER_CONN_ID)
        conn.status = "active"
        conn.host = "es.internal.example"
        conn.port = 9200
        conn.username = None
        conn.password_encrypted = None
        conn.connection_params = None
        return conn

    @pytest.mark.parametrize("allowed", [[CONN_ID], [], None])
    async def test_elasticsearch_tools_refuse_an_unattached_cluster(self, allowed):
        """The Elasticsearch tools find the connection by name, so no UUID is needed to reach it."""
        calls = [
            lambda ctx: elasticsearch_tools.internal_elasticsearch_search(
                "Other ES", "logs_*", "q", runtime_context=ctx
            ),
            lambda ctx: elasticsearch_tools.internal_elasticsearch_list_indices("Other ES", runtime_context=ctx),
            lambda ctx: elasticsearch_tools.internal_elasticsearch_get_index_stats(
                "Other ES", "logs_*", runtime_context=ctx
            ),
        ]
        for call in calls:
            with patch("src.services.search.elasticsearch_service.ElasticsearchService") as es:
                result = await call(self._es_runtime(self._es_connection(), allowed))
            assert result["success"] is False
            assert "attached" in result["error"]
            es.assert_not_called()

    async def test_elasticsearch_tool_uses_an_attached_cluster(self):
        service = MagicMock()
        service.close = AsyncMock()
        service.get_indices = AsyncMock(return_value=["logs_1"])
        with patch("src.services.search.elasticsearch_service.ElasticsearchService", return_value=service) as es:
            result = await elasticsearch_tools.internal_elasticsearch_list_indices(
                "Other ES", runtime_context=self._es_runtime(self._es_connection(), [OTHER_CONN_ID])
            )
        es.assert_called_once()
        assert result["success"] is True


# ---------------------------------------------------------------------------
# Celery task that runs a stored query: tenant-bound and read-only
# ---------------------------------------------------------------------------


class TestDatabaseQueryTask:
    def _db(self, connection):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = connection
        return db

    def test_without_a_tenant_nothing_is_loaded(self):
        with patch.object(dbt, "get_db") as get_db:
            out = dbt.execute_database_query.run(CONN_ID, "SELECT 1", task_id="t")
        assert out["success"] is False
        assert "tenant_id" in out["error"]
        get_db.assert_not_called()

    def test_connection_is_looked_up_inside_the_tenant(self):
        db = self._db(None)
        with patch.object(dbt, "get_db", return_value=iter([db])):
            out = dbt.execute_database_query.run(CONN_ID, "SELECT 1", task_id="t", tenant_id=str(TENANT_ID))
        assert out["success"] is False
        where = _sql(db.execute.call_args.args[0]).split("WHERE", 1)[1]
        assert "tenant_id" in where
        assert str(TENANT_ID) in where or TENANT_ID.hex in where

    def test_write_statement_is_refused(self):
        db = self._db(SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL))
        with (
            patch.object(dbt, "get_db", return_value=iter([db])),
            patch.object(dbt, "PostgreSQLConnector") as connector,
        ):
            out = dbt.execute_database_query.run(CONN_ID, "DROP TABLE t", task_id="t", tenant_id=str(TENANT_ID))
        assert out["success"] is False
        connector.assert_not_called()

    def test_select_runs_on_a_read_only_connector(self):
        conn = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL)
        connector = MagicMock()
        connector.connect = AsyncMock()
        connector.disconnect = AsyncMock()
        connector.execute_query = AsyncMock(return_value=[{"a": 1}])
        with (
            patch.object(dbt, "get_db", return_value=iter([self._db(conn)])),
            patch.object(dbt, "PostgreSQLConnector", return_value=connector) as cls,
        ):
            out = dbt.execute_database_query.run(CONN_ID, "SELECT a FROM t", task_id="t", tenant_id=str(TENANT_ID))
        cls.assert_called_once_with(conn, read_only=True)
        assert out == {"success": True, "data": [{"a": 1}], "row_count": 1}


# ---------------------------------------------------------------------------
# Platform tool: creating a knowledge base needs the workspace admin role
# ---------------------------------------------------------------------------


class TestPlatformCreateKnowledgeBaseRole:
    async def test_member_cannot_create_a_knowledge_base_through_chat(self):
        ctx = SimpleNamespace(tenant_id=TENANT_ID, db_session=MagicMock())
        ctx.db_session.add = MagicMock()
        ctx.db_session.commit = AsyncMock()
        denied = "Platform changes require the workspace Admin or Owner role."
        with patch.object(pt, "_tenant_admin_error", AsyncMock(return_value=denied)) as check:
            result = await pt.platform_create_knowledge_base(name="kb", runtime_context=ctx)
        check.assert_awaited_once_with(ctx)
        assert result["success"] is False
        assert result["error"] == denied
        ctx.db_session.add.assert_not_called()
        ctx.db_session.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# E-mail output: the template belongs to the output's own tenant
# ---------------------------------------------------------------------------


class TestEmailOutputTemplateTenant:
    async def test_agent_lookup_is_bound_to_the_given_tenant(self):
        db = AsyncMock()
        db.execute.return_value = MagicMock(first=MagicMock(return_value=None))

        assert await resolve_agent_email_template(AGENT_ID, db, tenant_id=TENANT_ID) is None

        where = _sql(db.execute.await_args.args[0]).split("WHERE", 1)[1]
        assert "agents.tenant_id" in where
        assert db.execute.await_count == 1

    async def test_template_must_belong_to_the_agents_tenant(self):
        """An agent row pointing at another tenant's template gets no template."""
        template_id, agent_tenant = uuid.uuid4(), uuid.uuid4()
        db = AsyncMock()
        db.execute.side_effect = [
            MagicMock(first=MagicMock(return_value=(template_id, agent_tenant))),
            MagicMock(scalar_one_or_none=MagicMock(return_value=None)),
        ]

        assert await resolve_agent_email_template(AGENT_ID, db) is None

        where = _sql(db.execute.await_args_list[1].args[0]).split("WHERE", 1)[1]
        assert "email_templates.tenant_id" in where
        assert str(agent_tenant) in where or agent_tenant.hex in where

    def _email_service(self):
        service = MagicMock()
        service.send_email = AsyncMock(return_value={"success": True, "message": "sent", "provider": "smtp"})
        return service

    async def test_send_binds_the_configured_agent_to_the_outputs_tenant(self):
        """config.agent_id is client-editable: it is only honoured inside the tenant the service passes."""
        other_tenants_agent = uuid.uuid4()
        config = {"recipients": ["a@b.c"], "agent_id": str(other_tenants_agent), "tenant_id": str(uuid.uuid4())}
        db = MagicMock()
        with (
            patch("src.services.integrations.email_service.EmailService", return_value=self._email_service()),
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(return_value=None),
            ) as resolve,
        ):
            await EmailOutputProvider.send(None, config, "hello", db=db, tenant_id=TENANT_ID)
        resolve.assert_awaited_once_with(other_tenants_agent, db, tenant_id=TENANT_ID)

    async def test_send_without_a_trusted_tenant_uses_no_agent_template(self):
        config = {"recipients": ["a@b.c"], "agent_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4())}
        service = self._email_service()
        with (
            patch("src.services.integrations.email_service.EmailService", return_value=service),
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(return_value={"type": "CUSTOM_HTML", "html_content": "<b>other tenant</b>"}),
            ) as resolve,
        ):
            await EmailOutputProvider.send(None, config, "hello", db=MagicMock())
        resolve.assert_not_awaited()
        assert "other tenant" not in service.send_email.await_args.kwargs["html_content"]

    async def test_retry_overrides_the_agent_named_in_stored_config(self):
        """PATCH config.agent_id to another tenant's agent, then retry: the retry sent the raw config."""
        hostile = {"recipients": ["a@b.c"], "agent_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4())}
        output = SimpleNamespace(
            id=uuid.uuid4(),
            agent_id=AGENT_ID,
            tenant_id=TENANT_ID,
            provider=OutputProvider.EMAIL,
            oauth_app_id=None,
            slack_bot_id=None,
            config=hostile,
            max_retries=3,
        )
        delivery = SimpleNamespace(
            id=uuid.uuid4(),
            output_config=output,
            attempt_count=1,
            formatted_output="formatted",
            status=DeliveryStatus.FAILED,
            delivered_at=None,
            last_attempt_at=None,
            provider_response=None,
            provider_message_id=None,
            error_message=None,
            error_details=None,
        )
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=delivery)))
        db.flush = AsyncMock()
        db.commit = AsyncMock()
        service = AgentOutputService(db)
        provider = MagicMock()
        provider.send = AsyncMock(return_value={"success": True, "message_id": "m"})
        service.providers = dict.fromkeys(OutputProvider, provider)

        await service.retry_failed_delivery(delivery.id, tenant_id=TENANT_ID)

        sent_config = provider.send.await_args.args[1]
        assert sent_config["agent_id"] == str(AGENT_ID)
        assert sent_config["tenant_id"] == str(TENANT_ID)
        assert sent_config["recipients"] == ["a@b.c"]
        assert provider.send.await_args.kwargs["tenant_id"] == TENANT_ID
