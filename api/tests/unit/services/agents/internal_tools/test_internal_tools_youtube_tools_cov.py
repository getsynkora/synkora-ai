"""Additional unit tests for src/services/agents/internal_tools/youtube_tools.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import youtube_tools as yt

MOD = "src.services.agents.internal_tools.youtube_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
VID = "dQw4w9WgXcQ"

pytestmark = pytest.mark.skipif(not yt._TRANSCRIPT_API_AVAILABLE, reason="youtube-transcript-api not installed")


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _runtime_context(agent_tool, oauth_app=None):
    ctx = MagicMock()
    ctx.db_session.execute = AsyncMock(side_effect=[_scalar(agent_tool), _scalar(oauth_app)])
    return ctx


def _http(response=None, side_effect=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=side_effect)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


def _response(status_code=200, payload=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    return response


def _no_transcript():
    return yt.NoTranscriptFound(VID, ["en"], MagicMock())


def _transcript(language_code="en", is_generated=False):
    transcript = MagicMock()
    transcript.language_code = language_code
    transcript.is_generated = is_generated
    transcript.fetch.return_value = [
        {"text": "Hello", "start": 0.0, "duration": 1.5},
        {"text": "big world", "start": 75.4, "duration": 2.0},
    ]
    return transcript


class TestGetYoutubeApiKey:
    async def test_no_agent_tool(self):
        with patch(RESOLVER), pytest.raises(ValueError, match="No OAuth app configured"):
            await yt._get_youtube_api_key(_runtime_context(None))

    async def test_agent_tool_without_oauth_app(self):
        with patch(RESOLVER), pytest.raises(ValueError, match="No OAuth app configured"):
            await yt._get_youtube_api_key(_runtime_context(MagicMock(oauth_app_id=None)))

    async def test_no_active_oauth_app(self):
        with patch(RESOLVER), pytest.raises(ValueError, match="No active YouTube OAuth app"):
            await yt._get_youtube_api_key(_runtime_context(MagicMock(oauth_app_id="app-1"), None))

    async def test_prefers_personal_token(self):
        oauth_app = MagicMock(id="app-1", api_token="enc-app")
        ctx = _runtime_context(MagicMock(oauth_app_id="app-1"), oauth_app)
        with (
            patch(RESOLVER) as resolver_cls,
            patch("src.services.agents.security.decrypt_value", side_effect=lambda v: f"dec:{v}"),
        ):
            resolver_cls.return_value.get_personal_token_record = AsyncMock(
                return_value=MagicMock(access_token="enc-user")
            )
            key = await yt._get_youtube_api_key(ctx)

        assert key == "dec:enc-user"
        resolver_cls.return_value.get_personal_token_record.assert_awaited_once_with("app-1", db=ctx.db_session)

    async def test_falls_back_to_app_token(self):
        oauth_app = MagicMock(id="app-1", api_token="enc-app")
        ctx = _runtime_context(MagicMock(oauth_app_id="app-1"), oauth_app)
        with (
            patch(RESOLVER) as resolver_cls,
            patch("src.services.agents.security.decrypt_value", side_effect=lambda v: f"dec:{v}"),
        ):
            resolver_cls.return_value.get_personal_token_record = AsyncMock(return_value=None)
            assert await yt._get_youtube_api_key(ctx) == "dec:enc-app"

    async def test_no_key_available(self):
        oauth_app = MagicMock(id="app-1", api_token=None)
        ctx = _runtime_context(MagicMock(oauth_app_id="app-1"), oauth_app)
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_personal_token_record = AsyncMock(return_value=MagicMock(access_token=None))
            with pytest.raises(ValueError, match="No YouTube API key available"):
                await yt._get_youtube_api_key(ctx)


class TestSearchVideos:
    async def test_requires_runtime_context(self):
        result = await yt.internal_youtube_search_videos("ai")
        assert result == {"success": False, "error": "Runtime context is required"}

    async def test_requires_query_or_channel(self):
        result = await yt.internal_youtube_search_videos("", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Either query or channel_id is required"}

    async def test_credential_error_is_returned(self):
        with patch(f"{MOD}._get_youtube_api_key", AsyncMock(side_effect=ValueError("no app"))):
            result = await yt.internal_youtube_search_videos("ai", runtime_context=MagicMock())
        assert result == {"success": False, "error": "no app"}

    async def test_success(self):
        payload = {
            "items": [
                {
                    "id": {"videoId": VID},
                    "snippet": {
                        "title": "AI news",
                        "channelTitle": "Chan",
                        "description": "d" * 300,
                        "publishedAt": "2025-01-01T00:00:00Z",
                        "thumbnails": {"medium": {"url": "https://img/1.jpg"}},
                    },
                },
                {"id": {}, "snippet": {}},
            ],
            "pageInfo": {"totalResults": 99},
        }
        cm, client = _http(_response(200, payload))
        with (
            patch(f"{MOD}._get_youtube_api_key", AsyncMock(return_value="KEY")),
            patch(f"{MOD}.httpx.AsyncClient", return_value=cm),
        ):
            result = await yt.internal_youtube_search_videos(
                "ai", channel_id="UC1", max_results=500, order="viewCount", runtime_context=MagicMock()
            )

        assert result["success"] is True
        assert result["count"] == 2
        assert result["total_results"] == 99
        first, second = result["videos"]
        assert first["url"] == f"https://www.youtube.com/watch?v={VID}"
        assert first["thumbnail_url"] == "https://img/1.jpg"
        assert len(first["description"]) == 200
        assert second["url"] == ""
        assert client.get.await_args.args[0] == f"{yt.YOUTUBE_API_BASE}/search"
        params = client.get.await_args.kwargs["params"]
        assert params["q"] == "ai"
        assert params["channelId"] == "UC1"
        assert params["maxResults"] == 50
        assert params["order"] == "viewCount"
        assert params["key"] == "KEY"
        assert params["publishedAfter"].endswith("Z")

    async def test_channel_only_omits_query(self):
        cm, client = _http(_response(200, {"items": []}))
        with (
            patch(f"{MOD}._get_youtube_api_key", AsyncMock(return_value="KEY")),
            patch(f"{MOD}.httpx.AsyncClient", return_value=cm),
        ):
            result = await yt.internal_youtube_search_videos(
                "", channel_id="UC1", max_results=0, runtime_context=MagicMock()
            )

        assert result == {"success": True, "videos": [], "count": 0, "total_results": 0}
        params = client.get.await_args.kwargs["params"]
        assert "q" not in params
        assert params["maxResults"] == 1

    async def test_bad_request(self):
        cm, _ = _http(_response(400, {"error": {"message": "invalid order"}}))
        with (
            patch(f"{MOD}._get_youtube_api_key", AsyncMock(return_value="KEY")),
            patch(f"{MOD}.httpx.AsyncClient", return_value=cm),
        ):
            result = await yt.internal_youtube_search_videos("ai", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Bad request: invalid order"}

    async def test_quota_exceeded(self):
        cm, _ = _http(_response(403))
        with (
            patch(f"{MOD}._get_youtube_api_key", AsyncMock(return_value="KEY")),
            patch(f"{MOD}.httpx.AsyncClient", return_value=cm),
        ):
            result = await yt.internal_youtube_search_videos("ai", runtime_context=MagicMock())
        assert result == {"success": False, "error": "YouTube API quota exceeded or invalid key"}

    async def test_timeout(self):
        cm, _ = _http(side_effect=httpx.TimeoutException("slow"))
        with (
            patch(f"{MOD}._get_youtube_api_key", AsyncMock(return_value="KEY")),
            patch(f"{MOD}.httpx.AsyncClient", return_value=cm),
        ):
            result = await yt.internal_youtube_search_videos("ai", runtime_context=MagicMock())
        assert result == {"success": False, "error": "YouTube API request timed out"}

    async def test_unexpected_error(self):
        response = _response(500)
        response.raise_for_status.side_effect = RuntimeError("server exploded")
        cm, _ = _http(response)
        with (
            patch(f"{MOD}._get_youtube_api_key", AsyncMock(return_value="KEY")),
            patch(f"{MOD}.httpx.AsyncClient", return_value=cm),
        ):
            result = await yt.internal_youtube_search_videos("ai", runtime_context=MagicMock())
        assert result == {"success": False, "error": "YouTube search failed: server exploded"}


class TestExtractVideoId:
    def test_unrecognised_input_returned_as_is(self):
        assert yt._extract_video_id("not a url") == "not a url"


class TestGetTranscript:
    async def test_defaults_to_english_and_formats_timestamps(self):
        transcript = _transcript()
        tlist = MagicMock()
        tlist.find_manually_created_transcript.return_value = transcript
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", return_value=tlist) as list_mock:
            result = await yt.internal_youtube_get_transcript(f"https://youtu.be/{VID}")

        list_mock.assert_called_once_with(VID)
        tlist.find_manually_created_transcript.assert_called_once_with(["en"])
        assert result["success"] is True
        assert result["language"] == "en"
        assert result["full_text"] == "Hello big world"
        assert result["word_count"] == 3
        assert [s["timestamp"] for s in result["segments"]] == ["00:00", "01:15"]

    async def test_falls_back_to_generated_transcript(self):
        transcript = _transcript(is_generated=True)
        tlist = MagicMock()
        tlist.find_manually_created_transcript.side_effect = _no_transcript()
        tlist.find_generated_transcript.side_effect = [_no_transcript(), transcript]
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", return_value=tlist):
            result = await yt.internal_youtube_get_transcript(VID, languages=["fr", "es"])

        assert result["success"] is True
        assert result["language"] == "es"
        assert result["is_generated"] is True
        assert tlist.find_manually_created_transcript.call_count == 2

    async def test_falls_back_to_any_available_and_translates(self):
        transcript = _transcript(language_code="de")
        translated = _transcript(language_code="en")
        transcript.translate.return_value = translated
        tlist = MagicMock()
        tlist.find_manually_created_transcript.side_effect = _no_transcript()
        tlist.find_generated_transcript.side_effect = _no_transcript()
        tlist.__iter__.return_value = iter([transcript])
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", return_value=tlist):
            result = await yt.internal_youtube_get_transcript(VID, translate_to="en")

        assert result["success"] is True
        assert result["language"] == "en"
        transcript.translate.assert_called_once_with("en")
        translated.fetch.assert_called_once()
        transcript.fetch.assert_not_called()

    async def test_translation_failure_keeps_original(self):
        transcript = _transcript(language_code="de")
        transcript.translate.side_effect = RuntimeError("not translatable")
        tlist = MagicMock()
        tlist.find_manually_created_transcript.return_value = transcript
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", return_value=tlist):
            result = await yt.internal_youtube_get_transcript(VID, languages=["de"], translate_to="en")

        assert result["success"] is True
        assert result["language"] == "de"
        transcript.fetch.assert_called_once()

    async def test_no_transcript_available(self):
        tlist = MagicMock()
        tlist.find_manually_created_transcript.side_effect = _no_transcript()
        tlist.find_generated_transcript.side_effect = _no_transcript()
        tlist.__iter__.side_effect = RuntimeError("iteration failed")
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", return_value=tlist):
            result = await yt.internal_youtube_get_transcript(VID)

        assert result == {"success": False, "error": "No transcript available for this video", "video_id": VID}

    async def test_transcripts_disabled(self):
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", side_effect=yt.TranscriptsDisabled(VID)):
            result = await yt.internal_youtube_get_transcript(VID)
        assert result == {"success": False, "error": "Transcripts are disabled for this video", "video_id": VID}

    async def test_video_unavailable(self):
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", side_effect=yt.VideoUnavailable(VID)):
            result = await yt.internal_youtube_get_transcript(VID)
        assert result == {"success": False, "error": "Video is unavailable", "video_id": VID}

    async def test_unexpected_error(self):
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", side_effect=RuntimeError("blocked")):
            result = await yt.internal_youtube_get_transcript(VID)
        assert result == {"success": False, "error": "blocked", "video_id": VID}


class TestListTranscriptLanguages:
    async def test_transcripts_disabled(self):
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", side_effect=yt.TranscriptsDisabled(VID)):
            result = await yt.internal_youtube_list_transcript_languages(VID)
        assert result == {"success": False, "error": "Transcripts are disabled for this video", "video_id": VID}

    async def test_video_unavailable(self):
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", side_effect=yt.VideoUnavailable(VID)):
            result = await yt.internal_youtube_list_transcript_languages(VID)
        assert result == {"success": False, "error": "Video is unavailable", "video_id": VID}

    async def test_unexpected_error(self):
        with patch.object(yt.YouTubeTranscriptApi, "list_transcripts", side_effect=RuntimeError("blocked")):
            result = await yt.internal_youtube_list_transcript_languages(VID)
        assert result == {"success": False, "error": "blocked", "video_id": VID}


class TestGetTranscriptSegment:
    async def test_propagates_transcript_failure(self):
        failure = {"success": False, "error": "Video is unavailable", "video_id": VID}
        with patch(f"{MOD}.internal_youtube_get_transcript", AsyncMock(return_value=failure)) as inner:
            result = await yt.internal_youtube_get_transcript_segment(VID, 0, 10, languages=["en"])

        assert result == failure
        inner.assert_awaited_once_with(video_id=VID, languages=["en"], config=None, runtime_context=None)

    async def test_unexpected_error(self):
        with patch(f"{MOD}.internal_youtube_get_transcript", AsyncMock(side_effect=RuntimeError("boom"))):
            result = await yt.internal_youtube_get_transcript_segment(VID, 0, 10)
        assert result == {"success": False, "error": "boom"}
