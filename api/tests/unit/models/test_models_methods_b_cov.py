"""Unit tests for pure-Python helpers on SQLAlchemy models (second batch; no database required)."""

import hashlib
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

import src.models  # noqa: F401  (ensures every mapper is registered)
from src.models.document import Document, DocumentStatus
from src.models.human_contact import HumanContact
from src.models.integration_config import IntegrationConfig
from src.models.knowledge_base import KnowledgeBase
from src.models.load_test import LoadTest
from src.models.mcp_server import MCPServer
from src.models.message import Message, MessageRole, MessageStatus
from src.models.monitoring_integration import MonitoringIntegration, MonitoringProvider
from src.models.oauth_app import OAuthApp
from src.models.project import Project, ProjectStatus
from src.models.proxy_config import ProxyConfig
from src.models.review_analytics import ReviewAnalytics, SentimentTrend
from src.models.scheduled_task import ScheduledTask, TaskExecution, TaskNotification
from src.models.subscription_plan import SubscriptionPlan
from src.models.team_invitation import InvitationStatus, TeamInvitation
from src.models.tenant import AccountRole, TenantAccountJoin
from src.models.tenant_compute_config import TenantComputeConfig
from src.models.tenant_subscription import SubscriptionStatus, TenantSubscription
from src.models.test_run import TestRun as LoadTestRun
from src.models.test_run import TestRunStatus as LoadTestRunStatus
from src.models.test_scenario import TestScenario as LoadTestScenario
from src.models.upload_file import FileSource, FileType, UploadFile
from src.models.usage_analytics import UsageAnalytics
from src.models.user_oauth_token import UserOAuthToken
from src.models.workflow_execution import (
    WorkflowExecution,
    WorkflowExecutionStatus,
    WorkflowStepExecution,
    WorkflowStepStatus,
)
from src.schemas.agent_domain import AgentDomainUpdate, ChatPageConfig
from src.schemas.autonomous_agent import AutonomousConfigCreate, AutonomousConfigUpdate
from src.services.agents.security import decrypt_value, encrypt_value

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _boom(*_args, **_kwargs):
    raise ValueError("crypto unavailable")


class TestDocument:
    def test_to_dict(self):
        doc = Document(
            id=uuid.uuid4(),
            name="d.pdf",
            status=DocumentStatus.COMPLETED,
            doc_metadata={"k": "v"},
            created_at=NOW,
            updated_at=NOW,
            source_created_at=NOW,
        )
        data = doc.to_dict()
        assert data["name"] == "d.pdf"
        assert data["status"] == DocumentStatus.COMPLETED.value
        assert data["metadata"] == {"k": "v"}
        assert data["source_created_at"] == NOW.isoformat()
        assert data["source_updated_at"] is None
        assert data["segment_count"] == 0

    def test_status_flags(self):
        assert Document(status=DocumentStatus.COMPLETED).is_processed is True
        assert Document(status=DocumentStatus.COMPLETED).has_error is False
        assert Document(status=DocumentStatus.ERROR).has_error is True
        assert Document(status=DocumentStatus.ERROR).is_processed is False

    def test_segment_count_prefers_annotation(self):
        doc = Document()
        assert doc.segment_count == 0
        doc._segment_count = 12
        assert doc.segment_count == 12

    def test_update_from_dict(self):
        doc_id = uuid.uuid4()
        doc = Document(id=doc_id, name="old", created_at=NOW)
        doc.update_from_dict({"name": "new", "id": uuid.uuid4(), "created_at": None, "bogus_field": 1})
        assert doc.name == "new"
        assert doc.id == doc_id
        assert doc.created_at == NOW
        assert doc.updated_at > NOW


class TestHumanContact:
    def test_channels(self):
        contact = HumanContact(
            name="n", email="a@b.c", slack_user_id="U1", slack_workspace_id="T1", whatsapp_number="+1"
        )
        assert contact.has_email and contact.has_slack and contact.has_whatsapp
        assert contact.get_available_channels() == ["email", "slack", "whatsapp"]

    def test_partial_slack_config_is_not_enough(self):
        contact = HumanContact(name="n", slack_user_id="U1")
        assert contact.has_slack is False
        assert contact.has_email is False
        assert contact.has_whatsapp is False
        assert contact.get_available_channels() == []


