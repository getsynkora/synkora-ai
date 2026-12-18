"""Additional unit tests for src/services/agents/llm_client.py (coverage of provider and streaming paths)."""

import asyncio
import builtins
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import llm_client as mod
from src.services.agents.config import ModelConfig
from src.services.agents.llm_client import (
    LLMProviderError,
    LLMStreamingTimeoutError,
    MultiProviderLLMClient,
    _is_provider_error,
    _llm_reasoning_ctx,
    _llm_usage_ctx,
)
from src.services.performance.circuit_breaker import CircuitBreakerOpen

CACHE_BETA = "prompt-caching-2024-07-31"
EPHEMERAL = {"type": "ephemeral"}


class _PassThroughBreaker:
    """Circuit breaker stand-in that simply awaits the wrapped coroutine function."""

    def __init__(self, exc: Exception | None = None):
        self.exc = exc
        self.calls = 0

    async def call_async(self, func):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return await func()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("LOAD_TEST_MODE", raising=False)
    monkeypatch.delenv("PLATFORM_MAX_TOKENS_PER_RESPONSE", raising=False)
    usage_token = _llm_usage_ctx.set(None)
    reasoning_token = _llm_reasoning_ctx.set(None)
    yield
    _llm_usage_ctx.reset(usage_token)
    _llm_reasoning_ctx.reset(reasoning_token)


@pytest.fixture
def langfuse():
    with patch.object(mod, "LangfuseService") as cls:
        inst = MagicMock()
        inst.should_trace.return_value = False
        cls.for_agent.return_value = inst
        yield inst


@pytest.fixture
def breaker():
    cb = _PassThroughBreaker()
    with patch.object(mod, "get_circuit_breaker", return_value=cb) as getter:
        cb.getter = getter
        yield cb


@pytest.fixture
def fake_litellm(monkeypatch):
    fake = MagicMock()
    fake.acompletion = AsyncMock()
    monkeypatch.setitem(sys.modules, "litellm", fake)
    return fake


def _make(provider: str = "mock", model: str = "gpt-4", **cfg) -> MultiProviderLLMClient:
    """Build a client with SDK constructors patched out; _client is replaced by a MagicMock."""
    config = ModelConfig(provider=provider, model_name=model, api_key="k", **cfg)
    with (
        patch("openai.AsyncOpenAI"),
        patch("anthropic.AsyncAnthropic"),
        patch("google.genai.Client"),
    ):
        client = MultiProviderLLMClient(config)
    if client.provider != "mock":
        client._client = MagicMock()
    return client


def _block_imports(monkeypatch, *names: str):
    """Make `import <name>` / `from <name> import ...` raise ImportError for the given top-level names."""
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name in names:
            raise ImportError(f"blocked {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)


async def _agen(items):
    for item in items:
        yield item


async def _collect(gen) -> list:
    return [chunk async for chunk in gen]


def _delta_chunk(content=None, usage=None, reasoning=None, no_choices=False):
    delta = SimpleNamespace(content=content, reasoning_content=reasoning)
    choices = [] if no_choices else [SimpleNamespace(delta=delta)]
    return SimpleNamespace(choices=choices, usage=usage)


class _AnthropicStream:
    def __init__(self, texts, final=None, final_exc=None):
        self._texts = texts
        self._final = final
        self._final_exc = final_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def text_stream(self):
        return _agen(self._texts)

    async def get_final_message(self):
        if self._final_exc:
            raise self._final_exc
        return self._final


class _ContentBomb(dict):
    """Dict whose .get('content') raises, to exercise the defensive cache-breakpoint guards."""

    def get(self, key, default=None):
        if key == "content":
            raise RuntimeError("boom")
        return super().get(key, default)


# ---------------------------------------------------------------------------
# Exceptions / helpers
# ---------------------------------------------------------------------------


class TestExceptions:
    def test_streaming_timeout_error_attributes(self):
        err = LLMStreamingTimeoutError("too slow", timeout=12, provider="openai")
        assert err.timeout == 12
        assert err.provider == "openai"
        assert str(err) == "too slow"

    def test_provider_error_attributes(self):
        original = RuntimeError("503")
        err = LLMProviderError("failed", provider="groq", original_error=original)
        assert err.provider == "groq"
        assert err.original_error is original
        assert str(err) == "failed"

    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            (RuntimeError("Rate limit reached"), True),
            (RuntimeError("upstream returned 503"), True),
            (ValueError("bad prompt"), False),
        ],
    )
    def test_is_provider_error(self, exc, expected):
        assert _is_provider_error(exc) is expected


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------


