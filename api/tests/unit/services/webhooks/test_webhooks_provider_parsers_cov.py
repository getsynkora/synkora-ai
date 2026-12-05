"""Unit tests for src/services/webhooks/provider_parsers.py."""

from datetime import datetime

import pytest

from src.services.webhooks.provider_parsers import ProviderParser


def _assert_iso_timestamp(parsed: dict) -> None:
    assert datetime.fromisoformat(parsed["timestamp"]).tzinfo is not None


class TestExtractMentions:
    def test_none_and_empty(self):
        assert ProviderParser._extract_mentions(None) == []
        assert ProviderParser._extract_mentions("") == []

    def test_unique_case_insensitive_order_preserved(self):
        text = "hey @alice and @Bob-Smith, also @ALICE and @carol!"
        assert ProviderParser._extract_mentions(text) == ["alice", "Bob-Smith", "carol"]

    def test_no_mentions(self):
        assert ProviderParser._extract_mentions("nothing here") == []


class TestParseGithub:
    @pytest.mark.parametrize(
        ("payload", "event", "expected"),
        [
            ({"action": "opened"}, "pull_request", "pull_request.opened"),
            ({}, "push", "push"),
            ({"action": "closed"}, None, "closed"),
            ({}, None, "unknown"),
        ],
    )
    def test_event_type(self, payload, event, expected):
        parsed = ProviderParser.parse_github(payload, event)
        assert parsed["event_type"] == expected
        assert parsed["provider"] == "github"
        assert parsed["repository"] is None
        assert parsed["sender"] is None
        assert parsed["data"] == {}
        assert parsed["mentions"] == []
        _assert_iso_timestamp(parsed)

    def test_pull_request_with_repo_and_sender(self):
        payload = {
            "action": "opened",
            "repository": {"full_name": "org/repo", "html_url": "https://gh/org/repo", "default_branch": "main"},
            "sender": {"login": "octo", "html_url": "https://gh/octo"},
            "pull_request": {
                "number": 7,
                "title": "Add thing",
                "body": "please review @alice",
                "state": "open",
                "html_url": "https://gh/pr/7",
                "head": {"ref": "feature"},
                "base": {"ref": "main"},
                "commits_url": "c",
                "diff_url": "d",
                "patch_url": "p",
                "user": {"login": "dev", "html_url": "https://gh/dev"},
            },
            # commits alongside a pull_request must not turn it into a push
            "commits": [{"id": "1", "message": "@ignored"}],
        }

        parsed = ProviderParser.parse_github(payload, "pull_request")

        assert parsed["repository"] == {"name": "org/repo", "url": "https://gh/org/repo", "default_branch": "main"}
        assert parsed["sender"] == {"username": "octo", "url": "https://gh/octo"}
        assert parsed["data"] == {
            "type": "pull_request",
            "number": 7,
            "title": "Add thing",
            "body": "please review @alice",
            "state": "open",
            "url": "https://gh/pr/7",
            "head_branch": "feature",
            "base_branch": "main",
            "commits_url": "c",
            "diff_url": "d",
            "patch_url": "p",
            "user": {"username": "dev", "url": "https://gh/dev"},
        }
        assert parsed["mentions"] == ["alice"]

    def test_pull_request_null_body(self):
        parsed = ProviderParser.parse_github({"pull_request": {"number": 1, "body": None}}, "pull_request")
        assert parsed["data"]["body"] == ""
        assert parsed["data"]["head_branch"] is None
        assert parsed["data"]["user"] == {"username": None, "url": None}

    def test_issue_with_comment_orders_comment_mentions_first(self):
        payload = {
            "action": "created",
            "issue": {
                "number": 3,
                "title": "Bug",
                "body": "cc @bob",
                "state": "open",
                "html_url": "https://gh/i/3",
                "labels": [{"name": "bug"}, {"name": "p1"}],
                "user": {"login": "reporter", "html_url": "https://gh/reporter"},
            },
            "comment": {
                "id": 99,
                "body": "@synkora please fix, @bob agrees",
                "user": {"login": "commenter", "html_url": "https://gh/commenter"},
                "html_url": "https://gh/c/99",
                "created_at": "t1",
                "updated_at": "t2",
            },
        }

        parsed = ProviderParser.parse_github(payload, "issue_comment")

        assert parsed["event_type"] == "issue_comment.created"
        assert parsed["data"]["type"] == "issue"
        assert parsed["data"]["number"] == 3
        assert parsed["data"]["labels"] == ["bug", "p1"]
        assert parsed["data"]["user"] == {"username": "reporter", "url": "https://gh/reporter"}
        assert parsed["data"]["comment"] == {
            "id": 99,
            "body": "@synkora please fix, @bob agrees",
            "user": "commenter",
            "user_url": "https://gh/commenter",
            "html_url": "https://gh/c/99",
            "created_at": "t1",
            "updated_at": "t2",
        }
        assert parsed["mentions"] == ["synkora", "bob"]

    def test_issue_alongside_pull_request_becomes_reference(self):
        payload = {
            "pull_request": {"number": 5, "body": "@pr-author"},
            "issue": {"number": 5, "title": "PR as issue", "state": "open", "html_url": "u", "body": "@issue-user"},
        }

        parsed = ProviderParser.parse_github(payload, "issue_comment")

        assert parsed["data"]["type"] == "pull_request"
        assert parsed["data"]["issue"] == {"number": 5, "title": "PR as issue", "state": "open", "url": "u"}
        assert parsed["mentions"] == ["pr-author", "issue-user"]

    def test_review(self):
        payload = {
            "action": "submitted",
            "pull_request": {"number": 2},
            "review": {
                "id": 11,
                "body": "LGTM @dev",
                "state": "approved",
                "user": {"login": "reviewer"},
                "html_url": "r",
                "submitted_at": "ts",
            },
        }

        parsed = ProviderParser.parse_github(payload, "pull_request_review")

        assert parsed["data"]["review"] == {
            "id": 11,
            "body": "LGTM @dev",
            "state": "approved",
            "user": "reviewer",
            "html_url": "r",
            "submitted_at": "ts",
        }
        assert parsed["mentions"] == ["dev"]

    def test_push(self):
        payload = {
            "ref": "refs/heads/main",
            "before": "aaa",
            "after": "bbb",
            "commits": [
                {"id": "c1", "message": "fix for @alice", "author": {"name": "Dev"}, "url": "u1"},
                {"id": "c2", "message": None, "url": "u2"},
                {"id": "c3", "message": "thanks @Alice @bob"},
            ],
        }

        parsed = ProviderParser.parse_github(payload, "push")

        assert parsed["event_type"] == "push"
        assert parsed["data"]["type"] == "push"
        assert parsed["data"]["ref"] == "refs/heads/main"
        assert parsed["data"]["before"] == "aaa"
        assert parsed["data"]["after"] == "bbb"
        assert parsed["data"]["commits"][0] == {"id": "c1", "message": "fix for @alice", "author": "Dev", "url": "u1"}
        assert parsed["data"]["commits"][1] == {"id": "c2", "message": None, "author": None, "url": "u2"}
        assert parsed["mentions"] == ["alice", "bob"]