class TestIntegrationConfig:
    def test_to_dict_hides_config_data_by_default(self):
        cfg = IntegrationConfig(provider="smtp", integration_type="email", config_data="encrypted-blob")
        data = cfg.to_dict()
        assert "config_data" not in data
        assert data["provider"] == "smtp"
        assert data["integration_type"] == "email"

    def test_to_dict_can_include_config_and_exclude_fields(self):
        cfg = IntegrationConfig(provider="smtp", config_data="encrypted-blob")
        data = cfg.to_dict(exclude={"provider"}, include_config=True)
        assert data["config_data"] == "encrypted-blob"
        assert "provider" not in data


class TestKnowledgeBaseSecrets:
    def test_embedding_config_round_trip(self):
        kb = KnowledgeBase(name="kb")
        kb.set_embedding_config_encrypted({"api_key": "sk-embed", "model": "m"})
        assert kb.embedding_config["api_key"] != "sk-embed"
        assert kb.embedding_config["model"] == "m"
        assert kb.get_embedding_config_decrypted() == {"api_key": "sk-embed", "model": "m"}
        # stored config is not mutated by decryption
        assert kb.embedding_config["api_key"] != "sk-embed"

    def test_embedding_config_empty(self):
        kb = KnowledgeBase(name="kb")
        kb.set_embedding_config_encrypted({})
        assert kb.embedding_config == {}
        assert kb.get_embedding_config_decrypted() == {}

    def test_embedding_config_ciphertext_from_a_client_is_not_trusted(self):
        # A value that looks like ciphertext is treated as plaintext: it is never stored as-is and decrypted later.
        kb = KnowledgeBase(name="kb")
        token = encrypt_value("sk-embed")
        assert token.startswith("gAAAAA")
        kb.set_embedding_config_encrypted({"api_key": token})
        assert kb.embedding_config["api_key"] != token
        assert kb.get_embedding_config_decrypted() == {"api_key": token}

    def test_embedding_config_without_api_key(self):
        kb = KnowledgeBase(name="kb")
        kb.set_embedding_config_encrypted({"model": "m", "api_key": ""})
        assert kb.embedding_config == {"model": "m", "api_key": ""}
        assert kb.get_embedding_config_decrypted() == {"model": "m", "api_key": ""}

    def test_embedding_decrypt_failure_returns_stored_value(self):
        kb = KnowledgeBase(name="kb", embedding_config={"api_key": "not-a-token"})
        assert kb.get_embedding_config_decrypted() == {"api_key": "not-a-token"}

    def test_embedding_encrypt_failure_propagates(self, monkeypatch):
        import src.services.agents.security as security

        monkeypatch.setattr(security, "encrypt_value", _boom)
        kb = KnowledgeBase(name="kb")
        with pytest.raises(ValueError, match="crypto unavailable"):
            kb.set_embedding_config_encrypted({"api_key": "sk"})

    def test_vector_db_config_round_trip(self):
        kb = KnowledgeBase(name="kb")
        kb.set_vector_db_config_encrypted({"api_key": "pc-key", "index": "i"})
        assert kb.vector_db_config["api_key"] != "pc-key"
        assert kb.get_vector_db_config_decrypted() == {"api_key": "pc-key", "index": "i"}

    def test_vector_db_config_empty_and_pre_encrypted(self):
        kb = KnowledgeBase(name="kb")
        kb.set_vector_db_config_encrypted(None)
        assert kb.vector_db_config == {}
        assert kb.get_vector_db_config_decrypted() == {}
        token = encrypt_value("pc-key")
        kb.set_vector_db_config_encrypted({"api_key": token})
        assert kb.vector_db_config["api_key"] != token
        assert kb.get_vector_db_config_decrypted() == {"api_key": token}

    def test_vector_db_decrypt_failure_returns_stored_value(self):
        kb = KnowledgeBase(name="kb", vector_db_config={"api_key": "not-a-token"})
        assert kb.get_vector_db_config_decrypted() == {"api_key": "not-a-token"}

    def test_vector_db_encrypt_failure_propagates(self, monkeypatch):
        import src.services.agents.security as security

        monkeypatch.setattr(security, "encrypt_value", _boom)
        kb = KnowledgeBase(name="kb")
        with pytest.raises(ValueError, match="crypto unavailable"):
            kb.set_vector_db_config_encrypted({"api_key": "pc"})


class TestLoadTest:
    def test_auth_config_round_trip(self):
        lt = LoadTest(name="lt")
        assert lt.get_auth_config() == {}
        lt.set_auth_config({"type": "bearer", "token": "t"})
        assert "bearer" not in lt.auth_config_encrypted
        assert lt.get_auth_config() == {"type": "bearer", "token": "t"}

    def test_last_run(self):
        lt = LoadTest(name="lt")
        assert lt.last_run is None
        first, second = LoadTestRun(), LoadTestRun()
        lt.test_runs = [first, second]
        assert lt.last_run is first