class TestInitialization:
    def test_load_test_mode_forces_mock(self, langfuse, monkeypatch):
        monkeypatch.setenv("LOAD_TEST_MODE", "true")
        config = ModelConfig(provider="openai", model_name="gpt-4", api_key="k")
        with patch("openai.AsyncOpenAI") as openai_cls:
            client = MultiProviderLLMClient(config)
        assert client.provider == "mock"
        assert client._client is None
        openai_cls.assert_not_called()

    def test_mock_provider_has_no_client(self, langfuse):
        client = _make("mock")
        assert client.provider == "mock"
        assert client._client is None

    @pytest.mark.parametrize(
        ("provider", "default_url"),
        [
            ("openrouter", "https://openrouter.ai/api/v1"),
            ("minimax", "https://api.minimax.chat/v1"),
            ("groq", "https://api.groq.com/openai/v1"),
        ],
    )
    def test_openai_compatible_default_base_urls(self, langfuse, provider, default_url):
        config = ModelConfig(provider=provider, model_name="m", api_key="k")
        with patch("openai.AsyncOpenAI") as openai_cls:
            client = MultiProviderLLMClient(config)
        openai_cls.assert_called_once_with(api_key="k", base_url=default_url)
        assert client._client is openai_cls.return_value

    @pytest.mark.parametrize("provider", ["openrouter", "minimax", "groq"])
    def test_openai_compatible_custom_base_url(self, langfuse, provider):
        config = ModelConfig(provider=provider, model_name="m", api_key="k", api_base="http://proxy/v1")
        with patch("openai.AsyncOpenAI") as openai_cls:
            MultiProviderLLMClient(config)
        openai_cls.assert_called_once_with(api_key="k", base_url="http://proxy/v1")

    def test_unsupported_provider(self, langfuse):
        with pytest.raises(ValueError, match="Unsupported provider: nope"):
            MultiProviderLLMClient(ModelConfig(provider="nope", model_name="m"))

    @pytest.mark.parametrize(
        ("provider", "blocked", "message"),
        [
            ("google", "google", "google-genai package not installed"),
            ("openai", "openai", "openai package not installed"),
            ("openrouter", "openai", "openai package not installed"),
            ("minimax", "openai", "openai package not installed"),
            ("groq", "openai", "openai package not installed"),
            ("anthropic", "anthropic", "anthropic package not installed"),
            ("litellm", "litellm", "litellm package not installed"),
        ],
    )
    def test_missing_sdk_raises_helpful_import_error(self, langfuse, monkeypatch, provider, blocked, message):
        _block_imports(monkeypatch, blocked)
        with pytest.raises(ImportError, match=message):
            MultiProviderLLMClient(ModelConfig(provider=provider, model_name="m", api_key="k"))

    def test_get_provider_info(self, langfuse):
        client = _make("mock", model="gpt-4", temperature=0.3, max_tokens=55)
        assert client.get_provider_info() == {
            "provider": "mock",
            "model": "gpt-4",
            "temperature": 0.3,
            "max_tokens": 55,
        }

    @pytest.mark.parametrize(
        ("model", "expected"),
        [("claude-3-haiku", True), ("Claude-Sonnet-4", True), ("gpt-4o", False)],
    )
    def test_supports_prompt_cache(self, langfuse, model, expected):
        assert _make("mock", model=model)._supports_prompt_cache() is expected


# ---------------------------------------------------------------------------
# Cost context / usage firing
# ---------------------------------------------------------------------------


class TestUsageFiring:
    def test_set_cost_context_defaults(self, langfuse):
        client = _make()
        client.set_cost_context("tenant-1", agent_id="a", conversation_id="c")
        assert client._cost_context == {
            "tenant_id": "tenant-1",
            "agent_id": "a",
            "conversation_id": "c",
            "routing_rules": None,
            "optimization_flags": {},
            "enable_response_cache": False,
            "system_prompt_hash": "",
            "agent_updated_at": None,
        }

    def test_no_context_does_nothing(self, langfuse):
        client = _make()
        _llm_usage_ctx.set({"input_tokens": 1, "output_tokens": 2})
        with patch("src.services.billing.llm_cost_service.fire_persist_llm_usage") as fire:
            client._read_and_fire_usage()
        fire.assert_not_called()
        # Usage is left untouched when there is no tenant to bill
        assert _llm_usage_ctx.get() == {"input_tokens": 1, "output_tokens": 2}

    def test_no_usage_and_no_cache_hit_does_nothing(self, langfuse):
        client = _make()
        client.set_cost_context("tenant-1")
        with patch("src.services.billing.llm_cost_service.fire_persist_llm_usage") as fire:
            client._read_and_fire_usage()
        fire.assert_not_called()

    def test_fires_usage_and_clears_context(self, langfuse):
        client = _make("mock", model="gpt-4")
        client.set_cost_context(
            "tenant-1",
            agent_id="agent-1",
            conversation_id="conv-1",
            routing_rules={"r": 1},
            optimization_flags={"compressed": True},
        )
        _llm_usage_ctx.set(
            {
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_read_tokens": 3,
                "cache_creation_tokens": 4,
                "cached_input_tokens": 5,
            }
        )
        with patch("src.services.billing.llm_cost_service.fire_persist_llm_usage") as fire:
            client._read_and_fire_usage()
        fire.assert_called_once_with(
            tenant_id="tenant-1",
            provider="mock",
            model_name="gpt-4",
            input_tokens=10,
            output_tokens=20,
            agent_id="agent-1",
            conversation_id="conv-1",
            cache_read_tokens=3,
            cache_creation_tokens=4,
            cached_input_tokens=5,
            optimization_flags={"compressed": True, "response_cache_hit": False, "routing_mode": "fixed"},
            routing_rules={"r": 1},
        )
        assert _llm_usage_ctx.get() is None

    def test_cache_hit_without_usage_records_zero_tokens(self, langfuse):
        client = _make()
        client.set_cost_context("tenant-1")
        with patch("src.services.billing.llm_cost_service.fire_persist_llm_usage") as fire:
            client._read_and_fire_usage(response_cache_hit=True)
        kwargs = fire.call_args.kwargs
        assert kwargs["input_tokens"] == 0
        assert kwargs["output_tokens"] == 0
        assert kwargs["optimization_flags"]["response_cache_hit"] is True

    def test_persist_failure_is_swallowed_and_context_cleared(self, langfuse):
        client = _make()
        client.set_cost_context("tenant-1")
        _llm_usage_ctx.set({"input_tokens": 1, "output_tokens": 1})
        with patch(
            "src.services.billing.llm_cost_service.fire_persist_llm_usage", side_effect=RuntimeError("db down")
        ) as fire:
            client._read_and_fire_usage()
        fire.assert_called_once()
        assert _llm_usage_ctx.get() is None


# ---------------------------------------------------------------------------
# Timeout wrappers
# ---------------------------------------------------------------------------


