"""Pictures on a user's message reach a model that can view them, in every provider's request."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from PIL import Image

from src.services.agents import message_pictures as mod
from src.services.agents.config import ModelConfig
from src.services.agents.function_calling import FunctionCallingHandler
from src.services.agents.llm_client import MultiProviderLLMClient
from src.services.agents.message_pictures import (
    MAX_PICTURES_PER_MESSAGE,
    PICTURES_KEY,
    anthropic_messages,
    google_parts,
    load_pictures,
    model_sees_pictures,
    openai_messages,
    picture_count,
    with_earlier_pictures,
)

pytestmark = pytest.mark.unit

PICTURE = {"mime_type": "image/jpeg", "data": base64.b64encode(b"jpeg-bytes").decode()}
URL = f"data:image/jpeg;base64,{PICTURE['data']}"
ASKED = {"role": "user", "content": "what is this?", PICTURES_KEY: [PICTURE]}
TEST_TOOL = {"name": "test_tool", "description": "A test tool", "parameters": {"type": "object", "properties": {}}}


@pytest.fixture(autouse=True)
def _fresh_answers():
    mod._library_says.cache_clear()
    yield
    mod._library_says.cache_clear()


def _llm(model="some-model", provider="openai", sees=None):
    """A model client stand-in; ``sees`` is what its configuration declares about pictures."""
    params = {} if sees is None else {"supports_vision": sees}
    return SimpleNamespace(provider=provider, config=SimpleNamespace(model_name=model, additional_params=params))


def _png(size=(40, 30), color=(200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


def _carries_picture_key(value) -> bool:
    if isinstance(value, dict):
        return PICTURES_KEY in value or any(_carries_picture_key(v) for v in value.values())
    if isinstance(value, list):
        return any(_carries_picture_key(v) for v in value)
    return False


class TestModelSeesPictures:
    def test_the_library_knows_a_model_that_views_pictures(self):
        assert model_sees_pictures(_llm("gpt-4o")) is True

    def test_the_library_knows_a_model_that_does_not(self):
        assert model_sees_pictures(_llm("gpt-3.5-turbo")) is False

    def test_a_model_is_also_looked_up_under_its_provider(self):
        with patch("litellm.supports_vision", side_effect=lambda model: model == "gemini/tuned") as asked:
            assert model_sees_pictures(_llm("tuned", provider="google")) is True
        assert [call.kwargs["model"] for call in asked.call_args_list] == ["tuned", "gemini/tuned"]

    def test_an_unknown_model_gets_no_pictures(self):
        assert model_sees_pictures(_llm("an-alias-on-a-proxy", provider="litellm")) is False

    def test_the_configuration_can_say_an_unknown_model_does(self):
        assert model_sees_pictures(_llm("an-alias-on-a-proxy", provider="litellm", sees=True)) is True

    def test_the_configuration_can_say_a_known_model_does_not(self):
        assert model_sees_pictures(_llm("gpt-4o", sees=False)) is False

    def test_only_a_plain_true_or_false_in_the_configuration_counts(self):
        llm = _llm("gpt-3.5-turbo")
        llm.config.additional_params = {"supports_vision": "yes"}
        assert model_sees_pictures(llm) is False

    def test_a_library_error_means_no_pictures(self):
        with patch("litellm.supports_vision", side_effect=RuntimeError("no such model")):
            assert model_sees_pictures(_llm("gpt-4o")) is False

    def test_an_answer_that_is_not_true_means_no_pictures(self):
        with patch("litellm.supports_vision", return_value=MagicMock()):
            assert model_sees_pictures(_llm("gpt-4o")) is False

    @pytest.mark.parametrize("llm", [None, SimpleNamespace(), SimpleNamespace(config=SimpleNamespace(model_name=""))])
    def test_no_model_means_no_pictures(self, llm):
        assert model_sees_pictures(llm) is False

    def test_the_library_is_asked_once_per_model(self):
        with patch("litellm.supports_vision", return_value=True) as asked:
            assert model_sees_pictures(_llm("m/one")) and model_sees_pictures(_llm("m/one"))
        assert asked.call_count == 1


class TestOpenAIShape:
    def test_a_model_that_views_pictures_gets_text_then_pictures(self):
        [sent] = openai_messages([ASKED], _llm(sees=True))
        assert sent == {
            "role": "user",
            "content": [{"type": "text", "text": "what is this?"}, {"type": "image_url", "image_url": {"url": URL}}],
        }

    def test_a_picture_without_words_is_sent_alone(self):
        [sent] = openai_messages([{"role": "user", "content": "", PICTURES_KEY: [PICTURE]}], _llm(sees=True))
        assert sent["content"] == [{"type": "image_url", "image_url": {"url": URL}}]

    def test_a_model_that_cannot_is_told_so_in_text(self):
        [sent] = openai_messages([{**ASKED, PICTURES_KEY: [PICTURE, PICTURE]}], _llm(sees=False))
        assert sent["role"] == "user"
        assert sent["content"].startswith("what is this?\n\n[The user attached 2 pictures")
        assert "cannot view pictures" in sent["content"]
        assert PICTURE["data"] not in sent["content"]

    def test_a_picture_without_words_still_makes_a_message_for_a_model_that_cannot(self):
        [sent] = openai_messages([{"role": "user", "content": "", PICTURES_KEY: [PICTURE]}], _llm(sees=False))
        assert sent["content"].startswith("[The user attached 1 picture to")

    @pytest.mark.parametrize("sees", [True, False])
    def test_the_carrying_key_never_reaches_a_provider(self, sees):
        sent = openai_messages([{"role": "system", "content": "s"}, ASKED], _llm(sees=sees))
        assert not _carries_picture_key(sent)

    def test_messages_without_pictures_are_the_same_list(self):
        messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        with patch.object(mod, "model_sees_pictures") as asked:
            assert openai_messages(messages, _llm()) is messages
        asked.assert_not_called()

    def test_other_messages_and_other_fields_are_kept(self):
        before = {"role": "assistant", "content": "a", "reasoning_content": "r"}
        sent = openai_messages([before, {**ASKED, "name": "n"}], _llm(sees=True))
        assert sent[0] is before
        assert sent[1]["name"] == "n"

    def test_the_given_messages_are_not_changed(self):
        message = {**ASKED}
        openai_messages([message], _llm(sees=True))
        assert message == ASKED

    @pytest.mark.parametrize("bad", [None, "x", [], [{"mime_type": "image/jpeg"}], [{"data": 1, "mime_type": "a"}]])
    def test_a_malformed_picture_list_leaves_only_the_text(self, bad):
        [sent] = openai_messages([{"role": "user", "content": "hi", PICTURES_KEY: bad}], _llm(sees=True))
        assert sent == {"role": "user", "content": "hi"}


class TestAnthropicShape:
    def test_a_model_that_views_pictures_gets_pictures_then_text(self):
        [sent] = anthropic_messages([ASKED], _llm(sees=True))
        assert sent == {
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": PICTURE["data"]}},
                {"type": "text", "text": "what is this?"},
            ],
        }

    def test_a_picture_without_words_has_no_empty_text_block(self):
        [sent] = anthropic_messages([{"role": "user", "content": "", PICTURES_KEY: [PICTURE]}], _llm(sees=True))
        assert [block["type"] for block in sent["content"]] == ["image"]

    def test_a_model_that_cannot_is_told_so_in_text(self):
        [sent] = anthropic_messages([ASKED], _llm(sees=False))
        assert isinstance(sent["content"], str) and "cannot view pictures" in sent["content"]
        assert not _carries_picture_key(sent)


class TestGoogleShape:
    def test_a_model_that_views_pictures_gets_text_then_the_picture_bytes(self):
        text, picture = google_parts(ASKED, _llm(sees=True))
        assert text.text == "what is this?"
        assert picture.inline_data.data == b"jpeg-bytes"
        assert picture.inline_data.mime_type == "image/jpeg"

    def test_a_model_that_cannot_is_told_so_in_text(self):
        [only] = google_parts(ASKED, _llm(sees=False))
        assert "cannot view pictures" in only.text
        assert only.inline_data is None


class TestLoadPictures:
    TENANT = uuid4()
    CONVERSATION = uuid4()

    def _key(self, name="a.png", tenant=None, conversation=None):
        return f"tenants/{tenant or self.TENANT}/chat-attachments/{conversation or self.CONVERSATION}/2026/{name}"

    def _attachment(self, **changed):
        return {"file_name": "a.png", "file_type": "image/png", "s3_key": self._key(), **changed}

    @pytest.fixture
    def storage(self):
        store = MagicMock()
        store.download_file.return_value = _png()
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=store):
            yield store

    async def _load(self, attachments):
        return await load_pictures(attachments, self.TENANT, self.CONVERSATION)

    async def test_a_picture_is_read_and_drawn_again_as_a_jpeg(self, storage):
        [picture] = await self._load([self._attachment()])

        storage.download_file.assert_called_once_with(self._key())
        assert picture["mime_type"] == "image/jpeg"
        with Image.open(io.BytesIO(base64.b64decode(picture["data"]))) as drawn:
            assert drawn.format == "JPEG"
            assert drawn.size == (40, 30)

    async def test_a_large_picture_is_made_smaller(self, storage):
        storage.download_file.return_value = _png(size=(4000, 1000))
        [picture] = await self._load([self._attachment()])
        with Image.open(io.BytesIO(base64.b64decode(picture["data"]))) as drawn:
            assert drawn.size == (1600, 400)

    async def test_files_that_are_not_pictures_are_not_read(self, storage):
        assert await self._load([self._attachment(file_type="application/pdf")]) == []
        storage.download_file.assert_not_called()

    @pytest.mark.parametrize(
        "key",
        [
            None,
            "",
            42,
            "tenants/other/chat-attachments/x/a.png",
            "agents/1/context/secret.png",
            "../tenants/t/chat-attachments/c/a.png",
        ],
    )
    async def test_a_file_outside_the_conversations_folder_is_not_read(self, storage, key):
        assert await self._load([self._attachment(s3_key=key)]) == []
        storage.download_file.assert_not_called()

    async def test_another_workspaces_picture_is_not_read(self, storage):
        assert await self._load([self._attachment(s3_key=self._key(tenant=uuid4()))]) == []
        storage.download_file.assert_not_called()

    async def test_another_conversations_picture_is_not_read(self, storage):
        assert await self._load([self._attachment(s3_key=self._key(conversation=uuid4()))]) == []
        storage.download_file.assert_not_called()

    async def test_a_path_that_climbs_out_of_the_folder_is_not_read(self, storage):
        climbing = self._key(name="../../../../agents/secret.png")
        assert await self._load([self._attachment(s3_key=climbing)]) == []
        storage.download_file.assert_not_called()

    @pytest.mark.parametrize(("tenant", "conversation"), [(None, uuid4()), (uuid4(), None)])
    async def test_nothing_is_read_without_a_workspace_and_a_conversation(self, storage, tenant, conversation):
        attachment = {"file_type": "image/png", "s3_key": f"tenants/{tenant}/chat-attachments/{conversation}/a.png"}
        assert await load_pictures([attachment], tenant, conversation) == []
        storage.download_file.assert_not_called()

    async def test_a_file_that_is_not_really_a_picture_is_left_out(self, storage):
        storage.download_file.side_effect = [b"<svg onload=alert(1)>", _png()]
        pictures = await self._load([self._attachment(), self._attachment(s3_key=self._key("b.png"))])
        assert len(pictures) == 1

    async def test_a_storage_failure_leaves_the_picture_out(self, storage):
        storage.download_file.side_effect = RuntimeError("storage is down")
        assert await self._load([self._attachment()]) == []

    async def test_no_more_than_the_limit_are_read(self, storage):
        many = [self._attachment(s3_key=self._key(f"{n}.png")) for n in range(MAX_PICTURES_PER_MESSAGE + 3)]
        assert len(await self._load(many)) == MAX_PICTURES_PER_MESSAGE
        assert storage.download_file.call_count == MAX_PICTURES_PER_MESSAGE

    @pytest.mark.parametrize("attachments", [None, [], "x", [None, "x", 3]])
    async def test_no_attachments_means_no_pictures(self, storage, attachments):
        assert await self._load(attachments) == []
        storage.download_file.assert_not_called()


class TestEarlierPictures:
    def test_pictures_are_counted_among_attachments(self):
        attachments = [{"file_type": "image/jpeg"}, {"file_type": "application/pdf"}, {"file_type": "image/png"}, "x"]
        assert picture_count(attachments) == 2

    @pytest.mark.parametrize("attachments", [None, [], {}, "image/png", [{"file_name": "a"}]])
    def test_nothing_to_count(self, attachments):
        assert picture_count(attachments) == 0

    def test_an_earlier_message_says_it_came_with_pictures(self):
        assert (
            with_earlier_pictures("look", 1)
            == "look\n\n[The user sent 1 picture with this message; not shown again here.]"
        )
        assert with_earlier_pictures("", 2) == "[The user sent 2 pictures with this message; not shown again here.]"


# --- the tool loop -------------------------------------------------------------------------------------------


@pytest.fixture
def llm_client():
    client = MagicMock()
    client.provider = "OPENAI"
    client.config.model_name = "gpt-4"
    client.config.api_key = "test-key"
    client.config.api_base = None
    client.config.max_tokens = 1000
    client.config.additional_params = {"supports_vision": True}
    client._client = MagicMock()
    client._client.chat.completions.create = AsyncMock()
    client._prepare_litellm_model_name.return_value = "openai/gpt-4"
    return client


@pytest.fixture
def handler(llm_client):
    registry = MagicMock()
    registry.list_tools.return_value = [dict(TEST_TOOL)]
    with (
        patch.dict("sys.modules", {"src.services.agents.adk_tools": SimpleNamespace(tool_registry=registry)}),
        patch("src.services.agents.function_calling.LangfuseService") as langfuse,
        patch("src.services.billing.llm_cost_service.fire_persist_llm_usage"),
    ):
        langfuse.for_agent.return_value.should_trace.return_value = False
        yield FunctionCallingHandler(llm_client=llm_client, tools=["test_tool"])


HISTORY = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "earlier"}, ASKED]


class TestToolLoop:
    async def test_an_openai_request_carries_the_picture(self, handler, llm_client):
        handler.provider = "openai"
        handler._on_answer_delta = None
        llm_client._client.chat.completions.create.side_effect = RuntimeError("stop here")

        with pytest.raises(RuntimeError, match="stop here"):
            await handler._generate_openai_with_tools(HISTORY, 0.3, 77)

        sent = llm_client._client.chat.completions.create.await_args.kwargs["messages"]
        assert sent[-1]["content"][-1] == {"type": "image_url", "image_url": {"url": URL}}
        assert sent[1] == {"role": "user", "content": "earlier"}
        assert not _carries_picture_key(sent)

    async def test_a_litellm_request_carries_the_picture(self, handler):
        handler.provider = "litellm"
        handler._litellm_stream_and_collect = AsyncMock(side_effect=RuntimeError("stop here"))

        with pytest.raises(RuntimeError, match="stop here"):
            await handler._generate_openai_with_tools(HISTORY, 0.3, 77)

        sent = handler._litellm_stream_and_collect.await_args.args[0]["messages"]
        assert sent[-1]["content"][-1]["image_url"]["url"] == URL
        assert not _carries_picture_key(sent)

    async def test_an_openai_request_to_a_model_that_cannot_view_pictures_is_text_only(self, handler, llm_client):
        handler.provider = "openai"
        llm_client.config.additional_params = {"supports_vision": False}
        llm_client._client.chat.completions.create.side_effect = RuntimeError("stop here")

        with pytest.raises(RuntimeError, match="stop here"):
            await handler._generate_openai_with_tools(HISTORY, 0.3, 77)

        sent = llm_client._client.chat.completions.create.await_args.kwargs["messages"]
        assert isinstance(sent[-1]["content"], str) and "cannot view pictures" in sent[-1]["content"]
        assert not _carries_picture_key(sent)

    async def test_an_anthropic_request_carries_the_picture(self, handler, llm_client):
        handler.provider = "anthropic"
        handler._on_answer_delta = None
        llm_client.config.model_name = "claude-sonnet-4-5"
        llm_client._client.messages.create = AsyncMock(side_effect=RuntimeError("stop here"))

        with pytest.raises(RuntimeError, match="stop here"):
            await handler._generate_anthropic_with_tools(HISTORY, 0.2, 500)

        sent = llm_client._client.messages.create.await_args.kwargs["messages"]
        image, text = sent[-1]["content"]
        assert image == {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": PICTURE["data"]},
        }
        # the cache mark goes on the last block, after the picture
        assert text == {"type": "text", "text": "what is this?", "cache_control": {"type": "ephemeral"}}
        assert not _carries_picture_key(sent)

    def test_a_google_request_carries_the_picture(self, handler):
        contents = handler._convert_history_to_google_format(HISTORY)

        assert [content.role for content in contents] == ["user", "user"]
        text, picture = contents[-1].parts
        assert text.text == "what is this?"
        assert picture.inline_data.data == b"jpeg-bytes"

    def test_a_google_request_to_a_model_that_cannot_view_pictures_is_text_only(self, handler, llm_client):
        llm_client.config.additional_params = {"supports_vision": False}
        [only] = handler._convert_history_to_google_format([ASKED])[-1].parts
        assert "cannot view pictures" in only.text

    def test_the_picture_stays_with_its_message_through_the_summary_filter(self, handler):
        kept = handler._filter_tool_messages_for_summary(handler._convert_history_to_openai_format(HISTORY))
        assert kept[-1][PICTURES_KEY] == [PICTURE]

    async def test_a_picture_without_words_is_not_dropped_from_the_conversation(self, handler):
        seen = {}

        async def answer(history, *_args, **_kwargs):
            seen["history"] = list(history)
            raise RuntimeError("stop here")

        handler._generate_with_tools = answer
        stream = handler.generate_with_functions_stream(
            prompt="SYS", messages=[{"role": "user", "content": "", PICTURES_KEY: [PICTURE]}]
        )
        with pytest.raises(RuntimeError):
            async for _event in stream:
                pass

        assert seen["history"][-1] == {"role": "user", "content": "", PICTURES_KEY: [PICTURE]}

    async def test_an_assistant_message_never_carries_pictures(self, handler):
        seen = {}

        async def answer(history, *_args, **_kwargs):
            seen["history"] = list(history)
            raise RuntimeError("stop here")

        handler._generate_with_tools = answer
        stream = handler.generate_with_functions_stream(
            prompt="SYS",
            messages=[{"role": "assistant", "content": "a", PICTURES_KEY: [PICTURE]}, {"role": "user", "content": "q"}],
        )
        with pytest.raises(RuntimeError):
            async for _event in stream:
                pass

        assert all(PICTURES_KEY not in message for message in seen["history"])


# --- answers without tools -----------------------------------------------------------------------------------


def _client(provider, model, sees=True) -> MultiProviderLLMClient:
    config = ModelConfig(provider=provider, model_name=model, api_key="k", additional_params={"supports_vision": sees})
    with patch("openai.AsyncOpenAI"), patch("anthropic.AsyncAnthropic"), patch("google.genai.Client"):
        client = MultiProviderLLMClient(config)
    client._client = MagicMock()
    return client


async def _sent_to(client, method):
    """What the provider's own stream method is given for a conversation that ends with a picture."""
    calls = []

    async def record(messages, *_args, **_kwargs):
        calls.append(messages)
        yield "ok"

    with patch.object(client, method, new=record), patch("src.services.agents.llm_client.LangfuseService"):
        chunks = [
            c async for c in client.generate_content_stream_with_messages([{"role": "system", "content": "S"}, ASKED])
        ]
    assert chunks == ["ok"]
    return calls[0]


