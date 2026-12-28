"""OAuth sign-in to a remote MCP server, run against a stand-in provider that speaks the real protocol.

The stand-in answers over HTTP exactly as an OAuth-protected MCP server and its authorization
server do: a 401 that names the protected-resource document, the two discovery documents, dynamic
client registration, and a token endpoint that checks the PKCE verifier against the challenge it
was shown. Only the browser step (the person approving) is done by the test.
"""

import base64
import gzip
import hashlib
import json
import time
import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from src.models.mcp_server import MCPServer
from src.services.mcp import oauth_connection
from src.services.mcp.mcp_client import MCPClient, MCPClientManager

MCP_URL = "https://mcp.example.com/mcp"
ISSUER = "https://auth.example.com"
REDIRECT = "https://console.example.com/mcp-servers/oauth/callback"


class Provider:
    """An OAuth-protected MCP server and its authorization server."""

    def __init__(self, *, pkce: bool = True, resource: str = MCP_URL, expires_in: int = 3600) -> None:
        self.pkce = pkce
        self.resource = resource
        self.expires_in = expires_in
        self.clients: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        self.refresh_tokens: set[str] = set()
        self.token_requests: list[dict] = []
        self.refuse_refresh = False

    def approve(self, authorization_url: str) -> tuple[str, str]:
        """The person signs in and approves: returns the (code, state) the browser is sent back with."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(authorization_url).query).items()}
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256"
        assert query["client_id"] in self.clients
        assert query["redirect_uri"] in self.clients[query["client_id"]]["redirect_uris"]
        code = f"code-{uuid.uuid4().hex}"
        self.codes[code] = query
        return code, query["state"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == MCP_URL:
            challenge = 'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={"resource": self.resource, "authorization_servers": [ISSUER], "scopes_supported": ["files:read"]},
            )
        if url == f"{ISSUER}/.well-known/oauth-authorization-server":
            # Compressed, as real providers send it
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
                content=gzip.compress(
                    json.dumps(
                        {
                            "issuer": ISSUER,
                            "authorization_endpoint": f"{ISSUER}/authorize",
                            "token_endpoint": f"{ISSUER}/token",
                            "registration_endpoint": f"{ISSUER}/register",
                            "response_types_supported": ["code"],
                            "code_challenge_methods_supported": ["S256"] if self.pkce else [],
                        }
                    ).encode()
                ),
            )
        if url == f"{ISSUER}/register":
            body = json.loads(request.content)
            client_id = f"client-{uuid.uuid4().hex[:8]}"
            self.clients[client_id] = body
            return httpx.Response(201, json={**body, "client_id": client_id})
        if url == f"{ISSUER}/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            if form["grant_type"] == "authorization_code":
                shown = self.codes.pop(form.get("code", ""), None)
                if shown is None:
                    return httpx.Response(400, json={"error": "invalid_grant", "error_description": "secret detail"})
                digest = hashlib.sha256(form["code_verifier"].encode()).digest()
                challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
                if challenge != shown["code_challenge"] or form["redirect_uri"] != shown["redirect_uri"]:
                    return httpx.Response(400, json={"error": "invalid_grant"})
            else:
                if self.refuse_refresh or form.get("refresh_token") not in self.refresh_tokens:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                self.refresh_tokens.discard(form["refresh_token"])
            refresh = f"refresh-{uuid.uuid4().hex}"
            self.refresh_tokens.add(refresh)
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{uuid.uuid4().hex}",
                    "token_type": "Bearer",
                    "expires_in": self.expires_in,
                    "refresh_token": refresh,
                },
            )
        return httpx.Response(404)


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def getdel(self, key):
        return self.data.pop(key, None)


def _server(url: str = MCP_URL, auth_config: dict | None = None) -> MCPServer:
    server = MCPServer(id=uuid.uuid4(), tenant_id=uuid.uuid4(), name="Files", url=url, auth_type="oauth")
    server.auth_config = auth_config
    return server


def _headers(server) -> httpx.Headers:
    """What the MCP client sends to this server."""
    return httpx.Headers(MCPClient([server])._build_headers(server))


def _db(server: MCPServer) -> AsyncMock:
    db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = server
    db.execute.return_value = found
    return db


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def wired(provider):
    """Route the flow's HTTP requests to the stand-in provider, and its state to an in-memory store."""
    redis = FakeRedis()

    def factory(url):
        return lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider.handle))

    with (
        patch.object(oauth_connection, "mcp_http_client_factory", factory),
        patch("src.config.redis.get_redis_async", return_value=redis),
    ):
        yield redis


async def _connect(server, provider, account_id) -> None:
    db = _db(server)
    url = await oauth_connection.start(db, server, account_id=account_id, redirect_uri=REDIRECT)
    code, state = provider.approve(url)
    await oauth_connection.complete(db, state=state, code=code, tenant_id=server.tenant_id, account_id=account_id)