class TestTimeoutWrappers:
    async def test_total_timeout_exceeded(self, langfuse):
        client = _make()
        fake_time = MagicMock()
        fake_time.time.side_effect = [0.0, 1000.0]
        with patch.object(mod, "time", fake_time), pytest.raises(LLMStreamingTimeoutError) as exc_info:
            await _collect(client._with_streaming_timeout(_agen(["a", "b"]), total_timeout=10))
        assert exc_info.value.timeout == 10
        assert exc_info.value.provider == "mock"
        assert "total timeout of 10 seconds" in str(exc_info.value)

    async def test_passes_chunks_and_fires_usage(self, langfuse):
        client = _make()
        with patch.object(client, "_read_and_fire_usage") as fire:
            chunks = await _collect(client._with_streaming_timeout(_agen(["a", "b"])))
        assert chunks == ["a", "b"]
        fire.assert_called_once_with()

    async def test_timeout_error_from_generator_is_translated(self, langfuse):
        client = _make()

        async def gen():
            yield "first"
            raise TimeoutError()

        received = []
        with patch.object(client, "_read_and_fire_usage") as fire, pytest.raises(LLMStreamingTimeoutError) as exc_info:
            async for chunk in client._with_streaming_timeout(gen(), chunk_timeout=7):
                received.append(chunk)
        assert received == ["first"]
        assert exc_info.value.timeout == 7
        assert "no response in 7 seconds" in str(exc_info.value)
        fire.assert_called_once_with()

    async def test_chunk_timeout_when_generator_stalls(self, langfuse):
        client = _make()
        client.chunk_timeout = 0.01

        async def stalled():
            yield "first"
            await asyncio.Event().wait()

        received = []
        with pytest.raises(LLMStreamingTimeoutError) as exc_info:
            async for chunk in client._wrap_with_chunk_timeout(stalled()):
                received.append(chunk)
        assert received == ["first"]
        assert exc_info.value.timeout == 0.01
        assert exc_info.value.provider == "mock"

    async def test_usage_stored_at_the_end_of_a_stream_reaches_the_caller(self, langfuse):
        """Provider generators store token usage after the last chunk; the wrapper must not lose it."""
        client = _make()

        async def stream():
            yield "first"
            _llm_usage_ctx.set({"input_tokens": 100, "output_tokens": 30})

        received = [chunk async for chunk in client._wrap_with_chunk_timeout(stream())]

        assert received == ["first"]
        assert _llm_usage_ctx.get() == {"input_tokens": 100, "output_tokens": 30}


# ---------------------------------------------------------------------------
# LiteLLM model name preparation
# ---------------------------------------------------------------------------


class TestPrepareLitellmModelName:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("anthropic/claude-3", "anthropic/claude-3"),
            ("claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
            ("gpt-4o", "openai/gpt-4o"),
            ("gemini-2.5-flash", "google/gemini-2.5-flash"),
            ("command-r-plus", "cohere/command-r-plus"),
            ("mixtral-8x7b", "mistral/mixtral-8x7b"),
            ("llama-4-maverick", "llama-4-maverick"),
        ],
    )
    def test_direct_mode_prefixes(self, langfuse, fake_litellm, model, expected):
        client = _make("litellm")
        assert client._prepare_litellm_model_name(model) == expected

    def test_proxy_mode_keeps_bare_name(self, langfuse, fake_litellm):
        client = _make("litellm", api_base="http://proxy:4000")
        assert client._prepare_litellm_model_name("claude-sonnet-4-5") == "claude-sonnet-4-5"


# ---------------------------------------------------------------------------
# generate_content
# ---------------------------------------------------------------------------


