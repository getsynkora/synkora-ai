"""Deleting an end user's uploaded files stays inside the workspace's own folder."""

import uuid
from unittest.mock import patch

import pytest

from src.services.privacy.end_user_data import EndUser, StoredFilesNotErased, _delete_stored_files, _owned_by


class FakeStorage:
    def __init__(self, keys, fail_on=None):
        self.keys = set(keys)
        self.fail_on = fail_on
        self.prefixes = []

    def list_files(self, prefix=""):
        self.prefixes.append(prefix)
        return [{"key": key} for key in sorted(self.keys) if key.startswith(prefix)]

    def delete_file(self, key):
        if key == self.fail_on:
            return False
        self.keys.discard(key)
        return True


def test_only_files_of_the_named_conversations_in_this_workspace_are_deleted():
    tenant, other_tenant, conversation, other_conversation = (uuid.uuid4() for _ in range(4))
    mine = f"tenants/{tenant}/chat-attachments/{conversation}/2026/01/01/a_photo.jpg"
    kept = {
        f"tenants/{tenant}/chat-attachments/{other_conversation}/2026/01/01/b.jpg",
        f"tenants/{other_tenant}/chat-attachments/{conversation}/2026/01/01/c.jpg",
        f"tenants/{tenant}/knowledge-base/doc.pdf",
    }
    storage = FakeStorage({mine, *kept})

    with patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage):
        assert _delete_stored_files(tenant, [conversation]) == 1

    assert storage.keys == kept
    assert all(p == f"tenants/{tenant}/chat-attachments/{conversation}/" for p in storage.prefixes)


def test_a_file_that_cannot_be_deleted_stops_the_erasure():
    tenant, conversation = uuid.uuid4(), uuid.uuid4()
    key = f"tenants/{tenant}/chat-attachments/{conversation}/a.jpg"
    with (
        patch("src.services.storage.s3_storage.get_s3_storage", return_value=FakeStorage({key}, fail_on=key)),
        pytest.raises(StoredFilesNotErased),
    ):
        _delete_stored_files(tenant, [conversation])


def test_an_end_user_must_be_named():
    with pytest.raises(ValueError):
        _owned_by(uuid.uuid4(), EndUser(external_org_id="org-1"))
