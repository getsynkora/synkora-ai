"""
Application configuration settings.

This module provides a centralized configuration management system using Pydantic Settings.
All configuration values are loaded from environment variables with validation and defaults.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .celery import CeleryConfig
from .database import DatabaseConfig
from .feature import (
    AWSConfig,
    BotWorkerConfig,
    CompanyBrainConfig,
    ComputeConfig,
    DOConfig,
    DomainConfig,
    FileUploadConfig,
    GCPConfig,
    HttpConfig,
    LangfuseConfig,
    LLMConfig,
    MonitoringConfig,
    StripeConfig,
    TracingConfig,
    VectorDBConfig,
    WorkspaceConfig,
)
from .redis import RedisConfig
from .security import LoggingConfig, RateLimitConfig, SecurityConfig


class AppConfig(BaseSettings):
    """Application configuration."""

    app_env: Literal["development", "staging", "production", "test"] = Field(
        default="development",
        description="Application environment",
    )

    app_version: str = Field(
        default="0.1.0",
        description="Application version",
    )

    app_debug: bool = Field(
        default=False,
        description="Enable debug mode",
    )

    api_host: str = Field(
        default="0.0.0.0",
        description="API host",
    )

    api_port: int = Field(
        default=5001,
        description="API port",
    )

    api_base_url: str = Field(
        default="http://localhost:5001",
        validation_alias="WEBHOOK_BASE_URL",
        description="Public-facing base URL of the API server (used to construct webhook URLs).",
    )

    app_base_url: str | None = Field(
        default=None,
        validation_alias="APP_BASE_URL",
        description="Public-facing base URL for A2A same-instance routing and SSRF bypass.",
    )

    max_managed_tenants_default: int = Field(
        default=50,
        validation_alias="MAX_MANAGED_TENANTS_DEFAULT",
        description="Customer workspaces a tenant may create with a platform key, unless its plan sets "
        "features.max_managed_tenants.",
    )

    rate_limit_ip_burst_multiplier: int = Field(
        default=20,
        validation_alias="RATE_LIMIT_IP_BURST_MULTIPLIER",
        description="Requests that carry an API key or token are limited per credential at the endpoint's limit and "
        "also per client IP at this many times that limit, so several keys can share one server IP while a client "
        "sending random credentials is still bounded.",
    )

    chat_billing_precheck_all_channels: bool = Field(
        default=True,
        validation_alias="CHAT_BILLING_PRECHECK_ALL_CHANNELS",
        description="Run the dashboard chat's subscription/credit pre-check on every channel (widget, Slack, "
        "Telegram, WhatsApp, Teams, A2A, MCP, voice, scheduler, webhooks). Set to false to restore the old "
        "behaviour where only the dashboard chat and the public agent API were checked.",
    )

    bill_runs_without_conversation: bool = Field(
        default=False,
        validation_alias="BILL_RUNS_WITHOUT_CONVERSATION",
        description="Charge credits for delivered agent runs that save no assistant message (scheduled tasks, "
        "webhooks, sub-agents, workflow agents, replies cut short after content went out). Off by default: "
        "turning it on charges customers for runs that were free before, which is a pricing decision.",
    )

    agent_lens_enabled: bool = Field(
        default=True,
        validation_alias="AGENT_LENS_ENABLED",
        description="Enable Agent Lens observability (tool call logging). Set to false to disable without code changes.",
    )

    creator_payouts_enabled: bool = Field(
        default=False,
        validation_alias="CREATOR_PAYOUTS_ENABLED",
        description="Run the monthly creator payout task (moves money through Stripe Connect). Off unless set.",
    )
    agent_email_hourly_limit: int = Field(
        default=200,
        validation_alias="AGENT_EMAIL_HOURLY_LIMIT",
        description="Recipients per hour a tenant's agents may email.",
    )
    agent_email_anonymous_hourly_limit: int = Field(
        default=20,
        validation_alias="AGENT_EMAIL_ANONYMOUS_HOURLY_LIMIT",
        description="Recipients per hour a tenant's agents may email on behalf of anonymous (widget/public) users.",
    )

    allow_private_network_targets: bool | None = Field(
        default=None,
        validation_alias="ALLOW_PRIVATE_NETWORK_TARGETS",
        description="Let tenants point database connections and vector DBs at private/internal hosts. "
        "Unset: allowed only when APP_ENV is development or test. Synkora's own DB/Redis/Qdrant stay blocked.",
    )

    claude_code_local_execution_enabled: bool = Field(
        default=False,
        validation_alias="CLAUDE_CODE_LOCAL_EXECUTION_ENABLED",
        description="Let claude_code agents use Bash/Write/Edit/WebFetch and a custom cwd inside the API container. "
        "Only enable for single-tenant/self-hosted deployments.",
    )

    load_test_k6_host_network: bool = Field(
        default=False,
        validation_alias="LOAD_TEST_K6_HOST_NETWORK",
        description="Run k6 load-test containers with --network host (local development only).",
    )

    # Inbound webhook secrets (platform-level)
    whatsapp_app_secret: str | None = Field(
        default=None,
        validation_alias="WHATSAPP_APP_SECRET",
        description="Meta App Secret used to verify X-Hub-Signature-256 on WhatsApp Cloud API webhooks for bots "
        "that have no per-bot app secret.",
    )
    meta_app_secret: str | None = Field(
        default=None,
        validation_alias="META_APP_SECRET",
        description="Alias of WHATSAPP_APP_SECRET (used when WHATSAPP_APP_SECRET is not set).",
    )
    recall_webhook_secret: str | None = Field(
        default=None,
        validation_alias="RECALL_WEBHOOK_SECRET",
        description="Platform Recall.ai (Svix) webhook signing secret (whsec_...).",
    )

    @property
    def is_development(self) -> bool:
        """Check if running in development mode."""
        return self.app_env == "development"

    @property
    def is_production(self) -> bool:
        """Check if running in production mode."""
        return self.app_env == "production"


class Settings(
    # Application configs
    AppConfig,
    # Infrastructure configs
    DatabaseConfig,
    RedisConfig,
    CeleryConfig,
    # Security configs
    SecurityConfig,
    RateLimitConfig,
    LoggingConfig,
    # Feature configs
    HttpConfig,
    FileUploadConfig,
    LLMConfig,
    VectorDBConfig,
    MonitoringConfig,
    LangfuseConfig,
    StripeConfig,
    DomainConfig,
    BotWorkerConfig,
    WorkspaceConfig,
    ComputeConfig,
    CompanyBrainConfig,
    TracingConfig,
    # Cloud/serverless execution backends
    AWSConfig,
    GCPConfig,
    DOConfig,
):
    """Main application settings combining all config modules."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """
    Get cached settings instance.

    Returns:
        Settings: Application settings instance

    Note:
        This function is cached to avoid re-reading environment variables
        on every call. The cache is cleared when the process restarts.
    """
    return Settings()


# Export settings instance
settings = get_settings()
