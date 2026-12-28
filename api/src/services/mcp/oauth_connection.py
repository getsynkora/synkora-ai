"""Signing in to a remote MCP server that is protected by OAuth 2.1.

Follows the MCP authorization flow: the server's 401 names its protected-resource document
(RFC 9728), that names the authorization server, whose metadata (RFC 8414) gives the endpoints.
The client is registered dynamically (RFC 7591) unless an admin entered a client ID, and the
person signs in with an authorization code and PKCE (S256). Tokens are kept in the server's
encrypted ``auth_config`` and refreshed before they expire.

SECURITY
- Every request here goes through the MCP egress guard: public addresses only, pinned DNS, no
  redirects. The addresses come from the remote server, so none of them is trusted.
- HTTPS only, for the MCP server and for every OAuth endpoint.
- A sign-in can only be completed by the account that started it, in the same workspace: the
  ``state`` is single-use and bound to both. Otherwise someone could start a sign-in for their own
  server record and have another person's approval land in it.
- A token is only ever sent to the address it was issued for. Changing a server's URL disconnects it.
- Tokens, secrets and codes are never logged, and provider responses are not echoed to the caller.
"""

import base64
import hashlib
import json
import logging
import secrets
import time
import uuid
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx
from mcp.client.auth.exceptions import OAuthFlowError, OAuthRegistrationError
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    extract_resource_metadata_from_www_auth,
    extract_scope_from_www_auth,
    get_client_metadata_scopes,
    handle_registration_response,
    validate_metadata_issuer,
)
from mcp.shared.auth import OAuthClientMetadata, OAuthMetadata, OAuthToken, ProtectedResourceMetadata
from mcp.shared.auth_utils import check_resource_allowed, resource_url_from_server_url
from mcp.types import LATEST_PROTOCOL_VERSION
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.mcp_server import MCPServer
from src.services.mcp.http_transport import mcp_http_client_factory

logger = logging.getLogger(__name__)

CLIENT_NAME = "Synkora"
STATE_TTL_SECONDS = 600
# Refresh this long before expiry, so a token does not run out in the middle of a reply
REFRESH_MARGIN_SECONDS = 120
MAX_RESPONSE_BYTES = 256 * 1024
_STATE_KEY = "mcp_oauth_state:"


class MCPOAuthError(Exception):
    """A sign-in step failed. The message is written for the console user and holds no secret.

    ``refused`` is true when the provider itself rejected the request (as opposed to being unreachable).
    """

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


def _require_https(url: str) -> None:
    if urlsplit(url).scheme != "https":
        raise MCPOAuthError("OAuth sign-in needs HTTPS for the MCP server and for every sign-in address.")


async def _send(method: str, url: str, **kwargs) -> httpx.Response:
    """One guarded request. The body is read up to a fixed size, so a hostile server cannot fill memory."""
    _require_https(url)
    try:
        async with (
            mcp_http_client_factory(url)(timeout=httpx.Timeout(15)) as client,
            client.stream(method, url, **kwargs) as response,
        ):
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise MCPOAuthError("The server's answer was too large.")
            # The body is already decompressed, so the headers describing its wire form are dropped
            headers = [
                (name, value)
                for name, value in response.headers.multi_items()
                if name.lower() not in ("content-encoding", "content-length", "transfer-encoding")
            ]
            return httpx.Response(response.status_code, headers=headers, content=body)
    except (httpx.HTTPError, ValueError) as exc:
        # ValueError is the egress guard refusing the destination
        logger.warning("MCP OAuth request to %s failed: %s", urlsplit(url).netloc, type(exc).__name__)
        raise MCPOAuthError(f"Could not reach {urlsplit(url).netloc}.") from exc