class TestGenerateContent:
    async def test_mock_provider_returns_canned_response(self, langfuse, breaker):
        client = _make("mock")
        with patch.object(mod.asyncio, "sleep", new=AsyncMock()) as sleep:
            result = await client.generate_content("hello")
        assert result in MultiProviderLLMClient.MOCK_RESPONSES
        sleep.assert_awaited_once()
        assert breaker.calls == 1
        assert breaker.getter.call_args.kwargs["name"] == "llm_mock_gpt-4"

    async def test_circuit_breaker_key_sanitizes_slashes(self, langfuse, breaker):
        client = _make("mock", model="org/model")
        with patch.object(client, "_generate_mock", new=AsyncMock(return_value="ok")):
            assert await client.generate_content("p") == "ok"
        assert breaker.getter.call_args.kwargs["name"] == "llm_mock_org_model"

    async def test_max_tokens_capped_to_platform_ceiling(self, langfuse, breaker, monkeypatch):
        monkeypatch.setenv("PLATFORM_MAX_TOKENS_PER_RESPONSE", "500")
        client = _make("mock")
        with patch.object(client, "_generate_mock", new=AsyncMock(return_value="ok")) as gen:
            await client.generate_content("p", max_tokens=9999, temperature=0.1)
        gen.assert_awaited_once_with("p", 0.1, 500)

    async def test_unsupported_provider_at_generation_time(self, langfuse, breaker):
        client = _make("mock")
        client.provider = "weird"
        with pytest.raises(ValueError, match="Unsupported provider: weird"):
            await client.generate_content("p")

    async def test_response_cache_hit_short_circuits(self, langfuse, breaker):
        client = _make("mock")
        client.set_cost_context("t1", agent_id="a1", enable_response_cache=True, system_prompt_hash="h")
        with (
            patch(
                "src.services.cache.llm_response_cache.get_cached_response", new=AsyncMock(return_value="cached!")
            ) as get_cached,
            patch.object(client, "_read_and_fire_usage") as fire,
        ):
            result = await client.generate_content("p", temperature=0.0)
        assert result == "cached!"
        assert breaker.calls == 0
        fire.assert_called_once_with(response_cache_hit=True)
        get_cached.assert_awaited_once_with(
            provider="mock",
            model_name="gpt-4",
            temperature=0.0,
            messages=[{"role": "user", "content": "p"}],
            system_prompt_hash="h",
            tenant_id="t1",
            agent_id="a1",
        )

    async def test_response_cache_miss_stores_response(self, langfuse, breaker):
        client = _make("mock")
        client.set_cost_context("t1", enable_response_cache=True)
        with (
            patch("src.services.cache.llm_response_cache.get_cached_response", new=AsyncMock(return_value=None)),
            patch("src.services.cache.llm_response_cache.set_cached_response", new=AsyncMock()) as set_cached,
            patch.object(client, "_generate_mock", new=AsyncMock(return_value="fresh")),
            patch.object(client, "_read_and_fire_usage"),
        ):
            result = await client.generate_content("p", temperature=0.0)
        assert result == "fresh"
        set_cached.assert_awaited_once_with(
            provider="mock",
            model_name="gpt-4",
            temperature=0.0,
            messages=[{"role": "user", "content": "p"}],
            response="fresh",
            system_prompt_hash="",
            tenant_id="t1",
            agent_id="",
        )

    async def test_response_cache_failures_fail_open(self, langfuse, breaker):
        client = _make("mock")
        client.set_cost_context("t1", enable_response_cache=True)
        with (
            patch(
                "src.services.cache.llm_response_cache.get_cached_response",
                new=AsyncMock(side_effect=RuntimeError("redis down")),
            ) as get_cached,
            patch(
                "src.services.cache.llm_response_cache.set_cached_response",
                new=AsyncMock(side_effect=RuntimeError("redis down")),
            ) as set_cached,
            patch.object(client, "_generate_mock", new=AsyncMock(return_value="fresh")),
            patch.object(client, "_read_and_fire_usage"),
        ):
            result = await client.generate_content("p")
        assert result == "fresh"
        get_cached.assert_awaited_once()
        set_cached.assert_awaited_once()

    async def test_trace_event_uses_api_reported_usage(self, langfuse, breaker):
        client = _make("mock")
        rt = SimpleNamespace(tenant_id="t", agent_id="a", conversation_id="c", llm_call_index=2, event_sequence=7)

        async def fake_generate(prompt, temp, max_tok, **kwargs):
            _llm_usage_ctx.set(
                {"input_tokens": 11, "output_tokens": 22, "cache_read_tokens": 3, "cache_creation_tokens": 4}
            )
            return "answer"

        with (
            patch.object(client, "_generate_mock", new=fake_generate),
            patch("src.services.agents.runtime_context.get_runtime_context", return_value=rt),
            patch("src.services.agents.agent_trace_service.fire_llm_call") as fire,
            patch("src.services.billing.llm_cost_service.calculate_cost", return_value=0.5) as calc,
        ):
            assert await client.generate_content("the prompt") == "answer"

        assert rt.llm_call_index == 3
        assert rt.event_sequence == 8
        calc.assert_called_once_with("gpt-4", 11, 22)
        kwargs = fire.call_args.kwargs
        assert kwargs["tenant_id"] == "t"
        assert kwargs["call_index"] == 3
        assert kwargs["sequence"] == 8
        assert kwargs["input_tokens"] == 11
        assert kwargs["output_tokens"] == 22
        assert kwargs["cost_usd"] == 0.5
        assert kwargs["status"] == "success"
        assert kwargs["error"] is None
        assert kwargs["response_preview"] == "answer"
        assert kwargs["system_prompt"] == "the prompt"
        assert kwargs["cache_read_tokens"] == 3
        assert kwargs["cache_creation_tokens"] == 4

    async def test_trace_event_falls_back_to_token_counter(self, langfuse, breaker):
        client = _make("mock")
        rt = SimpleNamespace(tenant_id="t", agent_id="a", conversation_id="c", llm_call_index=0, event_sequence=0)
        with (
            patch.object(client, "_generate_mock", new=AsyncMock(return_value="answer")),
            patch("src.services.agents.runtime_context.get_runtime_context", return_value=rt),
            patch("src.services.agents.agent_trace_service.fire_llm_call") as fire,
            patch("src.services.billing.llm_cost_service.calculate_cost", return_value=None),
            patch("src.services.agents.token_counter.TokenCounter.count_tokens", side_effect=[5, 9]) as count,
        ):
            await client.generate_content("the prompt")
        assert count.call_count == 2
        kwargs = fire.call_args.kwargs
        assert kwargs["input_tokens"] == 5
        assert kwargs["output_tokens"] == 9
        assert kwargs["cost_usd"] == 0.0

    async def test_trace_event_failure_never_blocks_response(self, langfuse, breaker):
        client = _make("mock")
        with (
            patch.object(client, "_generate_mock", new=AsyncMock(return_value="answer")),
            patch(
                "src.services.agents.runtime_context.get_runtime_context", side_effect=RuntimeError("ctx broken")
            ) as get_rt,
        ):
            assert await client.generate_content("p") == "answer"
        get_rt.assert_called_once()

    async def test_circuit_breaker_open_becomes_provider_error(self, langfuse):
        client = _make("mock")
        open_exc = CircuitBreakerOpen("llm_mock_gpt-4", 12.0)
        with (
            patch.object(mod, "get_circuit_breaker", return_value=_PassThroughBreaker(exc=open_exc)),
            pytest.raises(LLMProviderError) as exc_info,
        ):
            await client.generate_content("p")
        assert exc_info.value.provider == "mock"
        assert exc_info.value.original_error is open_exc
        assert "circuit breaker is open" in str(exc_info.value)

    async def test_provider_failure_fires_error_trace_and_wraps(self, langfuse, breaker):
        client = _make("mock")
        rt = SimpleNamespace(tenant_id="t", agent_id="a", conversation_id="c", llm_call_index=0, event_sequence=4)
        boom = RuntimeError("rate limit exceeded")
        with (
            patch.object(client, "_generate_mock", new=AsyncMock(side_effect=boom)),
            patch("src.services.agents.runtime_context.get_runtime_context", return_value=rt),
            patch("src.services.agents.agent_trace_service.fire_llm_call") as fire,
            pytest.raises(LLMProviderError) as exc_info,
        ):
            await client.generate_content("p")
        assert exc_info.value.original_error is boom
        assert exc_info.value.__cause__ is boom
        assert rt.llm_call_index == 1
        assert rt.event_sequence == 5
        kwargs = fire.call_args.kwargs
        assert kwargs["status"] == "error"
        assert kwargs["error"] == "rate limit exceeded"
        assert kwargs["input_tokens"] == 0
        assert kwargs["response_preview"] is None

    async def test_non_provider_failure_is_reraised_even_if_trace_fails(self, langfuse, breaker):
        client = _make("mock")
        with (
            patch.object(client, "_generate_mock", new=AsyncMock(side_effect=KeyError("oops"))),
            patch(
                "src.services.agents.runtime_context.get_runtime_context", side_effect=RuntimeError("ctx broken")
            ) as get_rt,
            pytest.raises(KeyError),
        ):
            await client.generate_content("p")
        get_rt.assert_called_once()