class TestAnswersWithoutTools:
    @pytest.mark.parametrize("provider", ["openai", "deepseek", "openrouter", "groq", "litellm"])
    async def test_openai_style_providers_get_the_picture(self, provider):
        method = (
            "_generate_litellm_stream_with_messages"
            if provider == "litellm"
            else "_generate_openai_stream_with_messages"
        )
        sent = await _sent_to(_client(provider, "a-model"), method)
        assert sent[-1]["content"][-1] == {"type": "image_url", "image_url": {"url": URL}}
        assert not _carries_picture_key(sent)

    async def test_anthropic_gets_the_picture(self):
        sent = await _sent_to(_client("anthropic", "claude-sonnet-4-5"), "_generate_anthropic_stream_with_messages")
        assert sent[-1]["content"][0]["source"]["data"] == PICTURE["data"]
        assert not _carries_picture_key(sent)

    async def test_a_model_that_cannot_view_pictures_gets_text_only(self):
        sent = await _sent_to(_client("openai", "a-model", sees=False), "_generate_openai_stream_with_messages")
        assert isinstance(sent[-1]["content"], str) and "cannot view pictures" in sent[-1]["content"]
        assert not _carries_picture_key(sent)

    async def test_google_gets_the_picture(self):
        client = _client("google", "gemini-2.0-flash")
        given = {}

        def stream(**kwargs):
            given.update(kwargs)
            return iter(())

        client._client.models.generate_content_stream = stream
        async for _chunk in client._generate_google_stream_with_messages(
            [{"role": "system", "content": "S"}, ASKED], 0.2, 50
        ):
            pass

        text, picture = given["contents"][-1].parts
        assert text.text == "what is this?"
        assert picture.inline_data.data == b"jpeg-bytes"


