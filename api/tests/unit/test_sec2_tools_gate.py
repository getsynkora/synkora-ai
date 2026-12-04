"""Smart-mode approval gate: every mutating tool is gated, read-only tools are not."""

import logging

import pytest

from src.services.agents import adk_tools
from src.services.agents.adk_tools import _ACTION_TOOL_NAMES, _NON_ACTION_TOOL_NAMES, is_action_tool


@pytest.fixture(scope="module")
def registry():
    logging.disable(logging.CRITICAL)
    try:
        return adk_tools.get_tool_registry()
    finally:
        logging.disable(logging.NOTSET)


def test_every_listed_name_is_a_registered_tool(registry):
    unknown = sorted((_ACTION_TOOL_NAMES | _NON_ACTION_TOOL_NAMES) - set(registry.tools))
    assert unknown == []


MUTATING = [
    "internal_run_command",
    "internal_send_email",
    "internal_send_bulk_emails",
    "internal_gmail_send_email",
    "internal_gmail_send_draft",
    "internal_gmail_reply",
    "internal_gmail_forward",
    "internal_gmail_bulk_delete",
    "internal_gmail_delete_email",
    "internal_gmail_empty_trash",
    "internal_google_drive_share_file",
    "internal_google_drive_remove_permission",
    "internal_google_drive_delete_file",
    "internal_google_drive_upload_file",
    "internal_s3_delete_file",
    "internal_send_push_notification",
    "internal_linkedin_post_text",
    "internal_linkedin_post_with_image",
    "internal_linkedin_post_to_page",
    "internal_linkedin_share_url",
    "internal_twitter_post_tweet",
    "internal_twitter_delete_tweet",
    "internal_github_update_pr",
    "internal_github_close_pr",
    "internal_github_merge_pr",
    "internal_github_delete_comment",
    "internal_github_post_issue_comment",
    "internal_create_github_repository",
    "internal_deploy_blog_to_github",
    "internal_enable_github_pages",
    "internal_gitlab_merge_mr",
    "internal_gitlab_create_file",
    "internal_gitlab_update_file",
    "internal_create_jira_issue",
    "internal_update_jira_issue",
    "internal_add_jira_comment",
    "internal_transition_jira_issue",
    "internal_create_clickup_task",
    "internal_update_clickup_task",
    "internal_create_zendesk_ticket",
    "internal_update_zendesk_ticket",
    "internal_1password_create_item",
    "internal_1password_update_item",
    "internal_1password_delete_item",
    "internal_1password_read_secret",
    "internal_browser_click",
    "internal_browser_fill_form",
    "internal_browser_evaluate",
    "internal_browser_set_proxy",
    "internal_query_database",
    "spawn_agent",
]

READ_ONLY = [
    "internal_gmail_list_emails",
    "internal_gmail_get_email",
    "internal_gmail_search_emails",
    "internal_google_drive_list_files",
    "internal_google_drive_get_file",
    "internal_google_drive_search_files",
    "internal_google_sheets_read_range",
    "internal_s3_list_files",
    "internal_s3_get_file_metadata",
    "internal_read_file",
    "internal_list_directory",
    "internal_search_files",
    "internal_web_fetch",
    "web_search",
    "internal_fetch_rss_feed",
    "internal_github_get_pr_details",
    "internal_github_list_issues",
    "internal_github_search_code",
    "internal_github_get_commits",
    "internal_git_get_commit_history",
    "internal_gitlab_list_merge_requests",
    "internal_gitlab_get_merge_request",
    "internal_get_jira_issue",
    "internal_search_jira_issues",
    "internal_get_clickup_task",
    "internal_search_zendesk_tickets",
    "internal_linkedin_get_posts",
    "internal_twitter_search_tweets",
    "internal_slack_read_channel_messages",
    "internal_slack_list_channels",
    "internal_1password_list_items",
    "internal_browser_navigate",
    "internal_browser_screenshot",
    "internal_browser_close_session",
    "internal_list_scheduled_tasks",
    "internal_request_user_input",
    "escalate_to_human",
]


@pytest.mark.parametrize("name", MUTATING)
def test_mutating_tools_are_gated(registry, name):
    assert name in registry.tools, f"{name} is not a registered tool"
    assert is_action_tool(name, registry.tools[name])


@pytest.mark.parametrize("name", READ_ONLY)
def test_read_only_tools_stay_usable(registry, name):
    assert name in registry.tools, f"{name} is not a registered tool"
    assert not is_action_tool(name, registry.tools[name])


def test_unlisted_and_mcp_tools_are_classified_by_name():
    assert is_action_tool("platform_delete_agent_channel", {})
    assert is_action_tool("crm-server_create_contact", None)
    assert is_action_tool("anything", {"tool_category": "action"})
    assert not is_action_tool("crm-server_list_contacts", None)
    assert not is_action_tool("internal_create_thing", {"tool_category": "read"})


@pytest.mark.asyncio
async def test_smart_mode_gate_uses_the_classifier():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    ctx = SimpleNamespace(shared_state={"approval_config": {"require_approval": True, "approval_mode": "smart"}})
    # Read-only tool: allowed without touching Redis.
    with patch("src.config.redis.get_redis_async", side_effect=AssertionError("gate should not run")):
        assert await adk_tools._check_approval_gate("internal_gmail_list_emails", {}, {}, ctx) is None

    # Mutating tool with a pre-approved token: reaches the token check.
    redis = SimpleNamespace(get=AsyncMock(return_value=b"1"), delete=AsyncMock())
    with patch("src.config.redis.get_redis_async", return_value=redis):
        assert await adk_tools._check_approval_gate("internal_run_command", {}, {"command": "ls"}, ctx) is None
    redis.get.assert_awaited_once()
