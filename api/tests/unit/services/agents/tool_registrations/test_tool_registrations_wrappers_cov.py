"""Delegation tests for the thin ``*_wrapper`` closures created by the tool registries.

Every registry registers wrappers whose only job is to pull ``_runtime_context`` out of the
tool config and forward the LLM-supplied arguments to the real ``internal_*`` tool function.
These tests register each registry against a recording registry, swap the underlying tool
function for a mock, invoke every wrapper with arguments built from its own JSON schema and
check that the call is forwarded (runtime context + arguments) and the tool result returned.
"""

import importlib
import inspect
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

_PKG = "src.services.agents.tool_registrations"

# registry module -> names of tools whose wrappers contain real logic and are tested elsewhere
_REGISTRIES: dict[str, set[str]] = {
    "aws_tools_registry": set(),
    "azure_tools_registry": set(),
    "blog_site_tools_registry": set(),
    "browser_tools_registry": set(),
    "clickup_tools_registry": set(),
    "digitalocean_tools_registry": set(),
    "document_tools_registry": set(),
    "email_tools_registry": set(),
    "followup_tools_registry": set(),
    "gcp_tools_registry": set(),
    "git_commit_tools_registry": set(),
    "github_comment_tools_registry": set(),
    "github_issue_tools_registry": set(),
    "github_pr_management_tools_registry": set(),
    "github_repo_tools_registry": set(),
    "gitlab_tools_registry": set(),
    "gmail_tools_registry": set(),
    "google_calendar_tools_registry": set(),
    "google_drive_tools_registry": set(),
    "hackernews_tools_registry": set(),
    "jira_tools_registry": set(),
    "linkedin_tools_registry": set(),
    "mailisk_tools_registry": set(),
    "onepassword_tools_registry": set(),
    "platform_tools_registry": set(),
    "pr_review_tools_registry": set(),
    "recall_tools_registry": set(),
    "role_tools_registry": set(),
    "slack_tools_registry": set(),
    "speckit_tools_registry": set(),
    "storage_tools_registry": set(),
    "tutorial_tools_registry": set(),
    "twitter_tools_registry": set(),
    "typesafe_tools_registry": set(),
    "youtube_tools_registry": set(),
    "zendesk_tools_registry": set(),
    "zoho_crm_tools_registry": set(),
    "zoom_tools_registry": set(),
}


def _sample_value(name: str, schema: dict[str, Any]) -> Any:
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = kind[0]
    if kind == "integer":
        return 7
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "array":
        return [f"{name}-item"]
    if kind == "object":
        return {"key": f"{name}-value"}
    return f"{name}-value"


def _register(module_name: str):
    module = importlib.import_module(f"{_PKG}.{module_name}")
    register_fns = [
        fn
        for name, fn in vars(module).items()
        if name.startswith("register_") and inspect.isfunction(fn) and fn.__module__ == module.__name__
    ]
    assert len(register_fns) == 1, f"expected exactly one register_* function in {module_name}"
    registry = MagicMock()
    register_fns[0](registry)
    tools = {}
    for call in registry.register_tool.call_args_list:
        tools[call.kwargs["name"]] = call.kwargs
    return module, tools


def _is_external_tool_fn(value: Any, module) -> bool:
    return inspect.isfunction(value) and value.__module__ != module.__name__ and value.__module__.startswith("src.")


def _mock_for(fn, sentinel) -> MagicMock:
    if inspect.iscoroutinefunction(fn):
        return AsyncMock(return_value=sentinel, name=fn.__name__)
    return MagicMock(return_value=sentinel, name=fn.__name__)


def _patch_delegates(wrapper, module, monkeypatch, sentinel) -> list[MagicMock]:
    """Replace the tool functions a wrapper delegates to (closure cells or module globals) with mocks."""
    mocks = []
    for cell in wrapper.__closure__ or ():
        try:
            value = cell.cell_contents
        except ValueError:  # empty cell
            continue
        if _is_external_tool_fn(value, module):
            mock = _mock_for(value, sentinel)
            cell.cell_contents = mock
            mocks.append(mock)
    for name in wrapper.__code__.co_names:
        value = vars(module).get(name)
        if _is_external_tool_fn(value, module):
            mock = _mock_for(value, sentinel)
            monkeypatch.setattr(module, name, mock)
            mocks.append(mock)
    return mocks


@pytest.mark.parametrize("module_name", sorted(_REGISTRIES))
async def test_wrappers_forward_runtime_context_and_arguments(module_name, monkeypatch):
    module, tools = _register(module_name)
    assert tools, f"{module_name} registered no tools"
    skipped = _REGISTRIES[module_name]
    assert skipped <= set(tools), "stale skip list"

    checked = 0
    for tool_name, spec in tools.items():
        if tool_name in skipped:
            continue
        wrapper = spec["function"]
        sentinel = {"success": True, "tool": tool_name}
        mocks = _patch_delegates(wrapper, module, monkeypatch, sentinel)
        assert mocks, f"{tool_name}: wrapper does not delegate to an internal tool function"

        runtime_context = SimpleNamespace(
            tenant_id=uuid.UUID(int=1),
            conversation_id=uuid.UUID(int=2),
            agent_id=uuid.UUID(int=3),
            user_id=uuid.UUID(int=4),
            agent=SimpleNamespace(agent_metadata={"voice_meetings_config": {"meeting_bot": {"enabled": True}}}),
        )
        properties = spec["parameters"].get("properties", {})
        sample = {name: _sample_value(name, schema) for name, schema in properties.items()}
        config = {"_runtime_context": runtime_context}

        result = wrapper(config=config, **sample)
        if inspect.isawaitable(result):
            result = await result

        called = [m for m in mocks if m.call_count]
        assert len(called) == 1, f"{tool_name}: expected exactly one delegate call, got {len(called)}"
        delegate = called[0]
        assert delegate.call_count == 1, tool_name
        assert result is sentinel, f"{tool_name}: wrapper must return the tool result unchanged"

        forwarded = delegate.call_args.kwargs
        if "runtime_context" in forwarded:
            assert forwarded["runtime_context"] is runtime_context, tool_name
        if "config" in forwarded:
            assert forwarded["config"] is config, tool_name
        for name, value in sample.items():
            if name not in forwarded:
                continue
            if name == "session_id" and hasattr(module, "_resolve_session_id"):
                # browser sessions are never forwarded raw: the label is scoped to the trusted principal
                value = module._resolve_session_id(sample, runtime_context)
            assert forwarded[name] == value, f"{tool_name}: argument {name!r} not forwarded unchanged"
        checked += 1

    assert checked == len(tools) - len(skipped)
