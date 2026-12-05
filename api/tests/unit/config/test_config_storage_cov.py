"""Coverage tests for src/config/storage.py."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

import src.config.storage as storage_mod
from src.config.storage import StorageConfig, get_storage_service


def _service(monkeypatch, config):
    monkeypatch.setattr(storage_mod, "storage_config", config)
    return get_storage_service()


@pytest.fixture
def local_service(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV", "test")
    config = StorageConfig(STORAGE_TYPE="local", STORAGE_LOCAL_PATH=str(tmp_path / "store"))
    return _service(monkeypatch, config), tmp_path / "store"


@pytest.fixture
def s3_service(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    config = StorageConfig(
        STORAGE_TYPE="s3", S3_BUCKET="bkt", S3_REGION="eu-west-1", S3_ACCESS_KEY="ak", S3_SECRET_KEY="", S3_ENDPOINT=""
    )
    with patch("boto3.client") as boto_client:
        service = _service(monkeypatch, config)
    return service, boto_client


@pytest.fixture
def azure_service(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    return _service(monkeypatch, StorageConfig(STORAGE_TYPE="azure"))


class TestStorageConfig:
    @pytest.mark.parametrize("env", ["production", "prod", "STAGING"])
    def test_local_storage_rejected_in_production(self, monkeypatch, env):
        monkeypatch.setenv("APP_ENV", env)

        with pytest.raises(ValueError, match="not allowed in production"):
            StorageConfig(STORAGE_TYPE="local")

    def test_s3_allowed_in_production(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")

        assert StorageConfig(STORAGE_TYPE="s3").STORAGE_TYPE == "s3"

    def test_relative_local_path_resolved_against_cwd(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APP_ENV", "test")
        monkeypatch.chdir(tmp_path)

        assert StorageConfig(STORAGE_TYPE="local", STORAGE_LOCAL_PATH="rel").local_storage_path == Path.cwd() / "rel"

    def test_ensure_local_storage_only_for_local(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APP_ENV", "test")
        target = tmp_path / "nope"

        StorageConfig(STORAGE_TYPE="s3", STORAGE_LOCAL_PATH=str(target)).ensure_local_storage()
        assert not target.exists()

        StorageConfig(STORAGE_TYPE="local", STORAGE_LOCAL_PATH=str(target)).ensure_local_storage()
        assert target.is_dir()


class TestLocalStorageService:
    def test_init_creates_directory(self, local_service):
        _, root = local_service

        assert root.is_dir()

    def test_save_get_and_delete_file(self, local_service):
        service, root = local_service

        saved = service.save_file("a/b/file.txt", b"hello")

        assert saved == str(root / "a/b/file.txt")
        assert (root / "a/b/file.txt").read_bytes() == b"hello"
        assert service.get_file_path("a/b/file.txt") == root / "a/b/file.txt"
        assert service.delete_file("a/b/file.txt") is True
        assert not (root / "a/b/file.txt").exists()
        assert service.delete_file("a/b/file.txt") is False

    def test_presigned_url_is_api_path(self, local_service):
        service, _ = local_service

        assert service.get_presigned_url("x/y.pdf") == "/api/files/x/y.pdf"


class TestS3StorageService:
    def test_init_builds_sigv4_client(self, s3_service):
        service, boto_client = s3_service

        kwargs = boto_client.call_args.kwargs
        assert boto_client.call_args.args == ("s3",)
        assert kwargs["region_name"] == "eu-west-1"
        assert kwargs["aws_access_key_id"] == "ak"
        assert kwargs["aws_secret_access_key"] is None
        assert kwargs["endpoint_url"] is None
        assert kwargs["config"].signature_version == "s3v4"
        assert service.s3_client is boto_client.return_value

    def test_save_file_puts_object_with_content_type(self, s3_service):
        service, _ = s3_service

        assert service.save_file("docs/report.PDF", b"data") == "docs/report.PDF"
        service.s3_client.put_object.assert_called_once_with(
            Bucket="bkt", Key="docs/report.PDF", Body=b"data", ContentType="application/pdf"
        )

    def test_content_type_lookup(self, s3_service):
        service, _ = s3_service

        assert service._get_content_type("a.png") == "image/png"
        assert service._get_content_type("a.jpeg") == "image/jpeg"
        assert service._get_content_type("a.unknown") == "application/octet-stream"

    @pytest.mark.parametrize(
        "url",
        ["https://s3/x?X-Amz-Algorithm=AWS4-HMAC-SHA256", "https://s3/x?AWSAccessKeyId=abc", "https://s3/x"],
    )
    def test_presigned_url(self, s3_service, url):
        service, _ = s3_service
        service.s3_client.generate_presigned_url.return_value = url

        assert service.get_presigned_url("k.txt", expiration=60) == url
        service.s3_client.generate_presigned_url.assert_called_once_with(
            "get_object", Params={"Bucket": "bkt", "Key": "k.txt"}, ExpiresIn=60
        )

    def test_presigned_url_client_error_wrapped(self, s3_service):
        service, _ = s3_service
        service.s3_client.generate_presigned_url.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject"
        )

        with pytest.raises(Exception, match="Failed to generate presigned URL"):
            service.get_presigned_url("k.txt")

    def test_local_only_operations_not_implemented(self, s3_service):
        service, _ = s3_service

        with pytest.raises(NotImplementedError, match="s3 storage not yet implemented"):
            service.get_file_path("k")
        with pytest.raises(NotImplementedError, match="s3 storage not yet implemented"):
            service.delete_file("k")


class TestAzureStorageService:
    def test_save_file_not_implemented(self, azure_service):
        with pytest.raises(NotImplementedError, match="Azure storage not yet implemented"):
            azure_service.save_file("a.txt", b"x")

    def test_presigned_url_not_implemented(self, azure_service):
        with pytest.raises(NotImplementedError, match="Presigned URLs not implemented for azure"):
            azure_service.get_presigned_url("a.txt")

    def test_unknown_storage_type_rejected_on_save(self, azure_service):
        azure_service.config = MagicMock(STORAGE_TYPE="gcs")

        with pytest.raises(ValueError, match="Unsupported storage type: gcs"):
            azure_service.save_file("a.txt", b"x")
