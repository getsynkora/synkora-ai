"""Role, email, blog, SSRF, 1Password, push and storage tool hardening."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

TENANT = uuid4()
AGENT = uuid4()
USER = uuid4()


def _ctx(user_id=None, **extra):
    values = {"tenant_id": TENANT, "agent_id": AGENT, "user_id": user_id, "db_session": MagicMock(), "shared_state": {}}
    values.update(extra)
    return SimpleNamespace(**values)


# --------------------------------------------------------------------------- role tools


class _MembershipDB:
    def __init__(self, member):
        self.member = member
        self.sql = ""

    async def execute(self, stmt):
        self.sql = str(stmt)
        return SimpleNamespace(scalar_one_or_none=lambda: uuid4() if self.member else None)


def _role_patches(db, service):
    async def _get_db():
        yield db

    return (
        patch("src.core.database.get_async_db", _get_db),
        patch("src.services.roles.project_service.ProjectService", return_value=service),
    )


@pytest.mark.asyncio
async def test_project_tools_refuse_projects_the_agent_is_not_assigned_to():
    from src.services.agents.internal_tools import role_tools

    db = _MembershipDB(member=False)
    service = MagicMock()
    for name in ("get_project", "get_context", "set_context_value", "get_project_agents"):
        setattr(service, name, AsyncMock())
    project_id = str(uuid4())
    db_patch, service_patch = _role_patches(db, service)
    with db_patch, service_patch:
        results = [
            await role_tools.internal_get_project_info(project_id, runtime_context=_ctx()),
            await role_tools.internal_get_project_context(project_id, runtime_context=_ctx()),
            await role_tools.internal_update_project_context(project_id, "k", "v", runtime_context=_ctx()),
            await role_tools.internal_get_project_agents(project_id, runtime_context=_ctx()),
            # No runtime context at all is not an authorisation either.
            await role_tools.internal_get_project_context(project_id, runtime_context=None),
        ]

    assert all("error" in r and "success" not in r for r in results)
    for name in ("get_project", "get_context", "set_context_value", "get_project_agents"):
        getattr(service, name).assert_not_awaited()
    assert "projects.tenant_id =" in db.sql and "project_agents.agent_id =" in db.sql


@pytest.mark.asyncio
async def test_project_tools_pass_the_runtime_tenant_to_the_service():
    from src.services.agents.internal_tools import role_tools

    db = _MembershipDB(member=True)
    service = MagicMock()
    service.get_context = AsyncMock(return_value={"a": 1})
    service.set_context_value = AsyncMock(return_value=object())
    project_id = uuid4()
    db_patch, service_patch = _role_patches(db, service)
    with db_patch, service_patch:
        read = await role_tools.internal_get_project_context(str(project_id), runtime_context=_ctx())
        write = await role_tools.internal_update_project_context(str(project_id), "k", "v", runtime_context=_ctx())

    assert read == {"success": True, "context": {"a": 1}}
    assert write["success"] is True
    service.get_context.assert_awaited_once_with(project_id, tenant_id=TENANT)
    service.set_context_value.assert_awaited_once_with(project_id=project_id, tenant_id=TENANT, key="k", value="v")


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant,agent", [(uuid4(), AGENT), (TENANT, uuid4())])
async def test_escalation_reply_is_only_readable_by_the_agent_that_raised_it(tenant, agent):
    from src.services.agents.internal_tools import role_tools

    escalation = MagicMock(tenant_id=tenant, from_agent_id=agent, human_response="the secret answer")
    service = MagicMock(get_escalation=AsyncMock(return_value=escalation))

    async def _get_db():
        yield MagicMock()

    with (
        patch("src.core.database.get_async_db", _get_db),
        patch("src.services.roles.human_escalation_service.HumanEscalationService", return_value=service),
    ):
        result = await role_tools.internal_check_escalation_status(str(uuid4()), runtime_context=_ctx())

    assert "not found" in result["error"].lower()
    assert "human_response" not in result


# --------------------------------------------------------------------------- email tools


class _FakeRedis:
    def __init__(self):
        self.counts: dict[str, int] = {}

    async def incrby(self, key, n):
        self.counts[key] = self.counts.get(key, 0) + n
        return self.counts[key]

    async def decrby(self, key, n):
        self.counts[key] -= n
        return self.counts[key]

    async def expire(self, key, ttl):
        return True


@pytest.fixture
def email_env():
    """Fake Redis + Celery task + configured sender; nothing leaves the process."""
    redis = _FakeRedis()
    task = MagicMock()
    task.delay.return_value = SimpleNamespace(id="task-1")
    with (
        patch("src.config.redis.get_redis_async", return_value=redis),
        patch("src.tasks.email_tasks.send_email_task", task),
        patch(
            "src.services.agents.internal_tools.email_tools._configured_senders",
            AsyncMock(return_value={"support@tenant.test"}),
        ),
    ):
        yield SimpleNamespace(redis=redis, task=task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"subject": "Hi\r\nBcc: victim@evil.test"},
        {"to_email": "a@b.test\nBcc: victim@evil.test"},
        {"from_email": "support@tenant.test\r\nX-Injected: 1"},
        {"from_name": "Support\nReply-To: evil@evil.test"},
        {"cc": "ok@b.test\r\nBcc: x@evil.test"},
        {"to_email": "a@b.test, c@d.test"},
        {"to_email": "Name <a@b.test>"},
        {"cc": "not-an-address"},
        {"from_name": "PayPal <security@paypal.com>"},
    ],
)
async def test_email_rejects_header_injection_and_malformed_addresses(email_env, overrides):
    from src.services.agents.internal_tools.email_tools import internal_send_email

    args = {"to_email": "user@example.com", "subject": "Hello", "body": "Body"}
    args.update(overrides)
    result = await internal_send_email(**args, runtime_context=_ctx(USER))

    assert result["success"] is False
    email_env.task.delay.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested,expected",
    [("ceo@victim-bank.test", None), ("Support@Tenant.test", "Support@Tenant.test"), (None, None)],
)
async def test_email_sender_must_be_configured_by_the_tenant(email_env, requested, expected):
    from src.services.agents.internal_tools.email_tools import internal_send_email

    result = await internal_send_email(
        to_email="user@example.com", subject="Hello", body="Body", from_email=requested, runtime_context=_ctx(USER)
    )

    assert result["success"] is True
    assert email_env.task.delay.call_args.kwargs["from_email"] == expected


@pytest.mark.asyncio
async def test_email_sender_is_dropped_when_config_cannot_be_read(email_env):
    from src.services.agents.internal_tools import email_tools

    with patch.object(email_tools, "_configured_senders", AsyncMock(side_effect=RuntimeError("db down"))):
        await email_tools.internal_send_email(
            to_email="user@example.com", subject="s", body="b", from_email="x@y.test", runtime_context=_ctx(USER)
        )

    assert email_env.task.delay.call_args.kwargs["from_email"] is None


@pytest.mark.asyncio
async def test_email_hourly_cap_per_tenant(email_env, monkeypatch):
    from src.config.settings import settings
    from src.services.agents.internal_tools import email_tools

    monkeypatch.setattr(settings, "agent_email_hourly_limit", 3)
    send = lambda **kw: email_tools.internal_send_email(  # noqa: E731
        to_email="user@example.com", subject="s", body="b", runtime_context=_ctx(USER), **kw
    )

    assert (await send(cc="a@b.test"))["success"] is True  # 2 recipients
    assert (await send())["success"] is True  # 3
    blocked = await send()
    assert blocked["success"] is False and "rate limit" in blocked["error"].lower()
    assert email_env.task.delay.call_count == 2
    # A refused send does not consume quota.
    assert max(email_env.redis.counts.values()) == 3


@pytest.mark.asyncio
async def test_email_anonymous_callers_get_a_lower_cap_and_recipient_limit(email_env):
    from src.services.agents.internal_tools import email_tools

    anon = _ctx(None)
    many = [f"u{i}@example.com" for i in range(6)]
    assert (await email_tools.internal_send_bulk_emails(many, "s", "b", runtime_context=anon))["success"] is False
    too_many_cc = await email_tools.internal_send_email(
        to_email="u@example.com", subject="s", body="b", cc=",".join(many[:5]), runtime_context=anon
    )
    assert too_many_cc["success"] is False
    email_env.task.delay.assert_not_called()

    sent = 0
    for i in range(email_tools.DEFAULT_ANONYMOUS_HOURLY_LIMIT + 3):
        result = await email_tools.internal_send_email(
            to_email=f"u{i}@example.com", subject="s", body="b", runtime_context=anon
        )
        sent += bool(result["success"])
    assert sent == email_tools.DEFAULT_ANONYMOUS_HOURLY_LIMIT

    # A signed-in member of the same tenant is not held to the anonymous cap.
    member = await email_tools.internal_send_email(
        to_email="u@example.com", subject="s", body="b", runtime_context=_ctx(USER)
    )
    assert member["success"] is True
    # Scheduled task runs (task_config in shared_state) keep the normal bulk limit.
    assert not email_tools._is_anonymous_caller(_ctx(None, shared_state={"task_config": {}}))


@pytest.mark.asyncio
async def test_email_rate_limit_fails_open_when_redis_is_down(email_env, caplog):
    from src.services.agents.internal_tools import email_tools

    with patch("src.config.redis.get_redis_async", side_effect=ConnectionError("redis down")):
        result = await email_tools.internal_send_email(
            to_email="user@example.com", subject="s", body="b", runtime_context=_ctx(USER)
        )

    assert result["success"] is True
    assert "rate limit unavailable" in caplog.text.lower()


# --------------------------------------------------------------------------- blog tools


@pytest.mark.asyncio
async def test_blog_tools_never_use_the_platform_github_token(monkeypatch):
    from src.services.agents.internal_tools import blog_site_tools

    monkeypatch.setenv("GITHUB_TOKEN", "platform-token")
    with patch.object(blog_site_tools, "get_httpx_client", AsyncMock(side_effect=AssertionError("no API call"))):
        created = await blog_site_tools.internal_create_github_repo("repo", config={})
        pages = await blog_site_tools.internal_enable_github_pages("repo", "someone-else", config={})
        traversal = await blog_site_tools.internal_enable_github_pages(
            "repo/../../user", "owner", config={"github_token": "tenant-token"}
        )

    assert created["success"] is False and pages["success"] is False and traversal["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repo_url,branch",
    [
        ("https://github.com/acme/site.git", "--upload-pack=touch /tmp/pwned"),
        ("https://github.com/acme/site.git", "main;id"),
        ("--upload-pack=touch /tmp/pwned", "main"),
        ("ext::sh -c id", "main"),
        ("file:///etc/passwd", "main"),
        ("https://127.0.0.1/acme/site.git", "main"),
        ("https://169.254.169.254/acme/site.git", "main"),
    ],
)
async def test_blog_deploy_validates_remote_and_branch(repo_url, branch):
    from src.services.agents.internal_tools import blog_site_tools

    run_git = AsyncMock()
    with (
        patch.object(blog_site_tools, "_get_workspace_path", return_value="/ws"),
        patch.object(blog_site_tools, "_validate_path_in_workspace", return_value=(True, None)),
        patch.object(blog_site_tools, "async_path_exists", AsyncMock(return_value=True)),
        patch.object(blog_site_tools, "async_run_git_command", run_git),
    ):
        result = await blog_site_tools.internal_deploy_to_github("/ws/site", repo_url, branch=branch)

    assert result["success"] is False
    run_git.assert_not_awaited()


# --------------------------------------------------------------------------- SSRF


@pytest.mark.asyncio
async def test_linkedin_image_download_goes_through_the_public_fetcher():
    from src.services.agents.internal_tools import linkedin_tools

    fetch = AsyncMock(side_effect=ValueError("Destination is forbidden"))
    with (
        patch.object(linkedin_tools, "fetch_public_url", fetch),
        patch.object(linkedin_tools, "_get_linkedin_credentials", AsyncMock(return_value={"access_token": "t"})),
        patch.object(
            linkedin_tools,
            "internal_linkedin_get_profile",
            AsyncMock(return_value={"success": True, "profile": {"id": "me"}}),
        ),
        patch("httpx.AsyncClient", side_effect=AssertionError("no direct HTTP client")),
    ):
        result = await linkedin_tools.internal_linkedin_post_with_image(
            "hello", image_url="http://169.254.169.254/latest/meta-data/", runtime_context=_ctx(USER)
        )

    assert result["success"] is False
    assert fetch.await_args.args[0] == "http://169.254.169.254/latest/meta-data/"


@pytest.mark.asyncio
async def test_video_scraper_og_image_goes_through_the_public_fetcher():
    from src.services.agents.internal_tools import video_scraper_tools

    fetch = AsyncMock(side_effect=ValueError("Destination is forbidden"))
    with (
        patch.object(video_scraper_tools, "fetch_public_url", fetch),
        patch("httpx.AsyncClient", side_effect=AssertionError("no direct HTTP client")),
    ):
        assert await video_scraper_tools._extract_dominant_color("http://10.0.0.5/internal.png") is None

    fetch.assert_awaited_once()


# --------------------------------------------------------------------------- 1Password


def _op_client():
    field = SimpleNamespace(id="password", title="Password", value="hunter2", field_type="Concealed")
    item = SimpleNamespace(id="i", title="DB", vault_id="v", fields=[field])
    return SimpleNamespace(
        secrets=SimpleNamespace(resolve=AsyncMock(return_value="hunter2")),
        items=SimpleNamespace(get=AsyncMock(return_value=item)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [None, {}, {"reveal_secret_values": "true"}, {"reveal_secret_values": False}])
async def test_onepassword_masks_secret_values_by_default(config):
    from src.services.agents.internal_tools import onepassword_tools as op

    ctx = {"oauth_apps": [{"provider": "onepassword", "config": {}}]}
    with patch.object(op, "_get_1password_client", AsyncMock(return_value=_op_client())):
        results = [
            await op.internal_1password_read_secret("op://v/i/password", config=config, runtime_context=ctx),
            await op.internal_1password_get_item("v", "i", config=config, runtime_context=ctx),
            await op.internal_1password_resolve_multiple(["op://v/i/password"], config=config, runtime_context=ctx),
        ]

    assert all(r["success"] for r in results)
    assert "hunter2" not in repr(results)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config,app_config", [({"reveal_secret_values": True}, {}), (None, {"reveal_secret_values": True})]
)
async def test_onepassword_reveals_only_with_the_explicit_setting(config, app_config):
    from src.services.agents.internal_tools import onepassword_tools as op

    ctx = {"oauth_apps": [{"provider": "onepassword", "config": app_config}]}
    with patch.object(op, "_get_1password_client", AsyncMock(return_value=_op_client())):
        secret = await op.internal_1password_read_secret("op://v/i/password", config=config, runtime_context=ctx)
        item = await op.internal_1password_get_item("v", "i", config=config, runtime_context=ctx)

    assert secret["value"] == "hunter2"
    assert item["item"]["fields"]["password"]["value"] == "hunter2"


# --------------------------------------------------------------------------- push notifications


class _WidgetDB:
    def __init__(self):
        self.sql = ""

    async def execute(self, stmt):
        self.sql = str(stmt)
        return SimpleNamespace(scalar_one_or_none=lambda: None)


@pytest.mark.asyncio
async def test_push_widget_lookup_is_tenant_scoped():
    from src.services.agents.internal_tools.push_notification_tools import internal_send_push_notification

    db = _WidgetDB()
    ctx = {"widget_id": str(uuid4()), "tenant_id": str(TENANT), "db_session": db, "user_id": str(USER)}
    result = await internal_send_push_notification("t", "b", runtime_context=ctx)

    assert result == {"success": False, "error": "Widget not found"}
    assert "agent_widgets.tenant_id =" in db.sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ctx_extra,kwargs",
    [
        ({"widget_user_id": "u1"}, {"topic": "synkora_w_someotherwidget"}),
        ({"widget_user_id": "u1"}, {"user_id": "someone-else"}),
        ({}, {}),  # broadcast with no own subscriber
        ({}, {"user_id": "anyone"}),
    ],
)
async def test_push_anonymous_conversations_only_notify_their_own_subscriber(ctx_extra, kwargs):
    from src.services.agents.internal_tools.push_notification_tools import internal_send_push_notification

    db = _WidgetDB()
    ctx = {"widget_id": str(uuid4()), "tenant_id": str(TENANT), "db_session": db, **ctx_extra}
    result = await internal_send_push_notification("t", "b", runtime_context=ctx, **kwargs)

    assert result["success"] is False
    assert db.sql == ""  # refused before the widget's FCM key is even loaded


@pytest.mark.asyncio
async def test_push_anonymous_default_targets_own_subscriber_not_broadcast():
    from src.services.agents.internal_tools.push_notification_tools import internal_send_push_notification

    widget_id = uuid4()
    db = MagicMock()
    db.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(fcm_server_key="key"))
    )
    firebase = MagicMock()
    ctx = {"widget_id": str(widget_id), "tenant_id": str(TENANT), "db_session": db, "widget_user_id": "u1"}
    with (
        patch.dict("sys.modules", {"firebase_admin": firebase, "firebase_admin.credentials": firebase.credentials}),
        patch("src.services.agents.security.decrypt_value", lambda v: v),
        patch("asyncio.to_thread", AsyncMock()),
    ):
        firebase.messaging = MagicMock()
        with patch.dict("sys.modules", {"firebase_admin.messaging": firebase.messaging}):
            result = await internal_send_push_notification("t", "b", runtime_context=ctx)

    assert result == {"success": True, "topic": f"synkora_w_{str(widget_id).replace('-', '')}_u_u1"}


# --------------------------------------------------------------------------- storage tools


@pytest.mark.asyncio
@pytest.mark.parametrize("requested,expected", [(86400 * 365, 3600), (600, 600), (0, 1), (-5, 1), ("soon", 3600)])
async def test_presign_expiration_is_capped_at_one_hour(requested, expected):
    from src.services.agents.internal_tools import storage_tools

    s3 = MagicMock(bucket_name="bucket")
    s3.generate_presigned_url.return_value = "https://signed"
    with patch.object(storage_tools, "get_s3_storage", return_value=s3):
        result = await storage_tools.internal_s3_generate_presigned_url(
            "report.pdf", expiration=requested, runtime_context=_ctx(USER)
        )

    assert result["expires_in"] == expected
    assert s3.generate_presigned_url.call_args.kwargs["expiration"] == expected


@pytest.mark.asyncio
async def test_storage_delete_requires_a_signed_in_user():
    from src.services.agents.internal_tools import storage_tools

    s3 = MagicMock(bucket_name="bucket")
    with patch.object(storage_tools, "get_s3_storage", return_value=s3):
        anonymous = await storage_tools.internal_s3_delete_file("report.pdf", runtime_context=_ctx(None))
        via_config = await storage_tools.internal_s3_delete_file("report.pdf", config={"_runtime_context": _ctx(None)})
        s3.delete_file.assert_not_called()

        member = await storage_tools.internal_s3_delete_file("report.pdf", runtime_context=_ctx(USER))
        scheduled = await storage_tools.internal_s3_delete_file(
            "report.pdf", runtime_context=_ctx(None, shared_state={"task_config": {}})
        )

    assert "error" in anonymous and "error" in via_config
    assert member["success"] is True and scheduled["success"] is True
    assert s3.delete_file.call_count == 2
