"""Unit tests for DigestService."""

import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.daily_digest import DailyDigest, DigestStatus
from src.services.data_sources.digest import service as digest_service
from src.services.data_sources.digest.base import RawItem
from src.services.data_sources.digest.service import DigestService, _empty_structured_data, _prose_summary

DAY = date(2025, 3, 10)
START = datetime(2025, 3, 10, tzinfo=UTC)
LLM_CONFIG = {"provider": "openai", "model": "gpt-4o", "api_key": "sk-test", "api_base": None, "max_tokens": 2000}
STRUCTURED = {
    "activity_level": "high",
    "highlights": ["Shipped v2", "Fixed outage"],
    "key_decisions": ["Adopt uv"],
    "action_items": [{"task": "Write docs", "owner": None}],
    "topics": ["release", "infra"],
}


def _result(scalar=None, scalars=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = scalars or []
    return result


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def svc(db):
    return DigestService(db)


@pytest.fixture
def data_source():
    return MagicMock(type="DataSourceType.SLACK", tenant_id=uuid.uuid4())


def _extractor(items):
    extractor = MagicMock()
    extractor.source_type = "SLACK"
    extractor.date_range.return_value = (START, START + timedelta(days=1))
    extractor.fetch_items = AsyncMock(return_value=items)
    extractor.build_prompt.return_value = "prompt"
    return extractor


class TestGenerate:
    async def test_missing_data_source_raises(self, svc, db):
        db.get.return_value = None
        with pytest.raises(ValueError, match="DataSource 7 not found"):
            await svc.generate(7, DAY)

    async def test_unsupported_source_type_marks_failed(self, svc, db, data_source):
        data_source.type = "notion"
        db.get.return_value = data_source
        digest = MagicMock()
        svc._upsert_digest = AsyncMock(return_value=digest)

        result = await svc.generate(1, DAY)

        svc._upsert_digest.assert_awaited_once_with(1, "NOTION", DAY, data_source.tenant_id)
        assert result is digest
        assert digest.status == DigestStatus.FAILED
        assert digest.error == "No extractor registered for source type: NOTION"
        assert db.commit.await_count == 2

    async def test_no_items_completes_with_empty_summary(self, svc, db, data_source):
        db.get.return_value = data_source
        digest = MagicMock()
        svc._upsert_digest = AsyncMock(return_value=digest)
        extractor = _extractor([])

        with patch("src.services.data_sources.digest.registry.get_extractor", return_value=extractor) as get_ext:
            result = await svc.generate(1, DAY)

        get_ext.assert_called_once_with("SLACK")
        assert result.status == DigestStatus.COMPLETED
        assert result.items_processed == 0
        assert result.structured_data == _empty_structured_data()
        assert result.summary_text == "No activity recorded on 2025-03-10."

    async def test_items_are_structured_by_llm(self, svc, db, data_source):
        db.get.return_value = data_source
        digest = MagicMock()
        svc._upsert_digest = AsyncMock(return_value=digest)
        items = [RawItem(text="a"), RawItem(text="b")]
        extractor = _extractor(items)
        svc._resolve_llm_config = AsyncMock(return_value=LLM_CONFIG)
        svc._process_items = AsyncMock(return_value=STRUCTURED)

        with patch("src.services.data_sources.digest.registry.get_extractor", return_value=extractor):
            result = await svc.generate(1, DAY)

        extractor.fetch_items.assert_awaited_once_with(data_source, START, START + timedelta(days=1), db)
        svc._process_items.assert_awaited_once_with(extractor, items, DAY, LLM_CONFIG)
        assert result.status == DigestStatus.COMPLETED
        assert result.error is None
        assert result.items_processed == 2
        assert result.structured_data == STRUCTURED
        assert result.summary_text.startswith("Slack digest for 2025-03-10: 2 items, high activity.")

    async def test_failure_is_recorded_and_truncated(self, svc, db, data_source):
        db.get.return_value = data_source
        digest = MagicMock()
        svc._upsert_digest = AsyncMock(return_value=digest)
        extractor = _extractor([RawItem(text="a")])
        svc._resolve_llm_config = AsyncMock(side_effect=RuntimeError("x" * 1500))

        with patch("src.services.data_sources.digest.registry.get_extractor", return_value=extractor):
            result = await svc.generate(1, DAY)

        assert result.status == DigestStatus.FAILED
        assert result.error == "x" * 1000
        assert db.commit.await_count == 2


class TestQueries:
    async def test_get_digest(self, svc, db):
        digest = MagicMock()
        db.execute.return_value = _result(scalar=digest)
        assert await svc.get_digest(1, DAY) is digest
        db.execute.assert_awaited_once()

    async def test_get_digests_for_tenant_filters_source_type(self, svc, db):
        digests = [MagicMock(), MagicMock()]
        db.execute.return_value = _result(scalars=digests)

        assert await svc.get_digests_for_tenant(uuid.uuid4(), DAY) == digests
        unfiltered = str(db.execute.await_args.args[0])
        assert await svc.get_digests_for_tenant(uuid.uuid4(), DAY, source_type="slack") == digests
        filtered = db.execute.await_args.args[0]

        assert "source_type" not in unfiltered.split("WHERE")[1]
        assert "source_type" in str(filtered).split("WHERE")[1]
        assert "SLACK" in filtered.compile().params.values()

    async def test_upsert_returns_existing(self, svc, db):
        existing = MagicMock()
        db.execute.return_value = _result(scalar=existing)

        assert await svc._upsert_digest(1, "SLACK", DAY, uuid.uuid4()) is existing
        db.add.assert_not_called()

    async def test_upsert_creates_new_row(self, svc, db):
        tenant_id = uuid.uuid4()
        db.execute.return_value = _result(scalar=None)

        digest = await svc._upsert_digest(5, "GMAIL", DAY, tenant_id)

        assert isinstance(digest, DailyDigest)
        assert (digest.tenant_id, digest.data_source_id, digest.source_type, digest.digest_date) == (
            tenant_id,
            5,
            "GMAIL",
            DAY,
        )
        db.add.assert_called_once_with(digest)
        db.flush.assert_awaited_once()


class TestResolveLlmConfig:
    async def test_no_config_row(self, svc, db):
        db.execute.return_value = _result(scalar=None)
        with pytest.raises(RuntimeError, match="No LLM configuration found"):
            await svc._resolve_llm_config(uuid.uuid4())

    async def test_row_without_api_key(self, svc, db):
        db.execute.return_value = _result(scalar=MagicMock(api_key=None))
        with pytest.raises(RuntimeError, match="No LLM configuration found"):
            await svc._resolve_llm_config(uuid.uuid4())

    async def test_undecryptable_key(self, svc, db):
        db.execute.return_value = _result(scalar=MagicMock(api_key="enc"))
        with (
            patch("src.services.agents.security.decrypt_value", return_value=""),
            pytest.raises(RuntimeError, match="has no API key"),
        ):
            await svc._resolve_llm_config(uuid.uuid4())

    async def test_success(self, svc, db):
        row = MagicMock(api_key="enc", provider="anthropic", model_name="claude", api_base="https://llm")
        db.execute.return_value = _result(scalar=row)
        with patch("src.services.agents.security.decrypt_value", return_value="sk-plain") as decrypt:
            config = await svc._resolve_llm_config(uuid.uuid4())

        decrypt.assert_called_once_with("enc")
        assert config == {
            "provider": "anthropic",
            "model": "claude",
            "api_key": "sk-plain",
            "api_base": "https://llm",
            "max_tokens": 2000,
        }


class TestProcessItems:
    async def test_small_prompt_is_one_llm_call(self, svc):
        extractor = _extractor([])
        svc._call_llm = AsyncMock(return_value=STRUCTURED)

        assert await svc._process_items(extractor, [RawItem(text="a")], DAY, LLM_CONFIG) == STRUCTURED
        svc._call_llm.assert_awaited_once_with("prompt", LLM_CONFIG)

    async def test_oversized_prompt_is_chunked_and_merged(self, svc):
        items = [RawItem(text=str(i)) for i in range(1100)]
        extractor = _extractor(items)
        extractor.build_prompt.side_effect = lambda chunk, _day: (
            "p" * 300_001 if len(chunk) == 1100 else f"n={len(chunk)}"
        )
        svc._call_llm = AsyncMock(side_effect=[{"part": 1}, {"part": 2}, {"part": 3}])
        svc._merge_partials = AsyncMock(return_value={"merged": True})

        result = await svc._process_items(extractor, items, DAY, LLM_CONFIG)

        assert result == {"merged": True}
        assert [c.args[0] for c in svc._call_llm.await_args_list] == ["n=500", "n=500", "n=100"]
        svc._merge_partials.assert_awaited_once_with(
            [{"part": 1}, {"part": 2}, {"part": 3}], "SLACK", DAY, 1100, LLM_CONFIG
        )

    async def test_merge_partials_prompts_llm_with_all_parts(self, svc):
        svc._call_llm = AsyncMock(return_value={"merged": True})

        result = await svc._merge_partials(
            [{"highlights": ["one"]}, {"highlights": ["two"]}], "SLACK", DAY, 42, LLM_CONFIG
        )

        assert result == {"merged": True}
        prompt, config = svc._call_llm.await_args.args
        assert config is LLM_CONFIG
        assert "consolidating 2 partial SLACK summaries for 2025-03-10" in prompt
        assert "Total items across all parts: 42." in prompt
        assert '"one"' in prompt and '"two"' in prompt


class TestCallLlm:
    @pytest.fixture
    def llm(self):
        with (
            patch("src.services.agents.config.ModelConfig") as model_config,
            patch("src.services.agents.llm_client.MultiProviderLLMClient") as client_cls,
        ):
            client_cls.return_value.generate_content = AsyncMock()
            yield model_config, client_cls

    async def test_parses_plain_json(self, svc, llm):
        model_config, client_cls = llm
        client_cls.return_value.generate_content.return_value = '  {"total_items": 3}  '

        assert await svc._call_llm("prompt", LLM_CONFIG) == {"total_items": 3}
        model_config.assert_called_once_with(
            provider="openai", model_name="gpt-4o", max_tokens=2000, api_key="sk-test", api_base=None
        )
        client_cls.assert_called_once_with(config=model_config.return_value)
        client_cls.return_value.generate_content.assert_awaited_once_with("prompt", max_tokens=2000)

    async def test_strips_markdown_fences(self, svc, llm):
        llm[1].return_value.generate_content.return_value = '```json\n{"a": 1}\n```'
        assert await svc._call_llm("prompt", LLM_CONFIG) == {"a": 1}

    async def test_strips_single_line_fence(self, svc, llm):
        llm[1].return_value.generate_content.return_value = '```{"a": 2}```'
        assert await svc._call_llm("prompt", LLM_CONFIG) == {"a": 2}

    @pytest.mark.parametrize("response", [None, "", "   \n"])
    async def test_empty_response_raises(self, svc, llm, response):
        llm[1].return_value.generate_content.return_value = response
        with pytest.raises(ValueError, match="LLM returned empty response"):
            await svc._call_llm("prompt", LLM_CONFIG)

    async def test_invalid_json_raises(self, svc, llm):
        llm[1].return_value.generate_content.return_value = "not json"
        with pytest.raises(ValueError, match="LLM returned invalid JSON"):
            await svc._call_llm("prompt", LLM_CONFIG)


class TestHelpers:
    def test_empty_structured_data(self):
        data = _empty_structured_data()
        assert data["total_items"] == 0
        assert data["activity_level"] == "low"
        assert data["highlights"] == [] and data["source_specific"] == {}
        assert _empty_structured_data() is not data

    def test_prose_summary_full(self):
        summary = _prose_summary(STRUCTURED, "SLACK", DAY, 12)
        assert summary == (
            "Slack digest for 2025-03-10: 12 items, high activity. Topics: release, infra. "
            "Highlights: Shipped v2 (+1 more). 1 decision(s) recorded. 1 action item(s) identified."
        )

    def test_prose_summary_minimal(self):
        assert digest_service._prose_summary({}, "GMAIL", DAY, 0) == (
            "Gmail digest for 2025-03-10: 0 items, medium activity."
        )

    def test_prose_summary_single_highlight_and_topic_cap(self):
        data = {"highlights": ["Only one"], "topics": [f"t{i}" for i in range(8)]}
        summary = _prose_summary(data, "GITHUB", DAY, 3)
        assert "Topics: t0, t1, t2, t3, t4." in summary
        assert summary.endswith("Highlights: Only one")