class TestProviderGenerators:
    async def test_anthropic_extra_headers_and_cache_beta(self, langfuse):
        client = _make(
            "anthropic", model="claude-3-haiku", additional_params={"extra_headers": {"x-custom": "1"}}, max_tokens=10
        )
        usage = SimpleNamespace(
            input_tokens=7, output_tokens=8, cache_read_input_tokens=2, cache_creation_input_tokens=None
        )
        client._client.messages.create = AsyncMock(
            return_value=SimpleNamespace(usage=usage, content=[SimpleNamespace(text="hi")])
        )
        result = await client._generate_anthropic("p", 0.2, None)
        assert result == "hi"
        kwargs = client._client.messages.create.call_args.kwargs
        assert kwargs["max_tokens"] == 4096
        assert kwargs["extra_headers"] == {"x-custom": "1", "anthropic-beta": CACHE_BETA}
        assert kwargs["timeout"] == 600.0
        assert _llm_usage_ctx.get() == {
            "input_tokens": 7,
            "output_tokens": 8,
            "cache_read_tokens": 2,
            "cache_creation_tokens": 0,
        }

    async def test_litellm_proxy_mode_forces_openai_routing(self, langfuse, fake_litellm):
        client = _make("litellm", model="llama-4-maverick", api_base="http://proxy:4000")
        fake_litellm.acompletion.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="out"))]
        )
        assert await client._generate_litellm("p", 0.5, 64, top_k=3) == "out"
        kwargs = fake_litellm.acompletion.call_args.kwargs
        assert kwargs["model"] == "llama-4-maverick"
        assert kwargs["api_base"] == "http://proxy:4000"
        assert kwargs["custom_llm_provider"] == "openai"
        assert kwargs["top_k"] == 3
        assert kwargs["drop_params"] is True

    async def test_mock_stream_yields_words_of_canned_response(self, langfuse):
        client = _make("mock")
        with patch.object(mod.asyncio, "sleep", new=AsyncMock()) as sleep:
            chunks = await _collect(client._generate_mock_stream("p", 0.1, None))
        text = "".join(chunks)
        assert text in MultiProviderLLMClient.MOCK_RESPONSES
        assert not chunks[0].startswith(" ")
        assert all(c.startswith(" ") for c in chunks[1:])
        assert sleep.await_count == len(chunks) + 1

    async def test_google_stream_single_turn(self, langfuse):
        client = _make("google", model="gemini-pro", top_p=0.9)
        client._client.models.generate_content_stream.return_value = [
            SimpleNamespace(text="a"),
            SimpleNamespace(text=""),
            SimpleNamespace(other=1),
            SimpleNamespace(text="b"),
        ]
        chunks = await _collect(client._generate_google_stream("prompt", 0.4, 100))
        assert chunks == ["a", "b"]
        kwargs = client._client.models.generate_content_stream.call_args.kwargs
        assert kwargs["model"] == "gemini-pro"
        assert kwargs["contents"] == "prompt"
        assert kwargs["config"].temperature == 0.4
        assert kwargs["config"].max_output_tokens == 100
        assert kwargs["config"].top_p == 0.9

    async def test_google_stream_with_messages_maps_roles_and_system(self, langfuse):
        client = _make("gemini", model="gemini-pro")
        client._client.models.generate_content_stream.return_value = [SimpleNamespace(text="x")]
        messages = [
            {"role": "system", "content": "sys1"},
            {"role": "system", "content": "sys2"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None},
        ]
        chunks = await _collect(client._generate_google_stream_with_messages(messages, 0.2, 50))
        assert chunks == ["x"]
        kwargs = client._client.models.generate_content_stream.call_args.kwargs
        contents = kwargs["contents"]
        assert [c.role for c in contents] == ["user", "model"]
        assert contents[0].parts[0].text == "hi"
        assert contents[1].parts[0].text == ""
        assert kwargs["config"].system_instruction == "sys1\n\nsys2"

    async def test_google_stream_with_messages_without_system(self, langfuse):
        client = _make("google", model="gemini-pro")
        client._client.models.generate_content_stream.return_value = []
        chunks = await _collect(client._generate_google_stream_with_messages([{"role": "user", "content": "q"}], 0, 5))
        assert chunks == []
        config = client._client.models.generate_content_stream.call_args.kwargs["config"]
        assert config.system_instruction is None

    async def test_anthropic_stream_passes_extra_headers(self, langfuse):
        client = _make("anthropic", model="claude-3-haiku", additional_params={"extra_headers": {"x-h": "v"}})
        client._client.messages.stream = MagicMock(return_value=_AnthropicStream(["a", "b"]))
        chunks = await _collect(client._generate_anthropic_stream("p", 0.3, None))
        assert chunks == ["a", "b"]
        kwargs = client._client.messages.stream.call_args.kwargs
        assert kwargs["extra_headers"] == {"x-h": "v"}
        assert kwargs["max_tokens"] == 4096

    async def test_litellm_stream_filters_empty_chunks(self, langfuse, fake_litellm):
        client = _make("litellm", model="gpt-4o", api_base="http://proxy")
        fake_litellm.acompletion.return_value = _agen(
            [
                _delta_chunk("a"),
                _delta_chunk(""),
                _delta_chunk(None),
                _delta_chunk(no_choices=True),
                SimpleNamespace(),
                _delta_chunk("b"),
            ]
        )
        chunks = await _collect(client._generate_litellm_stream("p", 0.1, 20, seed=1))
        assert chunks == ["a", "b"]
        kwargs = fake_litellm.acompletion.call_args.kwargs
        assert kwargs["stream"] is True
        assert kwargs["api_base"] == "http://proxy"
        assert kwargs["custom_llm_provider"] == "openai"
        assert kwargs["seed"] == 1
        assert kwargs["model"] == "gpt-4o"

    async def test_litellm_stream_direct_mode_has_no_api_base(self, langfuse, fake_litellm):
        client = _make("litellm", model="gpt-4o")
        fake_litellm.acompletion.return_value = _agen([_delta_chunk("a")])
        assert await _collect(client._generate_litellm_stream("p", 0.1, 20)) == ["a"]
        kwargs = fake_litellm.acompletion.call_args.kwargs
        assert kwargs["model"] == "openai/gpt-4o"
        assert "api_base" not in kwargs
        assert "custom_llm_provider" not in kwargs

    async def test_openai_stream_with_messages_captures_reasoning_and_usage(self, langfuse):
        client = _make("deepseek", model="deepseek-reasoner")
        usage = SimpleNamespace(
            prompt_tokens=5, completion_tokens=6, prompt_tokens_details=SimpleNamespace(cached_tokens=2)
        )
        client._client.chat.completions.create = AsyncMock(
            return_value=_agen(
                [
                    _delta_chunk(None, reasoning="think "),
                    _delta_chunk("hello", reasoning="more"),
                    _delta_chunk(no_choices=True, usage=usage),
                ]
            )
        )
        chunks = await _collect(client._generate_openai_stream_with_messages([{"role": "user", "content": "q"}], 1, 9))
        assert chunks == ["hello"]
        assert _llm_reasoning_ctx.get() == "think more"
        assert _llm_usage_ctx.get() == {"input_tokens": 5, "output_tokens": 6, "cached_input_tokens": 2}
        kwargs = client._client.chat.completions.create.call_args.kwargs
        # stream_options is OpenAI-only; temperature 1.0 is omitted
        assert "stream_options" not in kwargs
        assert "temperature" not in kwargs
        assert kwargs["max_completion_tokens"] == 9


