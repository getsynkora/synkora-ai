"""Additional unit tests for S3StorageService (boto3 client mocked)."""

import io
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from src.services.storage import s3_storage
from src.services.storage.s3_storage import S3StorageService, get_s3_storage, kb_storage_key

CACHE_ATTRS = (
    "_cached_s3_client",
    "_cached_presigned_client",
    "_cached_bucket_name",
    "_cached_region",
    "_cached_internal_endpoint_url",
    "_cached_public_endpoint_url",
)


@pytest.fixture(autouse=True)
def _reset_s3_service_cache(monkeypatch):
    """The class caches clients/config; keep every test isolated from that cache."""
    for attr in CACHE_ATTRS:
        monkeypatch.setattr(S3StorageService, attr, None)
    monkeypatch.setattr(S3StorageService, "_cache_initialized", False)


@pytest.fixture
def client():
    return MagicMock()


@pytest.fixture
def service(client):
    with patch("src.services.storage.s3_storage.boto3") as boto3:
        boto3.client.return_value = client
        svc = S3StorageService(bucket_name="test-bucket", region="us-east-1", access_key="key", secret_key="secret")
    svc.s3_client = client
    return svc


def _client_error(operation):
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, operation)


class _Stream:
    def __init__(self, *chunks):
        self._chunks = list(chunks)
        self.sizes = []

    async def read(self, size):
        self.sizes.append(size)
        return self._chunks.pop(0) if self._chunks else b""


class TestCachedInit:
    def test_cached_default_config_without_bucket_raises(self, monkeypatch):
        monkeypatch.setattr(S3StorageService, "_cache_initialized", True)
        monkeypatch.setattr(S3StorageService, "_cached_bucket_name", None)

        with pytest.raises(ValueError, match="S3 bucket name must be provided"):
            S3StorageService()

    def test_cached_clients_are_reused(self, monkeypatch, client):
        monkeypatch.setattr(S3StorageService, "_cache_initialized", True)
        monkeypatch.setattr(S3StorageService, "_cached_bucket_name", "cached-bucket")
        monkeypatch.setattr(S3StorageService, "_cached_region", "eu-west-1")
        monkeypatch.setattr(S3StorageService, "_cached_s3_client", client)

        with patch("src.services.storage.s3_storage.boto3") as boto3:
            default = S3StorageService()
            other_bucket = S3StorageService(bucket_name="other")

        boto3.client.assert_not_called()
        assert default.bucket_name == "cached-bucket"
        assert default.region == "eu-west-1"
        assert default.s3_client is client
        assert other_bucket.bucket_name == "other"


class TestUploadFile:
    def test_file_object_uploaded_with_content_disposition(self, service, client):
        file_obj = io.BytesIO(b"report")

        result = service.upload_file(file_obj, "reports/r.pdf", content_disposition="attachment")

        args = client.upload_fileobj.call_args
        assert args.args[0] is file_obj
        assert args.kwargs["ExtraArgs"] == {"ContentType": "application/pdf", "ContentDisposition": "attachment"}
        assert result["key"] == "reports/r.pdf"
        assert result["bucket"] == "test-bucket"


class TestListFiles:
    def test_lists_objects(self, service, client):
        modified = datetime(2025, 1, 1, tzinfo=UTC)
        client.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "a.txt", "Size": 3, "LastModified": modified, "ETag": '"abc"'},
                {"Key": "b.txt", "Size": 0, "ETag": '"def"'},
            ]
        }

        files = service.list_files(prefix="docs/", max_keys=10)

        client.list_objects_v2.assert_called_once_with(Bucket="test-bucket", Prefix="docs/", MaxKeys=10)
        assert files == [
            {"key": "a.txt", "size": 3, "last_modified": modified.isoformat(), "etag": "abc"},
            {"key": "b.txt", "size": 0, "last_modified": None, "etag": "def"},
        ]

    def test_client_error_is_wrapped(self, service, client):
        client.list_objects_v2.side_effect = _client_error("ListObjectsV2")

        with pytest.raises(Exception, match="S3 listing failed"):
            service.list_files()


class TestDownloadFileContent:
    @pytest.mark.parametrize(
        ("url", "key"),
        [
            ("s3://test-bucket/docs/a.txt", "docs/a.txt"),
            ("https://test-bucket.s3.us-east-1.amazonaws.com/docs/a.txt", "docs/a.txt"),
            ("docs/a.txt", "docs/a.txt"),
        ],
    )
    async def test_key_is_extracted_from_url(self, service, url, key):
        service.download_file = MagicMock(return_value=b"content")

        assert await service.download_file_content(url) == b"content"
        service.download_file.assert_called_once_with(key)

    @pytest.mark.parametrize(
        "url",
        ["s3://bucket-only", "https://test-bucket.s3.us-east-1.amazonaws.com", "https://example.com/docs/a.txt"],
    )
    async def test_invalid_urls_rejected(self, service, url):
        service.download_file = MagicMock()

        with pytest.raises(ValueError, match="Invalid S3 URL format"):
            await service.download_file_content(url)

        service.download_file.assert_not_called()


