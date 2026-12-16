"""Security regression tests: knowledge bases, data sources, database connections, custom domains, outputs."""

import io
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.controllers.brain_domains as brain_mod
import src.controllers.data_sources as ds_mod
import src.controllers.database_connections as dc_mod
import src.controllers.knowledge_bases as kb_mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent_output_config import (
    AgentOutputConfig,
    OutputConfigSecretError,
    mask_output_config,
    merge_output_config,
)
from src.models.data_source import DataSourceType
from src.models.database_connection import DatabaseConnectionType
from src.models.knowledge_base import KnowledgeBase, KnowledgeBaseStatus
from src.services.agents.security import decrypt_value, encrypt_value
from src.services.company_brain import domain_service as brain_service
from src.services.data_sources import endpoint_guard
from src.services.data_sources.config_secrets import SECRET_MASK, ConfigSecretError
from src.services.data_sources.confluence_connector import ConfluenceConnector
from src.services.data_sources.databricks_connector import DatabricksConnector
from src.services.data_sources.datadog_connector import DatadogConnector
from src.services.data_sources.endpoint_guard import EndpointError
from src.services.data_sources.gitlab_connector import GitLabConnector
from src.services.data_sources.jira_connector import JiraConnector
from src.services.domains.domain_service import DomainService

pytestmark = pytest.mark.unit

TENANT = uuid.uuid4()
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _app(router, *, admin_dep=None, db=None):
    """App with auth stubbed. With `admin_dep` the role gate is satisfied; without it the real gate runs."""
    db = db or AsyncMock()
    if not isinstance(db.add, MagicMock):
        db.add = MagicMock()
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    if admin_dep is not None:
        app.dependency_overrides[admin_dep] = lambda: None
    return TestClient(app), db


@pytest.fixture
def member(monkeypatch):
    """The caller is a plain member: the role check answers "not an admin"."""
    check = AsyncMock(return_value=False)
    monkeypatch.setattr("src.middleware.auth_middleware.AuthService.check_permission", check)
    return check


@pytest.fixture
def no_private_targets(monkeypatch):
    monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: False)
    monkeypatch.setattr(endpoint_guard, "private_network_targets_allowed", lambda: False)


@pytest.fixture
def no_http(monkeypatch):
    """Any attempt to build an HTTP client fails the test: a refused endpoint must never be dialled."""
    created = []

    def _client(*args, **kwargs):
        created.append(kwargs)
        raise AssertionError("an HTTP client was created for a refused endpoint")

    monkeypatch.setattr(httpx, "AsyncClient", _client)
    return created


# ---------------------------------------------------------------------------
# Knowledge-base config: no decryption oracle, no secrets in responses
# ---------------------------------------------------------------------------


def _stored_kb(**overrides):
    kb = KnowledgeBase(name="kb", tenant_id=TENANT)
    kb.id = 11
    kb.description = None
    kb.embedding_provider = "OPENAI"
    kb.embedding_model = "text-embedding-3-small"
    kb.vector_db_provider = "QDRANT"
    kb.chunking_strategy = "SEMANTIC"
    kb.chunk_size, kb.chunk_overlap, kb.min_chunk_size, kb.max_chunk_size = 1500, 150, 500, 3000
    kb.chunking_config = {}
    kb.ingestion_mode = "standard"
    kb.total_documents = kb.total_chunks = 0
    kb.status = KnowledgeBaseStatus.ACTIVE
    kb.created_at = kb.updated_at = NOW
    kb.embedding_config = {"api_key": encrypt_value("sk-embed"), "dimension": 3}
    kb.vector_db_config = {"url": "https://qdrant.acme.io", "api_key": encrypt_value("qd-key")}
    for key, value in overrides.items():
        setattr(kb, key, value)
    return kb