class TestAnthropicStreamWithMessages:
    async def test_caching_breakpoints_and_usage(self, langfuse):
        client = _make("anthropic", model="claude-3-haiku", additional_params={"extra_headers": {"x-h": "v"}})
        final = SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=10, output_tokens=20, cache_read_input_tokens=None, cache_creation_input_tokens=4
            )
        )
        client._client.messages.stream = MagicMock(return_value=_AnthropicStream(["a", "b"], final=final))
        messages = [
            {"role": "system", "content": "s1"},
            {"role": "system", "content": "s2"},
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "prior answer"},
            {"role": "user", "content": "now"},
        ]
        chunks = await _collect(client._generate_anthropic_stream_with_messages(messages, 0.5, None))
        assert chunks == ["a", "b"]
        kwargs = client._client.messages.stream.call_args.kwargs
        assert kwargs["max_tokens"] == 4096
        assert kwargs["system"] == [{"type": "text", "text": "s1\n\ns2", "cache_control": EPHEMERAL}]
        assert kwargs["extra_headers"] == {"x-h": "v", "anthropic-beta": CACHE_BETA}
        assert kwargs["messages"] == [
            {"role": "user", "content": "first"},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "prior answer", "cache_control": EPHEMERAL}],
            },
            {"role": "user", "content": "now"},
        ]
        # caller's list must not be mutated
        assert messages[3] == {"role": "assistant", "content": "prior answer"}
        assert _llm_usage_ctx.get() == {
            "input_tokens": 10,
            "output_tokens": 20,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 4,
        }

    async def test_non_cacheable_model_uses_plain_system_prompt(self, langfuse):
        client = _make("anthropic", model="legacy-model")
        client._client.messages.stream = MagicMock(
            return_value=_AnthropicStream(["x"], final_exc=RuntimeError("no final"))
        )
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},
        ]
        chunks = await _collect(client._generate_anthropic_stream_with_messages(messages, 0.5, 77))
        assert chunks == ["x"]
        kwargs = client._client.messages.stream.call_args.kwargs
        assert kwargs["system"] == "sys"
        assert kwargs["max_tokens"] == 77
        assert "extra_headers" not in kwargs
        assert kwargs["messages"] == messages[1:]
        # usage capture failure never blocks streaming
        assert _llm_usage_ctx.get() is None

    async def test_breakpoint_failure_never_blocks_stream(self, langfuse):
        client = _make("anthropic", model="claude-3-haiku")
        client._client.messages.stream = MagicMock(return_value=_AnthropicStream(["ok"], final=None))
        bomb = _ContentBomb(role="user", content="x")
        messages = [bomb, {"role": "user", "content": "now"}]
        chunks = await _collect(client._generate_anthropic_stream_with_messages(messages, 0.5, 10))
        assert chunks == ["ok"]
        kwargs = client._client.messages.stream.call_args.kwargs
        assert kwargs["messages"][0] is bomb
        assert "system" not in kwargs
        assert "extra_headers" not in kwargs

    async def test_max_tokens_error_is_translated_with_model_limit(self, langfuse):
        client = _make("anthropic", model="claude-3-haiku")
        err = RuntimeError(
            "max_tokens: 99999 > 8192, which is the maximum allowed number of output tokens for claude-3-haiku is 8192"
        )
        client._client.messages.stream = MagicMock(side_effect=err)
        with pytest.raises(ValueError, match=r"max_tokens \(99999\) exceeds 8192 for model 'claude-3-haiku'") as ei:
            await _collect(
                client._generate_anthropic_stream_with_messages([{"role": "user", "content": "q"}], 0.1, 99999)
            )
        assert ei.value.__cause__ is err

    async def test_max_tokens_error_without_parsable_limit(self, langfuse):
        client = _make("anthropic", model="claude-3-haiku")
        client._client.messages.stream = MagicMock(side_effect=RuntimeError("max_tokens above maximum allowed"))
        with pytest.raises(ValueError, match="exceeds the model's limit"):
            await _collect(client._generate_anthropic_stream_with_messages([{"role": "user", "content": "q"}], 0.1, 5))

    async def test_other_errors_propagate_unchanged(self, langfuse):
        client = _make("anthropic", model="claude-3-haiku")
        client._client.messages.stream = MagicMock(side_effect=RuntimeError("network broke"))
        with pytest.raises(RuntimeError, match="network broke"):
            await _collect(client._generate_anthropic_stream_with_messages([{"role": "user", "content": "q"}], 0.1, 5))