class TestMCPServer:
    def test_secret_fields_are_encrypted_and_readable(self):
        server = MCPServer(name="s", url="http://x")
        assert server.auth_config is None
        assert server.env_vars is None
        assert server.headers is None
        server.auth_config = {"token": "t"}
        server.env_vars = {"KEY": "v"}
        server.headers = {"X-Api": "h"}
        for raw in (server._auth_config_enc, server._env_vars_enc, server._headers_enc):
            assert raw.startswith("enc:")
        assert server.auth_config == {"token": "t"}
        assert server.env_vars == {"KEY": "v"}
        assert server.headers == {"X-Api": "h"}

    def test_setting_none_clears_fields(self):
        server = MCPServer(name="s", url="http://x")
        server.auth_config = {"token": "t"}
        server.env_vars = {"KEY": "v"}
        server.headers = {"X-Api": "h"}
        server.auth_config = None
        server.env_vars = None
        server.headers = None
        assert server._auth_config_enc is None
        assert server._env_vars_enc is None
        assert server._headers_enc is None
        assert (server.auth_config, server.env_vars, server.headers) == (None, None, None)

    def test_legacy_plaintext_rows_are_still_readable(self):
        server = MCPServer(name="s", url="http://x")
        server._auth_config_enc = '{"token": "legacy"}'
        server._env_vars_enc = '{"A": "1"}'
        server._headers_enc = '{"H": "2"}'
        assert server.auth_config == {"token": "legacy"}
        assert server.env_vars == {"A": "1"}
        assert server.headers == {"H": "2"}

    def test_to_dict_excludes_secrets(self):
        server = MCPServer(name="s", url="http://x")
        server.auth_config = {"token": "t"}
        server.env_vars = {"KEY": "v"}
        server.headers = {"X-Api": "h"}
        data = server.to_dict(exclude={"description"})
        assert data["name"] == "s"
        for hidden in ("auth_config", "env_vars", "headers", "description"):
            assert hidden not in data

    def test_to_dict_with_auth_returns_decrypted_secrets(self):
        server = MCPServer(name="s", url="http://x")
        server.auth_config = {"token": "t"}
        server.env_vars = {"KEY": "v"}
        server.headers = {"X-Api": "h"}
        data = server.to_dict_with_auth()
        assert data["auth_config"] == {"token": "t"}
        assert data["env_vars"] == {"KEY": "v"}
        assert data["headers"] == {"X-Api": "h"}


class TestMessage:
    def test_role_lookup_is_case_insensitive(self):
        assert MessageRole("user") is MessageRole.USER
        assert MessageRole("Assistant") is MessageRole.ASSISTANT
        with pytest.raises(ValueError):
            MessageRole("robot")
        with pytest.raises(ValueError):
            MessageRole(42)

    def test_to_dict_and_flags(self):
        conv_id = uuid.uuid4()
        msg = Message(
            conversation_id=conv_id,
            role=MessageRole.USER,
            content="hi",
            status=MessageStatus.COMPLETED,
            message_metadata={"a": 1},
            created_at=NOW,
        )
        data = msg.to_dict()
        assert data["conversation_id"] == str(conv_id)
        assert data["role"] == "USER"
        assert data["content"] == "hi"
        assert data["metadata"] == {"a": 1}
        assert data["created_at"] == NOW.isoformat()
        assert msg.is_user_message() is True
        assert msg.is_assistant_message() is False
        assert msg.is_completed() is True
        assert Message(role=MessageRole.ASSISTANT).is_assistant_message() is True


class TestMonitoringIntegration:
    def test_config_round_trip(self):
        integration = MonitoringIntegration(name="dd")
        assert integration.get_config() == {}
        integration.set_config({"api_key": "k", "app_key": "a"})
        assert "app_key" not in integration.config_data_encrypted
        assert integration.get_config() == {"api_key": "k", "app_key": "a"}

    def test_config_schema(self):
        schema = MonitoringIntegration.get_config_schema(MonitoringProvider.DATADOG)
        assert schema["required"] == ["api_key", "app_key"]
        assert MonitoringIntegration.get_config_schema("nope") == {"required": [], "optional": [], "fields": {}}
        for provider in MonitoringProvider:
            assert "required" in MonitoringIntegration.get_config_schema(provider)