class TestSignIn:
    async def test_full_flow_stores_a_token_the_client_then_sends(self, provider, wired):
        server = _server()
        account_id = uuid.uuid4()
        db = _db(server)

        url = await oauth_connection.start(db, server, account_id=account_id, redirect_uri=REDIRECT)

        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert url.startswith(f"{ISSUER}/authorize?")
        assert query["resource"] == MCP_URL
        assert query["scope"] == "files:read"
        assert len(query["code_challenge"]) == 43

        code, state = provider.approve(url)
        await oauth_connection.complete(db, state=state, code=code, tenant_id=server.tenant_id, account_id=account_id)

        exchange = provider.token_requests[0]
        assert exchange["resource"] == MCP_URL
        assert exchange["redirect_uri"] == REDIRECT

        token = oauth_connection.access_token(server)
        assert token and token.startswith("access-")
        assert _headers(server)["Authorization"] == f"Bearer {token}"

    async def test_the_record_shows_connected_but_never_the_token(self, provider, wired):
        server = _server()
        assert server.to_dict()["oauth_connected"] is False

        await _connect(server, provider, uuid.uuid4())

        shown = server.to_dict()
        assert shown["oauth_connected"] is True
        assert "access-" not in json.dumps(shown, default=str)
        assert "refresh-" not in json.dumps(shown, default=str)

    async def test_only_the_account_that_started_can_finish(self, provider, wired):
        server = _server()
        db = _db(server)
        url = await oauth_connection.start(db, server, account_id=uuid.uuid4(), redirect_uri=REDIRECT)
        code, state = provider.approve(url)

        with pytest.raises(oauth_connection.MCPOAuthError, match="another account"):
            await oauth_connection.complete(
                db, state=state, code=code, tenant_id=server.tenant_id, account_id=uuid.uuid4()
            )

        assert not oauth_connection.is_connected(server)
        assert provider.token_requests == []

    async def test_another_workspace_cannot_finish(self, provider, wired):
        server = _server()
        account_id = uuid.uuid4()
        db = _db(server)
        url = await oauth_connection.start(db, server, account_id=account_id, redirect_uri=REDIRECT)
        code, state = provider.approve(url)

        with pytest.raises(oauth_connection.MCPOAuthError):
            await oauth_connection.complete(db, state=state, code=code, tenant_id=uuid.uuid4(), account_id=account_id)

        assert not oauth_connection.is_connected(server)

    async def test_a_state_works_once(self, provider, wired):
        server = _server()
        account_id = uuid.uuid4()
        db = _db(server)
        url = await oauth_connection.start(db, server, account_id=account_id, redirect_uri=REDIRECT)
        code, state = provider.approve(url)
        await oauth_connection.complete(db, state=state, code=code, tenant_id=server.tenant_id, account_id=account_id)

        with pytest.raises(oauth_connection.MCPOAuthError, match="expired"):
            await oauth_connection.complete(
                db, state=state, code=code, tenant_id=server.tenant_id, account_id=account_id
            )

    async def test_a_made_up_state_is_refused(self, provider, wired):
        server = _server()
        with pytest.raises(oauth_connection.MCPOAuthError, match="expired"):
            await oauth_connection.complete(
                _db(server), state="guess", code="code", tenant_id=server.tenant_id, account_id=uuid.uuid4()
            )

    async def test_a_refused_code_does_not_echo_the_providers_text(self, provider, wired):
        server = _server()
        account_id = uuid.uuid4()
        db = _db(server)
        url = await oauth_connection.start(db, server, account_id=account_id, redirect_uri=REDIRECT)
        _, state = provider.approve(url)

        with pytest.raises(oauth_connection.MCPOAuthError) as refused:
            await oauth_connection.complete(
                db, state=state, code="wrong-code", tenant_id=server.tenant_id, account_id=account_id
            )

        assert "invalid_grant" in str(refused.value)
        assert "secret detail" not in str(refused.value)
        assert not oauth_connection.is_connected(server)

    async def test_connecting_again_reuses_the_registered_client(self, provider, wired):
        server = _server()
        account_id = uuid.uuid4()
        await _connect(server, provider, account_id)
        await _connect(server, provider, account_id)

        assert len(provider.clients) == 1


class TestRefusals:
    async def test_a_provider_without_pkce_is_refused(self, wired, provider):
        provider.pkce = False
        server = _server()
        with pytest.raises(oauth_connection.MCPOAuthError, match="PKCE"):
            await oauth_connection.start(_db(server), server, account_id=uuid.uuid4(), redirect_uri=REDIRECT)

    async def test_a_plain_http_server_is_refused(self, wired):
        server = _server(url="http://mcp.example.com/mcp")
        with pytest.raises(oauth_connection.MCPOAuthError, match="HTTPS"):
            await oauth_connection.start(_db(server), server, account_id=uuid.uuid4(), redirect_uri=REDIRECT)

    async def test_a_document_about_another_server_is_refused(self, wired, provider):
        provider.resource = "https://other.example.com/mcp"
        server = _server()
        with pytest.raises(oauth_connection.MCPOAuthError, match="different server"):
            await oauth_connection.start(_db(server), server, account_id=uuid.uuid4(), redirect_uri=REDIRECT)

    async def test_a_server_not_set_to_oauth_is_refused(self, wired):
        server = _server()
        server.auth_type = "bearer"
        with pytest.raises(oauth_connection.MCPOAuthError):
            await oauth_connection.start(_db(server), server, account_id=uuid.uuid4(), redirect_uri=REDIRECT)

    async def test_requests_go_through_the_egress_guard(self):
        """Without the stand-in, the real guard runs: a private address is refused before any request."""
        server = _server(url="https://127.0.0.1/mcp")
        with pytest.raises(oauth_connection.MCPOAuthError, match="Could not reach"):
            await oauth_connection.start(_db(server), server, account_id=uuid.uuid4(), redirect_uri=REDIRECT)