class TestKnowledgeBaseConfigSecrets:
    @pytest.mark.parametrize("setter", ["set_embedding_config_encrypted", "set_vector_db_config_encrypted"])
    def test_planted_ciphertext_is_never_decrypted(self, setter):
        """A client sends another secret's ciphertext as its api_key: it must not come back as plaintext."""
        planted = encrypt_value("victim-db-password-123")
        kb = KnowledgeBase(name="kb")
        getattr(kb, setter)({"api_key": planted})

        getter = "get_embedding_config_decrypted" if "embedding" in setter else "get_vector_db_config_decrypted"
        assert getattr(kb, getter)()["api_key"] == planted  # treated as an opaque key, not unwrapped
        assert "victim-db-password-123" not in str(getattr(kb, getter)())

    def test_planted_ciphertext_on_update_is_not_decrypted_either(self):
        planted = encrypt_value("victim-db-password-123")
        kb = _stored_kb()
        kb.update_vector_db_config({"url": "https://qdrant.acme.io", "api_key": planted})
        assert kb.get_vector_db_config_decrypted()["api_key"] == planted

    @pytest.mark.parametrize("incoming_key", [{"api_key": SECRET_MASK}, {}])
    def test_edit_without_retyping_the_key_keeps_it(self, incoming_key):
        """The dashboard sends back the mask (vector DB form) or leaves the key out (embedding form)."""
        kb = _stored_kb()
        kb.update_vector_db_config({"url": "https://qdrant.acme.io", "collection_name": "docs", **incoming_key})
        kb.update_embedding_config({"dimension": 5, **incoming_key})

        assert kb.get_vector_db_config_decrypted() == {
            "url": "https://qdrant.acme.io",
            "collection_name": "docs",
            "api_key": "qd-key",
        }
        assert kb.get_embedding_config_decrypted() == {"dimension": 5, "api_key": "sk-embed"}

    def test_new_key_replaces_and_empty_key_clears(self):
        kb = _stored_kb()
        kb.update_embedding_config({"api_key": "sk-new"})
        assert kb.embedding_config["api_key"] != "sk-new"
        assert kb.get_embedding_config_decrypted()["api_key"] == "sk-new"
        kb.update_embedding_config({"api_key": ""})
        assert kb.embedding_config["api_key"] == ""

    @pytest.mark.parametrize(
        "change",
        [
            {"url": "https://attacker.example"},
            {"url": "https://qdrant.acme.io", "port": 8443},
            {"host": "attacker.example"},
        ],
    )
    def test_moving_the_vector_db_while_keeping_the_key_is_refused(self, change):
        """Otherwise the stored key would be sent to a host the editor chose."""
        kb = _stored_kb()
        before = dict(kb.vector_db_config)
        with pytest.raises(ConfigSecretError):
            kb.update_vector_db_config({**change, "api_key": SECRET_MASK})
        with pytest.raises(ConfigSecretError):
            kb.update_vector_db_config(change)  # key left out
        assert kb.vector_db_config == before

    def test_moving_the_embedding_endpoint_while_keeping_the_key_is_refused(self):
        kb = _stored_kb()
        with pytest.raises(ConfigSecretError):
            kb.update_embedding_config({"api_base": "https://attacker.example/v1"})
        kb.update_embedding_config({"api_base": "https://llm.acme.io/v1", "api_key": "sk-retyped"})
        assert kb.get_embedding_config_decrypted()["api_key"] == "sk-retyped"

    async def test_responses_never_contain_the_key_or_its_ciphertext(self):
        kb = _stored_kb()
        db = AsyncMock()
        db.execute.return_value = _one(kb)
        listing = MagicMock()
        listing.scalars.return_value.all.return_value = [kb]

        got = await kb_mod.get_knowledge_base(kb_id=11, tenant_id=TENANT, db=db)
        db.execute.return_value = listing
        listed = (await kb_mod.list_knowledge_bases(skip=0, limit=10, tenant_id=TENANT, db=db))[0]

        for response in (got, listed):
            assert response.embedding_config == {"api_key": SECRET_MASK, "dimension": 3}
            assert response.vector_db_config == {"url": "https://qdrant.acme.io", "api_key": SECRET_MASK}
            assert "gAAAAA" not in response.model_dump_json()

    def test_create_response_is_masked(self):
        client, db = _app(kb_mod.router, admin_dep=kb_mod._require_admin)

        def _refresh(kb):
            kb.id, kb.created_at, kb.updated_at = 5, NOW, NOW
            kb.total_documents = kb.total_chunks = 0

        db.refresh.side_effect = _refresh
        planted = encrypt_value("victim-db-password-123")
        with patch.object(kb_mod, "validate_vector_db_config", new=AsyncMock()):
            response = client.post(
                "/knowledge-bases",
                json={
                    "name": "x",
                    "embedding_config": {"api_key": planted},
                    "vector_db_provider": "QDRANT",
                    "vector_db_config": {"url": "https://attacker.example", "api_key": "qd"},
                },
            )

        assert response.status_code == 201, response.text
        assert response.json()["embedding_config"] == {"api_key": SECRET_MASK}
        assert response.json()["vector_db_config"]["api_key"] == SECRET_MASK
        assert "victim-db-password-123" not in response.text

    def test_update_route_keeps_masked_key_and_refuses_redirect(self):
        client, db = _app(kb_mod.router, admin_dep=kb_mod._require_admin)
        kb = _stored_kb()
        db.execute.return_value = _one(kb)

        with patch.object(kb_mod, "validate_vector_db_config", new=AsyncMock()):
            kept = client.put(
                "/knowledge-bases/11",
                json={"vector_db_config": {"url": "https://qdrant.acme.io", "api_key": SECRET_MASK}},
            )
            moved = client.put(
                "/knowledge-bases/11",
                json={"vector_db_config": {"url": "https://attacker.example", "api_key": SECRET_MASK}},
            )

        assert kept.status_code == 200, kept.text
        assert kept.json()["vector_db_config"]["api_key"] == SECRET_MASK
        assert moved.status_code == 400
        assert kb.get_vector_db_config_decrypted() == {"url": "https://qdrant.acme.io", "api_key": "qd-key"}


