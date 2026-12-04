"""Additional coverage tests for S3 key ownership validation in the documents controller."""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.controllers.documents import _validate_s3_key_ownership


def _res(one=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    return result


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def tenant_id():
    return uuid.uuid4()


class TestValidateS3KeyOwnership:
    @pytest.mark.parametrize("key", ["knowledge-bases/kb-abc/file.pdf", "knowledge-bases/kb-1", "knowledge-bases"])
    async def test_kb_key_without_numeric_id_denied(self, db, tenant_id, key):
        assert await _validate_s3_key_ownership(key, tenant_id, db) is False
        db.execute.assert_not_awaited()

    async def test_kb_key_owned_by_tenant(self, db, tenant_id):
        db.execute.return_value = _res(MagicMock())

        assert await _validate_s3_key_ownership("knowledge-bases/kb-12/file.pdf", tenant_id, db) is True
        db.execute.assert_awaited_once()

    async def test_kb_key_of_other_tenant_denied(self, db, tenant_id):
        db.execute.return_value = _res(None)

        assert await _validate_s3_key_ownership("knowledge-bases/12/file.pdf", tenant_id, db) is False

    async def test_context_file_owned_by_tenant_agent(self, db, tenant_id):
        context_file = MagicMock()
        context_file.agent_id = uuid.uuid4()
        db.execute.side_effect = [_res(context_file), _res(MagicMock())]

        assert await _validate_s3_key_ownership("context-files/a/doc.txt", tenant_id, db) is True
        assert db.execute.await_count == 2

    async def test_context_file_of_other_tenant_agent_denied(self, db, tenant_id):
        context_file = MagicMock()
        context_file.agent_id = uuid.uuid4()
        db.execute.side_effect = [_res(context_file), _res(None)]

        assert await _validate_s3_key_ownership("agents/x/context-files/doc.txt", tenant_id, db) is False

    async def test_unknown_context_file_denied(self, db, tenant_id):
        db.execute.return_value = _res(None)

        assert await _validate_s3_key_ownership("context-files/a/doc.txt", tenant_id, db) is False
        db.execute.assert_awaited_once()

    async def test_context_file_without_agent_denied(self, db, tenant_id):
        context_file = MagicMock()
        context_file.agent_id = None
        db.execute.return_value = _res(context_file)

        assert await _validate_s3_key_ownership("context-files/a/doc.txt", tenant_id, db) is False

    @pytest.mark.parametrize("key", ["data-sources/abc/file.txt", "data-sources/5"])
    async def test_malformed_data_source_key_denied(self, db, tenant_id, key):
        assert await _validate_s3_key_ownership(key, tenant_id, db) is False
        db.execute.assert_not_awaited()

    async def test_data_source_key_owned_by_tenant(self, db, tenant_id):
        db.execute.return_value = _res(MagicMock())

        assert await _validate_s3_key_ownership("data-sources/5/file.txt", tenant_id, db) is True

    async def test_data_source_key_of_other_tenant_denied(self, db, tenant_id):
        db.execute.return_value = _res(None)

        assert await _validate_s3_key_ownership("data-sources/5/file.txt", tenant_id, db) is False

    @pytest.mark.parametrize("key", ["a//b", "a/../b", "./a", "a/b\x00c"])
    async def test_ambiguous_keys_denied(self, db, tenant_id, key):
        assert await _validate_s3_key_ownership(key, tenant_id, db) is False

    async def test_tenant_prefixed_key_allowed_without_lookup(self, db, tenant_id):
        assert await _validate_s3_key_ownership(f"documents/{tenant_id}/report.pdf", tenant_id, db) is True
        db.execute.assert_not_awaited()

    async def test_unrecognised_pattern_denied(self, db, tenant_id):
        assert await _validate_s3_key_ownership("misc/other/file.bin", tenant_id, db) is False
