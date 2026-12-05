"""Unit tests for DomainService."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.services.domains.domain_service import DomainService


def _result(value=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalars.return_value.all.return_value = items or []
    return res


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db, monkeypatch):
    monkeypatch.setenv("PLATFORM_DOMAIN", "synkora.test")
    return DomainService(db)


def _domain(**overrides):
    values = {
        "subdomain": "helper",
        "domain": None,
        "is_custom_domain": False,
        "is_verified": True,
        "verification_token": None,
        "verification_method": None,
        "status": "active",
        "chat_page_config": {},
        "updated_at": None,
        "error_message": "old",
        "last_verified_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestInit:
    def test_platform_domain_from_env(self, service):
        assert service.platform_domain == "synkora.test"


class TestCreateDomain:
    async def test_agent_not_found(self, service):
        service._get_agent = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="not found"):
            await service.create_domain(uuid4(), uuid4())

    async def test_generates_subdomain_and_creates_active_domain(self, service, db):
        service._get_agent = AsyncMock(return_value=SimpleNamespace(agent_name="My Helper Bot"))
        service._subdomain_exists = AsyncMock(return_value=False)
        agent_id, tenant_id = uuid4(), uuid4()

        domain = await service.create_domain(agent_id, tenant_id)

        assert domain.subdomain == "my-helper-bot"
        assert domain.domain is None
        assert domain.is_custom_domain is False
        assert domain.status == "active"
        assert domain.verification_token is None
        assert domain.chat_page_config == {}
        db.add.assert_called_once_with(domain)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(domain)

    async def test_duplicate_subdomain_rejected(self, service):
        service._get_agent = AsyncMock(return_value=SimpleNamespace(agent_name="x"))
        service._subdomain_exists = AsyncMock(return_value=True)
        with pytest.raises(ValueError, match="Subdomain 'taken' already exists"):
            await service.create_domain(uuid4(), uuid4(), subdomain="Taken")

    async def test_duplicate_custom_domain_rejected(self, service):
        service._get_agent = AsyncMock(return_value=SimpleNamespace(agent_name="x"))
        service._subdomain_exists = AsyncMock(return_value=False)
        service._custom_domain_exists = AsyncMock(return_value=True)
        with pytest.raises(ValueError, match="Custom domain 'chat.example.com' already exists"):
            await service.create_domain(uuid4(), uuid4(), subdomain="mybot", custom_domain="Chat.Example.com")

    async def test_custom_domain_is_pending_with_token(self, service):
        service._get_agent = AsyncMock(return_value=SimpleNamespace(agent_name="x"))
        service._subdomain_exists = AsyncMock(return_value=False)
        service._custom_domain_exists = AsyncMock(return_value=False)

        domain = await service.create_domain(
            uuid4(), uuid4(), subdomain="mybot", custom_domain="chat.example.com", chat_page_config={"a": 1}
        )

        assert domain.domain == "chat.example.com"
        assert domain.is_custom_domain is True
        assert domain.is_verified is False
        assert domain.status == "pending"
        assert domain.verification_method == "DNS"
        assert domain.verification_token
        assert domain.chat_page_config == {"a": 1}


class TestLookups:
    async def test_single_row_lookups(self, service, db):
        row = _domain()
        db.execute.return_value = _result(row)
        assert await service.get_domain(uuid4(), uuid4()) is row
        assert await service.get_domain_by_agent(uuid4(), uuid4()) is row
        assert await service.get_domain_by_subdomain("helper") is row
        assert await service.get_domain_by_custom_domain("chat.example.com") is row
        assert await service._get_agent(uuid4(), uuid4()) is row
        assert db.execute.await_count == 5

    async def test_list_domains(self, service, db):
        rows = [_domain(), _domain(subdomain="other")]
        db.execute.return_value = _result(items=rows)
        assert await service.list_domains(uuid4(), uuid4()) == rows

    async def test_exists_helpers(self, service, db):
        db.execute.return_value = _result(_domain())
        assert await service._subdomain_exists("helper") is True
        assert await service._custom_domain_exists("chat.example.com") is True
        db.execute.return_value = _result(None)
        assert await service._subdomain_exists("helper") is False
        assert await service._custom_domain_exists("chat.example.com") is False


class TestUpdateDomain:
    async def test_not_found(self, service):
        service.get_domain = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="not found"):
            await service.update_domain(uuid4(), uuid4())

    async def test_blank_subdomain_rejected(self, service):
        service.get_domain = AsyncMock(return_value=_domain())
        with pytest.raises(ValueError, match="Subdomain is required"):
            await service.update_domain(uuid4(), uuid4(), subdomain="   ")

    async def test_subdomain_taken(self, service):
        service.get_domain = AsyncMock(return_value=_domain())
        service._subdomain_exists = AsyncMock(return_value=True)
        with pytest.raises(ValueError, match="Subdomain 'newname' already exists"):
            await service.update_domain(uuid4(), uuid4(), subdomain="newname")

    async def test_subdomain_change_resets_verification(self, service, db):
        domain = _domain()
        service.get_domain = AsyncMock(return_value=domain)
        service._subdomain_exists = AsyncMock(return_value=False)

        result = await service.update_domain(uuid4(), uuid4(), subdomain=" NewName ")

        assert result is domain
        assert domain.subdomain == "newname"
        assert domain.is_verified is False
        assert domain.status == "active"  # not a custom domain: status untouched
        assert domain.verification_token is None
        assert domain.updated_at is not None
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(domain)

    async def test_same_subdomain_keeps_verification(self, service):
        domain = _domain()
        service.get_domain = AsyncMock(return_value=domain)
        service._subdomain_exists = AsyncMock()

        await service.update_domain(uuid4(), uuid4(), subdomain="helper")

        assert domain.is_verified is True
        service._subdomain_exists.assert_not_awaited()

    async def test_custom_domain_taken(self, service):
        service.get_domain = AsyncMock(return_value=_domain())
        service._custom_domain_exists = AsyncMock(return_value=True)
        with pytest.raises(ValueError, match="Custom domain 'chat.example.com' already exists"):
            await service.update_domain(uuid4(), uuid4(), custom_domain="chat.example.com")

    async def test_custom_domain_change_sets_pending_and_token(self, service):
        domain = _domain()
        service.get_domain = AsyncMock(return_value=domain)
        service._custom_domain_exists = AsyncMock(return_value=False)

        await service.update_domain(
            uuid4(), uuid4(), custom_domain="chat.example.com", is_custom_domain=True, chat_page_config={"t": 1}
        )

        assert domain.domain == "chat.example.com"
        assert domain.is_custom_domain is True
        assert domain.is_verified is False
        assert domain.status == "pending"
        assert domain.verification_method == "DNS"
        assert domain.verification_token
        assert domain.chat_page_config == {"t": 1}

    async def test_clearing_custom_domain(self, service):
        domain = _domain(domain="chat.example.com", is_custom_domain=True, verification_token="tok")
        service.get_domain = AsyncMock(return_value=domain)

        await service.update_domain(uuid4(), uuid4(), custom_domain="", is_custom_domain=False)

        assert domain.domain is None
        assert domain.is_custom_domain is False
        assert domain.is_verified is False
        assert domain.verification_token == "tok"

    async def test_enabling_custom_flag_keeps_existing_token(self, service):
        domain = _domain(verification_token="existing")
        service.get_domain = AsyncMock(return_value=domain)

        await service.update_domain(uuid4(), uuid4(), is_custom_domain=True)

        assert domain.verification_token == "existing"
        assert domain.is_verified is True


class TestDeleteAndVerify:
    async def test_delete_missing(self, service, db):
        service.get_domain = AsyncMock(return_value=None)
        assert await service.delete_domain(uuid4(), uuid4()) is False
        db.delete.assert_not_awaited()

    async def test_delete(self, service, db):
        domain = _domain()
        service.get_domain = AsyncMock(return_value=domain)
        assert await service.delete_domain(uuid4(), uuid4()) is True
        db.delete.assert_awaited_once_with(domain)
        db.commit.assert_awaited_once()

    async def test_verify_missing(self, service):
        service.get_domain = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="not found"):
            await service.verify_domain(uuid4(), uuid4())

    async def test_verify(self, service, db):
        domain = _domain(is_verified=False, status="pending")
        service.get_domain = AsyncMock(return_value=domain)

        assert await service.verify_domain(uuid4(), uuid4()) is domain

        assert domain.is_verified is True
        assert domain.status == "active"
        assert domain.error_message is None
        assert domain.last_verified_at is not None
        db.commit.assert_awaited_once()

    async def test_mark_failed_missing(self, service):
        service.get_domain = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="not found"):
            await service.mark_verification_failed(uuid4(), uuid4(), "bad")

    async def test_mark_failed(self, service, db):
        domain = _domain()
        service.get_domain = AsyncMock(return_value=domain)

        assert await service.mark_verification_failed(uuid4(), uuid4(), "TXT missing") is domain

        assert domain.status == "failed"
        assert domain.error_message == "TXT missing"
        db.commit.assert_awaited_once()


class TestGenerateSubdomain:
    async def test_normalises_name(self, service):
        service._subdomain_exists = AsyncMock(return_value=False)
        assert await service._generate_subdomain("  My  Cool_Agent!! ") == "my-cool-agent"

    async def test_truncates_to_fifty_chars(self, service):
        service._subdomain_exists = AsyncMock(return_value=False)
        assert await service._generate_subdomain("a" * 80) == "a" * 50

    async def test_adds_suffix_on_collision(self, service):
        service._subdomain_exists = AsyncMock(side_effect=[True, True, False])
        result = await service._generate_subdomain("bot")
        assert result.startswith("bot-")
        assert len(result) == len("bot-") + 4
        assert service._subdomain_exists.await_count == 3

    async def test_gives_up_after_ten_attempts(self, service):
        service._subdomain_exists = AsyncMock(return_value=True)
        result = await service._generate_subdomain("bot")
        assert result.startswith("bot-")
        assert service._subdomain_exists.await_count == 11


class TestValidation:
    def test_valid_subdomain_normalised(self, service):
        assert service._validate_subdomain("  My-Bot1 ") == "my-bot1"

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("ab", "between 3 and 63"),
            ("a" * 64, "between 3 and 63"),
            ("-abc", "start and end"),
            ("abc-", "start and end"),
            ("ab_cd", "only contain"),
            ("admin", "reserved"),
        ],
    )
    def test_invalid_subdomain(self, service, value, message):
        with pytest.raises(ValueError, match=message):
            service._validate_subdomain(value)

    def test_valid_custom_domain_normalised(self, service):
        assert service._validate_custom_domain(" Chat.Example.COM ") == "chat.example.com"

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("a.b", "between 4 and 253"),
            ("x" * 254, "between 4 and 253"),
            ("localhost", "at least two parts"),
            ("example..com", "between 1 and 63"),
            (("y" * 64) + ".com", "between 1 and 63"),
            ("-bad.com", "start and end"),
        ],
    )
    def test_invalid_custom_domain(self, service, value, message):
        with pytest.raises(ValueError, match=message):
            service._validate_custom_domain(value)

    def test_verification_tokens_are_unique(self, service):
        first, second = service._generate_verification_token(), service._generate_verification_token()
        assert first != second
        assert len(first) >= 32