# ---------------------------------------------------------------------------
# Role gates on destructive / secret-bearing writes
# ---------------------------------------------------------------------------

_GATED = [
    (kb_mod, "post", "/knowledge-bases", {"name": "x"}),
    (kb_mod, "put", "/knowledge-bases/1", {"name": "x"}),
    (kb_mod, "delete", "/knowledge-bases/1", None),
    (ds_mod, "post", "/data-sources", {"name": "x", "type": "SLACK", "knowledge_base_id": 1}),
    (ds_mod, "put", "/data-sources/1", {"name": "x"}),
    (ds_mod, "delete", "/data-sources/1", None),
    (ds_mod, "post", "/data-sources/1/link-oauth-app", {"oauth_app_id": 1}),
    (ds_mod, "post", "/data-sources/1/oauth-callback?code=c", None),
    (ds_mod, "post", "/data-sources/1/activate", None),
    (ds_mod, "post", "/data-sources/1/deactivate", None),
    (dc_mod, "post", "/api/v1/database-connections", {"name": "x", "type": "POSTGRESQL"}),
    (dc_mod, "put", f"/api/v1/database-connections/{uuid.uuid4()}", {"name": "x"}),
    (dc_mod, "post", "/api/v1/database-connections/test", {"name": "x", "type": "POSTGRESQL"}),
    (dc_mod, "post", f"/api/v1/database-connections/{uuid.uuid4()}/test", None),
    (dc_mod, "delete", f"/api/v1/database-connections/{uuid.uuid4()}", None),
    (brain_mod, "post", "/brain/domains", {"name": "Eng", "slug": "eng"}),
    (brain_mod, "patch", f"/brain/domains/{uuid.uuid4()}", {"name": "x"}),
    (brain_mod, "delete", f"/brain/domains/{uuid.uuid4()}", None),
    (brain_mod, "post", "/brain/domains/assign-source", {"data_source_id": 1, "domain_id": None}),
]


