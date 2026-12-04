"""SSRF hardening: private-address classification, DNS pinning, redirects, tenant connection targets."""

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from src.config.settings import settings
from src.services.mcp.http_transport import MCPHTTPTransport
from src.services.security import public_http, url_validator


def _addrinfo(ip: str):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip, 0))]


def _fake_dns(monkeypatch, mapping: dict[str, str]):
    """Patch the running loop's resolver (used by the pinned transport)."""

    async def getaddrinfo(host, *args, **kwargs):
        return _addrinfo(mapping[host])

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)


def _mock_network(monkeypatch, handler):
    monkeypatch.setattr(
        public_http, "MCPHTTPTransport", lambda url: MCPHTTPTransport(url, transport=httpx.MockTransport(handler))
    )


@pytest.fixture
def platform_settings(monkeypatch):
    monkeypatch.setattr(settings, "allow_private_network_targets", False)
    monkeypatch.setattr(settings, "db_host", "postgres")
    monkeypatch.setattr(settings, "db_port", 5432)
    monkeypatch.setattr(settings, "redis_url", "redis://redis:6379/0")
    monkeypatch.setattr(settings, "qdrant_url", "http://qdrant:6333")
    return settings


# --- Finding 1: private-IP classification -------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "::ffff:169.254.169.254",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "2002:a9fe:a9fe::1",  # 6to4 wrapping 169.254.169.254
        "127.0.0.1",
        "100.64.0.1",
        "fd00:ec2::254",
        "0.0.0.0",
        "::",
    ],
)
def test_private_ip_variants_are_private(ip):
    assert url_validator.is_private_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700:4700::1111"])
def test_public_ips_are_not_private(ip):
    assert not url_validator.is_private_ip(ip)


def test_validate_url_blocks_hostname_resolving_to_mapped_metadata(monkeypatch):
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda host: ["::ffff:169.254.169.254"])
    ok, _ = url_validator.validate_url("http://rebind.example/")
    assert not ok


def test_web_tools_ip_check_uses_hardened_classifier():
    from src.services.agents.internal_tools.web_tools import _is_ip_blocked

    assert _is_ip_blocked("::ffff:169.254.169.254")


# --- Pinned fetches: DNS rebinding and redirects --------------------------------------------


@pytest.mark.asyncio
async def test_pinned_client_connects_to_checked_ip_and_keeps_host(monkeypatch):
    _fake_dns(monkeypatch, {"api.example": "93.184.216.34"})
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    _mock_network(monkeypatch, handler)
    async with public_http.pinned_client("https://api.example/x") as client:
        response = await client.get("https://api.example/x")
    assert response.status_code == 200
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["Host"] == "api.example"


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["10.0.0.5", "::ffff:169.254.169.254", "127.0.0.1"])
async def test_pinned_client_rejects_private_resolution(monkeypatch, ip):
    _fake_dns(monkeypatch, {"api.example": ip})
    sent = AsyncMock()
    _mock_network(monkeypatch, sent)
    with pytest.raises(ValueError):
        async with public_http.pinned_client("https://api.example/") as client:
            await client.get("https://api.example/")
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_public_url_blocks_redirect_to_private_and_keeps_headers(monkeypatch):
    _fake_dns(monkeypatch, {"site.example": "93.184.216.34", "internal.example": "10.1.2.3"})

    async def handler(request):
        if request.headers["Host"] == "site.example" and request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "http://internal.example/admin"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<p>hi</p>")

    _mock_network(monkeypatch, handler)
    with pytest.raises(ValueError):
        await public_http.fetch_public_url("http://site.example/redirect")

    response = await public_http.fetch_public_url("http://site.example/page")
    assert response.headers["content-type"] == "text/html"
    assert response.text == "<p>hi</p>"


# --- Finding 2: crawler ---------------------------------------------------------------------


def _crawler_db():
    data_source = MagicMock(knowledge_base_id=None, tenant_id="t")
    result = MagicMock()
    result.scalar_one_or_none.return_value = data_source
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return lambda: session


