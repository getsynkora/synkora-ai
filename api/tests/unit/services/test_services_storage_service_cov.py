"""Additional unit tests for StorageService (DB session and storage config mocked)."""

import io
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models import FileType, UploadFile
from src.services.storage_service import StorageService


def _result(one=None, many=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = many or []
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


@pytest.fixture
def config():
    with patch("src.services.storage_service.storage_config") as mock_config:
        mock_config.MAX_FILE_SIZE = 1024
        mock_config.ALLOWED_EXTENSIONS = {".txt", ".zzunknown"}
        mock_config.STORAGE_TYPE = "local"
        mock_config.local_storage_path = Path("/srv/storage")
        yield mock_config


@pytest.fixture
def service(db, config):
    return StorageService(db)


class TestUploadFile:
    async def test_unknown_mime_type_defaults_to_octet_stream(self, service, db):
        service._store_local = AsyncMock()
        tenant_id = uuid.uuid4()

        uploaded = await service.upload_file(io.BytesIO(b"data"), "blob.zzunknown", tenant_id)

        assert isinstance(uploaded, UploadFile)
        assert uploaded.mime_type == "application/octet-stream"
        assert uploaded.file_type == FileType.OTHER
        assert uploaded.extension == ".zzunknown"
        assert uploaded.size == 4
        assert uploaded.key.startswith(f"{tenant_id}/") and uploaded.key.endswith(".zzunknown")
        service._store_local.assert_awaited_once()
        db.add.assert_called_once_with(uploaded)

    @pytest.mark.parametrize(
        ("storage_type", "message"),
        [("s3", "Use get_storage_service"), ("azure", "Azure storage not yet implemented")],
    )
    async def test_cloud_backends_are_not_supported_here(self, service, db, config, storage_type, message):
        config.STORAGE_TYPE = storage_type

        with pytest.raises(NotImplementedError, match=message):
            await service.upload_file(io.BytesIO(b"data"), "a.txt", uuid.uuid4())

        db.add.assert_not_called()
        db.commit.assert_not_awaited()


class TestListFiles:
    async def test_file_type_filter_is_applied(self, service, db):
        files = [SimpleNamespace(name="a.png")]
        db.execute.return_value = _result(many=files)

        assert await service.list_files(uuid.uuid4(), file_type=FileType.IMAGE, limit=5, offset=10) == files

        statement = db.execute.await_args.args[0]
        compiled = str(statement.compile(compile_kwargs={"literal_binds": False}))
        assert "file_type" in compiled.split("WHERE", 1)[1]
        assert statement._limit_clause.value == 5
        assert statement._offset_clause.value == 10


class TestFileLocation:
    def test_local_file_path_and_url(self, service):
        file = SimpleNamespace(id=uuid.uuid4(), key="tenant/2025/01/file.txt")

        assert service.get_file_path(file) == Path("/srv/storage/tenant/2025/01/file.txt")
        assert service.get_file_url(file) == f"/api/files/{file.id}"

    def test_cloud_storage_has_no_local_path(self, service, config):
        config.STORAGE_TYPE = "s3"
        file = SimpleNamespace(id=uuid.uuid4(), key="tenant/file.txt")

        assert service.get_file_path(file) is None
        assert service.get_file_url(file) == f"/api/files/{file.id}"