class TestWriteRoutesNeedAdmin:
    @pytest.mark.parametrize(("mod", "method", "path", "body"), _GATED, ids=[f"{g[1]} {g[2][:40]}" for g in _GATED])
    def test_member_is_refused_before_anything_is_touched(self, member, mod, method, path, body):
        client, db = _app(mod.router)
        response = client.request(method.upper(), path, json=body)
        assert response.status_code == 403, response.text
        db.execute.assert_not_awaited()
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize(
        ("mod", "path"),
        [(kb_mod, "/knowledge-bases/1"), (ds_mod, "/data-sources/1"), (brain_mod, "/brain/domains")],
    )
    def test_member_can_still_read(self, member, mod, path):
        client, db = _app(mod.router)
        db.execute.return_value = _one(None)
        with patch.object(brain_mod, "list_domains", new=AsyncMock(return_value=[])):
            response = client.get(path)
        assert response.status_code in (200, 404)
        member.assert_not_awaited()

    def test_admin_passes_the_gate(self, monkeypatch):
        monkeypatch.setattr("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=True))
        client, db = _app(kb_mod.router)
        db.execute.return_value = _one(None)
        assert client.delete("/knowledge-bases/1").status_code == 404


# ---------------------------------------------------------------------------
# Data-source connectors: tenant-supplied endpoints
# ---------------------------------------------------------------------------


def _source(config, **attrs):
    ds = MagicMock()
    ds.config = config
    ds.access_token_encrypted = attrs.get("access_token_encrypted")
    ds.oauth_app_id = None
    ds.oauth_app = None
    return ds


class TestConnectorEndpointGuard:
    @pytest.mark.parametrize(
        "base_url",
        [
            "http://qdrant:6333/collections?",  # trailing "?" swallows the API path the connector appends
            "https://jira.acme.io/#",
            "https://user:pw@jira.acme.io",
            "file:///etc/passwd",
            "gopher://10.0.0.5",
            "https://jira.acme.io\\@10.0.0.5",
            "https://jira.acme.io/ x",
            "",
            None,
        ],
    )
    def test_malformed_base_urls_are_refused_without_dns(self, monkeypatch, base_url):
        monkeypatch.setattr(endpoint_guard, "check_network_target", MagicMock(side_effect=AssertionError("dialled")))
        assert endpoint_guard.base_url_error(base_url)

    @pytest.mark.parametrize("base_url", ["http://10.0.0.5:8080", "http://127.0.0.1:6333", "http://[::1]:6379"])
    def test_internal_addresses_are_refused(self, no_private_targets, base_url):
        assert endpoint_guard.base_url_error(base_url)

    def test_cloud_metadata_is_refused_even_where_private_targets_are_allowed(self, monkeypatch):
        monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: True)
        assert endpoint_guard.base_url_error("http://169.254.169.254/latest")

    def test_public_base_url_is_allowed(self, monkeypatch):
        check = MagicMock(return_value=None)
        monkeypatch.setattr(endpoint_guard, "check_network_target", check)
        assert endpoint_guard.base_url_error("https://acme.atlassian.net/wiki") is None
        check.assert_called_once_with("acme.atlassian.net", 443)

    @pytest.mark.parametrize("site", ["x@10.0.0.5:8443", "10.0.0.5", "datadoghq.com.attacker.example", "evil.test/"])
    def test_datadog_site_must_be_a_datadog_site(self, site):
        with pytest.raises(EndpointError):
            endpoint_guard.datadog_site(site)
        assert endpoint_guard.config_endpoint_error(DataSourceType.DATADOG, {"site": site})

    def test_datadog_known_sites_and_default(self):
        assert endpoint_guard.datadog_site(None) == "datadoghq.com"
        assert endpoint_guard.datadog_site("datadoghq.eu") == "datadoghq.eu"
        assert endpoint_guard.config_endpoint_error(DataSourceType.DATADOG, {}) is None

    @pytest.mark.parametrize(
        ("ds_type", "config"),
        [
            (DataSourceType.CONFLUENCE, {"base_url": "http://10.0.0.5/wiki"}),
            (DataSourceType.JIRA, {"base_url": "http://127.0.0.1:8080"}),
            (DataSourceType.GITLAB, {"base_url": "http://169.254.169.254"}),
            (DataSourceType.DATABRICKS, {"host": "10.0.0.5"}),
            (DataSourceType.DATABRICKS, {"host": "dbc.example.com/x?y"}),
        ],
    )
    def test_every_configurable_connector_is_checked_at_save(self, no_private_targets, ds_type, config):
        assert endpoint_guard.config_endpoint_error(ds_type, config)

    def test_create_route_refuses_an_internal_base_url(self, no_private_targets):
        client, db = _app(ds_mod.router, admin_dep=ds_mod._require_admin)
        db.execute.return_value = _one(MagicMock(id=1))
        response = client.post(
            "/data-sources",
            json={
                "name": "c",
                "type": "CONFLUENCE",
                "knowledge_base_id": 1,
                "config": {"base_url": "http://127.0.0.1:6333/collections?", "pat": "x"},
            },
        )
        assert response.status_code == 400, response.text
        db.add.assert_not_called()

    def test_update_route_refuses_an_internal_base_url(self, no_private_targets):
        client, db = _app(ds_mod.router, admin_dep=ds_mod._require_admin)
        ds = MagicMock(type=DataSourceType.JIRA, config={"base_url": "https://acme.atlassian.net"})
        db.execute.return_value = _one(ds)
        response = client.put("/data-sources/1", json={"config": {"base_url": "http://10.0.0.5:8080"}})
        assert response.status_code == 400, response.text
        assert ds.config == {"base_url": "https://acme.atlassian.net"}
        db.commit.assert_not_awaited()

    async def test_confluence_does_not_dial_a_refused_endpoint(self, no_private_targets, no_http):
        """Rows saved before the check existed are still refused when the connector runs (test, sync)."""
        connector = ConfluenceConnector(_source({"base_url": "http://127.0.0.1:6333/collections?", "pat": "x"}), None)
        result = await connector.test_connection()
        assert result["success"] is False
        assert no_http == []

    async def test_jira_does_not_dial_a_refused_endpoint(self, no_private_targets, no_http):
        connector = JiraConnector(_source({"base_url": "http://10.0.0.5:8080"}), None)
        connector._build_headers = AsyncMock(return_value={"Authorization": "Bearer t"})
        assert await connector.connect() is False
        assert (await connector.test_connection())["success"] is False
        assert await connector._fetch_issue_page("project = X", 0, 10) == []
        assert no_http == []

    async def test_gitlab_does_not_dial_a_refused_endpoint(self, no_private_targets, no_http):
        connector = GitLabConnector(_source({"base_url": "http://169.254.169.254"}, access_token_encrypted="t"), None)
        with (
            patch("src.services.data_sources.gitlab_connector.decrypt_value", return_value="tok"),
            pytest.raises(EndpointError),
        ):
            await connector._make_request("GET", "/user")
        assert no_http == []

    async def test_datadog_does_not_dial_a_forged_site(self, no_http):
        connector = DatadogConnector(_source({"api_key": "a", "app_key": "b", "site": "x@10.0.0.5:8443"}), None)
        assert connector.base_url == ""
        assert (await connector.test_connection())["success"] is False
        assert (await connector.fetch_metrics("avg:cpu"))["success"] is False
        assert (await connector.fetch_logs("*"))["success"] is False
        assert no_http == []

    async def test_databricks_does_not_dial_an_internal_host(self, no_private_targets):
        connector = DatabricksConnector(_source({"host": "10.0.0.5", "token": "t", "http_path": "/sql"}), None)
        sql = MagicMock()
        with patch.dict("sys.modules", {"databricks": MagicMock(sql=sql), "databricks.sql": sql}):
            assert (await connector.test_connection())["success"] is False
            assert (await connector.execute_query("SELECT 1"))["success"] is False
        sql.connect.assert_not_called()

    async def test_databricks_dials_the_checked_public_host(self, monkeypatch):
        monkeypatch.setattr(endpoint_guard, "check_network_target", lambda host, port: None)
        connector = DatabricksConnector(
            _source({"host": "https://dbc-1.cloud.databricks.com/", "token": "t", "http_path": "/sql"}), None
        )
        sql = MagicMock()
        with patch.dict("sys.modules", {"databricks": MagicMock(sql=sql), "databricks.sql": sql}):
            assert (await connector.test_connection())["success"] is True
        assert sql.connect.call_args.kwargs["server_hostname"] == "dbc-1.cloud.databricks.com"

    async def test_client_is_pinned_to_the_checked_origin_and_never_redirects(self, monkeypatch):
        monkeypatch.setattr(endpoint_guard, "check_network_target", lambda host, port: None)
        client = await endpoint_guard.guarded_client("https://jira.acme.io", headers={"Authorization": "Bearer t"})
        async with client:
            assert client.follow_redirects is False
            assert client.headers["Authorization"] == "Bearer t"
            # A different host (e.g. the Location of a redirect, or a URL from a response) is refused outright.
            with pytest.raises(ValueError, match="origin"):
                await client.get("http://169.254.169.254/latest/meta-data")