@pytest.mark.asyncio
async def test_crawler_uses_pinned_fetch_and_validated_jina_fallback():
    from src.tasks.kb_tasks import _crawl_and_process_kb

    fetch = AsyncMock(side_effect=ValueError("Private destinations not allowed"))
    jina = AsyncMock(return_value={"content": "page text"})
    processor = MagicMock()
    processor.return_value.process_documents = AsyncMock(return_value={"documents_processed": 1})
    with (
        patch("src.core.database.create_celery_async_session", return_value=_crawler_db()),
        patch("src.services.security.public_http.fetch_public_url", fetch),
        patch("src.services.agents.internal_tools.web_tools._fetch_via_jina", jina),
        patch("src.services.data_sources.document_processor.DocumentProcessor", processor),
        patch("src.services.security.url_validator.resolve_hostname", return_value=["93.184.216.34"]),
    ):
        result = await _crawl_and_process_kb(1, "t", "https://site.example/", 1, False)
    fetch.assert_awaited_once()
    assert fetch.await_args.args[0] == "https://site.example/"
    jina.assert_awaited_once_with("https://site.example/")
    assert result["pages_processed"] == 1


@pytest.mark.asyncio
async def test_crawler_skips_private_start_url_including_jina():
    from src.tasks.kb_tasks import _crawl_and_process_kb

    fetch = AsyncMock()
    jina = AsyncMock()
    with (
        patch("src.core.database.create_celery_async_session", return_value=_crawler_db()),
        patch("src.services.security.public_http.fetch_public_url", fetch),
        patch("src.services.agents.internal_tools.web_tools._fetch_via_jina", jina),
        patch("src.services.security.url_validator.resolve_hostname", return_value=["::ffff:10.0.0.1"]),
    ):
        result = await _crawl_and_process_kb(1, "t", "https://rebind.example/", 1, False)
    fetch.assert_not_called()
    jina.assert_not_called()
    assert result["pages_processed"] == 0


# --- Finding 3: custom OpenAPI tools -------------------------------------------------------


def _executor():
    from src.services.custom_tools import OpenAPIParser, ToolExecutor

    schema = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "paths": {"/items": {"get": {"operationId": "list", "responses": {"200": {"description": "ok"}}}}},
    }
    return ToolExecutor(OpenAPIParser(schema, server_url="https://api.example"), "none", {})


@pytest.mark.asyncio
async def test_custom_tool_rebinding_to_private_is_blocked(monkeypatch):
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda host: ["93.184.216.34"])  # validation pass
    _fake_dns(monkeypatch, {"api.example": "169.254.169.254"})  # connect-time answer
    sent = AsyncMock()
    _mock_network(monkeypatch, sent)
    result = await _executor().execute("list", {})
    assert result["success"] is False
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_custom_tool_does_not_follow_redirects(monkeypatch):
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda host: ["93.184.216.34"])
    _fake_dns(monkeypatch, {"api.example": "93.184.216.34"})
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    _mock_network(monkeypatch, handler)
    result = await _executor().execute("list", {})
    assert result["success"] is False
    assert len(calls) == 1


# --- Finding 4: web fetch and remote agents -----------------------------------------------


@pytest.mark.asyncio
async def test_web_fetch_rebinding_is_blocked(monkeypatch):
    from src.services.agents.internal_tools import web_tools

    monkeypatch.setattr(web_tools, "_is_url_safe", AsyncMock(return_value=(True, None)))
    _fake_dns(monkeypatch, {"site.example": "127.0.0.1"})
    sent = AsyncMock()
    _mock_network(monkeypatch, sent)
    result = await web_tools.internal_web_fetch("https://site.example/", auto_fallback=False)
    assert "error" in result
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_web_fetch_follows_public_redirect(monkeypatch):
    from src.services.agents.internal_tools import web_tools

    monkeypatch.setattr(web_tools, "_is_url_safe", AsyncMock(return_value=(True, None)))
    _fake_dns(monkeypatch, {"site.example": "93.184.216.34"})

    async def handler(request):
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "/new"})
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, content=b"hello")

    _mock_network(monkeypatch, handler)
    result = await web_tools.internal_web_fetch("https://site.example/old")
    assert result["content"] == "hello"
    assert result["url"] == "https://site.example/new"


