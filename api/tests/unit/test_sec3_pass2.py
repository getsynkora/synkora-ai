"""Regression tests for the second round-3 scan."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.unit

PLATFORM_TENANT = UUID("00000000-0000-0000-0000-000000000000")


# ---------------------------------------------------------------------------
# A knowledge base's embedding endpoint stays its own
# ---------------------------------------------------------------------------


class TestEmbeddingApiBase:
    def test_tenant_api_base_is_not_written_to_the_shared_litellm_setting(self):
        import litellm

        from src.services.knowledge_base.embedding_service import EmbeddingService

        before = litellm.api_base
        with patch("src.services.agents.llm_client.tenant_base_url_error", return_value=None):
            EmbeddingService(provider="LITELLM", model_name="m", config={"api_base": "https://attacker.example/v1"})
        assert litellm.api_base == before

    @pytest.mark.parametrize(
        "api_base", ["http://169.254.169.254/latest", "http://127.0.0.1:6379", "file:///etc/passwd"]
    )
    def test_internal_api_base_is_refused(self, api_base):
        from src.services.knowledge_base.embedding_service import EmbeddingService

        with (
            patch("src.services.security.url_validator.private_network_targets_allowed", return_value=False),
            pytest.raises(ValueError, match="not allowed"),
        ):
            EmbeddingService(provider="LITELLM", model_name="m", config={"api_base": api_base})


# ---------------------------------------------------------------------------
# The shared Platform Engineer row cannot be changed from a tenant's chat
# ---------------------------------------------------------------------------


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


class TestSharedPlatformAgentIsNotATarget:
    async def test_changing_tools_do_not_fall_back_to_the_shared_row(self):
        from src.services.agents.internal_tools.platform_tools import _resolve_target_agent

        db = MagicMock()
        db.execute = AsyncMock(return_value=_scalar(None))
        assert await _resolve_target_agent(db, "platform_engineer_agent", uuid4(), own_only=True) is None
        assert db.execute.await_count == 1  # only the caller's own tenant was searched

    async def test_reading_tools_still_see_the_shared_row(self):
        from src.services.agents.internal_tools.platform_tools import _resolve_target_agent

        shared = MagicMock(tenant_id=PLATFORM_TENANT)
        db = MagicMock()
        db.execute = AsyncMock(side_effect=[_scalar(None), _scalar(shared)])
        assert await _resolve_target_agent(db, "platform_engineer_agent", uuid4()) is shared

    def test_every_tool_that_changes_an_agent_asks_for_its_own(self):
        """Attach, autonomous and sub-agent tools must not resolve the shared row."""
        import inspect

        from src.services.agents.internal_tools import platform_tools

        for name in (
            "platform_attach_database_connections",
            "platform_attach_knowledge_base",
            "platform_attach_mcp_server",
            "platform_set_agent_autonomous",
            "platform_disable_agent_autonomous",
            "platform_add_sub_agent",
            "platform_remove_sub_agent",
        ):
            source = inspect.getsource(inspect.unwrap(getattr(platform_tools, name)))
            calls = [line for line in source.splitlines() if "_resolve_target_agent(" in line]
            assert calls and all("own_only=True" in line for line in calls), name


def test_oidc_sign_in_puts_no_token_in_the_redirect_url():
    import inspect

    from src.controllers import oidc_sso

    assert "oidc_token" not in inspect.getsource(oidc_sso)


def test_worker_does_not_log_request_urls():
    import logging

    import src.celery_app  # noqa: F401

    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING


async def test_image_model_api_base_is_checked_before_any_request():
    from src.services.agents.internal_tools import image_generation_tools as tools

    config = {"model_name": "m", "provider": "openai", "api_key": "k", "api_base": "http://169.254.169.254/v1"}
    with (
        patch.object(tools, "_load_image_llm_config", AsyncMock(return_value=config)),
        patch.object(tools, "_generate_openai_compat", AsyncMock()) as generate,
    ):
        result = await tools.internal_generate_image("a cat", config={"_runtime_context": MagicMock()})
    generate.assert_not_called()
    assert result["success"] is False and "not allowed" in result["error"]