class TestParseClickup:
    def test_task_with_history(self):
        payload = {
            "event": "taskUpdated",
            "webhook_id": "wh-1",
            "task_id": "t1",
            "task_name": "Do it",
            "task_url": "https://cu/t1",
            "status": "open",
            "priority": "high",
            "assignees": ["a"],
            "tags": ["x"],
            "due_date": "2026-01-01",
            "description": "desc",
            "list_id": "l",
            "folder_id": "f",
            "space_id": "s",
            "history_items": [{"field": "status"}],
        }

        parsed = ProviderParser.parse_clickup(payload)

        assert parsed["provider"] == "clickup"
        assert parsed["event_type"] == "taskUpdated"
        assert parsed["workspace_id"] == "wh-1"
        assert parsed["data"] == {
            "type": "task",
            "task_id": "t1",
            "task_name": "Do it",
            "task_url": "https://cu/t1",
            "status": "open",
            "priority": "high",
            "assignees": ["a"],
            "tags": ["x"],
            "due_date": "2026-01-01",
            "description": "desc",
            "list_id": "l",
            "folder_id": "f",
            "space_id": "s",
            "changes": [{"field": "status"}],
        }
        _assert_iso_timestamp(parsed)

    def test_minimal_payload(self):
        parsed = ProviderParser.parse_clickup({})
        assert parsed["event_type"] == "unknown"
        assert parsed["workspace_id"] is None
        assert parsed["data"] == {}

    def test_task_defaults(self):
        parsed = ProviderParser.parse_clickup({"task_id": "t"})
        assert parsed["data"]["assignees"] == []
        assert parsed["data"]["tags"] == []
        assert "changes" not in parsed["data"]