@pytest.mark.asyncio
async def test_remote_agent_rebinding_is_blocked(monkeypatch):
    from src.services.agents.internal_tools import remote_agent_tool

    monkeypatch.setattr(remote_agent_tool, "_is_url_safe", lambda url: True)
    monkeypatch.setattr(settings, "app_base_url", None)
    _fake_dns(monkeypatch, {"agent.example": "10.0.0.9"})
    sent = AsyncMock()
    _mock_network(monkeypatch, sent)
    result = await remote_agent_tool.call_remote_agent("https://agent.example/api/a2a/agents/1", "hi")
    assert result["success"] is False
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_remote_agent_app_base_rewrite_may_reach_internal_api(monkeypatch):
    from src.services.agents.internal_tools import remote_agent_tool

    monkeypatch.setattr(settings, "app_base_url", "https://app.example")
    _fake_dns(monkeypatch, {"synkora-api": "172.18.0.5"})

    async def handler(request):
        return httpx.Response(200, json={"result": {"artifacts": [{"parts": [{"type": "text", "text": "ok"}]}]}})

    _mock_network(monkeypatch, handler)
    result = await remote_agent_tool.call_remote_agent("https://app.example/api/a2a/agents/1", "hi")
    assert result == {"success": True, "result": "ok", "task_id": None}


# --- Finding 5: tenant database connections -----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("db_type", "host", "port"),
    [
        ("POSTGRESQL", "10.0.0.7", 5432),
        ("POSTGRESQL", "localhost", 5433),
        ("ELASTICSEARCH", "169.254.169.254", 80),
        ("SUPABASE", "http://internal.example", None),
        ("DOCKER", "unix://var/run/docker.sock", None),
        ("DOCKER", "tcp://internal.example:2375", None),
    ],
)
async def test_db_connection_private_targets_rejected(monkeypatch, platform_settings, db_type, host, port):
    from src.controllers.database_connections import validate_connection_target
    from src.models.database_connection import DatabaseConnectionType

    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: {"localhost": ["127.0.0.1"]}.get(h, ["10.9.9.9"]))
    with pytest.raises(HTTPException) as exc:
        await validate_connection_target(DatabaseConnectionType(db_type), host, port)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "port"),
    [("postgres", 5432), ("10.0.0.2", 5432), ("redis", 6379), ("http://qdrant:6333", None)],
)
async def test_db_connection_platform_services_rejected_even_when_private_allowed(
    monkeypatch, platform_settings, host, port
):
    from src.controllers.database_connections import validate_connection_target
    from src.models.database_connection import DatabaseConnectionType

    monkeypatch.setattr(settings, "allow_private_network_targets", True)
    dns = {"postgres": ["10.0.0.2"], "redis": ["10.0.0.3"], "qdrant": ["10.0.0.4"]}
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: dns.get(h, []))
    db_type = DatabaseConnectionType.SUPABASE if host.startswith("http") else DatabaseConnectionType.POSTGRESQL
    with pytest.raises(HTTPException) as exc:
        await validate_connection_target(db_type, host, port)
    assert "Synkora" in exc.value.detail


@pytest.mark.asyncio
async def test_db_connection_private_allowed_with_setting_and_public_always(monkeypatch, platform_settings):
    from src.controllers.database_connections import validate_connection_target
    from src.models.database_connection import DatabaseConnectionType

    monkeypatch.setattr(
        url_validator, "resolve_hostname", lambda h: {"db.example": ["93.184.216.34"]}.get(h, ["10.0.0.2"])
    )
    await validate_connection_target(DatabaseConnectionType.POSTGRESQL, "db.example", 5432)
    await validate_connection_target(DatabaseConnectionType.SNOWFLAKE, "", None)  # no host dialled
    monkeypatch.setattr(settings, "allow_private_network_targets", True)
    await validate_connection_target(DatabaseConnectionType.MYSQL, "tenant-db", 3306)
    with pytest.raises(HTTPException):  # metadata stays blocked
        await validate_connection_target(DatabaseConnectionType.MYSQL, "169.254.169.254", 3306)