async def _discover(server_url: str) -> tuple[OAuthMetadata, str | None, str | None]:
    """Find the authorization server for an MCP server.

    Returns its metadata, the resource identifier to ask tokens for (None for a server that
    predates protected-resource documents), and the scopes to request.
    """
    probe = await _send(
        "POST",
        server_url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": CLIENT_NAME, "version": "1"},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
    )
    challenged = probe.status_code in (401, 403)
    challenge_scope = extract_scope_from_www_auth(probe) if challenged else None
    metadata_url = extract_resource_metadata_from_www_auth(probe) if challenged else None

    resource_metadata: ProtectedResourceMetadata | None = None
    for url in build_protected_resource_metadata_discovery_urls(metadata_url, server_url):
        try:
            reply = await _send("GET", url)
        except MCPOAuthError:
            continue
        if reply.status_code == 200:
            try:
                resource_metadata = ProtectedResourceMetadata.model_validate_json(reply.content)
                break
            except ValidationError:
                continue

    resource = None
    issuer = None
    if resource_metadata is not None:
        resource = resource_url_from_server_url(server_url)
        # The document must describe this server, not another one
        if not check_resource_allowed(requested_resource=resource, configured_resource=str(resource_metadata.resource)):
            raise MCPOAuthError("The server's sign-in document describes a different server.")
        if not resource_metadata.authorization_servers:
            raise MCPOAuthError("The server's sign-in document names no authorization server.")
        issuer = str(resource_metadata.authorization_servers[0])

    server_metadata: OAuthMetadata | None = None
    for url in build_oauth_authorization_server_metadata_discovery_urls(issuer, server_url):
        reply = await _send("GET", url)
        if reply.status_code == 200:
            try:
                server_metadata = OAuthMetadata.model_validate_json(reply.content)
                break
            except ValidationError:
                continue
        if reply.status_code >= 500:
            break
    if server_metadata is None:
        raise MCPOAuthError("This server does not publish OAuth sign-in details.")

    if issuer is not None:
        try:
            validate_metadata_issuer(server_metadata, issuer)
        except OAuthFlowError as exc:
            raise MCPOAuthError("The authorization server's details do not match its address.") from exc
    if "S256" not in (server_metadata.code_challenge_methods_supported or []):
        raise MCPOAuthError("The authorization server does not support PKCE (S256), which is required.")

    scope = get_client_metadata_scopes(challenge_scope, resource_metadata, server_metadata)
    return server_metadata, resource, scope


def _configured_client(auth_config: dict, issuer: str) -> dict | None:
    """The OAuth client to use: one an admin entered, else the one registered with this issuer."""
    if auth_config.get("client_id"):
        return {"client_id": auth_config["client_id"], "client_secret": auth_config.get("client_secret")}
    registered = auth_config.get("oauth_client") or {}
    return registered if registered.get("issuer") == issuer and registered.get("client_id") else None


async def _register_client(metadata: OAuthMetadata, issuer: str, redirect_uri: str, scope: str | None) -> dict:
    if not metadata.registration_endpoint:
        raise MCPOAuthError(
            "This server does not register clients itself. Create an OAuth client with the provider "
            "and add its client_id (and client_secret) to the auth config."
        )
    client_metadata = OAuthClientMetadata(
        client_name=CLIENT_NAME,
        redirect_uris=[redirect_uri],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        scope=scope,
    )
    reply = await _send(
        "POST",
        str(metadata.registration_endpoint),
        json=client_metadata.model_dump(by_alias=True, mode="json", exclude_none=True),
    )
    try:
        registered = await handle_registration_response(reply)
    except OAuthRegistrationError as exc:
        raise MCPOAuthError("The authorization server refused to register this app.", refused=True) from exc
    return {
        "issuer": issuer,
        "redirect_uri": redirect_uri,
        "client_id": registered.client_id,
        "client_secret": registered.client_secret,
        "auth_method": registered.token_endpoint_auth_method,
    }


def _auth_method(client: dict, metadata: OAuthMetadata) -> str:
    """How the client proves itself at the token endpoint."""
    if not client.get("client_secret"):
        return "none"
    if client.get("auth_method") in ("client_secret_basic", "client_secret_post"):
        return client["auth_method"]
    supported = metadata.token_endpoint_auth_methods_supported
    return "client_secret_basic" if not supported or "client_secret_basic" in supported else "client_secret_post"