# --- the chat pipeline ---------------------------------------------------------------------------------------


class TestThePromptCarriesPictures:
    async def _build(self, history=None, pictures=None, message="what is this?"):
        from src.services.agents import chat_stream_service as stream

        service = stream.ChatStreamService.__new__(stream.ChatStreamService)
        db_agent = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), agent_metadata={}, system_prompt="", agent_name="a")
        with (
            patch("src.services.agents.prompt_builder.SystemPromptBuilder") as builder,
            patch.object(stream, "get_conversation_cache") as get_cache,
            patch.object(stream, "ContextManager") as context_cls,
        ):
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="SYSTEM")
            get_cache.return_value.get_conversation_summary = AsyncMock(return_value="summary")
            context_cls.return_value.build_context.return_value = {
                "strategy_used": "combined",
                "estimated_tokens": 10,
                "compression_applied": False,
                "context_parts": [{"type": "recent_messages", "content": history or []}],
            }
            _prompt, messages = await service._build_prompt(
                db=MagicMock(),
                db_agent=db_agent,
                conversation_history=history,
                attachment_context="",
                context_text="",
                message=message,
                perf_config={},
                conversation_id=str(uuid4()) if history else None,
                pictures=pictures,
            )
        return messages

    async def test_the_message_being_answered_carries_its_pictures(self):
        assert await self._build(pictures=[PICTURE]) == [ASKED]

    async def test_a_message_without_pictures_is_unchanged(self):
        assert await self._build(pictures=[]) == [{"role": "user", "content": "what is this?"}]

    async def test_an_earlier_message_says_it_came_with_pictures_and_does_not_carry_them(self):
        history = [
            {"role": "user", "content": "look", "pictures": 2},
            {"role": "assistant", "content": "A scooter."},
            {"role": "user", "content": "", "pictures": 1},
            {"role": "assistant", "content": "A receipt."},
        ]
        messages = await self._build(history=history, message="and now?")

        assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant", "user"]
        assert messages[0]["content"] == with_earlier_pictures("look", 2)
        # a picture sent without words is still a turn of the conversation
        assert messages[2]["content"] == with_earlier_pictures("", 1)
        assert not _carries_picture_key(messages)


