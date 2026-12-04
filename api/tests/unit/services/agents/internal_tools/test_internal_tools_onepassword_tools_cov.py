"""Coverage tests for onepassword_tools.py (SDK fully mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import onepassword_tools as mod

APP = {"provider": "OnePassword", "api_token": "enc-token", "config": {"default_vault": "v-default"}}
CTX = {"oauth_apps": [{"provider": "github"}, APP]}
REVEAL_CTX = {"oauth_apps": [{**APP, "config": {"reveal_secret_values": True}}]}


async def _aiter(items):
    for item in items:
        yield item


@pytest.fixture
def client(monkeypatch):
    """Authenticated fake 1Password client returned by Client.authenticate."""
    fake = MagicMock()
    fake.secrets.resolve = AsyncMock(return_value="s3cret")
    fake.vaults.list_all = AsyncMock()
    fake.items.list = AsyncMock()
    fake.items.get = AsyncMock()
    fake.items.create = AsyncMock()
    fake.items.update = AsyncMock()
    fake.items.delete = AsyncMock()
    fake.items.archive = AsyncMock()
    fake.items.generate_password = AsyncMock(return_value="p" * 16)

    sdk_client = MagicMock()
    sdk_client.authenticate = AsyncMock(return_value=fake)
    monkeypatch.setattr(mod, "_SDK_AVAILABLE", True)
    monkeypatch.setattr(mod, "Client", sdk_client, raising=False)
    monkeypatch.setattr(
        mod,
        "ItemFieldType",
        SimpleNamespace(TEXT="TEXT", CONCEALED="CONCEALED", EMAIL="EMAIL", URL="URL", TOTP="TOTP"),
        raising=False,
    )
    monkeypatch.setattr(mod, "ItemField", lambda **kw: SimpleNamespace(**kw), raising=False)
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: f"dec:{v}")
    fake.sdk = sdk_client
    return fake


class TestHelpers:
    def test_get_app_from_object_context(self):
        assert mod._get_1password_app(SimpleNamespace(oauth_apps=[APP])) is APP

    def test_get_app_object_context_none_apps(self):
        assert mod._get_1password_app(SimpleNamespace(oauth_apps=None)) is None

    def test_get_app_no_match(self):
        assert mod._get_1password_app({"oauth_apps": [{"provider": "slack"}]}) is None
        assert mod._get_1password_app(object()) is None

    def test_reveal_allowed(self):
        assert mod._reveal_allowed(CTX) is False
        assert mod._reveal_allowed(CTX, {"reveal_secret_values": True}) is True
        assert mod._reveal_allowed(CTX, {"reveal_secret_values": "yes"}) is False
        assert mod._reveal_allowed(REVEAL_CTX) is True

    async def test_default_vault(self):
        assert await mod._get_default_vault(CTX) == "v-default"
        assert await mod._get_default_vault({"oauth_apps": [{"provider": "onepassword"}]}) is None


class TestGetClient:
    async def test_sdk_missing(self, monkeypatch):
        monkeypatch.setattr(mod, "_SDK_AVAILABLE", False)
        with pytest.raises(ValueError, match="SDK not installed"):
            await mod._get_1password_client(CTX)

    async def test_not_configured(self, client):
        with pytest.raises(ValueError, match="1Password not configured"):
            await mod._get_1password_client({"oauth_apps": []})

    async def test_no_token(self, client):
        with pytest.raises(ValueError, match="Service Account token not configured"):
            await mod._get_1password_client({"oauth_apps": [{"provider": "onepassword"}]})

    async def test_success(self, client):
        assert await mod._get_1password_client(CTX) is client
        client.sdk.authenticate.assert_awaited_once_with(
            auth="dec:enc-token", integration_name="Synkora", integration_version="1.0.0"
        )

    async def test_auth_failure(self, client):
        client.sdk.authenticate.side_effect = RuntimeError("bad token")
        with pytest.raises(ValueError, match="Failed to authenticate with 1Password: bad token"):
            await mod._get_1password_client(CTX)


class TestReadSecret:
    async def test_masked_by_default(self, client):
        result = await mod.internal_1password_read_secret("op://v/i/f", runtime_context=CTX)
        assert result == {
            "success": True,
            "value": "********",
            "masked": True,
            "reference": "op://v/i/f",
            "note": mod._MASKED_NOTE,
        }
        client.secrets.resolve.assert_awaited_once_with("op://v/i/f")

    async def test_revealed_when_opted_in(self, client):
        result = await mod.internal_1password_read_secret("op://v/i/f", runtime_context=REVEAL_CTX)
        assert result["value"] == "s3cret"
        assert "masked" not in result

    async def test_error(self, client):
        client.secrets.resolve.side_effect = RuntimeError("not found")
        result = await mod.internal_1password_read_secret("op://v/i/f", runtime_context=CTX)
        assert result == {"success": False, "error": "not found"}


class TestListVaults:
    async def test_success(self, client):
        client.vaults.list_all.return_value = _aiter(
            [SimpleNamespace(id="v1", title="Dev"), SimpleNamespace(id="v2", title="Prod")]
        )
        result = await mod.internal_1password_list_vaults(runtime_context=CTX)
        assert result == {"success": True, "vaults": [{"id": "v1", "name": "Dev"}, {"id": "v2", "name": "Prod"}]}

    async def test_error(self, client):
        client.vaults.list_all.side_effect = RuntimeError("denied")
        result = await mod.internal_1password_list_vaults(runtime_context=CTX)
        assert result == {"success": False, "error": "denied"}


class TestListItems:
    async def test_uses_default_vault(self, client):
        client.items.list.return_value = _aiter(
            [
                SimpleNamespace(id="i1", title="DB", vault_id="v-default", category="LOGIN"),
                SimpleNamespace(id="i2", title="Key", vault_id="v-default"),
            ]
        )
        result = await mod.internal_1password_list_items(runtime_context=CTX)
        assert result["success"] is True
        assert result["vault_id"] == "v-default"
        assert result["items"] == [
            {"id": "i1", "title": "DB", "vault_id": "v-default", "category": "LOGIN"},
            {"id": "i2", "title": "Key", "vault_id": "v-default", "category": None},
        ]
        client.items.list.assert_awaited_once_with("v-default")

    async def test_vault_required(self, client):
        ctx = {"oauth_apps": [{"provider": "onepassword", "api_token": "t"}]}
        result = await mod.internal_1password_list_items(runtime_context=ctx)
        assert result["success"] is False
        assert "vault_id is required" in result["error"]
        client.items.list.assert_not_awaited()

    async def test_error(self, client):
        client.items.list.side_effect = RuntimeError("boom")
        result = await mod.internal_1password_list_items(vault_id="v9", runtime_context=CTX)
        assert result == {"success": False, "error": "boom"}


def _item():
    return SimpleNamespace(
        id="i1",
        title="DB",
        vault_id="v1",
        category="LOGIN",
        fields=[
            SimpleNamespace(id="password", title="Password", value="hunter2", field_type="CONCEALED"),
            SimpleNamespace(id="", title="User Name", value="admin"),
        ],
        tags=("prod", "db"),
        urls=[SimpleNamespace(href="https://db.example")],
    )


class TestGetItem:
    async def test_masked(self, client):
        client.items.get.return_value = _item()
        result = await mod.internal_1password_get_item("v1", "i1", runtime_context=CTX)
        assert result["success"] is True
        item = result["item"]
        assert item["fields"]["password"] == {"title": "Password", "value": "********", "field_type": "CONCEALED"}
        assert item["fields"]["user_name"] == {"title": "User Name", "value": "********", "field_type": None}
        assert item["tags"] == ["prod", "db"]
        assert item["urls"] == ["https://db.example"]
        assert item["category"] == "LOGIN"
        client.items.get.assert_awaited_once_with("v1", "i1")

    async def test_revealed(self, client):
        client.items.get.return_value = _item()
        result = await mod.internal_1password_get_item(
            "v1", "i1", config={"reveal_secret_values": True}, runtime_context=CTX
        )
        assert result["item"]["fields"]["password"]["value"] == "hunter2"

    async def test_minimal_item(self, client):
        client.items.get.return_value = SimpleNamespace(id="i1", title="T", vault_id="v1")
        result = await mod.internal_1password_get_item("v1", "i1", runtime_context=CTX)
        assert result["item"] == {
            "id": "i1",
            "title": "T",
            "vault_id": "v1",
            "category": None,
            "fields": {},
            "tags": [],
            "urls": [],
        }

    async def test_error(self, client):
        client.items.get.side_effect = RuntimeError("missing")
        result = await mod.internal_1password_get_item("v1", "i1", runtime_context=CTX)
        assert result == {"success": False, "error": "missing"}


class TestCreateItem:
    async def test_sdk_missing(self, monkeypatch):
        monkeypatch.setattr(mod, "_SDK_AVAILABLE", False)
        result = await mod.internal_1password_create_item("v1", "T", runtime_context=CTX)
        assert result == {"success": False, "error": "1Password SDK not installed"}

    async def test_field_types(self, client):
        client.items.create.return_value = SimpleNamespace(id="new", title="T", vault_id="v1")
        result = await mod.internal_1password_create_item(
            "v1",
            "T",
            fields={
                "db_password": "p",
                "email": "a@b.c",
                "website": "https://x",
                "login_url": "https://y",
                "otp_seed": "123",
                "user_name": "bob",
            },
            tags=["x"],
            runtime_context=CTX,
        )
        assert result == {
            "success": True,
            "item": {"id": "new", "title": "T", "vault_id": "v1"},
            "message": "Created item 'T' in 1Password",
        }
        kwargs = client.items.create.await_args.kwargs
        assert kwargs["vault_id"] == "v1"
        assert kwargs["category"] == "LOGIN"
        assert kwargs["tags"] == ["x"]
        types = {f.id: f.field_type for f in kwargs["fields"]}
        assert types == {
            "db_password": "CONCEALED",
            "email": "EMAIL",
            "website": "URL",
            "login_url": "URL",
            "otp_seed": "TOTP",
            "user_name": "TEXT",
        }
        assert kwargs["fields"][0].title == "Db Password"
        assert kwargs["fields"][0].value == "p"

    async def test_no_fields(self, client):
        client.items.create.return_value = SimpleNamespace(id="new", title="T", vault_id="v1")
        await mod.internal_1password_create_item("v1", "T", category="SECURE_NOTE", runtime_context=CTX)
        assert client.items.create.await_args.kwargs["fields"] is None
        assert client.items.create.await_args.kwargs["category"] == "SECURE_NOTE"

    async def test_error(self, client):
        client.items.create.side_effect = RuntimeError("quota")
        result = await mod.internal_1password_create_item("v1", "T", runtime_context=CTX)
        assert result == {"success": False, "error": "quota"}


class TestUpdateItem:
    async def test_title_and_tags(self, client):
        client.items.update.return_value = SimpleNamespace(id="i1", title="New", vault_id="v1")
        result = await mod.internal_1password_update_item("v1", "i1", title="New", tags=[], runtime_context=CTX)
        assert result["success"] is True
        assert result["message"] == "Updated item 'New' in 1Password"
        client.items.update.assert_awaited_once_with(vault_id="v1", item_id="i1", title="New", tags=[])

    async def test_no_changes(self, client):
        client.items.update.return_value = SimpleNamespace(id="i1", title="Old", vault_id="v1")
        result = await mod.internal_1password_update_item("v1", "i1", runtime_context=CTX)
        assert result["item"] == {"id": "i1", "title": "Old", "vault_id": "v1"}
        client.items.update.assert_awaited_once_with(vault_id="v1", item_id="i1")

    async def test_error(self, client):
        client.items.update.side_effect = RuntimeError("conflict")
        result = await mod.internal_1password_update_item("v1", "i1", runtime_context=CTX)
        assert result == {"success": False, "error": "conflict"}


class TestDeleteArchive:
    async def test_delete(self, client):
        result = await mod.internal_1password_delete_item("v1", "i1", runtime_context=CTX)
        assert result == {"success": True, "message": "Deleted item i1 from 1Password"}
        client.items.delete.assert_awaited_once_with("v1", "i1")

    async def test_delete_error(self, client):
        client.items.delete.side_effect = RuntimeError("nope")
        result = await mod.internal_1password_delete_item("v1", "i1", runtime_context=CTX)
        assert result == {"success": False, "error": "nope"}

    async def test_archive(self, client):
        result = await mod.internal_1password_archive_item("v1", "i1", runtime_context=CTX)
        assert result == {"success": True, "message": "Archived item i1 in 1Password"}
        client.items.archive.assert_awaited_once_with("v1", "i1")

    async def test_archive_error(self, client):
        client.items.archive.side_effect = RuntimeError("nope")
        result = await mod.internal_1password_archive_item("v1", "i1", runtime_context=CTX)
        assert result == {"success": False, "error": "nope"}

    async def test_archive_requires_context(self):
        result = await mod.internal_1password_archive_item("v1", "i1")
        assert result == {"success": False, "error": "Runtime context is required"}


class TestGeneratePassword:
    async def test_success(self, client):
        result = await mod.internal_1password_generate_password(
            length=16, digits=False, symbols=True, runtime_context=CTX
        )
        assert result["success"] is True
        assert result["password"] == "p" * 16
        assert result["length"] == 16
        client.items.generate_password.assert_awaited_once_with(length=16, digits=False, symbols=True)

    async def test_error(self, client):
        client.items.generate_password.side_effect = RuntimeError("unsupported")
        result = await mod.internal_1password_generate_password(runtime_context=CTX)
        assert result == {"success": False, "error": "unsupported"}


class TestResolveMultiple:
    async def test_requires_context(self):
        result = await mod.internal_1password_resolve_multiple(["op://a"])
        assert result == {"success": False, "error": "Runtime context is required"}

    async def test_masked_with_partial_errors(self, client):
        client.secrets.resolve.side_effect = ["one", RuntimeError("missing")]
        result = await mod.internal_1password_resolve_multiple(["op://a", "op://b"], runtime_context=CTX)
        assert result == {
            "success": False,
            "secrets": {"op://a": "********"},
            "errors": [{"reference": "op://b", "error": "missing"}],
            "resolved_count": 1,
            "masked": True,
            "note": mod._MASKED_NOTE,
        }

    async def test_revealed(self, client):
        client.secrets.resolve.side_effect = ["one", "two"]
        result = await mod.internal_1password_resolve_multiple(["op://a", "op://b"], runtime_context=REVEAL_CTX)
        assert result["success"] is True
        assert result["secrets"] == {"op://a": "one", "op://b": "two"}
        assert result["errors"] is None
        assert result["masked"] is False

    async def test_client_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_SDK_AVAILABLE", False)
        result = await mod.internal_1password_resolve_multiple(["op://a"], runtime_context=CTX)
        assert result["success"] is False
        assert "SDK not installed" in result["error"]
