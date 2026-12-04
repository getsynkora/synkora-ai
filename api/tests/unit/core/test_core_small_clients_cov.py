"""Unit tests for src/core/http_client.py, ml_client.py and typesafe_client.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.core import http_client, ml_client
from src.core.ml_client import MLServiceClient, get_ml_client
from src.core.typesafe_client import TypeSafeClient, _normalize_question, make_typesafe_client


def _response(payload):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = payload
    return resp


# ---------------------------------------------------------------------------
# http_client
# ---------------------------------------------------------------------------


class TestHttpClient:
    @pytest.fixture(autouse=True)
    def _isolated_cache(self, monkeypatch):
        monkeypatch.setattr(http_client, "_clients", {})

    async def test_default_key_and_reuse(self):
        c1 = http_client.get_http_client()
        assert http_client._clients == {"_default": c1}
        assert http_client.get_http_client() is c1
        assert c1.follow_redirects is False
        await http_client.close_all_clients()

    async def test_base_url_and_explicit_key(self):
        by_url = http_client.get_http_client(base_url="http://svc.test", timeout=5.0)
        by_key = http_client.get_http_client(base_url="http://svc.test", key="other")
        assert by_url is not by_key
        assert set(http_client._clients) == {"http://svc.test", "other"}
        assert by_url.timeout.connect == 5.0
        await http_client.close_all_clients()

    async def test_closed_client_is_replaced(self):
        c1 = http_client.get_http_client(key="k")
        await c1.aclose()
        c2 = http_client.get_http_client(key="k")
        assert c2 is not c1
        assert not c2.is_closed
        await http_client.close_all_clients()

    async def test_close_all_clients(self):
        c1 = http_client.get_http_client(key="a")
        c2 = http_client.get_http_client(key="b")
        await http_client.close_all_clients()
        assert c1.is_closed
        assert c2.is_closed
        assert http_client._clients == {}


# ---------------------------------------------------------------------------
# ml_client
# ---------------------------------------------------------------------------


class TestMLClient:
    @pytest.fixture
    def client(self):
        c = MLServiceClient(base_url="http://ml.test")
        http = MagicMock()
        http.is_closed = False
        http.post = AsyncMock(return_value=_response({}))
        http.aclose = AsyncMock()
        c._client = http
        return c

    def test_get_client_rejects_short_key(self):
        c = MLServiceClient(base_url="http://ml.test")
        with (
            patch.object(ml_client.settings, "ml_api_key", "short"),
            pytest.raises(RuntimeError, match="at least 32 characters"),
        ):
            c._get_client()

    def test_get_client_rejects_missing_key(self):
        c = MLServiceClient(base_url="http://ml.test")
        with patch.object(ml_client.settings, "ml_api_key", None), pytest.raises(RuntimeError):
            c._get_client()

    async def test_get_client_builds_with_key_header(self):
        c = MLServiceClient(base_url="http://ml.test")
        key = "k" * 32
        with patch.object(ml_client.settings, "ml_api_key", key):
            http = c._get_client()
            assert http.headers["X-ML-Key"] == key
            assert c._get_client() is http
        await c.close()
        assert http.is_closed

    async def test_close_noop_without_client(self):
        c = MLServiceClient(base_url="http://ml.test")
        await c.close()
        assert c._client is None

    async def test_embed_with_model(self, client):
        client._client.post.return_value = _response({"embeddings": [[0.1], [0.2]]})
        assert await client.embed(["a", "b"], model="m1") == [[0.1], [0.2]]
        client._client.post.assert_called_once_with("/v1/embed", json={"texts": ["a", "b"], "model": "m1"})

    async def test_embed_text_returns_first(self, client):
        client._client.post.return_value = _response({"embeddings": [[0.5, 0.6]]})
        assert await client.embed_text("hello") == [0.5, 0.6]
        client._client.post.assert_called_once_with("/v1/embed", json={"texts": ["hello"]})

    async def test_get_embedding_dimension(self, client):
        client._client.post.return_value = _response({"dimension": 384})
        assert await client.get_embedding_dimension(model="m") == 384
        client._client.post.assert_awaited_once_with("/v1/embed", json={"texts": [" "], "model": "m"})

    async def test_get_embedding_dimension_default_model(self, client):
        client._client.post.return_value = _response({"dimension": 8})
        assert await client.get_embedding_dimension() == 8
        client._client.post.assert_awaited_once_with("/v1/embed", json={"texts": [" "]})

    async def test_rerank(self, client):
        client._client.post.return_value = _response({"results": [{"id": 1}]})
        out = await client.rerank("q", [{"id": 1}, {"id": 2}], top_k=1, score_weight=0.5, model="ce")
        assert out == [{"id": 1}]
        client._client.post.assert_awaited_once_with(
            "/v1/rerank",
            json={"query": "q", "results": [{"id": 1}, {"id": 2}], "top_k": 1, "score_weight": 0.5, "model": "ce"},
        )

    async def test_rerank_without_model(self, client):
        client._client.post.return_value = _response({"results": []})
        assert await client.rerank("q", []) == []
        assert "model" not in client._client.post.call_args.kwargs["json"]

    async def test_initialize_tools(self, client):
        assert await client.initialize_tools("agent-1", [{"name": "t"}]) is None
        client._client.post.assert_awaited_once_with(
            "/v1/tools/initialize", json={"agent_id": "agent-1", "tools": [{"name": "t"}]}
        )

    async def test_search_tools(self, client):
        client._client.post.return_value = _response(
            {"tools": [{"name": "a", "score": 0.9}, {"name": "b", "score": 0.4}]}
        )
        assert await client.search_tools("agent-1", "find", limit=2, threshold=0.1) == [("a", 0.9), ("b", 0.4)]
        client._client.post.assert_awaited_once_with(
            "/v1/tools/search", json={"agent_id": "agent-1", "query": "find", "limit": 2, "threshold": 0.1}
        )

    async def test_http_error_propagates(self, client):
        resp = _response({})
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("x", request=MagicMock(), response=MagicMock())
        client._client.post.return_value = resp
        with pytest.raises(httpx.HTTPStatusError):
            await client.initialize_tools("a", [])

    def test_get_ml_client_singleton(self, monkeypatch):
        monkeypatch.setattr(ml_client, "_ml_client", None)
        first = get_ml_client()
        assert isinstance(first, MLServiceClient)
        assert get_ml_client() is first


# ---------------------------------------------------------------------------
# typesafe_client
# ---------------------------------------------------------------------------


class TestNormalizeQuestion:
    def test_noul_default(self):
        assert _normalize_question({"question": "Is X?"}) == {"type": "noul", "instructions": "Is X?"}

    def test_instructions_fallback_and_empty(self):
        assert _normalize_question({"type": "noul", "instructions": "raw"})["instructions"] == "raw"
        assert _normalize_question({})["instructions"] == ""

    def test_choice_list_becomes_dict(self):
        wire = _normalize_question({"type": "choice", "question": "Which?", "options": ["a", "b"]})
        assert wire == {"type": "choice", "instructions": "Which?", "criteria": {"a": None, "b": None}}

    def test_choice_dict_passthrough(self):
        wire = _normalize_question({"type": "choice", "question": "Which?", "criteria": {"a": "desc"}})
        assert wire["criteria"] == {"a": "desc"}

    def test_score_list_and_tuple(self):
        assert _normalize_question({"type": "score", "levels": ["lo", "hi"]})["criteria"] == ["lo", "hi"]
        assert _normalize_question({"type": "score", "criteria": ("lo", "hi")})["criteria"] == ["lo", "hi"]


def _patched_async_client(post):
    http = MagicMock()
    http.post = post
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=http)
    cm.__aexit__ = AsyncMock(return_value=False)
    return patch("src.core.typesafe_client.httpx.AsyncClient", return_value=cm)


class TestTypeSafeClient:
    def test_init_strips_trailing_slash(self):
        c = TypeSafeClient(api_key="k", base_url="https://ts.test/v1/", model="m")
        assert c._base_url == "https://ts.test/v1"
        assert c._default_model == "m"

    async def test_no_questions(self):
        c = TypeSafeClient(api_key="k")
        assert await c.evaluate("state", {}) == {"error": "No questions provided", "answers": {}}

    async def test_invalid_type_short_circuits(self):
        c = TypeSafeClient(api_key="k")
        post = AsyncMock()
        with _patched_async_client(post):
            out = await c.evaluate("state", {"q1": {"type": "essay", "question": "?"}})
        assert out["answers"] == {}
        assert "Invalid question type 'essay' for key 'q1'" in out["error"]
        post.assert_not_awaited()

    async def test_success(self):
        c = TypeSafeClient(api_key="key", base_url="https://ts.test/v1")
        post = AsyncMock(return_value=_response({"answers": {"q1": True}}))
        with _patched_async_client(post):
            out = await c.evaluate({"page": 1}, {"q1": {"question": "ok?"}}, model="jev-2")
        assert out == {"answers": {"q1": True}}
        post.assert_awaited_once_with(
            "https://ts.test/v1/systemone",
            json={
                "state": {"page": 1},
                "model": "jev-2",
                "questions": {"q1": {"type": "noul", "instructions": "ok?"}},
            },
            headers={"Authorization": "Bearer key", "Content-Type": "application/json"},
        )

    async def test_default_model_used(self):
        c = TypeSafeClient(api_key="key")
        post = AsyncMock(return_value=_response({"answers": {}}))
        with _patched_async_client(post):
            await c.evaluate("s", {"q": {"type": "noul", "question": "?"}})
        assert post.call_args.kwargs["json"]["model"] == "jev-latest"

    async def test_http_status_error(self):
        c = TypeSafeClient(api_key="key")
        bad = MagicMock(status_code=422, text="bad input" * 100)
        resp = _response({})
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("x", request=MagicMock(), response=bad)
        with _patched_async_client(AsyncMock(return_value=resp)):
            out = await c.evaluate("s", {"q": {"question": "?"}})
        assert out["status_code"] == 422
        assert out["answers"] == {}
        assert out["error"].startswith("TypeSafe API returned 422: bad input")
        assert len(out["error"]) <= len("TypeSafe API returned 422: ") + 200

    async def test_request_error(self):
        c = TypeSafeClient(api_key="key")
        with _patched_async_client(AsyncMock(side_effect=httpx.ConnectError("refused"))):
            out = await c.evaluate("s", {"q": {"question": "?"}})
        assert out == {"error": "TypeSafe API connection error: refused", "answers": {}}

    async def test_unexpected_error(self):
        c = TypeSafeClient(api_key="key")
        with _patched_async_client(AsyncMock(side_effect=ValueError("weird"))):
            out = await c.evaluate("s", {"q": {"question": "?"}})
        assert out == {"error": "Unexpected error: weird", "answers": {}}


def test_make_typesafe_client_defaults_and_overrides():
    c = make_typesafe_client({"api_key": "abc"})
    assert (c._api_key, c._base_url, c._default_model) == ("abc", "https://api.typesafe.ai/v1", "jev-latest")
    c2 = make_typesafe_client({"api_key": "abc", "base_url": "https://x.test/", "model": "m2"})
    assert (c2._base_url, c2._default_model) == ("https://x.test", "m2")
    with pytest.raises(KeyError):
        make_typesafe_client({})
