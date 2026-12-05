"""Unit tests for remaining branches of context_relevance_pruner and context_summarizer."""

import sys
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.context_relevance_pruner import resolve_typesafe_client_for_pruning
from src.services.agents.context_summarizer import ContextSummarizer

pytestmark = pytest.mark.unit

CREDENTIALS_PATH = "src.services.agents.credential_resolver.CredentialResolver.get_typesafe_credentials"
TOKEN_COUNTER_MODULE = "src.services.agents.token_counter"


class TestResolveTypesafeClientForPruning:
    async def test_returns_none_when_no_credentials_configured(self):
        with (
            patch(CREDENTIALS_PATH, AsyncMock(return_value=None)) as get_credentials,
            patch("src.core.typesafe_client.make_typesafe_client") as make_client,
        ):
            client = await resolve_typesafe_client_for_pruning(str(uuid.uuid4()), MagicMock())

        assert client is None
        get_credentials.assert_awaited_once()
        make_client.assert_not_called()

    async def test_builds_client_from_resolved_credentials(self):
        credentials = {"api_key": "key", "base_url": "https://typesafe.test/v1", "model": "jev"}
        sentinel = object()

        with (
            patch(CREDENTIALS_PATH, AsyncMock(return_value=credentials)),
            patch("src.core.typesafe_client.make_typesafe_client", return_value=sentinel) as make_client,
        ):
            client = await resolve_typesafe_client_for_pruning(uuid.uuid4(), MagicMock())

        assert client is sentinel
        make_client.assert_called_once_with(credentials)

    async def test_invalid_tenant_id_never_raises(self):
        assert await resolve_typesafe_client_for_pruning("not-a-uuid", MagicMock()) is None


class TestContextSummarizerBranches:
    async def test_technical_context_uses_technical_prompt(self):
        summarizer = ContextSummarizer(llm_client=None)
        summarizer.summarize_messages = AsyncMock(return_value="tech summary")
        messages = [{"role": "user", "content": "x" * 100}]

        result = await summarizer.summarize_with_context(messages, context_type="technical", existing_summary="old")

        assert result["summary"] == "tech summary"
        assert result["context_type"] == "technical"
        assert result["had_existing_summary"] is True
        assert result["compression_ratio"] == 0.12
        kwargs = summarizer.summarize_messages.await_args.kwargs
        assert kwargs["prompt_type"] == "technical"
        assert kwargs["context_prefix"].startswith("Previous summary:\nold")

    def test_should_summarize_falls_back_to_char_estimate(self, monkeypatch):
        monkeypatch.setitem(sys.modules, TOKEN_COUNTER_MODULE, None)
        summarizer = ContextSummarizer()
        messages = [{"role": "user", "content": "a" * 400}, {"role": "assistant"}]  # ~100 tokens

        assert summarizer.should_summarize(messages, threshold_messages=10, threshold_tokens=100) is True
        assert summarizer.should_summarize(messages, threshold_messages=10, threshold_tokens=101) is False

    def test_estimate_summary_tokens_falls_back_to_char_estimate(self, monkeypatch):
        monkeypatch.setitem(sys.modules, TOKEN_COUNTER_MODULE, None)
        messages = [{"role": "user", "content": "a" * 400}, {"role": "user", "content": "b" * 400}]

        assert ContextSummarizer().estimate_summary_tokens(messages) == 20
        assert ContextSummarizer().estimate_summary_tokens(messages, compression_ratio=0.5) == 100