class TestOAuthApp:
    def test_to_dict_without_tokens(self):
        app = OAuthApp(id=1, provider="github", app_name="gh", auth_method="oauth", access_token="tok")
        data = app.to_dict()
        assert data["provider"] == "github"
        assert data["tags"] == []
        assert "has_access_token" not in data
        assert "tok" not in str(data)

    def test_to_dict_oauth_token_status(self):
        app = OAuthApp(provider="github", auth_method="oauth", access_token="tok", token_expires_at=NOW)
        data = app.to_dict(include_tokens=True)
        assert data["has_access_token"] is True
        assert data["has_refresh_token"] is False
        assert data["token_expires_at"] == NOW.isoformat()
        assert OAuthApp(auth_method="oauth").to_dict(include_tokens=True)["token_expires_at"] is None

    @pytest.mark.parametrize("method", ["api_token", "basic_auth"])
    def test_to_dict_api_token_status(self, method):
        data = OAuthApp(auth_method=method, api_token="t").to_dict(include_tokens=True)
        assert data["has_api_token"] is True
        assert "has_access_token" not in data

    def test_to_dict_github_app_status(self):
        data = OAuthApp(auth_method="github_app", client_id="12345", client_secret="pem").to_dict(include_tokens=True)
        assert data["has_private_key"] is True
        assert data["app_id"] == "12345"


class TestProject:
    def test_context_values(self):
        project = Project(name="p")
        assert project.get_context_value("k", "default") == "default"
        project.set_context_value("k", "v")
        assert project.shared_context == {"k": "v"}
        assert project.get_context_value("k") == "v"
        assert project.get_context_value("missing") is None
        project.set_context_value("k2", 2)
        assert project.shared_context == {"k": "v", "k2": 2}

    def test_external_ref_and_status(self):
        project = Project(name="p", status=ProjectStatus.ACTIVE.value)
        assert project.get_external_ref("jira") is None
        project.external_project_ref = {"jira": "PROJ-1"}
        assert project.get_external_ref("jira") == "PROJ-1"
        assert project.get_external_ref("linear") is None
        assert project.is_active is True
        assert Project(name="p", status="archived").is_active is False


class TestProxyConfig:
    def test_generate_and_verify_api_key(self):
        full_key, prefix, key_hash = ProxyConfig.generate_api_key()
        assert prefix == "sk-proxy-"
        assert full_key.startswith(prefix)
        assert key_hash == hashlib.sha256(full_key.encode()).hexdigest()
        assert ProxyConfig.hash_api_key(full_key) == key_hash
        cfg = ProxyConfig(name="p", api_key_hash=key_hash)
        assert cfg.verify_api_key(full_key) is True
        assert cfg.verify_api_key(full_key + "x") is False

    def test_increment_usage(self):
        cfg = ProxyConfig(name="p", usage_count=1, total_tokens_generated=10)
        cfg.increment_usage(5)
        cfg.increment_usage()
        assert cfg.usage_count == 3
        assert cfg.total_tokens_generated == 15

    def test_default_mock_config(self):
        default = ProxyConfig(name="p").default_mock_config
        assert default["latency"]["ttft_min_ms"] == 100


class TestReviewAnalytics:
    def test_to_dict_trend_flags_and_dates(self):
        analytics = ReviewAnalytics(
            sentiment_trend=SentimentTrend.IMPROVING.value,
            rating_change=0.3,
            review_volume_change=-2,
            period_start=NOW,
            period_end=NOW + timedelta(days=7),
        )
        data = analytics.to_dict()
        assert data["has_positive_trend"] is True
        assert data["has_negative_trend"] is False
        assert data["rating_improved"] is True
        assert data["volume_increased"] is False
        assert data["period_start"] == NOW.isoformat()
        assert data["period_end"] == (NOW + timedelta(days=7)).isoformat()

    def test_to_dict_declining_without_changes(self):
        data = ReviewAnalytics(sentiment_trend=SentimentTrend.DECLINING.value).to_dict()
        assert data["has_negative_trend"] is True
        assert data["rating_improved"] is False
        assert data["volume_increased"] is False
        assert data["period_start"] is None

    def test_sentiment_percentages(self):
        analytics = ReviewAnalytics(sentiment_distribution={"positive": 30, "negative": 10}, total_reviews=40)
        assert analytics.positive_percentage == 75.0
        assert analytics.negative_percentage == 25.0

    def test_sentiment_percentages_edge_cases(self):
        assert ReviewAnalytics(sentiment_distribution=None, total_reviews=5).positive_percentage is None
        assert ReviewAnalytics(sentiment_distribution=None, total_reviews=5).negative_percentage is None
        empty = ReviewAnalytics(sentiment_distribution={"positive": 1, "negative": 1}, total_reviews=0)
        assert empty.positive_percentage == 0.0
        assert empty.negative_percentage == 0.0