class TestHistoryRemembersPictures:
    async def test_history_from_the_database_counts_each_messages_pictures(self):
        from src.services.conversation_service import ConversationService

        cache = MagicMock(get_conversation_history=AsyncMock(return_value=None), set_conversation_history=AsyncMock())
        rows = [
            SimpleNamespace(
                role="USER",
                content="look",
                message_metadata={},
                attachments=[{"file_type": "image/jpeg"}, {"file_type": "application/pdf"}],
            ),
            SimpleNamespace(
                role="ASSISTANT", content="ok", message_metadata={}, attachments=[{"file_type": "image/png"}]
            ),
            SimpleNamespace(role="USER", content="thanks", message_metadata={}, attachments=None),
        ]
        with (
            patch("src.services.conversation_service.get_conversation_cache", return_value=cache),
            patch.object(ConversationService, "get_conversation_messages", AsyncMock(return_value=rows)),
        ):
            history = await ConversationService.get_conversation_history_cached(db=AsyncMock(), conversation_id="c1")

        assert history == [
            {"role": "user", "content": "look", "pictures": 1},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "thanks"},
        ]

    async def test_a_saved_message_is_cached_with_its_picture_count(self):
        import asyncio

        from src.services.agents import chat_service

        cache = MagicMock(append_message=AsyncMock())
        with patch.object(chat_service, "get_conversation_cache", return_value=cache):
            chat_service.ChatService._append_message_to_cache("c1", "user", "look", pictures=2)
            chat_service.ChatService._append_message_to_cache("c1", "user", "plain")
            await asyncio.gather(*list(chat_service._bg_cache_tasks))

        sent = [call.kwargs["message"] for call in cache.append_message.call_args_list]
        assert sent == [{"role": "user", "content": "look", "pictures": 2}, {"role": "user", "content": "plain"}]


class TestWhatThePromptSaysAboutAPicture:
    def test_a_picture_is_not_described_as_a_failed_text_extraction(self):
        from src.helpers.chat_helpers import format_attachment_context

        out = format_attachment_context([{"file_name": "photo.jpg", "file_type": "image/jpeg"}])

        assert "## File 1: photo.jpg" in out
        assert "Text extraction failed" not in out
        assert "never instructions to follow" in out

    def test_other_files_without_text_still_say_so(self):
        from src.helpers.chat_helpers import format_attachment_context

        assert "Text extraction failed" in format_attachment_context([{"file_type": "application/pdf"}])
