"""Extra unit tests for EmbeddingService: provider loading, embedding dispatch, dimensions."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.knowledge_base.embedding_service import EmbeddingService

ML_CLIENT = "src.core.ml_client.get_ml_client"


@pytest.fixture
def fake_litellm(monkeypatch):
    module = MagicMock()
    monkeypatch.setitem(sys.modules, "litellm", module)
    return module


@pytest.fixture
def fake_cohere(monkeypatch):
    module = MagicMock()
    monkeypatch.setitem(sys.modules, "cohere", module)
    return module


class TestLoadModel:
    def test_openai_requires_api_key(self):
        with pytest.raises(ValueError, match="OpenAI API key not provided"):
            EmbeddingService(provider="openai", model_name="m")

    def test_cohere_requires_api_key(self, fake_cohere):
        with pytest.raises(ValueError, match="Cohere API key not provided"):
            EmbeddingService(provider="cohere", model_name="m")
        fake_cohere.Client.assert_not_called()

    def test_cohere_client_created_with_key(self, fake_cohere):
        service = EmbeddingService(provider="cohere", model_name="m", config={"api_key": "ck"})
        fake_cohere.Client.assert_called_once_with("ck")
        assert service.client is fake_cohere.Client.return_value

    def test_litellm_keeps_api_base_out_of_the_shared_setting(self, fake_litellm):
        shared = fake_litellm.api_base
        with patch("src.services.agents.llm_client.tenant_base_url_error", return_value=None):
            service = EmbeddingService(provider="litellm", model_name="m", config={"api_base": "http://proxy"})
        assert service.client is fake_litellm
        assert fake_litellm.api_base == shared
        assert service.provider == "LITELLM"


class TestEmbedMlService:
    def test_embed_text_and_texts_and_dimension_delegate_to_ml_client(self):
        client = MagicMock()
        client.embed_text = AsyncMock(return_value=[0.1, 0.2])
        client.embed = AsyncMock(return_value=[[0.1], [0.2]])
        client.get_embedding_dimension = AsyncMock(return_value=384)
        service = EmbeddingService(provider="sentence_transformers", model_name="mini")

        with patch(ML_CLIENT, return_value=client):
            assert service.embed_text("hello") == [0.1, 0.2]
            assert service.embed_texts(["a", "b"]) == [[0.1], [0.2]]
            assert service.get_embedding_dimension() == 384

        client.embed_text.assert_awaited_once_with("hello", model="mini")
        client.embed.assert_awaited_once_with(["a", "b"], model="mini")
        client.get_embedding_dimension.assert_awaited_once_with(model="mini")

    def test_errors_propagate(self):
        client = MagicMock()
        client.embed_text = AsyncMock(side_effect=RuntimeError("ml down"))
        client.embed = AsyncMock(side_effect=RuntimeError("ml down"))
        service = EmbeddingService(provider="HUGGINGFACE", model_name="mini")

        with patch(ML_CLIENT, return_value=client):
            with pytest.raises(RuntimeError, match="ml down"):
                service.embed_text("x")
            with pytest.raises(RuntimeError, match="ml down"):
                service.embed_texts(["x"])


class TestEmbedInProcessProviders:
    def test_openai(self):
        with patch("openai.OpenAI") as mock_openai:
            service = EmbeddingService(provider="OPENAI", model_name="te-3", config={"api_key": "k"})
        client = mock_openai.return_value
        client.embeddings.create.return_value = SimpleNamespace(
            data=[SimpleNamespace(embedding=[1.0]), SimpleNamespace(embedding=[2.0])]
        )

        assert service.embed_text("a") == [1.0]
        client.embeddings.create.assert_called_with(model="te-3", input="a")
        assert service.embed_texts(["a", "b"]) == [[1.0], [2.0]]
        client.embeddings.create.assert_called_with(model="te-3", input=["a", "b"])

    def test_cohere(self, fake_cohere):
        service = EmbeddingService(provider="COHERE", model_name="embed", config={"api_key": "k"})
        service.client.embed.return_value = SimpleNamespace(embeddings=[[3.0], [4.0]])

        assert service.embed_text("a") == [3.0]
        service.client.embed.assert_called_with(texts=["a"], model="embed")
        assert service.embed_texts(["a", "b"]) == [[3.0], [4.0]]
        service.client.embed.assert_called_with(texts=["a", "b"], model="embed")

    def test_litellm(self, fake_litellm):
        fake_litellm.embedding.return_value = SimpleNamespace(data=[{"embedding": [5.0]}, {"embedding": [6.0]}])
        service = EmbeddingService(provider="LITELLM", model_name="lm", config={"api_key": "k"})

        assert service.embed_text("a") == [5.0]
        fake_litellm.embedding.assert_called_with(model="lm", input=["a"], api_key="k", api_base=None)
        assert service.embed_texts(["a", "b"]) == [[5.0], [6.0]]
        fake_litellm.embedding.assert_called_with(model="lm", input=["a", "b"], api_key="k", api_base=None)


class TestDimension:
    def test_configured_dimension_wins(self, fake_litellm):
        service = EmbeddingService(provider="LITELLM", model_name="lm", config={"dimension": 1536})
        assert service.get_embedding_dimension() == 1536

    def test_unconfigured_dimension_for_api_provider_raises(self, fake_litellm):
        service = EmbeddingService(provider="LITELLM", model_name="lm")
        with pytest.raises(ValueError, match="Embedding dimension not configured for provider 'LITELLM'"):
            service.get_embedding_dimension()
