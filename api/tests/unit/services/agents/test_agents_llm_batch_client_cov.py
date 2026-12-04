"""Unit tests for src/services/agents/llm_batch_client.py (OpenAI / Anthropic batch clients)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.llm_batch_client import (
    AnthropicBatchClient,
    BatchRequest,
    BatchResult,
    OpenAIBatchClient,
    get_batch_client,
)


def _ctx_client():
    """SDK client mock usable as `async with client as c`."""
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


class _AsyncIter:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for item in self._items:
            yield item


class TestDataclasses:
    def test_batch_request_defaults(self):
        req = BatchRequest(custom_id="a", messages=[], model="m", max_tokens=5)
        assert req.system_prompt is None

    def test_batch_result_defaults(self):
        res = BatchResult(custom_id="a", content="x", error=None)
        assert (res.input_tokens, res.output_tokens) == (0, 0)


class TestGetBatchClient:
    def test_openai(self):
        client = get_batch_client("OpenAI", "key", "gpt-x")
        assert isinstance(client, OpenAIBatchClient)
        assert (client.api_key, client.model) == ("key", "gpt-x")

    def test_anthropic_aliases(self):
        for name in ("anthropic", "Claude"):
            client = get_batch_client(name, "key", "claude-x")
            assert isinstance(client, AnthropicBatchClient)
            assert (client.api_key, client.model) == ("key", "claude-x")

    def test_unsupported_provider(self):
        assert get_batch_client("gemini", "key", "m") is None


class TestOpenAIBatchClient:
    def test_make_client_uses_api_key(self):
        with patch("openai.AsyncOpenAI") as ctor:
            result = OpenAIBatchClient("sk-1", "gpt-x")._make_client()
        ctor.assert_called_once_with(api_key="sk-1")
        assert result is ctor.return_value

    async def test_submit_builds_jsonl_and_creates_batch(self):
        sdk = _ctx_client()
        sdk.files.create = AsyncMock(return_value=SimpleNamespace(id="file-1"))
        sdk.batches.create = AsyncMock(return_value=SimpleNamespace(id="batch-1"))
        client = OpenAIBatchClient("sk-1", "default-model")
        requests = [
            BatchRequest("r1", [{"role": "user", "content": "hi"}], "gpt-a", 100, system_prompt="be nice"),
            BatchRequest("r2", [{"role": "user", "content": "yo"}], "", 50),
        ]

        with patch.object(client, "_make_client", return_value=sdk):
            batch_id = await client.submit(requests)

        assert batch_id == "batch-1"
        file_kwargs = sdk.files.create.await_args.kwargs
        assert file_kwargs["purpose"] == "batch"
        name, payload, mime = file_kwargs["file"]
        assert (name, mime) == ("batch_requests.jsonl", "application/jsonl")
        lines = [json.loads(line) for line in payload.decode().split("\n")]
        assert lines[0] == {
            "custom_id": "r1",
            "method": "POST",
            "url": "/v1/chat/completions",
            "body": {
                "model": "gpt-a",
                "messages": [{"role": "system", "content": "be nice"}, {"role": "user", "content": "hi"}],
                "max_completion_tokens": 100,
            },
        }
        # Empty per-request model falls back to the client's default; no system message added
        assert lines[1]["body"]["model"] == "default-model"
        assert lines[1]["body"]["messages"] == [{"role": "user", "content": "yo"}]
        sdk.batches.create.assert_awaited_once_with(
            input_file_id="file-1", endpoint="/v1/chat/completions", completion_window="24h"
        )
        sdk.__aexit__.assert_awaited_once()

    async def test_poll_not_completed(self):
        sdk = _ctx_client()
        sdk.batches.retrieve = AsyncMock(return_value=SimpleNamespace(status="in_progress", output_file_id=None))
        client = OpenAIBatchClient("sk", "m")

        with patch.object(client, "_make_client", return_value=sdk):
            assert await client.poll("b1") == ("in_progress", None)
        sdk.batches.retrieve.assert_awaited_once_with("b1")

    async def test_poll_completed_without_output_file_is_failed(self):
        sdk = _ctx_client()
        sdk.batches.retrieve = AsyncMock(return_value=SimpleNamespace(status="completed", output_file_id=None))
        client = OpenAIBatchClient("sk", "m")

        with patch.object(client, "_make_client", return_value=sdk):
            assert await client.poll("b1") == ("failed", None)

    async def test_poll_completed_parses_results(self):
        ok = {
            "custom_id": "r1",
            "response": {
                "status_code": 200,
                "body": {
                    "choices": [{"message": {"content": "answer"}}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3},
                },
            },
        }
        failed = {"custom_id": "r2", "response": {"status_code": 500}, "error": {"message": "boom"}}
        failed_no_msg = {"custom_id": "r3", "response": {"status_code": 400}}
        raw = "\n".join([json.dumps(ok), "   ", json.dumps(failed), "not-json", json.dumps(failed_no_msg)]) + "\n"
        sdk = _ctx_client()
        sdk.batches.retrieve = AsyncMock(return_value=SimpleNamespace(status="completed", output_file_id="out-1"))
        sdk.files.content = AsyncMock(return_value=SimpleNamespace(text=raw))
        client = OpenAIBatchClient("sk", "m")

        with patch.object(client, "_make_client", return_value=sdk):
            status, results = await client.poll("b1")

        assert status == "completed"
        sdk.files.content.assert_awaited_once_with("out-1")
        assert results == [
            BatchResult("r1", "answer", None, input_tokens=7, output_tokens=3),
            BatchResult("r2", None, "boom"),
            BatchResult("r3", None, "unknown error"),
        ]

    async def test_poll_decodes_bytes_content(self):
        line = {"custom_id": "r1", "response": {"status_code": 200, "body": {"choices": []}}}
        sdk = _ctx_client()
        sdk.batches.retrieve = AsyncMock(return_value=SimpleNamespace(status="completed", output_file_id="out-1"))
        sdk.files.content = AsyncMock(return_value=json.dumps(line).encode())
        client = OpenAIBatchClient("sk", "m")

        with patch.object(client, "_make_client", return_value=sdk):
            status, results = await client.poll("b1")

        assert status == "completed"
        assert results == [BatchResult("r1", None, None)]


class TestAnthropicBatchClient:
    def test_make_client_uses_api_key(self):
        with patch("anthropic.AsyncAnthropic") as ctor:
            result = AnthropicBatchClient("ak-1", "claude-x")._make_client()
        ctor.assert_called_once_with(api_key="ak-1")
        assert result is ctor.return_value

    async def test_submit_builds_params(self):
        sdk = _ctx_client()
        sdk.beta.messages.batches.create = AsyncMock(return_value=SimpleNamespace(id="msgbatch-1"))
        client = AnthropicBatchClient("ak", "default-claude")
        msgs = [{"role": "user", "content": "hi"}]

        with patch.object(client, "_make_client", return_value=sdk):
            batch_id = await client.submit(
                [BatchRequest("r1", msgs, "claude-a", 10, system_prompt="sys"), BatchRequest("r2", msgs, "", 20)]
            )

        assert batch_id == "msgbatch-1"
        sdk.beta.messages.batches.create.assert_awaited_once_with(
            requests=[
                {
                    "custom_id": "r1",
                    "params": {"model": "claude-a", "max_tokens": 10, "messages": msgs, "system": "sys"},
                },
                {"custom_id": "r2", "params": {"model": "default-claude", "max_tokens": 20, "messages": msgs}},
            ]
        )

    async def test_poll_in_progress(self):
        sdk = _ctx_client()
        sdk.beta.messages.batches.retrieve = AsyncMock(return_value=SimpleNamespace(processing_status="in_progress"))
        client = AnthropicBatchClient("ak", "m")

        with patch.object(client, "_make_client", return_value=sdk):
            assert await client.poll("b1") == ("in_progress", None)
        sdk.beta.messages.batches.retrieve.assert_awaited_once_with("b1")

    async def test_poll_ended_collects_results(self):
        succeeded = SimpleNamespace(
            custom_id="r1",
            result=SimpleNamespace(
                type="succeeded",
                message=SimpleNamespace(
                    content=[SimpleNamespace(text="hello")],
                    usage=SimpleNamespace(input_tokens=4, output_tokens=2),
                ),
            ),
        )
        empty = SimpleNamespace(
            custom_id="r2",
            result=SimpleNamespace(
                type="succeeded",
                message=SimpleNamespace(content=[], usage=SimpleNamespace(input_tokens=1, output_tokens=0)),
            ),
        )
        errored = SimpleNamespace(custom_id="r3", result=SimpleNamespace(type="errored", error="rate limited"))
        expired = SimpleNamespace(custom_id="r4", result=SimpleNamespace(type="expired"))
        sdk = _ctx_client()
        sdk.beta.messages.batches.retrieve = AsyncMock(return_value=SimpleNamespace(processing_status="ended"))
        sdk.beta.messages.batches.results = AsyncMock(return_value=_AsyncIter([succeeded, empty, errored, expired]))
        client = AnthropicBatchClient("ak", "m")

        with patch.object(client, "_make_client", return_value=sdk):
            status, results = await client.poll("b1")

        assert status == "completed"
        sdk.beta.messages.batches.results.assert_awaited_once_with("b1")
        assert results == [
            BatchResult("r1", "hello", None, input_tokens=4, output_tokens=2),
            BatchResult("r2", None, None, input_tokens=1, output_tokens=0),
            BatchResult("r3", None, "rate limited"),
            BatchResult("r4", None, "None"),
        ]