# ---------------------------------------------------------------------------
# Database connections: endpoint change needs the password; Datadog key masked
# ---------------------------------------------------------------------------


def _connection(**overrides):
    conn = MagicMock()
    conn.id = uuid.uuid4()
    conn.tenant_id = TENANT
    conn.name = "Prod"
    conn.database_type = DatabaseConnectionType.POSTGRESQL
    conn.host = "db.acme.io"
    conn.port = 5432
    conn.database_name = "app"
    conn.username = "app_user"
    conn.database_path = None
    conn.password_encrypted = "gAAAAA-stored"
    conn.get_safe_connection_params.return_value = {}
    conn.status = "active"
    conn.created_at = conn.updated_at = NOW
    for key, value in overrides.items():
        setattr(conn, key, value)
    return conn


class TestDatabaseConnectionEndpointChange:
    @pytest.fixture
    def ctx(self):
        client, db = _app(dc_mod.router, admin_dep=dc_mod._require_admin)
        with patch.object(dc_mod, "check_database_target", return_value=None):
            yield client, db

    @pytest.mark.parametrize(
        "body",
        [
            {"host": "attacker.example"},
            {"port": 6543},
            {"host": "attacker.example", "port": 5432, "password": ""},
            {"connection_params": {"host": "attacker.example"}},
        ],
    )
    def test_repointing_without_the_password_is_refused(self, ctx, body):
        """Otherwise the next connect would hand the stored password to the new server."""
        client, db = ctx
        conn = _connection()
        db.execute.return_value = _one(conn)

        response = client.put(f"/api/v1/database-connections/{conn.id}", json=body)

        assert response.status_code == 400, response.text
        assert "password" in response.json()["detail"]
        assert (conn.host, conn.port) == ("db.acme.io", 5432)
        conn.set_password.assert_not_called()
        db.commit.assert_not_awaited()

    def test_repointing_with_the_password_is_allowed(self, ctx):
        client, db = ctx
        conn = _connection()
        db.execute.return_value = _one(conn)

        response = client.put(
            f"/api/v1/database-connections/{conn.id}", json={"host": "db2.acme.io", "password": "retyped"}
        )

        assert response.status_code == 200, response.text
        assert conn.host == "db2.acme.io"
        conn.set_password.assert_called_once_with("retyped")

    def test_edit_form_resending_the_same_endpoint_needs_no_password(self, ctx):
        """The dashboard always sends host and port back; only a real change needs the password."""
        client, db = ctx
        conn = _connection()
        db.execute.return_value = _one(conn)

        response = client.put(
            f"/api/v1/database-connections/{conn.id}",
            json={"name": "Renamed", "host": "db.acme.io", "port": 5432, "username": "app_user"},
        )

        assert response.status_code == 200, response.text
        assert conn.name == "Renamed"
        conn.set_password.assert_not_called()

    def test_connection_without_a_stored_password_can_be_repointed(self, ctx):
        client, db = ctx
        conn = _connection(password_encrypted=None)
        db.execute.return_value = _one(conn)
        response = client.put(f"/api/v1/database-connections/{conn.id}", json={"host": "es2.acme.io"})
        assert response.status_code == 200, response.text

    def test_datadog_application_key_is_masked_and_survives_an_edit(self, ctx):
        client, db = ctx
        conn = _connection(
            database_type=DatabaseConnectionType.DATADOG, host="datadoghq.com", port=0, username="dd-app-key-secret"
        )
        db.execute.return_value = _one(conn)
        listing = MagicMock()
        listing.scalars.return_value.all.return_value = [conn]
        listing.scalar.return_value = 1

        got = client.get(f"/api/v1/database-connections/{conn.id}")
        edited = client.put(
            f"/api/v1/database-connections/{conn.id}", json={"name": "DD", "username": got.json()["username"]}
        )
        db.execute.return_value = listing
        listed = client.get("/api/v1/database-connections")

        assert got.json()["username"] == SECRET_MASK
        assert edited.status_code == 200 and edited.json()["username"] == SECRET_MASK
        assert conn.username == "dd-app-key-secret"
        assert "dd-app-key-secret" not in got.text + edited.text + listed.text

    def test_ordinary_usernames_are_still_shown(self, ctx):
        client, db = ctx
        conn = _connection()
        db.execute.return_value = _one(conn)
        assert client.get(f"/api/v1/database-connections/{conn.id}").json()["username"] == "app_user"