class TestLitellmStreamWithMessages:
    async def test_claude_model_gets_cache_breakpoints_and_usage(self, langfuse, fake_litellm):
        client = _make("litellm", model="claude-sonnet-4-5", api_base="http://proxy")
        usage = SimpleNamespace(
            prompt_tokens=3, completion_tokens=4, prompt_tokens_details=SimpleNamespace(cached_tokens=None)
        )
        fake_litellm.acompletion.return_value = _agen(
            [_delta_chunk("a"), _delta_chunk(""), _delta_chunk("b"), _delta_chunk(no_choices=True, usage=usage)]
        )
        messages = [
            {"role": "system", "content": "s1"},
            {"role": "user", "content": "first"},
            {"role": "system", "content": "s2"},
            {"role": "assistant", "content": "prior"},
            {"role": "user", "content": "now"},
        ]
        chunks = await _collect(client._generate_litellm_stream_with_messages(messages, 0.3, 40, seed=2))
        assert chunks == ["a", "b"]
        kwargs = fake_litellm.acompletion.call_args.kwargs
        assert kwargs["model"] == "claude-sonnet-4-5"
        assert kwargs["messages"] == [
            {"role": "system", "content": [{"type": "text", "text": "s1\n\ns2", "cache_control": EPHEMERAL}]},
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": [{"type": "text", "text": "prior", "cache_control": EPHEMERAL}]},
            {"role": "user", "content": "now"},
        ]
        assert kwargs["extra_headers"] == {"anthropic-beta": CACHE_BETA}
        assert kwargs["stream_options"] == {"include_usage": True}
        assert kwargs["api_base"] == "http://proxy"
        assert kwargs["custom_llm_provider"] == "openai"
        assert kwargs["seed"] == 2
        # caller's messages untouched
        assert messages[3] == {"role": "assistant", "content": "prior"}
        assert _llm_usage_ctx.get() == {
            "input_tokens": 3,
            "output_tokens": 4,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        }

    async def test_non_claude_model_passes_messages_through(self, langfuse, fake_litellm):
        client = _make("litellm", model="gpt-4o")
        usage = SimpleNamespace(
            prompt_tokens=8, completion_tokens=9, prompt_tokens_details=SimpleNamespace(cached_tokens=6)
        )
        fake_litellm.acompletion.return_value = _agen([_delta_chunk("z", usage=usage)])
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
        chunks = await _collect(client._generate_litellm_stream_with_messages(messages, 0.3, None))
        assert chunks == ["z"]
        kwargs = fake_litellm.acompletion.call_args.kwargs
        assert kwargs["model"] == "openai/gpt-4o"
        assert kwargs["messages"] == messages
        assert "extra_headers" not in kwargs
        assert "api_base" not in kwargs
        assert _llm_usage_ctx.get()["cache_read_tokens"] == 6

    async def test_breakpoint_and_usage_failures_never_block_stream(self, langfuse, fake_litellm):
        client = _make("litellm", model="claude-3-haiku")

        class _BadUsage:
            @property
            def prompt_tokens_details(self):
                raise RuntimeError("bad usage")

        fake_litellm.acompletion.return_value = _agen([_delta_chunk("ok", usage=_BadUsage())])
        bomb = _ContentBomb(role="user", content="x")
        chunks = await _collect(
            client._generate_litellm_stream_with_messages([bomb, {"role": "user", "content": "now"}], 0.3, 5)
        )
        assert chunks == ["ok"]
        kwargs = fake_litellm.acompletion.call_args.kwargs
        assert kwargs["messages"][0] is bomb
        assert "extra_headers" not in kwargs
        assert _llm_usage_ctx.get() is None


# ---------------------------------------------------------------------------
# Public streaming entry points (dispatch + error translation)
# ---------------------------------------------------------------------------


def _recorder(chunks, calls):
    def factory(*args, **kwargs):
        calls.append((args, kwargs))
        return _agen(chunks)

    return factory


def _raiser(exc):
    async def gen(*args, **kwargs):
        raise exc
        yield  # unreachable; makes this an async generator

    return gen


STREAM_DISPATCH = [
    ("mock", "_generate_mock_stream"),
    ("google", "_generate_google_stream"),
    ("openai", "_generate_openai_stream"),
    ("anthropic", "_generate_anthropic_stream"),
    ("litellm", "_generate_litellm_stream"),
]

MESSAGES_DISPATCH = [
    ("google", "_generate_google_stream_with_messages"),
    ("groq", "_generate_openai_stream_with_messages"),
    ("claude", "_generate_anthropic_stream_with_messages"),
    ("litellm", "_generate_litellm_stream_with_messages"),
]