class TestScheduledTask:
    def test_config_accessors_and_to_dict(self):
        task = ScheduledTask(
            id=uuid.uuid4(),
            name="nightly",
            task_type="database_query",
            config={"database_connection_id": 7, "query": "select 1"},
            last_run_at=NOW,
            is_active=True,
        )
        assert task.database_connection_id == 7
        assert task.query == "select 1"
        data = task.to_dict()
        assert data["name"] == "nightly"
        assert data["config"]["query"] == "select 1"
        assert data["last_run_at"] == NOW.isoformat()
        assert data["next_run_at"] is None

    def test_execution_and_notification_to_dict(self):
        task_id = uuid.uuid4()
        execution = TaskExecution(task_id=task_id, status="success", started_at=NOW, result={"rows": 1})
        data = execution.to_dict()
        assert data["task_id"] == str(task_id)
        assert data["status"] == "success"
        assert data["started_at"] == NOW.isoformat()
        assert data["completed_at"] is None
        assert data["result"] == {"rows": 1}

        notification = TaskNotification(task_id=task_id, notification_type="email", config={"to": "a@b.c"})
        ndata = notification.to_dict()
        assert ndata["notification_type"] == "email"
        assert ndata["config"] == {"to": "a@b.c"}
        assert ndata["task_id"] == str(task_id)


class TestSubscriptionModels:
    def test_yearly_discount_percentage(self):
        plan = SubscriptionPlan(name="pro", price_monthly=Decimal("10"), price_yearly=Decimal("96"))
        assert plan.yearly_discount_percentage == pytest.approx(20.0)
        assert SubscriptionPlan(price_monthly=Decimal("10"), price_yearly=None).yearly_discount_percentage is None
        assert (
            SubscriptionPlan(price_monthly=Decimal("0"), price_yearly=Decimal("5")).yearly_discount_percentage is None
        )

    def test_subscription_status_helpers(self):
        active = TenantSubscription(status=SubscriptionStatus.ACTIVE)
        trial = TenantSubscription(status=SubscriptionStatus.TRIAL)
        other = next(s for s in SubscriptionStatus if s not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL))
        assert active.is_active is True and active.is_trial is False
        assert trial.is_active is True and trial.is_trial is True
        assert TenantSubscription(status=other).is_active is False

    def test_days_until_renewal(self):
        assert TenantSubscription(current_period_end=None).days_until_renewal is None
        future = TenantSubscription(current_period_end=datetime.now(UTC) + timedelta(days=10, hours=1))
        assert future.days_until_renewal == 10
        past = TenantSubscription(current_period_end=datetime.now(UTC) - timedelta(days=3))
        assert past.days_until_renewal == 0


class TestTeamInvitation:
    def test_create_invitation(self):
        tenant_id, inviter = uuid.uuid4(), uuid.uuid4()
        before = datetime.now(UTC)
        invitation = TeamInvitation.create_invitation(tenant_id, "new@x.io", "editor", inviter, expiry_days=3)
        assert invitation.tenant_id == tenant_id
        assert invitation.email == "new@x.io"
        assert invitation.role == "editor"
        assert invitation.invited_by == inviter
        assert invitation.status == InvitationStatus.PENDING
        assert len(invitation.token) >= 32
        assert before + timedelta(days=3) <= invitation.expires_at <= datetime.now(UTC) + timedelta(days=3)
        assert invitation.is_expired is False
        assert invitation.is_pending is True

    def test_tokens_are_unique(self):
        assert TeamInvitation.generate_token() != TeamInvitation.generate_token()

    def test_expired_invitation_is_not_pending(self):
        invitation = TeamInvitation(
            status=InvitationStatus.PENDING, expires_at=datetime.now(UTC) - timedelta(seconds=1)
        )
        assert invitation.is_expired is True
        assert invitation.is_pending is False

    def test_state_transitions(self):
        invitation = TeamInvitation(status=InvitationStatus.PENDING, expires_at=datetime.now(UTC) + timedelta(days=1))
        invitation.accept()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.accepted_at is not None
        assert invitation.is_pending is False
        invitation.revoke()
        assert invitation.status == InvitationStatus.REVOKED
        assert invitation.revoked_at is not None
        invitation.mark_expired()
        assert invitation.status == InvitationStatus.EXPIRED