async def _token_request(token_endpoint: str, form: dict, client: dict, auth_method: str) -> OAuthToken:
    headers = {"Accept": "application/json"}
    form = {**form, "client_id": client["client_id"]}
    if auth_method == "client_secret_basic":
        pair = f"{quote(client['client_id'], safe='')}:{quote(client['client_secret'], safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    elif auth_method == "client_secret_post":
        form["client_secret"] = client["client_secret"]

    reply = await _send("POST", token_endpoint, data=form, headers=headers)
    if reply.status_code != 200:
        # Only the standard error code is passed on, never the provider's free text
        code = ""
        try:
            code = str(json.loads(reply.content).get("error", ""))[:60]
        except (ValueError, AttributeError):
            pass
        refused = 400 <= reply.status_code < 500
        raise MCPOAuthError(f"The provider refused the sign-in{f' ({code})' if code else ''}.", refused=refused)
    try:
        token = OAuthToken.model_validate_json(reply.content)
    except ValidationError as exc:
        raise MCPOAuthError("The provider's token answer could not be read.") from exc
    if token.token_type.lower() != "bearer":
        raise MCPOAuthError("The provider issued a token type this app cannot use.")
    return token


def _expires_at(token: OAuthToken) -> float | None:
    return time.time() + token.expires_in if token.expires_in else None


async def start(db: AsyncSession, server: MCPServer, *, account_id: uuid.UUID, redirect_uri: str) -> str:
    """Prepare a sign-in for ``server`` and return the address to send the person to."""
    from src.config.redis import get_redis_async

    if (server.auth_type or "").lower() != "oauth" or not server.url:
        raise MCPOAuthError("This MCP server is not set to OAuth.")
    callback = urlsplit(redirect_uri)
    # OAuth 2.1 allows a plain-HTTP callback only on the machine itself (local development)
    if callback.scheme != "https" and callback.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise MCPOAuthError("OAuth sign-in needs the console to be served over HTTPS.")

    metadata, resource, scope = await _discover(server.url)
    issuer = str(metadata.issuer)
    authorization_endpoint = str(metadata.authorization_endpoint)
    token_endpoint = str(metadata.token_endpoint)
    _require_https(authorization_endpoint)
    _require_https(token_endpoint)

    auth_config = server.auth_config or {}
    client = _configured_client(auth_config, issuer)
    if client is not None and not auth_config.get("client_id") and client.get("redirect_uri") != redirect_uri:
        client = None  # registered for another callback address: register again
    if client is None:
        client = await _register_client(metadata, issuer, redirect_uri, scope)
        server.auth_config = {**auth_config, "oauth_client": client}
        await db.commit()

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

    record = {
        "server_id": str(server.id),
        "tenant_id": str(server.tenant_id),
        "account_id": str(account_id),
        "server_url": server.url,
        "issuer": issuer,
        "token_endpoint": token_endpoint,
        "auth_method": _auth_method(client, metadata),
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "resource": resource,
        "scope": scope,
        "verifier": verifier,
    }
    await get_redis_async().set(_STATE_KEY + state, json.dumps(record), ex=STATE_TTL_SECONDS)

    params = {
        "response_type": "code",
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if resource:
        params["resource"] = resource
    if scope:
        params["scope"] = scope
    parts = urlsplit(authorization_endpoint)
    query = urlencode([*parse_qsl(parts.query, keep_blank_values=True), *params.items()])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


async def complete(
    db: AsyncSession, *, state: str, code: str, tenant_id: uuid.UUID, account_id: uuid.UUID
) -> MCPServer:
    """Finish a sign-in: exchange the code and store the tokens on the server record."""
    from src.config.redis import get_redis_async

    raw = await get_redis_async().getdel(_STATE_KEY + state)
    if not raw:
        raise MCPOAuthError("This sign-in has expired. Start it again.")
    record = json.loads(raw)
    if record["tenant_id"] != str(tenant_id) or record["account_id"] != str(account_id):
        raise MCPOAuthError("This sign-in was started by another account.")

    result = await db.execute(
        select(MCPServer).filter(MCPServer.id == uuid.UUID(record["server_id"]), MCPServer.tenant_id == tenant_id)
    )
    server = result.scalar_one_or_none()
    if server is None or server.url != record["server_url"] or (server.auth_type or "").lower() != "oauth":
        raise MCPOAuthError("The MCP server changed while signing in. Start it again.")
    auth_config = server.auth_config or {}
    client = _configured_client(auth_config, record["issuer"])
    if client is None or client["client_id"] != record["client_id"]:
        raise MCPOAuthError("The MCP server changed while signing in. Start it again.")

    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": record["redirect_uri"],
        "code_verifier": record["verifier"],
    }
    if record["resource"]:
        form["resource"] = record["resource"]
    token = await _token_request(record["token_endpoint"], form, client, record["auth_method"])

    server.auth_config = {
        **auth_config,
        "oauth": {
            "server_url": server.url,
            "issuer": record["issuer"],
            "token_endpoint": record["token_endpoint"],
            "auth_method": record["auth_method"],
            "resource": record["resource"],
            "scope": token.scope or record["scope"],
            "access_token": token.access_token,
            "refresh_token": token.refresh_token,
            "expires_at": _expires_at(token),
        },
    }
    await db.commit()
    await db.refresh(server)
    logger.info("MCP server %s connected with OAuth by account %s", server.id, account_id)
    return server


