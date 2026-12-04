"""Security: storage references are confined to the owning knowledge base / tenant."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from src.services.storage.s3_storage import kb_storage_key

TENANT = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
BUCKET = "bucket"


@pytest.mark.unit
class TestKbStorageKey:
    @pytest.mark.parametrize(
        "ref,expected",
        [
            ("s3://bucket/knowledge-bases/kb-7/uploads/a.pdf", "knowledge-bases/kb-7/uploads/a.pdf"),
            (
                "knowledge-bases/kb-7/documents/doc-1/images/image_1.png",
                "knowledge-bases/kb-7/documents/doc-1/images/image_1.png",
            ),
            (f"s3://bucket/tenants/{TENANT}/slack/2026/01/01/m.json", f"tenants/{TENANT}/slack/2026/01/01/m.json"),
        ],
    )
    def test_accepts_own_kb_and_tenant_objects(self, ref, expected):
        assert kb_storage_key(ref, 7, TENANT, BUCKET) == expected

    @pytest.mark.parametrize(
        "ref",
        [
            "s3://bucket/knowledge-bases/kb-8/uploads/a.pdf",  # another KB
            "s3://bucket/knowledge-bases/kb-77/uploads/a.pdf",  # prefix confusion
            f"s3://bucket/tenants/{OTHER}/secret.pdf",  # another tenant
            "s3://other-bucket/knowledge-bases/kb-7/uploads/a.pdf",  # another bucket
            "s3://bucket/agent-uploads/shot.png",  # unscoped object
            "s3://bucket/knowledge-bases/kb-7/../kb-8/a.pdf",  # traversal-looking key
            "https://evil.example/knowledge-bases/kb-7/a.pdf",
            "",
            None,
        ],
    )
    def test_rejects_foreign_objects(self, ref):
        assert kb_storage_key(ref, 7, TENANT, BUCKET) is None


@pytest.fixture
def s3_service():
    with (
        patch("src.services.storage.s3_storage.boto3") as mock_boto3,
        patch.dict(
            "os.environ",
            {
                "AWS_S3_BUCKET": "test-bucket",
                "AWS_ENDPOINT_URL": "http://minio:9000",
                "AWS_PUBLIC_ENDPOINT_URL": "http://localhost:9000",
            },
        ),
    ):
        client = MagicMock()
        mock_boto3.client.return_value = client
        from src.services.storage.s3_storage import S3StorageService

        service = S3StorageService()
        service.s3_client = client
        body = MagicMock()
        body.read.return_value = b"bytes"
        client.get_object.return_value = {"Body": body}
        yield service, client


@pytest.mark.unit
@pytest.mark.asyncio
class TestDownloadIfOwnUrl:
    async def test_downloads_object_in_tenant_scope(self, s3_service):
        service, client = s3_service
        url = f"http://localhost:9000/test-bucket/tenants/{TENANT}/screenshots/s.png?X-Amz-Signature=x"
        assert await service.download_if_own_url(url, tenant=TENANT) == b"bytes"
        client.get_object.assert_called_once_with(Bucket="test-bucket", Key=f"tenants/{TENANT}/screenshots/s.png")

    async def test_refuses_other_tenant_object(self, s3_service):
        service, client = s3_service
        url = f"http://localhost:9000/test-bucket/tenants/{OTHER}/screenshots/s.png"
        assert await service.download_if_own_url(url, tenant=TENANT) is None
        client.get_object.assert_not_called()

    async def test_relative_key_is_rooted_in_tenant(self, s3_service):
        service, client = s3_service
        await service.download_if_own_url("http://localhost:9000/test-bucket/agent-uploads/shot.png", tenant=TENANT)
        client.get_object.assert_called_once_with(Bucket="test-bucket", Key=f"tenants/{TENANT}/agent-uploads/shot.png")

    async def test_refuses_without_tenant(self, s3_service):
        service, client = s3_service
        assert await service.download_if_own_url("http://localhost:9000/test-bucket/agent-uploads/shot.png") is None
        client.get_object.assert_not_called()


@pytest.mark.unit
class TestSlackStorageTenant:
    def test_resolves_tenant_from_dict_object_and_config(self):
        from src.services.agents.internal_tools.slack_tools import _storage_tenant

        assert _storage_tenant({"tenant_id": TENANT}, None) == TENANT
        assert _storage_tenant(MagicMock(tenant_id=uuid.UUID(TENANT)), None) == TENANT
        assert _storage_tenant(None, {"_runtime_context": MagicMock(tenant_id=TENANT)}) == TENANT
        assert _storage_tenant({"agent_id": "x"}, None) is None
        assert _storage_tenant({"tenant_id": "not-a-uuid"}, None) is None

    @pytest.mark.asyncio
    async def test_upload_file_passes_runtime_tenant(self):
        from unittest.mock import AsyncMock

        from src.services.agents.internal_tools.slack_tools import internal_slack_upload_file

        slack = AsyncMock()
        slack.files_upload_v2.return_value = {"file": {"id": "F1", "permalink": "p"}}
        s3 = MagicMock()
        s3.download_if_own_url = AsyncMock(return_value=b"own")
        with (
            patch("src.services.agents.internal_tools.slack_tools._get_slack_client", AsyncMock(return_value=slack)),
            patch("src.services.agents.internal_tools.slack_tools.get_s3_storage", return_value=s3),
        ):
            await internal_slack_upload_file(
                channel_id="C1",
                filename="a.png",
                file_url="http://localhost:9000/b/x.png",
                runtime_context={"tenant_id": TENANT},
            )
        s3.download_if_own_url.assert_awaited_once_with("http://localhost:9000/b/x.png", tenant=TENANT)