# ---------------------------------------------------------------------------
# Agent outputs: webhook URLs and headers
# ---------------------------------------------------------------------------

_WEBHOOK = {
    "url": "https://hooks.acme.io/services/T000/B000/s3cr3t?token=abc",
    "method": "POST",
    "headers": {"Authorization": "Bearer hook-secret", "Content-Type": "application/json", "X-Tenant-Key": "k1"},
}


class TestOutputConfigSecrets:
    def test_response_masks_url_secret_and_header_values(self):
        output = AgentOutputConfig(name="hook", config=dict(_WEBHOOK))
        shown = output.to_dict()["config"]

        assert shown["url"] == f"https://hooks.acme.io/{SECRET_MASK}"
        assert shown["headers"] == {
            "Authorization": SECRET_MASK,
            "Content-Type": "application/json",
            "X-Tenant-Key": SECRET_MASK,
        }
        assert shown["method"] == "POST"
        for secret in ("s3cr3t", "abc", "hook-secret", "k1"):
            assert secret not in str(shown)
        assert output.config == _WEBHOOK  # the stored config, used for delivery, is untouched

    def test_discord_style_webhook_url_is_masked(self):
        shown = mask_output_config({"webhook_url": "https://discord.com/api/webhooks/1/tok", "username": "Agent"})
        assert shown == {"webhook_url": f"https://discord.com/{SECRET_MASK}", "username": "Agent"}

    def test_sending_the_masks_back_keeps_stored_values(self):
        edited = {**mask_output_config(_WEBHOOK), "method": "PUT"}
        assert merge_output_config(_WEBHOOK, edited) == {**_WEBHOOK, "method": "PUT"}

    def test_new_values_replace_stored_ones(self):
        merged = merge_output_config(
            _WEBHOOK, {"url": "https://new.acme.io/hook", "headers": {"Authorization": "Bearer new"}}
        )
        assert merged == {"url": "https://new.acme.io/hook", "headers": {"Authorization": "Bearer new"}}

    def test_new_url_cannot_inherit_masked_headers(self):
        """Otherwise the stored Authorization header would be delivered to the new address."""
        with pytest.raises(OutputConfigSecretError):
            merge_output_config(
                _WEBHOOK, {"url": "https://attacker.example/x", "headers": {"Authorization": SECRET_MASK}}
            )

    def test_half_edited_masked_url_is_refused(self):
        with pytest.raises(OutputConfigSecretError):
            merge_output_config(_WEBHOOK, {"url": f"https://attacker.example/{SECRET_MASK}"})

    def test_mask_for_a_header_that_was_never_stored_is_dropped(self):
        merged = merge_output_config(
            {"url": "https://a.io/h"}, {"url": "https://a.io/h", "headers": {"X": SECRET_MASK}}
        )
        assert merged["headers"] == {}


