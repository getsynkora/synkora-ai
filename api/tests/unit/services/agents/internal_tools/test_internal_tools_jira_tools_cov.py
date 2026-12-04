"""Coverage tests for Jira internal tools (error paths and helpers)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import jira_tools as jt

RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
NO_CTX = "No runtime context available"


class TestTypesafeClient:
    async def test_no_runtime_context(self):
        assert await jt._get_typesafe_client(None) is None

    async def test_builds_client(self):
        with (
            patch(RESOLVER) as resolver,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value={"k": "v"})
            assert await jt._get_typesafe_client(MagicMock()) == "client"
        make.assert_called_once_with({"k": "v"})

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await jt._get_typesafe_client(MagicMock()) is None

    async def test_error_returns_none(self):
        with patch(RESOLVER, side_effect=RuntimeError("boom")):
            assert await jt._get_typesafe_client(MagicMock()) is None


class TestAgileRequestValidation:
    async def test_oauth_requires_cloud_id_and_token(self):
        with pytest.raises(ValueError, match="OAuth requires cloud_id and access_token"):
            await jt._make_jira_agile_request("GET", "/board", {"auth_type": "oauth", "cloud_id": "c"})

    async def test_basic_requires_all_fields(self):
        with pytest.raises(ValueError, match="Basic auth requires domain, email, and api_token"):
            await jt._make_jira_agile_request("GET", "/board", {"domain": "acme"})


class TestErrorPathsWithoutRuntimeContext:
    """Every tool must report a failure dict (not raise) when credentials cannot be resolved."""

    @pytest.mark.parametrize(
        ("func", "args"),
        [
            (jt.internal_search_jira_issues, ("project = X",)),
            (jt.internal_update_jira_issue, ("X-1", {"summary": "s"})),
            (jt.internal_transition_jira_issue, ("X-1", "31")),
            (jt.internal_get_jira_project, ("X",)),
            (jt.internal_create_jira_issue, ("X", "Summary")),
            (jt.internal_get_jira_boards, ()),
            (jt.internal_get_jira_sprints, (1,)),
            (jt.internal_get_sprint_issues, (1,)),
            (jt.internal_start_jira_sprint, (1,)),
            (jt.internal_close_jira_sprint, (1,)),
            (jt.internal_get_jira_users, ("X",)),
        ],
    )
    async def test_returns_error_dict(self, func, args):
        result = await func(*args, runtime_context=None)
        assert result["success"] is False
        assert NO_CTX in result["error"]