async def disconnect(db: AsyncSession, server: MCPServer) -> None:
    """Forget the tokens. The registered client is kept, so connecting again does not register a new one."""
    auth_config = dict(server.auth_config or {})
    if auth_config.pop("oauth", None) is not None:
        server.auth_config = auth_config
        await db.commit()
        await db.refresh(server)


def _connection(server) -> dict:
    """The stored sign-in, only if it was made for the address the server has now."""
    if (getattr(server, "auth_type", "") or "").lower() != "oauth":
        return {}
    connection = (server.auth_config or {}).get("oauth") or {}
    return connection if connection.get("server_url") == server.url else {}


def access_token(server) -> str | None:
    return _connection(server).get("access_token")


def is_connected(server) -> bool:
    return bool(access_token(server))


def _refresh_due(connection: dict) -> bool:
    expires_at = connection.get("expires_at")
    return bool(expires_at and connection.get("refresh_token") and expires_at - time.time() < REFRESH_MARGIN_SECONDS)


async def refresh_if_due(server: MCPServer) -> bool:
    """Renew a token that is about to expire. Returns True when the stored record changed.

    Runs in its own session and locks the row, so two workers never spend the same refresh
    token: the second one finds the token already renewed and just reloads it.
    """
    if not _refresh_due(_connection(server)):
        return False

    from src.core.database import get_async_session_factory

    async with get_async_session_factory()() as session:
        result = await session.execute(select(MCPServer).filter(MCPServer.id == server.id).with_for_update())
        row = result.scalar_one_or_none()
        if row is None:
            return False
        connection = _connection(row)
        if not _refresh_due(connection):
            return True  # renewed by another worker meanwhile

        auth_config = row.auth_config or {}
        client = _configured_client(auth_config, connection["issuer"])
        form = {"grant_type": "refresh_token", "refresh_token": connection["refresh_token"]}
        if connection.get("resource"):
            form["resource"] = connection["resource"]
        try:
            if client is None:
                raise MCPOAuthError("The OAuth client is no longer configured.", refused=True)
            token = await _token_request(connection["token_endpoint"], form, client, connection["auth_method"])
        except MCPOAuthError as exc:
            if not exc.refused:
                logger.warning("MCP server %s: token refresh could not be sent, will retry", row.id)
                return False
            # The provider no longer accepts the refresh token: an admin has to sign in again
            logger.warning("MCP server %s: token refresh refused, OAuth connection removed", row.id)
            auth_config = dict(auth_config)
            auth_config.pop("oauth", None)
            row.auth_config = auth_config
            await session.commit()
            return True

        row.auth_config = {
            **auth_config,
            "oauth": {
                **connection,
                "access_token": token.access_token,
                # Providers that rotate refresh tokens send a new one; the others keep the old
                "refresh_token": token.refresh_token or connection["refresh_token"],
                "expires_at": _expires_at(token),
            },
        }
        await session.commit()
        return True
