"""Unit tests for the load-testing mock LLM providers (zero latency, deterministic error rates)."""

import json

import pytest

from src.services.load_testing.mock_providers.anthropic_mock import AnthropicMockProvider
from src.services.load_testing.mock_providers.base import AI_TEMPLATES, LOREM_WORDS, MockError
from src.services.load_testing.mock_providers.google_mock import GoogleMockProvider
from src.services.load_testing.mock_providers.openai_mock import OpenAIMockProvider

NO_LATENCY = {"ttft_min_ms": 0, "ttft_max_ms": 0, "inter_token_min_ms": 0, "inter_token_max_ms": 0}


def _config(error_rate=0.0, error_types=None, tokens=8, **extra):
    cfg = {
        "latency": dict(NO_LATENCY),
        "response": {"min_tokens": tokens, "max_tokens": tokens},
        "errors": {"rate": error_rate, "types": error_types or ["rate_limit"]},
    }
    cfg.update(extra)
    return cfg


async def _collect(agen):
    return [chunk async for chunk in agen]


class TestMockError:
    def test_fields(self):
        err = MockError("timeout", "Request timed out.", 504)
        assert (err.error_type, err.message, err.status_code) == ("timeout", "Request timed out.", 504)
        assert str(err) == "Request timed out."

    def test_default_status(self):
        assert MockError("x", "y").status_code == 500


class TestBaseProvider:
    def test_init_defaults(self):
        p = OpenAIMockProvider({})
        assert p.latency_config == {}
        assert p.response_config == {}
        assert p.error_config == {}
        assert p.models_config == {}

    def test_should_error_respects_rate(self):
        assert OpenAIMockProvider(_config(error_rate=1.0))._should_error() is True
        assert OpenAIMockProvider(_config(error_rate=0.0))._should_error() is False

    @pytest.mark.parametrize(
        ("kind", "error_type", "status"),
        [
            ("rate_limit", "rate_limit_exceeded", 429),
            ("timeout", "timeout", 504),
            ("server_error", "internal_error", 500),
            ("invalid_request", "invalid_request", 400),
            ("authentication", "authentication_error", 401),
            ("something_else", "unknown_error", 500),
        ],
    )
    def test_get_error_mapping(self, kind, error_type, status):
        err = OpenAIMockProvider(_config(error_types=[kind]))._get_error()
        assert isinstance(err, MockError)
        assert err.error_type == error_type
        assert err.status_code == status

    def test_delays_within_configured_bounds(self):
        p = OpenAIMockProvider(
            {"latency": {"ttft_min_ms": 200, "ttft_max_ms": 200, "inter_token_min_ms": 30, "inter_token_max_ms": 30}}
        )
        assert p._get_ttft_delay() == pytest.approx(0.2)
        assert p._get_inter_token_delay() == pytest.approx(0.03)

    def test_default_delays_and_tokens_in_range(self):
        p = OpenAIMockProvider({})
        assert 0.1 <= p._get_ttft_delay() <= 0.5
        assert 0.01 <= p._get_inter_token_delay() <= 0.05
        assert 50 <= p._get_response_tokens() <= 500

    def test_generate_content_lorem(self):
        p = OpenAIMockProvider({})
        content = p._generate_content(100)
        words = content.split()
        assert len(words) == 75
        assert any(content.startswith(t.replace("{topic}", "")[:10]) for t in AI_TEMPLATES)
        assert words[-1] in LOREM_WORDS

    def test_generate_content_template_with_topic(self):
        p = OpenAIMockProvider({"response": {"templates": ["About {topic}:"]}})
        content = p._generate_content(4)
        assert content.startswith("About ")
        assert "{topic}" not in content

    def test_generate_content_without_lorem_repeats_base(self):
        p = OpenAIMockProvider({"response": {"templates": ["one two"], "use_lorem": False}})
        assert p._generate_content(8) == "one two one two one two"
        # target smaller than the base still yields the base once
        assert p._generate_content(1) == "one two"

    def test_validate_model(self):
        open_p = OpenAIMockProvider({})
        assert open_p._validate_model("anything") == "anything"
        assert open_p._validate_model("") == "gpt-4-turbo"
        restricted = OpenAIMockProvider({"models": {"allowed": ["a", "b"], "default": "a"}})
        assert restricted._validate_model("b") == "b"
        assert restricted._validate_model("zzz") == "a"

    def test_estimate_input_tokens(self):
        p = OpenAIMockProvider({})
        assert p._estimate_input_tokens([{"content": "x" * 8}, {"content": "y" * 4}, {}]) == 3

    def test_generate_id(self):
        p = OpenAIMockProvider({})
        first, second = p._generate_id(), p._generate_id()
        assert first.startswith("chatcmpl-")
        assert len(first) == len("chatcmpl-") + 24
        assert first != second