class TestParseJira:
    def test_full_issue_event(self):
        payload = {
            "webhookEvent": "jira:issue_updated",
            "issue": {
                "id": "10001",
                "key": "PRJ-1",
                "self": "https://jira/issue/10001",
                "fields": {
                    "summary": "Broken",
                    "description": "It broke",
                    "status": {"name": "Open"},
                    "priority": {"name": "High"},
                    "issuetype": {"name": "Bug"},
                    "assignee": {"displayName": "Ann"},
                    "reporter": {"displayName": "Rob"},
                    "labels": ["l1"],
                    "components": [{"name": "api"}, {"name": "web"}],
                    "created": "c",
                    "updated": "u",
                },
            },
            "comment": {"id": "5", "body": "hi", "author": {"displayName": "Cat"}, "created": "cc", "updated": "cu"},
            "user": {"name": "ann", "displayName": "Ann", "emailAddress": "ann@example.com"},
            "changelog": {"items": [{"field": "status"}]},
        }

        parsed = ProviderParser.parse_jira(payload)

        assert parsed["provider"] == "jira"
        assert parsed["event_type"] == "jira:issue_updated"
        data = parsed["data"]
        assert data["type"] == "issue"
        assert data["issue_id"] == "10001"
        assert data["issue_key"] == "PRJ-1"
        assert data["summary"] == "Broken"
        assert data["description"] == "It broke"
        assert data["status"] == "Open"
        assert data["priority"] == "High"
        assert data["issue_type"] == "Bug"
        assert data["url"] == "https://jira/issue/10001"
        assert data["assignee"] == "Ann"
        assert data["reporter"] == "Rob"
        assert data["labels"] == ["l1"]
        assert data["components"] == ["api", "web"]
        assert data["created"] == "c"
        assert data["updated"] == "u"
        assert data["comment"] == {"id": "5", "body": "hi", "author": "Cat", "created": "cc", "updated": "cu"}
        assert data["changelog"] == {"items": [{"field": "status"}]}
        assert parsed["user"] == {"username": "ann", "display_name": "Ann", "email": "ann@example.com"}
        _assert_iso_timestamp(parsed)

    def test_unassigned_issue(self):
        parsed = ProviderParser.parse_jira({"issue": {"id": "1", "fields": {"assignee": None}}})
        assert parsed["event_type"] == "unknown"
        assert parsed["data"]["assignee"] is None
        assert parsed["data"]["reporter"] is None
        assert parsed["data"]["status"] is None
        assert parsed["data"]["components"] == []
        assert "user" not in parsed

    def test_comment_only(self):
        parsed = ProviderParser.parse_jira({"webhookEvent": "comment_created", "comment": {"id": "1", "body": "b"}})
        assert parsed["data"] == {"comment": {"id": "1", "body": "b", "author": None, "created": None, "updated": None}}


class TestParseSlack:
    def test_event_wrapper_overrides_type(self):
        payload = {
            "type": "event_callback",
            "team_id": "T1",
            "event": {"type": "app_mention", "channel": "C1", "user": "U1", "text": "hi", "ts": "1", "thread_ts": "0"},
        }

        parsed = ProviderParser.parse_slack(payload)

        assert parsed["provider"] == "slack"
        assert parsed["event_type"] == "app_mention"
        assert parsed["team_id"] == "T1"
        assert parsed["data"] == {
            "type": "app_mention",
            "channel": "C1",
            "user": "U1",
            "text": "hi",
            "ts": "1",
            "thread_ts": "0",
        }

    def test_reaction_added(self):
        payload = {"event": {"type": "reaction_added", "reaction": "thumbsup", "item": {"ts": "9"}}}

        parsed = ProviderParser.parse_slack(payload)

        assert parsed["event_type"] == "reaction_added"
        assert parsed["data"]["reaction"] == "thumbsup"
        assert parsed["data"]["item"] == {"ts": "9"}
        assert "team_id" not in parsed

    def test_event_without_type_keeps_outer_type(self):
        parsed = ProviderParser.parse_slack({"type": "event_callback", "event": {"text": "x"}})
        assert parsed["event_type"] == "event_callback"
        assert parsed["data"]["type"] == "event_callback"

    def test_no_event(self):
        parsed = ProviderParser.parse_slack({})
        assert parsed["event_type"] == "unknown"
        assert parsed["data"] == {}
        _assert_iso_timestamp(parsed)