def test_private_targets_default_follows_app_env(monkeypatch):
    monkeypatch.setattr(settings, "allow_private_network_targets", None)
    monkeypatch.setattr(settings, "app_env", "production")
    assert not url_validator.private_network_targets_allowed()
    monkeypatch.setattr(settings, "app_env", "development")
    assert url_validator.private_network_targets_allowed()


# --- Finding 6: vector DB providers and pool ------------------------------------------------


def test_qdrant_tenant_url_to_private_address_rejected(monkeypatch, platform_settings):
    from src.services.knowledge_base.providers.qdrant_provider import QdrantProvider

    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: ["169.254.169.254"])
    with patch("src.services.knowledge_base.providers.qdrant_provider.QdrantClient") as client:
        with pytest.raises(ConnectionError):
            QdrantProvider({"url": "http://evil.example:6333"}).connect()
        with pytest.raises(ConnectionError):
            QdrantProvider({"host": "10.0.0.1", "port": 6333}).connect()
        client.assert_not_called()


def test_qdrant_platform_and_managed_default_allowed(monkeypatch, platform_settings):
    from src.services.knowledge_base.providers.qdrant_provider import QdrantProvider

    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: ["10.0.0.4"])
    with patch("src.services.knowledge_base.providers.qdrant_provider.QdrantClient") as client:
        QdrantProvider({"url": "http://qdrant:6333"}).connect()
        QdrantProvider({}).connect()
        assert client.call_count == 2


def test_qdrant_accepts_namespace_kwarg():
    from src.services.knowledge_base.providers.qdrant_provider import QdrantProvider

    provider = QdrantProvider({})
    provider.client = MagicMock()
    provider.client.search.return_value = []
    assert provider.search(collection_name="kb-1", query_vector=[0.1], namespace="1") == []
    assert provider.add_vectors(collection_name="kb-1", vectors=[{"id": "a", "vector": [0.1]}], namespace="1") == ["a"]
    provider.delete_vectors(collection_name="kb-1", vector_ids=["a"], namespace="1")


def test_pinecone_platform_key_fallback_cannot_delete_shared_indexes(monkeypatch):
    from src.services.knowledge_base.providers.pinecone_provider import PineconeProvider

    monkeypatch.setenv("PINECONE_API_KEY", "platform-secret")
    provider = PineconeProvider({"index_name": "other-tenant"})
    assert provider.uses_platform_key is True
    assert provider.api_key == "platform-secret"

    provider.client = MagicMock()
    with pytest.raises(PermissionError):
        provider.delete_collection("other-tenant")
    provider.client.delete_index.assert_not_called()


def test_pinecone_own_key_can_delete_its_index(monkeypatch):
    from src.services.knowledge_base.providers.pinecone_provider import PineconeProvider

    monkeypatch.setenv("PINECONE_API_KEY", "platform-secret")
    provider = PineconeProvider({"index_name": "mine", "api_key": "tenant-key"})
    assert provider.uses_platform_key is False
    assert provider.api_key == "tenant-key"

    provider.client = MagicMock()
    provider.delete_collection("mine")
    provider.client.delete_index.assert_called_once_with("mine")


def test_pinecone_requires_some_key(monkeypatch):
    from src.services.knowledge_base.providers.pinecone_provider import PineconeProvider

    monkeypatch.delenv("PINECONE_API_KEY", raising=False)
    with pytest.raises(ValueError):
        PineconeProvider({"index_name": "any"})


def test_pool_key_distinguishes_api_keys():
    from src.models.knowledge_base import VectorDBProvider
    from src.services.performance.connection_pool import VectorDBConnectionPool

    pool = VectorDBConnectionPool.__new__(VectorDBConnectionPool)
    key_a = pool._get_config_key(VectorDBProvider.QDRANT, {"url": "https://q.example", "api_key": "a"})
    key_b = pool._get_config_key(VectorDBProvider.QDRANT, {"url": "https://q.example", "api_key": "b"})
    assert key_a != key_b