class TestTenantAccountJoin:
    @pytest.mark.parametrize(
        ("role", "owner", "admin", "edit"),
        [
            (AccountRole.OWNER, True, True, True),
            (AccountRole.ADMIN, False, True, True),
            (AccountRole.EDITOR, False, False, True),
        ],
    )
    def test_role_helpers(self, role, owner, admin, edit):
        join = TenantAccountJoin(role=role)
        assert join.is_owner is owner
        assert join.is_admin is admin
        assert join.can_edit is edit

    def test_lowest_role_cannot_edit(self):
        others = [r for r in AccountRole if r not in (AccountRole.OWNER, AccountRole.ADMIN, AccountRole.EDITOR)]
        assert others, "expected at least one read-only role"
        assert TenantAccountJoin(role=others[0]).can_edit is False


class TestTenantComputeConfig:
    def test_table_and_to_dict(self):
        assert TenantComputeConfig.__tablename__ == "tenant_compute_configs"
        tid = uuid.uuid4()
        cfg = TenantComputeConfig(tenant_id=tid, s3_bucket="bucket", s3_region="eu-west-1", created_at=NOW)
        data = cfg.to_dict()
        assert data["tenant_id"] == str(tid)
        assert data["s3_bucket"] == "bucket"
        assert data["s3_region"] == "eu-west-1"
        assert data["created_at"] == NOW.isoformat()
        assert data["updated_at"] is None


class TestLoadTestRun:
    def test_duration_and_activity(self):
        run = LoadTestRun(status=LoadTestRunStatus.RUNNING, started_at=NOW, completed_at=NOW + timedelta(seconds=90))
        assert run.duration_seconds == 90.0
        assert run.is_active is True
        finished = LoadTestRun(status=LoadTestRunStatus.COMPLETED, started_at=NOW)
        assert finished.duration_seconds is None
        assert finished.is_active is False

    def test_to_dict_includes_computed_fields(self):
        run = LoadTestRun(status=LoadTestRunStatus.PENDING, started_at=NOW, completed_at=NOW + timedelta(seconds=5))
        data = run.to_dict(exclude={"k6_script"})
        assert data["duration_seconds"] == 5.0
        assert data["is_active"] is True
        assert "k6_script" not in data


class TestLoadTestScenario:
    def test_render_prompt_defaults_when_missing(self):
        assert LoadTestScenario(prompts=None).render_prompt() == {"role": "user", "content": "Hello"}
        assert LoadTestScenario(prompts=[{"content": "a"}]).render_prompt(3) == {"role": "user", "content": "Hello"}

    def test_render_prompt_non_template_returned_as_copy(self):
        prompts = [{"role": "system", "content": "{{name}}"}]
        scenario = LoadTestScenario(prompts=prompts)
        rendered = scenario.render_prompt()
        assert rendered == {"role": "system", "content": "{{name}}"}
        assert rendered is not prompts[0]

    def test_render_prompt_template_variables(self):
        scenario = LoadTestScenario(
            prompts=[
                {
                    "is_template": True,
                    "content": "{{city}}|{{empty}}|{{n}}|{{f}}|{{id}}|{{odd}}|{{unknown}}|{{implicit}}",
                }
            ],
            variables={
                "city": {"type": "list", "values": ["Paris"]},
                "empty": {"type": "list", "values": []},
                "n": {"type": "random_int", "min": 5, "max": 5},
                "f": {"type": "random_float", "min": 2.0, "max": 2.0},
                "id": {"type": "uuid"},
                "odd": {"type": "mystery"},
                "implicit": {"values": ["X"]},
            },
        )
        rendered = scenario.render_prompt()
        assert rendered["role"] == "user"
        city, empty, n, f, uid, odd, unknown, implicit = rendered["content"].split("|")
        assert (city, empty, n, f) == ("Paris", "", "5", "2.00")
        assert uuid.UUID(uid)
        assert odd == "{{odd}}"
        assert unknown == "{{unknown}}"
        assert implicit == "X"

    def test_render_prompt_template_without_variables(self):
        scenario = LoadTestScenario(prompts=[{"is_template": True, "role": "assistant", "content": "hi {{x}}"}])
        assert scenario.render_prompt() == {"role": "assistant", "content": "hi {{x}}"}

    def test_think_time_constant(self):
        scenario = LoadTestScenario(think_time_config={"min_ms": 250, "max_ms": 900, "distribution": "constant"})
        assert scenario.get_think_time_ms() == 250

    def test_think_time_uniform_default_bounds(self):
        value = LoadTestScenario(think_time_config=None).get_think_time_ms()
        assert 1000 <= value <= 3000

    def test_think_time_exponential_is_clamped(self):
        scenario = LoadTestScenario(think_time_config={"min_ms": 100, "max_ms": 200, "distribution": "exponential"})
        for _ in range(20):
            assert 100 <= scenario.get_think_time_ms() <= 200