class TestParseGitlab:
    def test_merge_request(self):
        payload = {
            "object_kind": "merge_request",
            "project": {
                "id": 1,
                "name": "proj",
                "path_with_namespace": "g/proj",
                "web_url": "https://gl/g/proj",
                "default_branch": "main",
            },
            "user": {"id": 2, "username": "dev", "name": "Dev", "email": "d@example.com", "avatar_url": "a"},
            "object_attributes": {
                "action": "open",
                "state": "opened",
                "iid": 4,
                "id": 40,
                "title": "MR",
                "description": "ping @reviewer",
                "url": "https://gl/mr/4",
                "source_branch": "f",
                "target_branch": "main",
                "source_project_id": 1,
                "target_project_id": 1,
                "author_id": 2,
                "assignee_id": 3,
                "merge_status": "can_be_merged",
                "work_in_progress": False,
            },
        }

        parsed = ProviderParser.parse_gitlab(payload)

        assert parsed["provider"] == "gitlab"
        assert parsed["event_type"] == "merge_request.open"
        assert parsed["project"] == {
            "id": 1,
            "name": "proj",
            "path_with_namespace": "g/proj",
            "web_url": "https://gl/g/proj",
            "default_branch": "main",
        }
        assert parsed["user"] == {
            "id": 2,
            "username": "dev",
            "name": "Dev",
            "email": "d@example.com",
            "avatar_url": "a",
        }
        assert parsed["data"] == {
            "type": "merge_request",
            "iid": 4,
            "id": 40,
            "title": "MR",
            "description": "ping @reviewer",
            "state": "opened",
            "url": "https://gl/mr/4",
            "source_branch": "f",
            "target_branch": "main",
            "source_project_id": 1,
            "target_project_id": 1,
            "author_id": 2,
            "assignee_id": 3,
            "merge_status": "can_be_merged",
            "work_in_progress": False,
        }
        assert parsed["mentions"] == ["reviewer"]
        _assert_iso_timestamp(parsed)

    def test_issue_uses_state_when_no_action(self):
        payload = {
            "object_kind": "issue",
            "labels": [{"title": "bug"}],
            "object_attributes": {
                "state": "opened",
                "iid": 1,
                "id": 10,
                "title": "Issue",
                "description": None,
                "url": "u",
                "author_id": 5,
                "assignee_ids": [6],
            },
        }

        parsed = ProviderParser.parse_gitlab(payload)

        assert parsed["event_type"] == "issue.opened"
        assert parsed["project"] is None
        assert parsed["user"] is None
        assert parsed["data"] == {
            "type": "issue",
            "iid": 1,
            "id": 10,
            "title": "Issue",
            "description": "",
            "state": "opened",
            "url": "u",
            "labels": ["bug"],
            "author_id": 5,
            "assignee_ids": [6],
        }
        assert parsed["mentions"] == []

    def _note(self, **extra):
        return {
            "object_kind": "note",
            "object_attributes": {
                "id": 77,
                "note": "@synkora take a look",
                "noteable_type": "MergeRequest",
                "url": "n",
                "author_id": 1,
                "created_at": "c",
                "updated_at": "u",
            },
            **extra,
        }

    def test_note_on_merge_request(self):
        mr = {"iid": 4, "id": 40, "title": "MR", "state": "opened", "url": "m", "source_branch": "f"}
        parsed = ProviderParser.parse_gitlab(self._note(merge_request=mr))

        assert parsed["event_type"] == "note"
        assert parsed["data"]["type"] == "note"
        assert parsed["data"]["noteable_type"] == "mergerequest"
        assert parsed["data"]["comment"] == {
            "id": 77,
            "body": "@synkora take a look",
            "url": "n",
            "author_id": 1,
            "created_at": "c",
            "updated_at": "u",
        }
        assert parsed["data"]["merge_request"] == {
            "iid": 4,
            "id": 40,
            "title": "MR",
            "state": "opened",
            "url": "m",
            "source_branch": "f",
            "target_branch": None,
        }
        assert parsed["mentions"] == ["synkora"]

    def test_note_on_issue(self):
        parsed = ProviderParser.parse_gitlab(self._note(issue={"iid": 2, "id": 20, "title": "I", "state": "s"}))
        assert parsed["data"]["issue"] == {"iid": 2, "id": 20, "title": "I", "state": "s", "url": None}
        assert "merge_request" not in parsed["data"]

    def test_note_on_commit(self):
        parsed = ProviderParser.parse_gitlab(self._note(commit={"id": "abc", "message": "m", "url": "cu"}))
        assert parsed["data"]["commit"] == {"id": "abc", "message": "m", "url": "cu"}

    def test_push(self):
        payload = {
            "object_kind": "push",
            "ref": "refs/heads/main",
            "before": "a",
            "after": "b",
            "checkout_sha": "b",
            "total_commits_count": 2,
            "commits": [
                {"id": "1", "message": "hi @alice", "author": {"name": "Dev"}, "url": "u", "added": ["x"]},
                {"id": "2", "message": None},
            ],
        }

        parsed = ProviderParser.parse_gitlab(payload)

        assert parsed["event_type"] == "push"
        assert parsed["data"]["type"] == "push"
        assert parsed["data"]["checkout_sha"] == "b"
        assert parsed["data"]["total_commits_count"] == 2
        assert parsed["data"]["commits"][0] == {
            "id": "1",
            "message": "hi @alice",
            "author": "Dev",
            "url": "u",
            "added": ["x"],
            "modified": [],
            "removed": [],
        }
        assert parsed["data"]["commits"][1]["author"] is None
        assert parsed["mentions"] == ["alice"]

    def test_unknown_kind_with_commits_treated_as_push(self):
        parsed = ProviderParser.parse_gitlab({"commits": []})
        assert parsed["event_type"] == "unknown"
        assert parsed["data"]["type"] == "push"
        assert parsed["data"]["commits"] == []

    def test_unknown_kind_without_commits(self):
        parsed = ProviderParser.parse_gitlab({"object_kind": "pipeline"})
        assert parsed["event_type"] == "pipeline"
        assert parsed["data"] == {}