class TestTokenUse:
    async def test_a_token_is_not_sent_to_a_changed_address(self, provider, wired):
        server = _server()
        await _connect(server, provider, uuid.uuid4())

        server.url = "https://elsewhere.example.com/mcp"

        assert oauth_connection.access_token(server) is None
        assert "Authorization" not in _headers(server)
        assert server.to_dict()["oauth_connected"] is False

    async def test_disconnect_forgets_the_tokens_and_keeps_the_client(self, provider, wired):
        server = _server()
        await _connect(server, provider, uuid.uuid4())

        await oauth_connection.disconnect(_db(server), server)

        assert not oauth_connection.is_connected(server)
        assert server.auth_config["oauth_client"]["client_id"] in provider.clients

    async def test_a_signed_in_users_token_is_not_sent_to_an_oauth_server(self, provider, wired):
        """In a widget chat the user's token goes to the workspace's own servers, never to a third party's."""
        server = _server()
        await _connect(server, provider, uuid.uuid4())
        server.status = "ACTIVE"
        own = MCPServer(id=uuid.uuid4(), tenant_id=server.tenant_id, name="Own", url="https://own.example.com/mcp")
        own.auth_type, own.status, own.transport_type = "none", "ACTIVE", "http"
        server.transport_type = "http"

        db = AsyncMock()
        found = MagicMock()
        found.scalars.return_value.all.return_value = [
            types.SimpleNamespace(mcp_server=server, mcp_config=None),
            types.SimpleNamespace(mcp_server=own, mcp_config=None),
        ]
        db.execute.return_value = found

        with patch.object(MCPClient, "connect", AsyncMock()):
            client = await MCPClientManager().get_agent_client_with_user_token(uuid.uuid4(), db, "user-jwt")

        assert client.servers["Files"] is server
        assert _headers(server)["Authorization"] == f"Bearer {oauth_connection.access_token(server)}"
        assert client.servers["Own"].auth_config["token"] == "user-jwt"


class TestRefresh:
    @staticmethod
    def _own_session(row):
        session = AsyncMock()
        found = MagicMock()
        found.scalar_one_or_none.return_value = row
        session.execute.return_value = found

        @asynccontextmanager
        async def open_session():
            yield session

        return patch("src.core.database.get_async_session_factory", return_value=lambda: open_session()), session

    async def test_a_fresh_token_is_left_alone(self, provider, wired):
        server = _server()
        await _connect(server, provider, uuid.uuid4())

        assert await oauth_connection.refresh_if_due(server) is False
        assert len(provider.token_requests) == 1

    async def test_a_token_about_to_expire_is_renewed(self, provider, wired):
        provider.expires_in = 30
        server = _server()
        await _connect(server, provider, uuid.uuid4())
        before = oauth_connection.access_token(server)
        old_refresh = server.auth_config["oauth"]["refresh_token"]

        patched, session = self._own_session(server)
        provider.expires_in = 3600
        with patched:
            assert await oauth_connection.refresh_if_due(server) is True

        assert oauth_connection.access_token(server) not in (None, before)
        assert server.auth_config["oauth"]["refresh_token"] != old_refresh
        assert server.auth_config["oauth"]["expires_at"] > time.time() + 3000
        assert provider.token_requests[-1]["grant_type"] == "refresh_token"
        assert provider.token_requests[-1]["resource"] == MCP_URL
        session.commit.assert_awaited_once()

    async def test_a_refused_refresh_disconnects(self, provider, wired):
        provider.expires_in = 30
        server = _server()
        await _connect(server, provider, uuid.uuid4())
        provider.refuse_refresh = True

        patched, _ = self._own_session(server)
        with patched:
            assert await oauth_connection.refresh_if_due(server) is True

        assert not oauth_connection.is_connected(server)

    async def test_an_unreachable_provider_keeps_the_connection_for_a_retry(self, provider, wired):
        provider.expires_in = 30
        server = _server()
        await _connect(server, provider, uuid.uuid4())

        patched, session = self._own_session(server)
        with (
            patched,
            patch.object(oauth_connection, "_send", AsyncMock(side_effect=oauth_connection.MCPOAuthError("x"))),
        ):
            assert await oauth_connection.refresh_if_due(server) is False

        assert oauth_connection.is_connected(server)
        session.commit.assert_not_awaited()