class TestGenerateContentStream:
    @pytest.mark.parametrize(("provider", "method"), STREAM_DISPATCH)
    async def test_dispatches_to_provider_stream(self, langfuse, fake_litellm, monkeypatch, provider, method):
        monkeypatch.setenv("PLATFORM_MAX_TOKENS_PER_RESPONSE", "100")
        client = _make(provider, temperature=0.6)
        calls = []
        with patch.object(client, method, new=_recorder(["a", "b"], calls)):
            chunks = await _collect(client.generate_content_stream("p", max_tokens=5000, extra=1))
        assert chunks == ["a", "b"]
        # max_tokens capped at the platform ceiling, config temperature used
        assert calls == [(("p", 0.6, 100), {"extra": 1})]

    async def test_unsupported_provider(self, langfuse):
        client = _make("mock")
        client.provider = "weird"
        with pytest.raises(ValueError, match="Unsupported provider: weird"):
            await _collect(client.generate_content_stream("p"))

    async def test_provider_error_passthrough(self, langfuse):
        client = _make("mock")
        original = LLMProviderError("already", provider="mock", original_error=RuntimeError("x"))
        with (
            patch.object(client, "_generate_mock_stream", new=_raiser(original)),
            pytest.raises(LLMProviderError) as ei,
        ):
            await _collect(client.generate_content_stream("p"))
        assert ei.value is original

    async def test_circuit_breaker_open_translated(self, langfuse):
        client = _make("mock")
        open_exc = CircuitBreakerOpen("cb", 3.0)
        with (
            patch.object(client, "_generate_mock_stream", new=_raiser(open_exc)),
            pytest.raises(LLMProviderError) as ei,
        ):
            await _collect(client.generate_content_stream("p"))
        assert ei.value.original_error is open_exc
        assert "circuit breaker is open" in str(ei.value)

    async def test_known_provider_failure_translated(self, langfuse):
        client = _make("mock")
        boom = RuntimeError("service unavailable")
        with patch.object(client, "_generate_mock_stream", new=_raiser(boom)), pytest.raises(LLMProviderError) as ei:
            await _collect(client.generate_content_stream("p"))
        assert ei.value.original_error is boom
        assert "stream failed" in str(ei.value)

    async def test_unknown_failure_reraised(self, langfuse):
        client = _make("mock")
        with patch.object(client, "_generate_mock_stream", new=_raiser(KeyError("x"))), pytest.raises(KeyError):
            await _collect(client.generate_content_stream("p"))


class TestGenerateContentStreamWithMessages:
    MESSAGES = [{"role": "user", "content": "last question"}]

    @pytest.mark.parametrize(("provider", "method"), MESSAGES_DISPATCH)
    async def test_dispatches_to_provider_stream(self, langfuse, fake_litellm, monkeypatch, provider, method):
        monkeypatch.setenv("PLATFORM_MAX_TOKENS_PER_RESPONSE", "100")
        client = _make(provider)
        calls = []
        with patch.object(client, method, new=_recorder(["a"], calls)):
            chunks = await _collect(
                client.generate_content_stream_with_messages(self.MESSAGES, temperature=0.0, max_tokens=5000)
            )
        assert chunks == ["a"]
        assert calls == [((self.MESSAGES, 0.0, 100), {})]

    async def test_mock_provider_uses_last_message_as_prompt(self, langfuse, monkeypatch):
        monkeypatch.setenv("PLATFORM_MAX_TOKENS_PER_RESPONSE", "500000")
        client = _make("mock")
        calls = []
        with patch.object(client, "_generate_mock_stream", new=_recorder(["m"], calls)):
            chunks = await _collect(
                client.generate_content_stream_with_messages(self.MESSAGES, temperature=0.2, max_tokens=150000)
            )
        assert chunks == ["m"]
        # high max_tokens (>100k) is allowed through when under the platform ceiling
        assert calls == [(("last question", 0.2, 150000), {})]

    async def test_mock_provider_with_no_messages_uses_empty_prompt(self, langfuse):
        client = _make("mock")
        calls = []
        with patch.object(client, "_generate_mock_stream", new=_recorder([], calls)):
            assert await _collect(client.generate_content_stream_with_messages([])) == []
        assert calls[0][0][0] == ""

    async def test_unsupported_provider(self, langfuse):
        client = _make("mock")
        client.provider = "weird"
        with pytest.raises(ValueError, match="Unsupported provider: weird"):
            await _collect(client.generate_content_stream_with_messages(self.MESSAGES))

    async def test_provider_error_passthrough(self, langfuse):
        client = _make("mock")
        original = LLMProviderError("already", provider="mock", original_error=RuntimeError("x"))
        with (
            patch.object(client, "_generate_mock_stream", new=_raiser(original)),
            pytest.raises(LLMProviderError) as ei,
        ):
            await _collect(client.generate_content_stream_with_messages(self.MESSAGES))
        assert ei.value is original

    async def test_circuit_breaker_open_translated(self, langfuse):
        client = _make("mock")
        open_exc = CircuitBreakerOpen("cb", 3.0)
        with (
            patch.object(client, "_generate_mock_stream", new=_raiser(open_exc)),
            pytest.raises(LLMProviderError) as ei,
        ):
            await _collect(client.generate_content_stream_with_messages(self.MESSAGES))
        assert ei.value.original_error is open_exc

    async def test_known_provider_failure_translated(self, langfuse):
        client = _make("mock")
        boom = RuntimeError("AuthenticationError: invalid api key")
        with patch.object(client, "_generate_mock_stream", new=_raiser(boom)), pytest.raises(LLMProviderError) as ei:
            await _collect(client.generate_content_stream_with_messages(self.MESSAGES))
        assert ei.value.original_error is boom
        assert ei.value.__cause__ is boom

    async def test_unknown_failure_reraised(self, langfuse):
        client = _make("mock")
        with patch.object(client, "_generate_mock_stream", new=_raiser(KeyError("x"))), pytest.raises(KeyError):
            await _collect(client.generate_content_stream_with_messages(self.MESSAGES))