class TestParseSentry:
    def test_legacy_format(self):
        payload = {
            "project": "backend",
            "level": "error",
            "culprit": "app.views",
            "message": "Boom",
            "url": "https://sentry/issue/1",
            "event": {
                "event_id": "evt1",
                "title": "ValueError: boom",
                "stacktrace": {"frames": [1]},
                "tags": [["env", "prod"]],
            },
        }

        parsed = ProviderParser.parse_sentry(payload)

        assert parsed["provider"] == "sentry"
        assert parsed["event_type"] == "error"
        data = parsed["data"]
        assert data["action"] == "triggered"
        assert data["issue_id"] == "evt1"
        assert data["issue_title"] == "ValueError: boom"
        assert data["issue_url"] == "https://sentry/issue/1"
        assert data["level"] == "error"
        assert data["culprit"] == "app.views"
        assert data["project"] == "backend"
        assert data["stack_trace"] == {"frames": [1]}
        assert data["tags"] == [["env", "prod"]]
        assert data["times_seen"] == 0
        assert data["raw"] is payload
        _assert_iso_timestamp(parsed)

    def test_legacy_fallbacks(self):
        payload = {
            "project_slug": "slug",
            "message": "fallback title",
            "event": {
                "id": "id2",
                "level": "warning",
                "culprit": "inner",
                "sentry.interfaces.Stacktrace": {"frames": [2]},
            },
        }

        data = ProviderParser.parse_sentry(payload)["data"]

        assert data["issue_id"] == "id2"
        assert data["issue_title"] == "fallback title"
        assert data["level"] == "warning"
        assert data["culprit"] == "inner"
        assert data["project"] == "slug"
        assert data["stack_trace"] == {"frames": [2]}
        assert data["issue_url"] == ""

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"action": "triggered", "resource": "event_alert"}, "event_alert"),
            ({"action": "critical", "resource": "metric_alert"}, "metric_alert"),
            ({"action": "created", "resource": "issue"}, "issue"),
            ({"action": "triggered"}, "issue_alert"),
            ({"action": "resolved"}, "resolved"),
            ({}, "error"),
        ],
    )
    def test_alerts_api_event_types(self, payload, expected):
        parsed = ProviderParser.parse_sentry(payload)
        assert parsed["event_type"] == expected
        assert parsed["data"]["action"] == payload.get("action", "")
        assert parsed["data"]["project"] == ""

    def test_alerts_api_issue_fields(self):
        payload = {
            "action": "created",
            "resource": "issue",
            "data": {
                "issue": {
                    "id": "42",
                    "title": "Crash",
                    "web_url": "https://sentry/42",
                    "level": "fatal",
                    "culprit": "main",
                    "project": {"slug": "api"},
                    "status": "unresolved",
                    "times_seen": 9,
                    "firstSeen": "f",
                    "lastSeen": "l",
                },
                "event": {"stacktrace": {"frames": []}, "sentry.interfaces.Stacktrace": {"a": 1}, "tags": ["t"]},
            },
        }

        data = ProviderParser.parse_sentry(payload)["data"]

        assert data["issue_id"] == "42"
        assert data["issue_title"] == "Crash"
        assert data["issue_url"] == "https://sentry/42"
        assert data["level"] == "fatal"
        assert data["culprit"] == "main"
        assert data["project"] == "api"
        assert data["status"] == "unresolved"
        assert data["times_seen"] == 9
        assert data["first_seen"] == "f"
        assert data["last_seen"] == "l"
        assert data["stack_trace"] == {"a": 1}
        assert data["tags"] == ["t"]
        assert data["raw"] is payload

    def test_alerts_api_event_fallbacks(self):
        payload = {
            "action": "triggered",
            "data": {
                "issue": {"permalink": "https://sentry/p", "project": "not-a-dict"},
                "event": {"title": "From event", "level": "info", "culprit": "ev", "stacktrace": {"s": 1}},
            },
        }

        data = ProviderParser.parse_sentry(payload)["data"]

        assert data["issue_title"] == "From event"
        assert data["issue_url"] == "https://sentry/p"
        assert data["level"] == "info"
        assert data["culprit"] == "ev"
        assert data["project"] == ""
        assert data["stack_trace"] == {"s": 1}