class TestUploadFile:
    def test_to_dict_and_helpers(self):
        fid, creator = uuid.uuid4(), uuid.uuid4()
        upload = UploadFile(
            id=fid,
            created_by=creator,
            name="pic.png",
            key="k/pic.png",
            size=2 * 1024 * 1024,
            file_type=FileType.IMAGE,
            source=FileSource.UPLOAD,
            metadata_={"w": 1},
        )
        data = upload.to_dict()
        assert data["id"] == str(fid)
        assert data["created_by"] == str(creator)
        assert data["file_type"] == "IMAGE"
        assert data["source"] == "UPLOAD"
        assert data["metadata"] == {"w": 1}
        assert upload.url == f"/files/{fid}"
        assert upload.size_mb == 2.0
        assert upload.is_image() is True
        assert upload.is_document() is False
        assert UploadFile(file_type=FileType.DOCUMENT).is_document() is True


class TestUsageAnalytics:
    def test_get_or_create_returns_existing(self):
        existing = UsageAnalytics(total_count=3, credits_consumed=1)
        session = MagicMock()
        session.query.return_value.filter_by.return_value.first.return_value = existing
        tenant_id = uuid.uuid4()
        record = UsageAnalytics.get_or_create(session, tenant_id, "chat", date(2026, 1, 1))
        assert record is existing
        session.add.assert_not_called()
        session.query.return_value.filter_by.assert_called_once_with(
            tenant_id=tenant_id, agent_id=None, date=date(2026, 1, 1), metric_type="chat"
        )

    def test_get_or_create_creates_and_flushes(self):
        session = MagicMock()
        session.query.return_value.filter_by.return_value.first.return_value = None
        tenant_id, agent_id = uuid.uuid4(), uuid.uuid4()
        record = UsageAnalytics.get_or_create(session, tenant_id, "chat", date(2026, 1, 1), agent_id=agent_id)
        assert (record.tenant_id, record.agent_id, record.metric_type) == (tenant_id, agent_id, "chat")
        assert (record.total_count, record.credits_consumed) == (0, 0)
        session.add.assert_called_once_with(record)
        session.flush.assert_called_once()

    def test_increment(self):
        record = UsageAnalytics(total_count=1, credits_consumed=2)
        record.increment()
        record.increment(count=4, credits=3)
        assert record.total_count == 6
        assert record.credits_consumed == 5


class TestUserOAuthToken:
    def test_tokens_are_encrypted_at_rest(self):
        token = UserOAuthToken()
        assert token.access_token is None
        assert token.refresh_token is None
        token.access_token = "access"
        token.refresh_token = "refresh"
        assert token._access_token_enc != "access"
        assert decrypt_value(token._access_token_enc) == "access"
        assert token.access_token == "access"
        assert token.refresh_token == "refresh"
        token.access_token = None
        token.refresh_token = None
        assert token._access_token_enc is None
        assert token._refresh_token_enc is None

    def test_undecryptable_tokens_read_as_none(self):
        token = UserOAuthToken()
        token._access_token_enc = "rotated-key-ciphertext"
        token._refresh_token_enc = "rotated-key-ciphertext"
        assert token.access_token is None
        assert token.refresh_token is None

    def test_encrypt_failure_raises_runtime_error(self, monkeypatch):
        import src.services.agents.security as security

        monkeypatch.setattr(security, "encrypt_value", _boom)
        token = UserOAuthToken()
        with pytest.raises(RuntimeError, match="access_token"):
            token.access_token = "a"
        with pytest.raises(RuntimeError, match="refresh_token"):
            token.refresh_token = "r"

    def test_to_dict(self):
        account_id = uuid.uuid4()
        token = UserOAuthToken(account_id=account_id, oauth_app_id=3, provider_email="a@b.c", token_expires_at=NOW)
        token.access_token = "access"
        data = token.to_dict()
        assert data["account_id"] == str(account_id)
        assert data["provider_email"] == "a@b.c"
        assert data["has_access_token"] is True
        assert data["has_refresh_token"] is False
        assert data["token_expires_at"] == NOW.isoformat()
        assert "access" not in {str(v) for v in data.values()}
        bare = UserOAuthToken().to_dict(include_token_status=False)
        assert "has_access_token" not in bare
        assert UserOAuthToken().to_dict()["token_expires_at"] is None


