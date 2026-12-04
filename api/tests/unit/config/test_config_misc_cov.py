"""Coverage tests for src/config/database.py, feature.py and security.py."""

import ssl
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from src.config import feature as feature_mod
from src.config.database import DatabaseConfig
from src.config.security import SecurityConfig, get_encryption_key

GOOD_KEY = "k" * 40
GOOD_FERNET = "f" * 44


def _db(**kwargs) -> DatabaseConfig:
    base = {"db_host": "localhost", "db_username": "u", "db_password": "p", "db_database": "d"}
    return DatabaseConfig(**{**base, **kwargs})


class TestDatabaseConfig:
    def test_sync_engine_options(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "test")
        cfg = _db()

        opts = cfg.sqlalchemy_engine_options

        assert opts["connect_args"] == {"options": "-c timezone=UTC"}
        assert opts["pool_reset_on_return"] == "rollback"
        assert opts["pool_size"] == cfg.sqlalchemy_pool_size
        assert opts["pool_use_lifo"] == cfg.sqlalchemy_pool_use_lifo

    def test_async_options_sslmode_disable(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "test")
        opts = _db(db_extras="sslmode=disable").sqlalchemy_async_engine_options

        assert opts["connect_args"]["ssl"] is False
        assert "statement_cache_size" not in opts["connect_args"]

    def test_async_options_invalid_sslmode_rejected(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "test")
        with pytest.raises(ValueError, match="Use sslmode=verify-full"):
            _ = _db(db_extras="sslmode=prefer").sqlalchemy_async_engine_options

    def test_async_options_client_cert_loaded(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "test")
        context = MagicMock()
        cfg = _db(db_extras="sslmode=verify-ca&sslrootcert=system&sslcert=/c.pem&sslkey=/k.pem")

        with patch("ssl.create_default_context", return_value=context) as create:
            opts = cfg.sqlalchemy_async_engine_options

        create.assert_called_once_with(cafile=None)
        context.load_cert_chain.assert_called_once_with("/c.pem", "/k.pem")
        assert context.check_hostname is False
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert opts["connect_args"]["ssl"] is context

    def test_async_options_pgbouncer_disables_statement_cache_and_pre_ping(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "test")
        opts = _db(pgbouncer_enabled=True, sqlalchemy_pool_pre_ping=True).sqlalchemy_async_engine_options

        assert opts["connect_args"]["statement_cache_size"] == 0
        assert opts["pool_pre_ping"] is False


class TestFeatureConfig:
    def test_cors_origins_split_and_stripped(self):
        cfg = feature_mod.HttpConfig(inner_cors_origins=" http://a.com , ,http://b.com")

        assert cfg.cors_origins == ["http://a.com", "http://b.com"]

    def test_allowed_extensions_split_and_stripped(self):
        cfg = feature_mod.FileUploadConfig(inner_allowed_extensions="txt, pdf,,md ")

        assert cfg.allowed_extensions == ["txt", "pdf", "md"]

    def test_empty_milvus_port_becomes_none(self):
        assert feature_mod.VectorDBConfig(milvus_port="").milvus_port is None
        assert feature_mod.VectorDBConfig(milvus_port="19530").milvus_port == 19530

    def test_stripe_is_configured(self):
        assert (
            feature_mod.StripeConfig(
                stripe_enabled=True, stripe_secret_key="sk", stripe_publishable_key="pk"
            ).is_configured
            is True
        )
        assert (
            feature_mod.StripeConfig(
                stripe_enabled=False, stripe_secret_key="sk", stripe_publishable_key="pk"
            ).is_configured
            is False
        )

    def test_aws_is_configured(self):
        full = feature_mod.AWSConfig(
            aws_access_key_id="a", aws_secret_access_key="s", aws_lambda_function_arn="arn:aws:lambda:x"
        )
        partial = feature_mod.AWSConfig(aws_access_key_id="a", aws_secret_access_key=None, aws_lambda_function_arn=None)

        assert full.is_configured is True
        assert partial.is_configured is False

    def test_gcp_is_configured(self):
        full = feature_mod.GCPConfig(gcp_project_id="p", gcp_service_account_json="{}", cloud_run_job_name="job")
        partial = feature_mod.GCPConfig(gcp_project_id="p", gcp_service_account_json=None, cloud_run_job_name=None)

        assert full.is_configured is True
        assert partial.is_configured is False

    def test_do_is_configured(self):
        full = feature_mod.DOConfig(do_api_token="t", do_functions_endpoint="https://faas.example/fn")
        partial = feature_mod.DOConfig(do_api_token="t", do_functions_endpoint=None)

        assert full.is_configured is True
        assert partial.is_configured is False


class TestSecurityConfig:
    def test_get_encryption_key_missing_raises(self, monkeypatch):
        monkeypatch.delenv("ENCRYPTION_KEY", raising=False)

        with pytest.raises(ValueError, match="ENCRYPTION_KEY environment variable is not set"):
            get_encryption_key()

    def test_get_encryption_key_returns_env_value(self, monkeypatch):
        monkeypatch.setenv("ENCRYPTION_KEY", "abc")

        assert get_encryption_key() == "abc"

    def test_short_secret_key_rejected(self):
        with pytest.raises(ValidationError, match="at least 32 characters"):
            SecurityConfig(secret_key="short", jwt_secret_key=GOOD_KEY, encryption_key=GOOD_FERNET)

    def test_placeholder_secret_key_rejected(self):
        with pytest.raises(ValidationError, match="Default placeholder key detected"):
            SecurityConfig(secret_key="your-" + "x" * 40, jwt_secret_key=GOOD_KEY, encryption_key=GOOD_FERNET)

    def test_short_encryption_key_rejected(self):
        with pytest.raises(ValidationError, match="valid Fernet key"):
            SecurityConfig(secret_key=GOOD_KEY, jwt_secret_key=GOOD_KEY, encryption_key="tooshort")

    def test_placeholder_encryption_key_rejected(self):
        with pytest.raises(ValidationError, match="Default placeholder ENCRYPTION_KEY"):
            SecurityConfig(secret_key=GOOD_KEY, jwt_secret_key=GOOD_KEY, encryption_key="YOUR-" + "x" * 45)

    def test_valid_config_and_asymmetric_flag(self):
        hs = SecurityConfig(secret_key=GOOD_KEY, jwt_secret_key=GOOD_KEY, encryption_key=GOOD_FERNET)
        rs = SecurityConfig(
            secret_key=GOOD_KEY, jwt_secret_key=GOOD_KEY, encryption_key=GOOD_FERNET, jwt_algorithm="RS256"
        )

        assert hs.is_asymmetric_jwt is False
        assert rs.is_asymmetric_jwt is True