class TestParseCustom:
    def test_default_event_type(self):
        payload = {"a": 1}
        parsed = ProviderParser.parse_custom(payload)
        assert parsed["provider"] == "custom"
        assert parsed["event_type"] == "webhook"
        assert parsed["data"] is payload
        _assert_iso_timestamp(parsed)

    def test_top_level_event_type_field(self):
        parsed = ProviderParser.parse_custom({"kind": "order.created"}, {"event_type_field": "kind"})
        assert parsed["event_type"] == "order.created"

    def test_nested_event_type_field(self):
        payload = {"meta": {"event": {"name": "deploy"}}}
        parsed = ProviderParser.parse_custom(payload, {"event_type_field": "meta.event.name"})
        assert parsed["event_type"] == "deploy"

    def test_missing_field_falls_back_to_webhook(self):
        parsed = ProviderParser.parse_custom({"meta": {}}, {"event_type_field": "meta.event.name"})
        assert parsed["event_type"] == "webhook"


class TestParseDispatch:
    @pytest.mark.parametrize(
        ("provider", "payload", "event_type"),
        [
            ("github", {"action": "opened"}, "opened"),
            ("gitlab", {"object_kind": "push"}, "push"),
            ("clickup", {"event": "taskCreated"}, "taskCreated"),
            ("jira", {"webhookEvent": "jira:issue_created"}, "jira:issue_created"),
            ("slack", {"type": "event_callback"}, "event_callback"),
            ("sentry", {"action": "created"}, "issue"),
            ("custom", {"x": 1}, "webhook"),
        ],
    )
    def test_routes_to_provider_parser(self, provider, payload, event_type):
        parsed = ProviderParser.parse(provider, payload)
        assert parsed["provider"] == provider
        assert parsed["event_type"] == event_type

    def test_custom_receives_config(self):
        parsed = ProviderParser.parse("custom", {"t": "ping"}, {"event_type_field": "t"})
        assert parsed["event_type"] == "ping"

    def test_unknown_provider_returns_raw_payload(self):
        payload = {"k": "v"}
        parsed = ProviderParser.parse("mystery", payload)
        assert parsed["provider"] == "mystery"
        assert parsed["event_type"] == "unknown"
        assert parsed["data"] is payload
        _assert_iso_timestamp(parsed)
