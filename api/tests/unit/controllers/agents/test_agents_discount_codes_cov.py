"""Coverage tests for the agent discount-code controller."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.discount_codes import public_router, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent_discount_code import DiscountType

MODULE = "src.controllers.agents.discount_codes"
TENANT_ID = uuid.uuid4()


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _rows(items):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    return result


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)
    app.include_router(public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestListDiscountCodes:
    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.get("/missing/discount-codes")

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent not found"

    def test_no_pricing_returns_empty_list(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=uuid.uuid4())), _one(None)]

        response = client.get("/my-agent/discount-codes")

        assert response.status_code == 200
        assert response.json() == {"codes": []}
        assert db.execute.await_count == 2

    def test_returns_codes(self, client, db):
        code = SimpleNamespace(code="SAVE10", discount_value=10, is_active=True)
        db.execute.side_effect = [
            _one(SimpleNamespace(id=uuid.uuid4())),
            _one(SimpleNamespace(id=uuid.uuid4())),
            _rows([code]),
        ]

        response = client.get("/my-agent/discount-codes")

        assert response.status_code == 200
        assert response.json() == {"codes": [{"code": "SAVE10", "discount_value": 10, "is_active": True}]}


class TestCreateDiscountCode:
    BODY = {"code": "SAVE10", "discount_type": DiscountType.PERCENTAGE.value, "discount_value": "10"}

    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.post("/missing/discount-codes", json=self.BODY)

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent not found"

    def test_pricing_not_configured(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=uuid.uuid4())), _one(None)]

        response = client.post("/my-agent/discount-codes", json=self.BODY)

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent has no pricing configuration"

    def test_creates_code_with_parsed_dates(self, client, db):
        pricing = SimpleNamespace(id=uuid.uuid4())
        db.execute.side_effect = [_one(SimpleNamespace(id=uuid.uuid4())), _one(pricing)]
        valid_from = datetime.now(UTC).replace(microsecond=0)
        valid_until = (valid_from + timedelta(days=30)).replace(tzinfo=None)
        created = SimpleNamespace(code="SAVE10", max_uses=5)

        with patch(f"{MODULE}.DiscountCodeService.create_code", new=AsyncMock(return_value=created)) as create_code:
            response = client.post(
                "/my-agent/discount-codes",
                json={
                    **self.BODY,
                    "max_uses": 5,
                    "valid_from": valid_from.isoformat(),
                    "valid_until": valid_until.isoformat(),
                },
            )

        assert response.status_code == 200
        assert response.json() == {"code": {"code": "SAVE10", "max_uses": 5}}
        kwargs = create_code.await_args.kwargs
        assert kwargs["agent_pricing_id"] == pricing.id
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["code"] == "SAVE10"
        assert kwargs["discount_type"] == DiscountType.PERCENTAGE
        assert kwargs["discount_value"] == Decimal("10")
        assert kwargs["max_uses"] == 5
        assert kwargs["valid_from"] == valid_from
        # A naive timestamp is interpreted as UTC.
        assert kwargs["valid_until"] == valid_until.replace(tzinfo=UTC)

    def test_service_value_error_becomes_400(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=uuid.uuid4())), _one(SimpleNamespace(id=uuid.uuid4()))]

        with patch(
            f"{MODULE}.DiscountCodeService.create_code", new=AsyncMock(side_effect=ValueError("Code already exists"))
        ) as create_code:
            response = client.post("/my-agent/discount-codes", json=self.BODY)

        assert response.status_code == 400
        assert response.json()["detail"] == "Code already exists"
        assert create_code.await_args.kwargs["valid_from"] is None
        assert create_code.await_args.kwargs["valid_until"] is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"code": "   "},
            {"discount_value": "101"},
            {"valid_from": "not-a-date"},
            {"valid_until": "2000-01-01T00:00:00"},
            {"valid_from": "2999-01-01T00:00:00"},
        ],
    )
    def test_invalid_body_rejected(self, client, db, overrides):
        response = client.post("/my-agent/discount-codes", json={**self.BODY, **overrides})

        assert response.status_code == 422
        db.execute.assert_not_awaited()

    def test_valid_until_must_follow_valid_from(self, client, db):
        now = datetime.now(UTC)
        body = {
            **self.BODY,
            "valid_from": (now + timedelta(days=10)).isoformat(),
            "valid_until": (now + timedelta(days=5)).isoformat(),
        }

        response = client.post("/my-agent/discount-codes", json=body)

        assert response.status_code == 422
        assert "valid_until must be after valid_from" in response.text


class TestDeleteDiscountCode:
    def test_code_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.delete(f"/my-agent/discount-codes/{uuid.uuid4()}")

        assert response.status_code == 404
        assert response.json()["detail"] == "Discount code not found"
        db.commit.assert_not_awaited()

    def test_deactivates_code(self, client, db):
        code = SimpleNamespace(is_active=True)
        db.execute.side_effect = [_one(code)]

        response = client.delete(f"/my-agent/discount-codes/{uuid.uuid4()}")

        assert response.status_code == 200
        assert response.json() == {"deleted": True}
        assert code.is_active is False
        db.commit.assert_awaited_once()


class TestValidateDiscountCode:
    def test_unknown_code_is_invalid(self, client):
        pricing_id = uuid.uuid4()
        with patch(f"{MODULE}.DiscountCodeService.validate_code", new=AsyncMock(return_value=None)) as validate:
            response = client.post(
                "/api/public/discount-codes/validate", json={"code": "NOPE", "agent_pricing_id": str(pricing_id)}
            )

        assert response.status_code == 200
        assert response.json() == {"valid": False}
        assert validate.await_args.args[:2] == ("NOPE", pricing_id)

    def test_valid_code_returns_discount(self, client):
        discount = SimpleNamespace(discount_type=DiscountType.PERCENTAGE, discount_value=Decimal("12.50"))
        with patch(f"{MODULE}.DiscountCodeService.validate_code", new=AsyncMock(return_value=discount)):
            response = client.post(
                "/api/public/discount-codes/validate", json={"code": "SAVE", "agent_pricing_id": str(uuid.uuid4())}
            )

        assert response.json() == {
            "valid": True,
            "discount_type": DiscountType.PERCENTAGE.value,
            "discount_value": 12.5,
        }
