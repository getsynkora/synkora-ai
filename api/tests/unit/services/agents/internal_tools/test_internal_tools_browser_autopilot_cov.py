"""Coverage tests for browser_autopilot: TypeSafe decision building, field text generation and the run loop."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import browser_autopilot as ap

MOD = "src.services.agents.internal_tools.browser_autopilot"
TENANT = "11111111-1111-1111-1111-111111111111"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"


def _answer(choice, ids, confidence=0.9):
    probabilities = dict.fromkeys(ids, 0.0)
    probabilities[choice] = 1.0
    return {"choice": choice, "probabilities": probabilities, "confidence": confidence}


def _click(node, label="Submit"):
    return {"node": node, "kind": "click", "id": f"e{node}", "label": label, "role": "button", "value": ""}


def _fill(node, label="Email"):
    return {"node": node, "kind": "fill", "id": f"e{node}", "label": label, "role": "textbox", "value": ""}


def _upload(node, label="Resume"):
    return {"node": node, "kind": "upload", "id": f"e{node}", "label": label, "role": "file", "value": ""}


WAIT = {"kind": "wait", "id": "wait", "label": "Wait for the page"}


def _page(actions=None, **extra):
    return {"actions": actions or [], "url": "https://e.com", "title": "Title", "text": "Body", **extra}


def _snap(fingerprint="f0", url="https://e.com/0", **extra):
    return {
        "success": True,
        "actions": [],
        "url": url,
        "title": f"T {fingerprint}",
        "text": f"text {fingerprint}",
        "fingerprint": fingerprint,
        "page_key": "pk",
        "guards": {"g": 1},
        "marker": "m",
        "frame_data": [],
        **extra,
    }


def _decision(operation, action=None, target=None, confidence=0.8):
    return {"operation": operation, "target": target, "action": action, "confidence": confidence}


class TestScraperAccessor:
    def test_returns_shared_client(self):
        sentinel = object()
        with patch("src.core.scraper_client.get_scraper_client", return_value=sentinel):
            assert ap._scraper() is sentinel


class TestChoose:
    async def test_click_target_resolved_in_one_request(self):
        page = _page([_click(1, "Search"), _click(2, "Cancel"), WAIT])
        operations = ["CLICK", "WAIT", "DONE", "BLOCKED"]
        typesafe = MagicMock()
        typesafe.evaluate = AsyncMock(
            return_value={
                "answers": {
                    "operation": _answer("CLICK", operations, confidence=0.7),
                    "click_target": _answer("2", ["1", "2"]),
                }
            }
        )
        history = [{"action": f"a{i}", "kind": "click", "text": None, "page_changed": True, "x": 1} for i in range(12)]

        decision = await ap.choose(typesafe, page, "find things", history)

        assert decision == {"operation": "CLICK", "target": "2", "action": page["actions"][1], "confidence": 0.7}
        sent = typesafe.evaluate.await_args.kwargs
        assert set(sent["questions"]) == {"operation", "click_target"}
        assert set(sent["questions"]["operation"]["criteria"]) == set(operations)
        assert sent["questions"]["operation"]["criteria"]["WAIT"] == "Wait for the page"
        assert sent["questions"]["click_target"]["criteria"]["1"]["element"] == "[1] Search"
        assert sent["questions"]["click_target"]["criteria"]["1"]["role"] == "button"
        assert sent["state"]["page"] == {"url": "https://e.com", "title": "Title", "text": "Body"}
        assert len(sent["state"]["recent_actions"]) == 10
        assert sent["state"]["recent_actions"][-1] == {
            "action": "a11",
            "kind": "click",
            "text": None,
            "page_changed": True,
        }

    async def test_control_operation(self):
        page = _page([_click(1), WAIT])
        typesafe = MagicMock()
        typesafe.evaluate = AsyncMock(
            return_value={"answers": {"operation": _answer("WAIT", ["CLICK", "WAIT", "DONE", "BLOCKED"])}}
        )
        decision = await ap.choose(typesafe, page, "goal", [])
        assert decision["operation"] == "WAIT"
        assert decision["action"] is WAIT
        assert decision["target"] is None

    async def test_done_has_no_action(self):
        typesafe = MagicMock()
        typesafe.evaluate = AsyncMock(return_value={"answers": {"operation": _answer("DONE", ["DONE", "BLOCKED"])}})
        decision = await ap.choose(typesafe, _page(), "goal", [])
        assert decision == {"operation": "DONE", "target": None, "action": None, "confidence": 0.9}

    async def test_typesafe_error_raises(self):
        typesafe = MagicMock()
        typesafe.evaluate = AsyncMock(return_value={"error": "quota exceeded"})
        with pytest.raises(RuntimeError, match="TypeSafe decision failed: quota exceeded"):
            await ap.choose(typesafe, _page(), "goal", [])

    async def test_missing_target_answer_rejected(self):
        typesafe = MagicMock()
        typesafe.evaluate = AsyncMock(
            return_value={"answers": {"operation": _answer("CLICK", ["CLICK", "DONE", "BLOCKED"])}}
        )
        with pytest.raises(ValueError, match="Invalid TypeSafe response"):
            await ap.choose(typesafe, _page([_click(1)]), "goal", [])


class TestTextLlmFactory:
    def _context(self, row, agent_id=None):
        result = MagicMock()
        result.scalar_one_or_none.return_value = row
        db = MagicMock()
        db.execute = AsyncMock(return_value=result)
        return SimpleNamespace(db_session=db, agent_id=agent_id or str(uuid.uuid4()))

    async def test_requires_agent_id(self):
        ctx = SimpleNamespace(db_session=MagicMock(), agent_id=None)
        factory = await ap._make_text_llm_factory(ctx)
        with pytest.raises(ValueError, match="No agent context"):
            await factory()

    async def test_requires_default_llm_config(self):
        ctx = self._context(None)
        factory = await ap._make_text_llm_factory(ctx)
        with pytest.raises(ValueError, match="no default LLM configured"):
            await factory()
        ctx.db_session.execute.assert_awaited_once()

    async def test_builds_client_with_capped_tokens(self):
        row = SimpleNamespace(
            provider="openai", model_name="gpt-4o-mini", max_tokens=4096, api_key="enc", api_base="https://api"
        )
        ctx = self._context(row)
        factory = await ap._make_text_llm_factory(ctx)
        with (
            patch("src.services.agents.llm_client.MultiProviderLLMClient") as client_cls,
            patch("src.services.agents.security.decrypt_value", return_value="plain") as decrypt,
        ):
            client, max_tokens = await factory()
        assert client is client_cls.return_value
        assert max_tokens == 512
        decrypt.assert_called_once_with("enc")
        model_config = client_cls.call_args.kwargs["config"]
        assert model_config.provider == "openai"
        assert model_config.model_name == "gpt-4o-mini"
        assert model_config.max_tokens == 512
        assert model_config.api_key == "plain"
        assert model_config.api_base == "https://api"

    async def test_missing_api_key_and_default_tokens(self):
        row = SimpleNamespace(provider="gemini", model_name="flash", max_tokens=None, api_key=None, api_base=None)
        factory = await ap._make_text_llm_factory(self._context(row))
        with (
            patch("src.services.agents.llm_client.MultiProviderLLMClient") as client_cls,
            patch("src.services.agents.security.decrypt_value") as decrypt,
        ):
            _, max_tokens = await factory()
        assert max_tokens == 512
        decrypt.assert_not_called()
        assert client_cls.call_args.kwargs["config"].api_key == ""

    async def test_smaller_configured_token_limit_is_kept(self):
        row = SimpleNamespace(provider="gemini", model_name="flash", max_tokens=128, api_key=None, api_base=None)
        factory = await ap._make_text_llm_factory(self._context(row))
        with patch("src.services.agents.llm_client.MultiProviderLLMClient"):
            _, max_tokens = await factory()
        assert max_tokens == 128


class TestGenerateFieldText:
    async def _run(self, raw, history=None):
        client = MagicMock()
        client.generate_content = AsyncMock(return_value=raw)
        factory = AsyncMock(return_value=(client, 64))
        value = await ap.generate_field_text(
            factory, "log in as amy", {"label": "Email", "role": "textbox", "value": ""}, _page(), history or []
        )
        return value, client

    async def test_plain_json(self):
        value, client = await self._run('{"text": "amy@example.com"}', history=[{"action": "Click", "text": None}])
        assert value == "amy@example.com"
        prompt = client.generate_content.await_args.args[0]
        assert "Goal: log in as amy" in prompt
        assert '"label": "Email"' in prompt
        assert "Page title: Title" in prompt
        assert client.generate_content.await_args.kwargs == {"max_tokens": 64}

    async def test_fenced_json(self):
        value, _ = await self._run('```json\n{"text": "amy"}\n```')
        assert value == "amy"

    async def test_fence_without_newline(self):
        value, _ = await self._run('```{"text": "amy"}```')
        assert value == "amy"

    async def test_explicit_null(self):
        value, _ = await self._run('{"text": null}')
        assert value is None

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", None, "not json", '{"text": 5}', '{"text": "a", "extra": 1}', '["text"]', '{"value": "a"}'],
    )
    async def test_unusable_output_returns_none(self, raw):
        value, _ = await self._run(raw)
        assert value is None


class TestReadWorkspaceFilesCompute:
    def _ctx(self, compute):
        return SimpleNamespace(tenant_id=TENANT, compute_session=compute)

    async def test_reads_via_compute_session(self):
        compute = SimpleNamespace(base_path="/remote/ws", read_file_bytes=AsyncMock(return_value=b"abc"))
        files = await ap._read_workspace_files(["docs/cv.pdf"], self._ctx(compute), None)
        assert files == [{"name": "cv.pdf", "mime_type": "application/pdf", "content_base64": "YWJj"}]
        compute.read_file_bytes.assert_awaited_once_with("/remote/ws/docs/cv.pdf")

    async def test_compute_without_binary_reads(self):
        compute = SimpleNamespace(base_path="/remote/ws")
        with pytest.raises(ValueError, match="does not support binary uploads"):
            await ap._read_workspace_files(["a.txt"], self._ctx(compute), None)

    async def test_unreadable_file(self):
        compute = SimpleNamespace(base_path="/remote/ws", read_file_bytes=AsyncMock(return_value=None))
        with pytest.raises(ValueError, match="could not be read: a.txt"):
            await ap._read_workspace_files(["a.txt"], self._ctx(compute), None)

    async def test_total_size_limit(self):
        compute = SimpleNamespace(base_path="/remote/ws", read_file_bytes=AsyncMock(return_value=b"123456"))
        with (
            patch("src.services.security.workspace_files.MAX_UPLOAD_BYTES", 10),
            pytest.raises(ValueError, match="Total upload exceeds"),
        ):
            await ap._read_workspace_files(["a.txt", "b.txt"], self._ctx(compute), None)


class TestGetTypesafeClient:
    async def test_no_runtime_context(self):
        assert await ap._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value=None)
        with patch(RESOLVER, return_value=resolver):
            assert await ap._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value={"api_key": "k"})
        with (
            patch(RESOLVER, return_value=resolver),
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            assert await ap._get_typesafe_client(MagicMock()) == "client"
        make.assert_called_once_with({"api_key": "k"})


@pytest.fixture
def env():
    """Patch every collaborator of internal_browser_autopilot; returns a namespace of the mocks."""
    scraper = MagicMock()
    scraper.browser_navigate = AsyncMock(return_value={"success": True})
    scraper.browser_handle_dialog = AsyncMock(return_value={"success": True})
    scraper.browser_list_pages = AsyncMock(return_value={"success": True, "pages": [{"id": "p1"}]})
    scraper.browser_fast_snapshot = AsyncMock(return_value=_snap())
    scraper.browser_fast_act = AsyncMock(return_value={"success": True})
    factory = AsyncMock()
    with (
        patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=MagicMock())) as get_typesafe,
        patch(f"{MOD}._scraper", return_value=scraper),
        patch(f"{MOD}._make_text_llm_factory", AsyncMock(return_value=factory)),
        patch(f"{MOD}.choose", new_callable=AsyncMock) as choose,
        patch(f"{MOD}.generate_field_text", new_callable=AsyncMock) as gen_text,
        patch(f"{MOD}._read_workspace_files", new_callable=AsyncMock) as read_files,
    ):
        yield SimpleNamespace(
            scraper=scraper,
            choose=choose,
            gen_text=gen_text,
            read_files=read_files,
            get_typesafe=get_typesafe,
            factory=factory,
        )


class TestAutopilotSetup:
    async def test_typesafe_not_configured(self, env):
        env.get_typesafe.return_value = None
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is False
        assert "TypeSafe AI is not configured" in result["error"]
        env.scraper.browser_fast_snapshot.assert_not_called()

    async def test_unreadable_upload_files(self, env):
        env.read_files.side_effect = ValueError("Invalid workspace path")
        result = await ap.internal_browser_autopilot("goal", file_paths=["../x"])
        assert result == {"success": False, "error": "Could not read file_paths: Invalid workspace path"}
        env.scraper.browser_navigate.assert_not_called()

    async def test_navigation_failure(self, env):
        env.scraper.browser_navigate.return_value = {"success": False, "error": "DNS"}
        result = await ap.internal_browser_autopilot("goal", url="https://e.com", session_id="s1")
        assert result == {"success": False, "error": "Navigation failed: DNS"}
        env.scraper.browser_navigate.assert_awaited_once_with(url="https://e.com", session_id="s1", page_id=None)

    async def test_initial_snapshot_failure_and_dialog_arming_is_best_effort(self, env):
        env.scraper.browser_handle_dialog.side_effect = RuntimeError("unsupported")
        env.scraper.browser_list_pages.return_value = {"success": False}
        env.scraper.browser_fast_snapshot.return_value = {"success": False, "error": "no page"}
        result = await ap.internal_browser_autopilot("goal")
        assert result == {"success": False, "error": "Snapshot failed: no page", "history": []}
        env.choose.assert_not_called()


class TestAutopilotLoop:
    async def test_done_immediately(self, env):
        env.choose.return_value = _decision("DONE", confidence=0.95)
        result = await ap.internal_browser_autopilot("read the page", url="https://e.com")
        assert result["success"] is True
        assert result["status"] == "done"
        assert result["steps"] == 0
        assert result["confidence"] == 0.95
        assert result["history"] == []
        assert result["final_url"] == "https://e.com/0"
        assert result["pages_seen"] == [{"url": "https://e.com/0", "title": "T f0", "text": "text f0"}]
        assert result["page_title"] == "T f0"
        env.scraper.browser_handle_dialog.assert_awaited_once_with(
            session_id="default", page_id=None, action="accept", persistent=True
        )

    async def test_blocked(self, env):
        env.choose.return_value = _decision("BLOCKED")
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is True
        assert result["status"] == "blocked"

    async def test_decision_error(self, env):
        env.choose.side_effect = ValueError("Invalid TypeSafe response; no action executed.")
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is False
        assert result["error"] == "Invalid TypeSafe response; no action executed."
        assert len(result["pages_seen"]) == 1
        assert result["page_text"] == "text f0"

    async def test_operation_without_action(self, env):
        env.choose.return_value = _decision("CLICK", action=None)
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is False
        assert result["error"] == "No action available for operation CLICK"
        env.scraper.browser_fast_act.assert_not_called()

    async def test_fill_then_done(self, env):
        action = _fill(1)
        env.choose.side_effect = [_decision("TYPE_TEXT", action, "1", 0.6), _decision("DONE")]
        env.gen_text.return_value = "amy@example.com"
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), _snap("f1", url="https://e.com/1")]

        result = await ap.internal_browser_autopilot("sign up", session_id="s1", page_id="p1")

        assert result["status"] == "done"
        assert result["steps"] == 1
        assert result["history"] == [
            {
                "step": 1,
                "action": "Email",
                "kind": "fill",
                "text": "amy@example.com",
                "confidence": 0.6,
                "page_changed": True,
                "switched_to_new_tab": False,
                "url": "https://e.com/1",
            }
        ]
        assert [p["url"] for p in result["pages_seen"]] == ["https://e.com/0", "https://e.com/1"]
        env.scraper.browser_fast_act.assert_awaited_once_with(
            action=action,
            session_id="s1",
            page_id="p1",
            text="amy@example.com",
            page_key="pk",
            guards={"g": 1},
            marker="m",
            frame_data=[],
            files=None,
        )
        assert env.gen_text.await_args.args[:3] == (env.factory, "sign up", action)
        # A fill does not open tabs, so pages are only listed once up front.
        assert env.scraper.browser_list_pages.await_count == 1

    async def test_text_generation_failure_sends_no_text(self, env):
        env.choose.side_effect = [_decision("TYPE_TEXT", _fill(1), "1"), _decision("DONE")]
        env.gen_text.side_effect = RuntimeError("llm down")
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), _snap("f1")]
        result = await ap.internal_browser_autopilot("goal")
        assert result["status"] == "done"
        assert env.scraper.browser_fast_act.await_args.kwargs["text"] is None
        assert result["history"][0]["text"] is None

    async def test_upload_without_files(self, env):
        env.choose.return_value = _decision("UPLOAD_FILE", _upload(1), "1")
        result = await ap.internal_browser_autopilot("attach resume")
        assert result["success"] is False
        assert "no file_paths were supplied" in result["error"]
        env.scraper.browser_fast_act.assert_not_called()

    async def test_upload_sends_files(self, env):
        files = [{"name": "cv.pdf", "mime_type": "application/pdf", "content_base64": "YQ=="}]
        env.read_files.return_value = files
        env.choose.side_effect = [_decision("UPLOAD_FILE", _upload(1), "1"), _decision("DONE")]
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), _snap("f1")]
        ctx, config = MagicMock(), {"workspace_path": "/ws"}
        result = await ap.internal_browser_autopilot(
            "attach resume", file_paths=["cv.pdf"], runtime_context=ctx, config=config
        )
        assert result["status"] == "done"
        env.read_files.assert_awaited_once_with(["cv.pdf"], ctx, config)
        assert env.scraper.browser_fast_act.await_args.kwargs["files"] == files
        env.gen_text.assert_not_called()

    async def test_act_failure(self, env):
        env.choose.return_value = _decision("CLICK", _click(1), "1")
        env.scraper.browser_fast_act.return_value = {"success": False, "error": "element detached"}
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is False
        assert result["error"] == "element detached"
        assert result["history"] == []

    async def test_stale_page_is_reobserved_without_consuming_budget(self, env):
        env.choose.side_effect = [
            _decision("CLICK", _click(1), "1"),
            _decision("CLICK", _click(1), "1"),
            _decision("DONE"),
        ]
        env.scraper.browser_fast_act.side_effect = [{"stale": True}, {"success": True}]
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), _snap("f1"), _snap("f2")]
        result = await ap.internal_browser_autopilot("goal", max_steps=1)
        assert result["status"] == "max_steps"
        assert result["steps"] == 1
        assert len(result["history"]) == 1
        assert env.scraper.browser_fast_act.await_count == 2

    async def test_page_that_never_settles(self, env):
        env.choose.return_value = _decision("CLICK", _click(1), "1")
        env.scraper.browser_fast_act.return_value = {"stale": True}
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is False
        assert result["error"] == "Page kept changing before any decision could be executed."
        assert env.scraper.browser_fast_act.await_count == ap._MAX_STALE_RETRIES + 1
        assert result["history"] == []

    async def test_snapshot_failure_after_stale(self, env):
        env.choose.return_value = _decision("CLICK", _click(1), "1")
        env.scraper.browser_fast_act.return_value = {"stale": True}
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), {"success": False, "error": "closed"}]
        result = await ap.internal_browser_autopilot("goal")
        assert result == {"success": False, "error": "Snapshot failed: closed", "history": []}

    async def test_snapshot_failure_after_action(self, env):
        env.choose.return_value = _decision("CLICK", _click(1), "1")
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), {"success": False, "error": "crashed"}]
        result = await ap.internal_browser_autopilot("goal")
        assert result == {"success": False, "error": "Snapshot failed: crashed", "history": []}

    async def test_click_opening_new_tab_is_followed(self, env):
        env.choose.side_effect = [_decision("CLICK", _click(1, "Open listing"), "1"), _decision("DONE")]
        env.scraper.browser_list_pages.side_effect = [
            {"success": True, "pages": [{"id": "p1"}]},
            {"success": True, "pages": [{"id": "p1"}, {"id": "p3"}, {"id": "p2"}]},
        ]
        # Same fingerprint on purpose: switching tabs alone must count as a page change.
        env.scraper.browser_fast_snapshot.side_effect = [_snap("f0"), _snap("f0", url="https://e.com/listing")]

        result = await ap.internal_browser_autopilot("open the first listing", session_id="s1", page_id="p1")

        assert result["status"] == "done"
        assert result["history"][0]["switched_to_new_tab"] is True
        assert result["history"][0]["page_changed"] is True
        assert result["final_url"] == "https://e.com/listing"
        assert env.scraper.browser_fast_snapshot.await_args_list[-1].kwargs == {"session_id": "s1", "page_id": "p2"}
        assert [p["url"] for p in result["pages_seen"]] == ["https://e.com/0", "https://e.com/listing"]

    async def test_stalled_after_three_ineffective_actions(self, env):
        env.choose.return_value = _decision("CLICK", _click(1), "1")
        result = await ap.internal_browser_autopilot("goal")
        assert result["success"] is False
        assert result["status"] == "blocked"
        assert result["steps"] == 3
        assert result["reason"].startswith("Stalled")
        assert [h["page_changed"] for h in result["history"]] == [False, False, False]
        assert len(result["pages_seen"]) == 1

    async def test_waiting_is_not_treated_as_a_stall(self, env):
        env.choose.return_value = _decision("WAIT", WAIT)
        result = await ap.internal_browser_autopilot("goal", max_steps=4)
        assert result["status"] == "max_steps"
        assert result["steps"] == 4
        assert all(h["kind"] == "wait" for h in result["history"])

    async def test_step_budget_is_clamped_to_at_least_one(self, env):
        env.choose.return_value = _decision("CLICK", _click(1), "1")
        result = await ap.internal_browser_autopilot("goal", max_steps=0)
        assert result["status"] == "max_steps"
        assert result["steps"] == 1