class TestUploadFileStreaming:
    async def test_multipart_upload_of_chunks(self, service, client):
        client.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        client.upload_part.side_effect = [{"ETag": "etag-1"}, {"ETag": "etag-2"}]
        stream = _Stream(b"aaaa", b"bb")

        result = await service.upload_file_streaming(stream, "big/file.csv", metadata={"rows": 2}, chunk_size=4)

        client.create_multipart_upload.assert_called_once_with(
            Bucket="test-bucket", Key="big/file.csv", ContentType="text/csv", Metadata={"rows": "2"}
        )
        assert stream.sizes == [4, 4, 4]
        assert [call.kwargs["PartNumber"] for call in client.upload_part.call_args_list] == [1, 2]
        assert [call.kwargs["Body"] for call in client.upload_part.call_args_list] == [b"aaaa", b"bb"]
        client.complete_multipart_upload.assert_called_once_with(
            Bucket="test-bucket",
            Key="big/file.csv",
            UploadId="upload-1",
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": "etag-1"}, {"PartNumber": 2, "ETag": "etag-2"}]},
        )
        client.abort_multipart_upload.assert_not_called()
        assert result == {
            "bucket": "test-bucket",
            "key": "big/file.csv",
            "url": "s3://test-bucket/big/file.csv",
            "region": "us-east-1",
            "size": 6,
        }

    async def test_empty_stream_uploads_empty_object(self, service, client):
        client.create_multipart_upload.return_value = {"UploadId": "upload-1"}

        result = await service.upload_file_streaming(_Stream(), "empty.bin", content_type="application/x-thing")

        client.abort_multipart_upload.assert_called_once_with(
            Bucket="test-bucket", Key="empty.bin", UploadId="upload-1"
        )
        client.put_object.assert_called_once_with(
            Bucket="test-bucket", Key="empty.bin", Body=b"", ContentType="application/x-thing"
        )
        client.complete_multipart_upload.assert_not_called()
        assert result["size"] == 0

    async def test_part_failure_aborts_upload_and_wraps_client_error(self, service, client):
        client.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        client.upload_part.side_effect = _client_error("UploadPart")
        client.abort_multipart_upload.side_effect = RuntimeError("abort failed too")

        with pytest.raises(Exception, match="S3 streaming upload failed"):
            await service.upload_file_streaming(_Stream(b"data"), "unknown-extension")

        client.abort_multipart_upload.assert_called_once_with(
            Bucket="test-bucket", Key="unknown-extension", UploadId="upload-1"
        )
        assert client.create_multipart_upload.call_args.kwargs["ContentType"] == "application/octet-stream"
        client.complete_multipart_upload.assert_not_called()

    async def test_stream_read_error_aborts_and_propagates(self, service, client):
        client.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        stream = MagicMock()
        stream.read = AsyncMock(side_effect=OSError("connection reset"))

        with pytest.raises(OSError, match="connection reset"):
            await service.upload_file_streaming(stream, "a.txt")

        client.abort_multipart_upload.assert_called_once()

    async def test_create_multipart_client_error_is_wrapped(self, service, client):
        client.create_multipart_upload.side_effect = _client_error("CreateMultipartUpload")

        with pytest.raises(Exception, match="S3 streaming upload failed"):
            await service.upload_file_streaming(_Stream(b"data"), "a.txt")

        client.abort_multipart_upload.assert_not_called()


class TestKbStorageKey:
    def test_non_string_or_empty_ref_is_rejected(self):
        tenant_id = uuid.uuid4()

        assert kb_storage_key(None, 1, tenant_id, "bucket") is None
        assert kb_storage_key("", 1, tenant_id, "bucket") is None
        assert kb_storage_key(123, 1, tenant_id, "bucket") is None

    def test_tenant_scoped_keys_are_accepted(self):
        tenant_id = uuid.uuid4()
        key = f"tenants/{tenant_id}/uploads/a.pdf"

        assert kb_storage_key(key, 5, tenant_id, "bucket") == key
        assert kb_storage_key(f"s3://bucket/{key}", 5, tenant_id, "bucket") == key

    def test_own_knowledge_base_prefix_is_accepted(self):
        tenant_id = uuid.uuid4()

        assert kb_storage_key("knowledge-bases/kb-5/doc.pdf", 5, tenant_id, "bucket") == "knowledge-bases/kb-5/doc.pdf"
        assert (
            kb_storage_key("s3://bucket/knowledge-bases/kb-5/doc.pdf", 5, tenant_id, "bucket")
            == "knowledge-bases/kb-5/doc.pdf"
        )

    def test_foreign_references_are_rejected(self):
        tenant_id = uuid.uuid4()

        assert kb_storage_key("knowledge-bases/kb-6/doc.pdf", 5, tenant_id, "bucket") is None
        assert kb_storage_key(f"tenants/{uuid.uuid4()}/uploads/a.pdf", 5, tenant_id, "bucket") is None
        assert kb_storage_key("s3://other-bucket/knowledge-bases/kb-5/doc.pdf", 5, tenant_id, "bucket") is None
        assert kb_storage_key("https://example.com/knowledge-bases/kb-5/doc.pdf", 5, tenant_id, "bucket") is None
        assert kb_storage_key("misc/notes.txt", 5, tenant_id, "bucket") is None


class TestGetS3Storage:
    def test_singleton_is_created_once(self, monkeypatch):
        monkeypatch.setattr(s3_storage, "_s3_storage_instance", None)

        with patch.object(s3_storage, "S3StorageService") as service_cls:
            first = get_s3_storage()
            second = get_s3_storage()

        service_cls.assert_called_once_with()
        assert first is second is service_cls.return_value
