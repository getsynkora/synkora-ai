"""Unit tests for ReviewSyncService (DB, embeddings and vector DB mocked)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.app_review import AppReview
from src.models.document import Document
from src.models.document_segment import DocumentSegment
from src.models.knowledge_base import VectorDBProvider
from src.services.app_store import review_sync_service as mod
from src.services.app_store.review_sync_service import ReviewSyncService


def _result(scalar=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    return res


def _db(*results):
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    return db


@pytest.fixture
def text_processor():
    with patch.object(mod, "TextProcessor") as cls:
        yield cls.return_value


def _source(**overrides):
    tenant_id = uuid.uuid4()
    base = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "app_id": "com.example",
        "app_name": "Example",
        "store_type": "google_play",
        "knowledge_base_id": None,
        "last_sync_at": None,
        "total_reviews_collected": 0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _review(**overrides):
    base = {
        "review_id": "rev-1",
        "author_name": "Ann",
        "rating": 5,
        "title": None,
        "content": "Great app",
        "language": None,
        "country": None,
        "app_version": None,
        "device_type": None,
        "review_date": None,
        "sentiment": None,
        "sentiment_score": None,
        "topics": None,
        "issues": None,
        "features_mentioned": None,
        "has_response": False,
        "response_text": None,
        "response_date": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _full_review(**overrides):
    values = {
        "review_id": "rev-full",
        "title": "Title",
        "language": "en",
        "country": "us",
        "app_version": "3.1",
        "device_type": "Pixel",
        "review_date": datetime(2026, 4, 5, tzinfo=UTC),
        "sentiment": "positive",
        "sentiment_score": 0.0,
        "topics": ["ui_ux"],
        "issues": [{"description": "slow"}],
        "features_mentioned": ["export"],
        "has_response": True,
        "response_text": "Thanks!",
        "response_date": datetime(2026, 4, 6, tzinfo=UTC),
    }
    values.update(overrides)
    return _review(**values)


def _kb(source, **overrides):
    kb = MagicMock()
    kb.id = uuid.uuid4()
    kb.name = "KB"
    kb.tenant_id = source.tenant_id
    kb.embedding_provider.value = "openai"
    kb.embedding_model = "text-embedding-3-small"
    kb.vector_db_provider = "PINECONE"
    kb.chunk_size = 500
    kb.chunk_overlap = 50
    kb.chunking_strategy = "fixed"
    kb.min_chunk_size = 10
    kb.max_chunk_size = 1000
    kb.chunking_config = {}
    kb.total_chunks = 5
    kb.total_documents = 0
    kb.get_embedding_config_decrypted.return_value = {"api_key": "k"}
    kb.get_vector_db_config_decrypted.return_value = {"url": "u"}
    for key, value in overrides.items():
        setattr(kb, key, value)
    return kb


# ---------------------------------------------------------------- sync_source


async def test_sync_source_not_found(text_processor):
    service = ReviewSyncService(_db(_result(None)))
    assert service.embedding_service is None
    assert service.text_processor is text_processor
    assert await service.sync_source(uuid.uuid4()) == {"success": False, "error": "App store source not found"}


async def test_sync_source_no_reviews_fetched(text_processor):
    source = _source()
    db = _db(_result(source))
    connector = MagicMock()
    connector.fetch_reviews = AsyncMock(return_value=[])

    with patch("src.services.app_store.get_connector", return_value=connector) as get_connector:
        result = await ReviewSyncService(db).sync_source(source.id)

    get_connector.assert_called_once_with(source, db)
    assert result == {"success": True, "reviews_fetched": 0, "reviews_synced": 0}
    db.commit.assert_not_awaited()


async def test_sync_source_saves_new_and_updates_existing_without_kb(text_processor):
    source = _source()
    existing = SimpleNamespace(review_id="old", content="before", rating=1, title="keep me")
    raw = [
        {
            "reviewId": "new",
            "userName": "Bob",
            "score": 4,
            "content": "Nice",
            "at": datetime(2026, 1, 1, tzinfo=UTC),
            "thumbsUpCount": 2,
            "reviewCreatedVersion": "1.0",
            "replyContent": "Thanks",
            "repliedAt": datetime(2026, 1, 2, tzinfo=UTC),
        },
        {"review_id": "old", "rating": 3, "content": "after", "review_date": datetime(2026, 1, 3, tzinfo=UTC)},
    ]
    db = _db(_result(source), _result(None), _result(existing), _result(items=[1, 2, 3]))
    connector = MagicMock()
    connector.fetch_reviews = AsyncMock(return_value={"reviews": raw})

    with patch("src.services.app_store.get_connector", return_value=connector):
        result = await ReviewSyncService(db).sync_source(source.id)

    assert result == {
        "success": True,
        "reviews_fetched": 2,
        "reviews_synced": 2,
        "reviews_embedded": 0,
        "total_chunks": 0,
    }
    new_review = db.add.call_args.args[0]
    assert isinstance(new_review, AppReview)
    assert new_review.app_store_source_id == source.id
    assert new_review.review_id == "new"
    assert new_review.author_name == "Bob"
    assert new_review.rating == 4
    assert new_review.thumbs_up_count == 2
    assert new_review.app_version == "1.0"
    assert new_review.has_response is True
    assert new_review.response_text == "Thanks"
    # Existing review: non-None values for known attributes are overwritten, None values are ignored
    assert existing.content == "after"
    assert existing.rating == 3
    assert existing.title == "keep me"
    assert not hasattr(existing, "author_name")
    assert source.total_reviews_collected == 3
    assert source.last_sync_at is not None
    assert db.commit.await_count == 2


async def test_sync_source_with_knowledge_base(text_processor):
    source = _source(knowledge_base_id=uuid.uuid4())
    db = _db(_result(source), _result(None), _result(items=[1]))
    connector = MagicMock()
    connector.fetch_reviews = AsyncMock(return_value=[{"reviewId": "r", "score": 5, "content": "c", "at": "2026"}])
    service = ReviewSyncService(db)
    service.sync_reviews_to_kb = AsyncMock(return_value={"reviews_synced": 1, "reviews_embedded": 1, "total_chunks": 4})

    with patch("src.services.app_store.get_connector", return_value=connector):
        result = await service.sync_source(source.id)

    assert result == {
        "success": True,
        "reviews_fetched": 1,
        "reviews_synced": 1,
        "reviews_embedded": 1,
        "total_chunks": 4,
    }
    synced_source, synced_reviews = service.sync_reviews_to_kb.await_args.args
    assert synced_source is source
    assert [r.review_id for r in synced_reviews] == ["r"]
    assert source.total_reviews_collected == 1


async def test_sync_source_error_rolls_back(text_processor):
    source = _source()
    db = _db(_result(source))

    with patch("src.services.app_store.get_connector", side_effect=ValueError("Unsupported store type: x")):
        result = await ReviewSyncService(db).sync_source(source.id)

    assert result == {"success": False, "error": "Unsupported store type: x"}
    db.rollback.assert_awaited_once()


# --------------------------------------------------------- sync_reviews_to_kb


async def test_sync_reviews_to_kb_without_knowledge_base(text_processor):
    db = _db()
    result = await ReviewSyncService(db).sync_reviews_to_kb(_source(), [_review(), _review()])
    assert result == {"success": True, "reviews_synced": 2, "reviews_embedded": 0, "total_chunks": 0}
    db.execute.assert_not_awaited()


async def test_sync_reviews_to_kb_kb_not_found(text_processor):
    source = _source(knowledge_base_id=uuid.uuid4())
    result = await ReviewSyncService(_db(_result(None))).sync_reviews_to_kb(source, [_review()])
    assert result == {"success": False, "error": "Knowledge base not found", "reviews_synced": 0}


async def test_sync_reviews_to_kb_rejects_other_tenant_kb(text_processor):
    source = _source(knowledge_base_id=uuid.uuid4())
    kb = _kb(source, tenant_id=uuid.uuid4())
    service = ReviewSyncService(_db(_result(kb)))
    service._sync_and_embed = AsyncMock()

    result = await service.sync_reviews_to_kb(source, [_review()])

    assert result == {"success": False, "error": "Knowledge base not found", "reviews_synced": 0}
    service._sync_and_embed.assert_not_awaited()


async def test_sync_reviews_to_kb_delegates_to_embed(text_processor):
    source = _source(knowledge_base_id=uuid.uuid4())
    kb = _kb(source)
    reviews = [_review()]
    service = ReviewSyncService(_db(_result(kb)))
    service._sync_and_embed = AsyncMock(return_value={"success": True})

    assert await service.sync_reviews_to_kb(source, reviews) == {"success": True}
    service._sync_and_embed.assert_awaited_once_with(source, kb, reviews)


# ------------------------------------------------------------ _sync_and_embed


async def test_sync_and_embed_full_flow(text_processor):
    source = _source()
    kb = _kb(source)
    big_text = "x" * 45000
    existing_doc = SimpleNamespace(id=uuid.uuid4(), content="old", doc_metadata={})
    reviews = [
        _full_review(),
        _review(review_id="rev-existing"),
        _review(review_id="rev-nochunks"),
        _review(review_id="rev-error"),
    ]
    text_processor.chunk_text.side_effect = [
        [{"text": big_text}, {"text": "second chunk"}],
        [{"text": "only chunk"}],
        [],
        RuntimeError("chunker failed"),
    ]
    db = _db(
        _result(None),  # review 1: document lookup
        MagicMock(),  # review 1: delete segments
        _result(existing_doc),  # review 2: document lookup
        MagicMock(),  # review 2: delete segments
        _result(None),  # review 3: document lookup
        _result(None),  # review 4: document lookup
        _result(items=[1, 2, 3]),  # document count
    )
    embedding_service = MagicMock()
    embedding_service.get_embedding_dimension.return_value = 1536
    embedding_service.embed_texts.side_effect = [[[0.1], [0.2]], [[0.3]]]
    vector_db = MagicMock()
    vector_db.collection_exists.return_value = False
    vector_db.add_vectors.side_effect = lambda **kwargs: [v["id"] for v in kwargs["vectors"]]

    with (
        patch.object(mod, "EmbeddingService", return_value=embedding_service) as embedding_cls,
        patch.object(mod.VectorDBProviderFactory, "create", return_value=vector_db) as factory_create,
        patch.object(mod, "kb_collection_name", return_value="kb_coll"),
    ):
        service = ReviewSyncService(db)
        result = await service._sync_and_embed(source, kb, reviews)

    assert result == {"success": True, "reviews_synced": 2, "reviews_embedded": 2, "total_chunks": 3}
    embedding_cls.assert_called_once_with(
        provider="openai", model_name="text-embedding-3-small", config={"api_key": "k"}
    )
    factory_create.assert_called_once_with(provider_type=VectorDBProvider.PINECONE, config={"url": "u"})
    vector_db.connect.assert_called_once()
    vector_db.create_collection.assert_called_once_with(
        collection_name="kb_coll", dimension=1536, distance_metric="cosine"
    )
    vector_db.disconnect.assert_called_once()

    documents = [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], Document)]
    segments = [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], DocumentSegment)]
    assert [d.external_id for d in documents] == ["rev-full", "rev-nochunks", "rev-error"]
    assert documents[0].name == "Example - Review by Ann: Title"
    assert documents[0].source_type == "app_review"
    assert documents[0].tenant_id == source.tenant_id
    assert documents[0].char_count == len(documents[0].content)
    assert documents[1].name == "Example - Review by Ann"
    assert [s.position for s in segments] == [0, 1, 0]
    assert segments[1].content == "second chunk"
    assert segments[1].word_count == 2
    assert segments[1].tokens == 3

    # Existing document is refreshed instead of duplicated
    assert existing_doc.content == "Rating: 5/5 stars\n\nReview: Great app\n\nMetadata: Author: Ann"
    assert existing_doc.doc_metadata["review_id"] == "rev-existing"

    first_call, second_call = vector_db.add_vectors.call_args_list
    assert first_call.kwargs["collection_name"] == "kb_coll"
    assert first_call.kwargs["namespace"] == str(kb.id)
    payload = first_call.kwargs["vectors"][1]["payload"]
    assert first_call.kwargs["vectors"][1]["vector"] == [0.2]
    assert payload["chunk_index"] == 1
    assert payload["text"] == "second chunk"
    assert payload["review_id"] == "rev-full"
    assert payload["sentiment"] == "positive"
    assert payload["review_date"] == "2026-04-05T00:00:00+00:00"
    assert payload["language"] == "en"
    assert payload["country"] == "us"
    assert payload["app_version"] == "3.1"
    assert payload["topics"] == ["ui_ux"]
    assert payload["issues"] == [{"description": "slow"}]
    minimal_payload = second_call.kwargs["vectors"][0]["payload"]
    assert minimal_payload["document_id"] == str(existing_doc.id)
    for optional in ("sentiment", "review_date", "language", "country", "app_version", "topics", "issues"):
        assert optional not in minimal_payload

    assert kb.total_documents == 3
    assert kb.total_chunks == 8
    db.rollback.assert_awaited_once()
    assert db.commit.await_count == 3
    chunk_kwargs = text_processor.chunk_text.call_args_list[0].kwargs
    assert chunk_kwargs["chunk_size"] == 500
    assert chunk_kwargs["strategy"] == "fixed"
    assert chunk_kwargs["metadata"]["review_id"] == "rev-full"


async def test_sync_and_embed_existing_collection_with_enum_provider(text_processor):
    source = _source()
    kb = _kb(source, vector_db_provider=VectorDBProvider.QDRANT)
    text_processor.chunk_text.return_value = [{"text": "chunk"}]
    db = _db(_result(None), MagicMock(), _result(items=[1]))
    embedding_service = MagicMock()
    embedding_service.embed_texts.return_value = [[0.5]]
    vector_db = MagicMock()
    vector_db.collection_exists.return_value = True
    vector_db.add_vectors.return_value = ["id-1"]

    with (
        patch.object(mod, "EmbeddingService", return_value=embedding_service),
        patch.object(mod.VectorDBProviderFactory, "create", return_value=vector_db) as factory_create,
        patch.object(mod, "kb_collection_name", return_value="kb_coll"),
    ):
        result = await ReviewSyncService(db)._sync_and_embed(source, kb, [_review()])

    assert result == {"success": True, "reviews_synced": 1, "reviews_embedded": 1, "total_chunks": 1}
    assert factory_create.call_args.kwargs["provider_type"] is VectorDBProvider.QDRANT
    vector_db.create_collection.assert_not_called()
    embedding_service.get_embedding_dimension.assert_not_called()
    assert kb.total_documents == 1
    assert kb.total_chunks == 6


async def test_sync_and_embed_setup_failure_rolls_back(text_processor):
    source = _source()
    kb = _kb(source)
    kb.get_embedding_config_decrypted.side_effect = RuntimeError("cannot decrypt")
    db = _db()

    result = await ReviewSyncService(db)._sync_and_embed(source, kb, [_review()])

    assert result == {"success": False, "error": "cannot decrypt", "reviews_synced": 0}
    db.rollback.assert_awaited_once()


# -------------------------------------------------------------------- helpers


def test_format_review_for_embedding_full(text_processor):
    text = ReviewSyncService(AsyncMock())._format_review_for_embedding(_full_review())
    assert text == (
        "Title: Title\n\n"
        "Rating: 5/5 stars\n\n"
        "Review: Great app\n\n"
        "Metadata: Author: Ann, App Version: 3.1, Language: en, Country: us, Date: 2026-04-05\n\n"
        "Developer Response: Thanks!"
    )


def test_format_review_for_embedding_minimal(text_processor):
    review = _review(author_name=None, content="", has_response=True, response_text=None)
    assert ReviewSyncService(AsyncMock())._format_review_for_embedding(review) == "Rating: 5/5 stars"


def test_create_review_metadata_full(text_processor):
    source = _source()
    metadata = ReviewSyncService(AsyncMock())._create_review_metadata(_full_review(), source)
    assert metadata == {
        "review_id": "rev-full",
        "app_store_source_id": str(source.id),
        "app_name": "Example",
        "app_id": "com.example",
        "store_type": "google_play",
        "rating": 5,
        "author_name": "Ann",
        "review_date": "2026-04-05T00:00:00+00:00",
        "has_response": True,
        "title": "Title",
        "language": "en",
        "country": "us",
        "app_version": "3.1",
        "device_type": "Pixel",
        "sentiment": "positive",
        "sentiment_score": 0.0,
        "topics": ["ui_ux"],
        "issues": [{"description": "slow"}],
        "features_mentioned": ["export"],
        "response_text": "Thanks!",
        "response_date": "2026-04-06T00:00:00+00:00",
    }


def test_create_review_metadata_minimal(text_processor):
    source = _source()
    metadata = ReviewSyncService(AsyncMock())._create_review_metadata(_review(), source)
    assert metadata == {
        "review_id": "rev-1",
        "app_store_source_id": str(source.id),
        "app_name": "Example",
        "app_id": "com.example",
        "store_type": "google_play",
        "rating": 5,
        "author_name": "Ann",
        "review_date": None,
        "has_response": False,
    }