class TestWorkflowExecution:
    def test_lifecycle(self):
        wf = WorkflowExecution()
        wf.mark_started()
        assert wf.status == WorkflowExecutionStatus.RUNNING
        assert datetime.fromisoformat(wf.started_at)
        assert wf.is_resumable is True
        assert wf.is_terminal is False
        wf.mark_paused()
        assert wf.status == WorkflowExecutionStatus.PAUSED
        assert wf.is_resumable is True
        wf.mark_completed({"answer": 42})
        assert wf.status == WorkflowExecutionStatus.COMPLETED
        assert wf.final_result == {"answer": 42}
        assert wf.is_terminal is True
        assert wf.is_resumable is False

    def test_completed_without_result_failed_and_cancelled(self):
        wf = WorkflowExecution()
        wf.mark_completed()
        assert wf.final_result is None
        wf.mark_failed("exploded")
        assert wf.status == WorkflowExecutionStatus.FAILED
        assert wf.error == "exploded"
        assert wf.is_terminal is True
        wf.mark_cancelled()
        assert wf.status == WorkflowExecutionStatus.CANCELLED
        assert wf.completed_at is not None
        assert wf.is_terminal is True


class TestWorkflowStepExecution:
    def test_lifecycle(self):
        step = WorkflowStepExecution()
        assert step.duration_seconds is None
        step.mark_started()
        assert step.status == WorkflowStepStatus.RUNNING
        assert step.duration_seconds is None
        step.mark_completed(output="result", output_key="k")
        assert step.status == WorkflowStepStatus.COMPLETED
        assert step.output_data == "result"
        assert step.output_key == "k"
        assert step.duration_seconds >= 0

    def test_completed_without_output_failed_and_skipped(self):
        step = WorkflowStepExecution()
        step.mark_completed()
        assert step.output_data is None
        assert step.output_key is None
        step.mark_failed("bad")
        assert step.status == WorkflowStepStatus.FAILED
        assert step.error == "bad"
        step.mark_skipped("not needed")
        assert step.status == WorkflowStepStatus.SKIPPED
        assert step.skip_reason == "not needed"

    def test_duration_from_timestamps(self):
        step = WorkflowStepExecution(started_at=NOW.isoformat(), completed_at=(NOW + timedelta(seconds=12)).isoformat())
        assert step.duration_seconds == 12.0
        assert WorkflowStepExecution(started_at="garbage", completed_at="also garbage").duration_seconds is None


class TestSchemas:
    def test_agent_domain_subdomain_cannot_be_blank(self):
        with pytest.raises(ValidationError, match="Subdomain cannot be empty"):
            AgentDomainUpdate(subdomain="   ")
        assert AgentDomainUpdate(subdomain="bot").subdomain == "bot"
        assert AgentDomainUpdate().subdomain is None

    def test_chat_page_config_hex_colours(self):
        cfg = ChatPageConfig(primary_color="#FF5733", secondary_color="#abc", text_color=None)
        assert cfg.primary_color == "#FF5733"
        assert cfg.secondary_color == "#abc"
        with pytest.raises(ValidationError, match="hex format"):
            ChatPageConfig(primary_color="red")
        with pytest.raises(ValidationError, match="Invalid hex color format"):
            ChatPageConfig(background_color="#12345")

    def test_autonomous_config_create_schedule(self):
        cfg = AutonomousConfigCreate(goal="Summarise open issues", schedule="hourly")
        assert cfg.schedule == "hourly"
        assert AutonomousConfigCreate(goal="Summarise open issues", schedule="0 */4 * * *").schedule == "0 */4 * * *"
        with pytest.raises(ValidationError, match="Invalid schedule"):
            AutonomousConfigCreate(goal="Summarise open issues", schedule="whenever")

    def test_autonomous_config_update_schedule(self):
        assert AutonomousConfigUpdate().schedule is None
        assert AutonomousConfigUpdate(schedule="daily").schedule == "daily"
        with pytest.raises(ValidationError, match="Invalid schedule"):
            AutonomousConfigUpdate(schedule="not a cron")