class TestOpenAIMock:
    async def test_generate_response(self):
        p = OpenAIMockProvider(_config(tokens=8, models={"allowed": ["gpt-4"], "default": "gpt-4"}))
        resp = await p.generate_response({"model": "other", "messages": [{"role": "user", "content": "x" * 40}]})
        assert resp["object"] == "chat.completion"
        assert resp["model"] == "gpt-4"
        assert resp["choices"][0]["message"]["role"] == "assistant"
        assert resp["choices"][0]["finish_reason"] == "stop"
        assert len(resp["choices"][0]["message"]["content"].split()) >= 6
        assert resp["usage"] == {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18}
        assert resp["system_fingerprint"] == f"fp_mock_{resp['id'][-8:]}"

    async def test_generate_response_error(self):
        p = OpenAIMockProvider(_config(error_rate=1.0, error_types=["authentication"]))
        with pytest.raises(MockError) as exc:
            await p.generate_response({})
        assert exc.value.status_code == 401

    async def test_generate_stream(self):
        p = OpenAIMockProvider(_config(tokens=8))
        chunks = await _collect(p.generate_stream({"model": "gpt-x"}))
        assert chunks[-1] == "data: [DONE]\n\n"
        assert all(c.startswith("data: ") and c.endswith("\n\n") for c in chunks)
        payloads = [json.loads(c[len("data: ") :]) for c in chunks[:-1]]
        assert {p_["id"] for p_ in payloads} == {payloads[0]["id"]}
        assert payloads[-1]["choices"][0] == {"index": 0, "delta": {}, "logprobs": None, "finish_reason": "stop"}
        deltas = [p_["choices"][0]["delta"]["content"] for p_ in payloads[:-1]]
        assert len(deltas) >= 6
        assert not deltas[-1].endswith(" ")
        assert all(d.endswith(" ") for d in deltas[:-1])
        assert payloads[0]["model"] == "gpt-x"

    async def test_generate_stream_error(self):
        p = OpenAIMockProvider(_config(error_rate=1.0, error_types=["timeout"]))
        chunks = await _collect(p.generate_stream({}))
        assert len(chunks) == 1
        assert json.loads(chunks[0][len("data: ") :]) == {"error": {"type": "timeout", "message": "Request timed out."}}

    def test_get_models_list(self):
        assert [m["id"] for m in OpenAIMockProvider({}).get_models_list()["data"]] == [
            "gpt-4",
            "gpt-4-turbo",
            "gpt-3.5-turbo",
        ]
        listing = OpenAIMockProvider({"models": {"allowed": ["m1"]}}).get_models_list()
        assert listing == {
            "object": "list",
            "data": [{"id": "m1", "object": "model", "created": 1686935002, "owned_by": "synkora-mock"}],
        }