# ---------------------------------------------------------------------------
# Custom domains: an unverified claim by another tenant does not lock the owner out
# ---------------------------------------------------------------------------


def _claim(tenant_id, *, verified=False):
    return SimpleNamespace(
        tenant_id=tenant_id,
        domain="chat.victim.com",
        is_custom_domain=True,
        is_verified=verified,
        verification_token="squatter-token",
        verification_method="DNS",
        status="active" if verified else "pending",
        error_message=None,
    )


class TestCustomDomainSquatting:
    @pytest.fixture
    def service(self):
        db = AsyncMock()
        db.add = MagicMock()
        return DomainService(db)

    async def test_owner_takes_over_an_unverified_claim_by_proving_dns_control(self, service):
        squatter, owner = uuid.uuid4(), uuid.uuid4()
        claim = _claim(squatter)
        service.db.execute.return_value = _one(claim)
        token = service._takeover_token("chat.victim.com", owner)
        service._has_txt_record = AsyncMock(return_value=True)

        assert await service._claim_custom_domain("chat.victim.com", owner) == token

        service._has_txt_record.assert_awaited_once_with("chat.victim.com", token)
        assert (claim.domain, claim.is_custom_domain, claim.is_verified) == (None, False, False)
        assert claim.verification_token is None

    async def test_create_succeeds_for_the_owner_and_reuses_the_proof_token(self, service):
        squatter, owner = uuid.uuid4(), uuid.uuid4()
        service._get_agent = AsyncMock(return_value=SimpleNamespace(agent_name="bot"))
        service._subdomain_exists = AsyncMock(return_value=False)
        service.db.execute.return_value = _one(_claim(squatter))
        service._has_txt_record = AsyncMock(return_value=True)

        domain = await service.create_domain(uuid.uuid4(), owner, subdomain="bot", custom_domain="chat.victim.com")

        assert domain.domain == "chat.victim.com"
        assert domain.is_verified is False and domain.status == "pending"  # normal verification still applies
        assert domain.verification_token == service._takeover_token("chat.victim.com", owner)

    async def test_without_dns_proof_nobody_can_displace_a_pending_claim(self, service):
        """The squatter (or anyone else) cannot bounce a real owner's pending claim either."""
        first, second = uuid.uuid4(), uuid.uuid4()
        claim = _claim(first)
        service.db.execute.return_value = _one(claim)
        service._has_txt_record = AsyncMock(return_value=False)

        with pytest.raises(ValueError, match="_synkora-verification.chat.victim.com") as exc:
            await service._claim_custom_domain("chat.victim.com", second)

        assert service._takeover_token("chat.victim.com", second) in str(exc.value)
        assert claim.domain == "chat.victim.com" and claim.verification_token == "squatter-token"
        service.db.flush.assert_not_awaited()

    async def test_verified_domain_stays_unique(self, service):
        service.db.execute.return_value = _one(_claim(uuid.uuid4(), verified=True))
        service._has_txt_record = AsyncMock(return_value=True)
        with pytest.raises(ValueError, match="already exists"):
            await service._claim_custom_domain("chat.victim.com", uuid.uuid4())
        service._has_txt_record.assert_not_awaited()

    async def test_takeover_token_is_per_tenant_and_per_domain(self, service):
        a, b = uuid.uuid4(), uuid.uuid4()
        assert service._takeover_token("chat.victim.com", a) == service._takeover_token("chat.victim.com", a)
        assert service._takeover_token("chat.victim.com", a) != service._takeover_token("chat.victim.com", b)
        assert service._takeover_token("chat.victim.com", a) != service._takeover_token("x.victim.com", a)

    async def test_unclaimed_domain_needs_no_proof(self, service):
        service.db.execute.return_value = _one(None)
        assert await service._claim_custom_domain("chat.victim.com", uuid.uuid4()) is None


# ---------------------------------------------------------------------------
# KB upload: HTML is not served inline from the storage origin
# ---------------------------------------------------------------------------