class TestAnthropicMock:
    async def test_generate_response(self):
        p = AnthropicMockProvider(_config(tokens=8))
        resp = await p.generate_response({"model": "claude-x", "messages": [{"content": "x" * 20}]})
        assert resp["id"].startswith("msg_")
        assert resp["type"] == "message"
        assert resp["model"] == "claude-x"
        assert resp["content"][0]["type"] == "text"
        assert resp["content"][0]["text"]
        assert resp["stop_reason"] == "end_turn"
        assert resp["usage"] == {"input_tokens": 5, "output_tokens": 8}

    async def test_generate_response_default_model(self):
        resp = await AnthropicMockProvider(_config()).generate_response({})
        assert resp["model"] == "claude-3-sonnet-20240229"

    async def test_generate_response_error(self):
        p = AnthropicMockProvider(_config(error_rate=1.0, error_types=["rate_limit"]))
        with pytest.raises(MockError) as exc:
            await p.generate_response({})
        assert exc.value.status_code == 429

    async def test_generate_stream_event_sequence(self):
        p = AnthropicMockProvider(_config(tokens=8))
        chunks = await _collect(p.generate_stream({"messages": [{"content": "x" * 12}]}))
        events = [c.split("\n")[0].removeprefix("event: ") for c in chunks]
        data = [json.loads(c.split("\n")[1].removeprefix("data: ")) for c in chunks]
        assert events[:2] == ["message_start", "content_block_start"]
        assert events[-3:] == ["content_block_stop", "message_delta", "message_stop"]
        assert set(events[2:-3]) == {"content_block_delta"}
        assert data[0]["message"]["usage"] == {"input_tokens": 3, "output_tokens": 0}
        text = "".join(d["delta"]["text"] for d in data[2:-3])
        assert len(text.split()) == len(events[2:-3])
        assert not text.endswith(" ")
        assert data[-2]["usage"] == {"output_tokens": 8}
        assert data[-2]["delta"]["stop_reason"] == "end_turn"

    async def test_generate_stream_error(self):
        p = AnthropicMockProvider(_config(error_rate=1.0, error_types=["server_error"]))
        chunks = await _collect(p.generate_stream({}))
        assert len(chunks) == 1
        assert chunks[0].startswith("event: error\n")
        body = json.loads(chunks[0].split("\n")[1].removeprefix("data: "))
        assert body == {"type": "error", "error": {"type": "internal_error", "message": "Internal server error."}}


class TestGoogleMock:
    CONTENTS = [{"parts": [{"text": "x" * 8}, "y" * 4, 123]}, {}]

    async def test_generate_response(self):
        p = GoogleMockProvider(_config(tokens=8))
        resp = await p.generate_response({"contents": self.CONTENTS})
        candidate = resp["candidates"][0]
        assert candidate["finishReason"] == "STOP"
        assert candidate["content"]["role"] == "model"
        assert candidate["content"]["parts"][0]["text"]
        assert len(candidate["safetyRatings"]) == 4
        assert resp["usageMetadata"] == {"promptTokenCount": 3, "candidatesTokenCount": 8, "totalTokenCount": 11}

    async def test_generate_response_error(self):
        p = GoogleMockProvider(_config(error_rate=1.0, error_types=["invalid_request"]))
        with pytest.raises(MockError) as exc:
            await p.generate_response({})
        assert exc.value.status_code == 400

    async def test_generate_stream_accumulates_text(self):
        p = GoogleMockProvider(_config(tokens=16))
        chunks = [json.loads(c) for c in await _collect(p.generate_stream({"contents": self.CONTENTS}))]
        assert len(chunks) >= 2
        texts = [c["candidates"][0]["content"]["parts"][0]["text"] for c in chunks]
        assert all(later.startswith(earlier) for earlier, later in zip(texts, texts[1:], strict=False))
        assert [c["candidates"][0]["finishReason"] for c in chunks[:-1]] == [None] * (len(chunks) - 1)
        assert chunks[-1]["candidates"][0]["finishReason"] == "STOP"
        assert chunks[-1]["usageMetadata"] == {"promptTokenCount": 3, "candidatesTokenCount": 16, "totalTokenCount": 19}
        assert all("usageMetadata" not in c for c in chunks[:-1])

    async def test_generate_stream_error(self):
        p = GoogleMockProvider(_config(error_rate=1.0, error_types=["rate_limit"]))
        chunks = await _collect(p.generate_stream({}))
        assert len(chunks) == 1
        assert json.loads(chunks[0]) == {
            "error": {
                "code": 429,
                "message": "Rate limit exceeded. Please retry after 60 seconds.",
                "status": "RATE_LIMIT_EXCEEDED",
            }
        }

    def test_estimate_input_tokens_google_empty(self):
        assert GoogleMockProvider({})._estimate_input_tokens_google([]) == 0