class TestKnowledgeBaseUploadContentType:
    async def _upload(self, filename, sniffed):
        db = AsyncMock()
        db.add = MagicMock()
        kb = MagicMock(id=11, tenant_id=TENANT, total_documents=0)
        db.execute.side_effect = [_one(kb), _one(MagicMock(id=3))]
        file = MagicMock(filename=filename)
        file.read = AsyncMock(return_value=b"<img src=x onerror=alert(1)>")
        with (
            patch.object(kb_mod, "S3StorageService") as s3_cls,
            patch.object(kb_mod, "_kb_file_security") as security,
            patch.object(kb_mod.magic, "from_buffer", return_value=sniffed),
            patch.object(kb_mod, "process_kb_documents"),
        ):
            s3_cls.return_value.upload_file.return_value = {"url": "s3://bucket/key"}
            security.validate_file.return_value = {"is_valid": True, "errors": []}
            await kb_mod.upload_documents(kb_id=11, files=[file], tenant_id=TENANT, db=db)
        return s3_cls.return_value.upload_file.call_args.kwargs, db.add.call_args_list[0].args[0]

    @pytest.mark.parametrize("filename", ["page.html", "page.HTM"])
    async def test_html_is_stored_as_an_opaque_download(self, filename):
        stored, document = await self._upload(filename, "text/html")
        assert stored["content_type"] == "application/octet-stream"
        assert stored["content_disposition"] == "attachment"
        assert document.mime_type == "text/html"  # still parsed as HTML for indexing

    async def test_plain_documents_keep_their_type(self):
        stored, _ = await self._upload("notes.txt", "text/plain")
        assert stored["content_type"] == "text/plain"
        assert stored["content_disposition"] is None


# ---------------------------------------------------------------------------
# Brain domains: assign-source checks the domain's tenant
# ---------------------------------------------------------------------------


class TestAssignSourceDomainTenant:
    @pytest.fixture(autouse=True)
    def _cache(self, monkeypatch):
        monkeypatch.setattr(brain_service, "_invalidate_domain_cache", AsyncMock())

    async def test_another_tenants_domain_is_refused(self):
        source = SimpleNamespace(brain_domain_id=None)
        db = AsyncMock()
        db.execute.side_effect = [_one(source), _one(None)]  # own source found; domain not in this tenant

        assert await brain_service.assign_data_source(1, uuid.uuid4(), TENANT, db) is False

        assert source.brain_domain_id is None
        db.commit.assert_not_awaited()

    async def test_own_domain_and_unassign_still_work(self):
        source = SimpleNamespace(brain_domain_id=None)
        domain_id = uuid.uuid4()
        db = AsyncMock()
        db.execute.side_effect = [_one(source), _one(SimpleNamespace(id=domain_id)), _one(source)]

        assert await brain_service.assign_data_source(1, domain_id, TENANT, db) is True
        assert source.brain_domain_id == domain_id
        assert await brain_service.assign_data_source(1, None, TENANT, db) is True
        assert source.brain_domain_id is None


# ---------------------------------------------------------------------------
# Data-analysis upload: the filename cannot steer the storage key
# ---------------------------------------------------------------------------


class TestDataAnalysisUploadFilename:
    @pytest.mark.parametrize("filename", ["../../../other-tenant/evil.csv", "..\\..\\evil.csv", "/etc/cron.d/evil.csv"])
    async def test_storage_key_stays_inside_the_tenant_prefix(self, filename):
        from src.services import data_analysis_service as das

        storage = MagicMock()
        storage.upload_file = AsyncMock(return_value="stored")
        with patch.object(das, "get_storage_service", return_value=storage):
            service = das.DataAnalysisService(AsyncMock(), TENANT)
        service._process_csv_file = AsyncMock(return_value={"success": True})
        file = MagicMock(filename=filename, size=3, file=io.BytesIO(b"a,b"))
        file.seek = AsyncMock()

        result = await service.upload_and_process_file(file, "csv")

        assert result["success"] is True
        key = storage.upload_file.await_args.args[1]
        prefix = f"data-analysis/{TENANT}/"
        assert key.startswith(prefix)
        assert ".." not in key and "\\" not in key
        assert key.count("/") == prefix.count("/") + 3  # yyyy/mm/dd/<name>: the name adds no directories
        assert key.endswith("evil.csv")


def test_stored_secrets_use_the_platform_key():
    """Sanity check for the tests above: a planted ciphertext really is decryptable by the platform."""
    assert decrypt_value(encrypt_value("victim-db-password-123")) == "victim-db-password-123"
