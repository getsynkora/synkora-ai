"""Coverage tests for the agent landing page controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.landing_page import public_router, router, webhook_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.billing.agent_user_subscription_service import PricingNotFoundError

MOD = "src.controllers.agents.landing_page"
TENANT_ID = uuid.uuid4()


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router, prefix="/agents")
    app.include_router(public_router)
    app.include_router(webhook_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


def _agent(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "agent_name": "Helper",
        "avatar": None,
        "description": "desc",
        "allow_subscriptions": True,
        "is_public": True,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _pricing(model="PAID"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        pricing_model=model,
        session_credits=1,
        daily_credits=2,
        weekly_credits=3,
        monthly_subscription_credits=4,
        trial_messages=None,
    )


class TestOwnerProfile:
    def test_get_agent_not_found(self, client, db):
        db.execute.return_value = _result(None)
        resp = client.get("/agents/a/public-profile")
        assert resp.status_code == 404

    def test_get_no_profile(self, client, db):
        db.execute.side_effect = [_result(_agent()), _result(None)]
        resp = client.get("/agents/a/public-profile")
        assert resp.status_code == 200
        assert resp.json() == {"profile": None}

    def test_get_profile(self, client, db):
        db.execute.side_effect = [_result(_agent()), _result(SimpleNamespace(slug="s", tagline="t"))]
        resp = client.get("/agents/a/public-profile")
        assert resp.json() == {"profile": {"slug": "s", "tagline": "t"}}

    def test_upsert_agent_not_found(self, client, db):
        db.execute.return_value = _result(None)
        assert client.put("/agents/a/public-profile", json={"slug": "x"}).status_code == 404

    def test_upsert_success_and_value_error(self, client, db):
        agent = _agent()
        db.execute.return_value = _result(agent)
        with patch(f"{MOD}.AgentPublicProfileService.upsert_profile", new_callable=AsyncMock) as upsert:
            upsert.return_value = SimpleNamespace(slug="x")
            resp = client.put("/agents/a/public-profile", json={"slug": "x"})
            assert resp.status_code == 200
            assert resp.json() == {"profile": {"slug": "x"}}
            assert upsert.await_args.kwargs["data"] == {"slug": "x"}
            assert upsert.await_args.kwargs["agent_id"] == agent.id

            upsert.side_effect = ValueError("slug taken")
            resp = client.put("/agents/a/public-profile", json={"slug": "x"})
            assert resp.status_code == 400
            assert resp.json()["detail"] == "slug taken"

    def test_publish(self, client, db):
        db.execute.return_value = _result(None)
        assert client.post("/agents/a/public-profile/publish").status_code == 404

        db.execute.return_value = _result(_agent())
        with patch(f"{MOD}.AgentPublicProfileService.publish_profile", new_callable=AsyncMock) as publish:
            publish.return_value = SimpleNamespace(slug="pub")
            resp = client.post("/agents/a/public-profile/publish")
            assert resp.json() == {"published": True, "slug": "pub"}

            publish.side_effect = ValueError("no profile")
            resp = client.post("/agents/a/public-profile/publish")
            assert resp.status_code == 400


class TestPublicLanding:
    def _profile(self):
        return SimpleNamespace(
            slug="s",
            tagline="t",
            long_description="ld",
            hero_image_url=None,
            preview_video_url=None,
            gallery_images=[],
            example_conversations=[],
            creator_bio=None,
            creator_display_name=None,
            seo_title=None,
            seo_description=None,
            og_image_url=None,
            cta_label=None,
            accent_color=None,
            view_count=5,
        )

    def test_full_profile(self, client):
        creator = SimpleNamespace(
            username="u",
            display_name="d",
            bio="b",
            avatar_url=None,
            website_url=None,
            twitter_url=None,
            linkedin_url=None,
            github_url=None,
        )
        pricing = _pricing()
        data = {"profile": self._profile(), "agent": _agent(avatar="s3://b/k"), "pricing": pricing, "creator": creator}
        with (
            patch(f"{MOD}.AgentPublicProfileService.get_public_profile_full", new_callable=AsyncMock) as full,
            patch(f"{MOD}.convert_s3_uri_to_presigned_url", return_value="https://signed") as conv,
        ):
            full.return_value = data
            resp = client.get("/api/public/agents/s")
        body = resp.json()
        assert resp.status_code == 200
        assert body["cta_label"] == "Try it free"
        assert body["agent_avatar"] == "https://signed"
        assert body["pricing"]["id"] == str(pricing.id)
        assert body["pricing"]["trial_messages"] == 0
        assert body["creator"]["username"] == "u"
        assert body["view_count"] == 5
        conv.assert_called_once()

    def test_full_profile_without_pricing_or_creator(self, client):
        data = {"profile": self._profile(), "agent": _agent(), "pricing": None, "creator": None}
        with patch(f"{MOD}.AgentPublicProfileService.get_public_profile_full", new_callable=AsyncMock) as full:
            full.return_value = data
            body = client.get("/api/public/agents/s").json()
        assert body["agent_name"] == "Helper"
        assert body["pricing"] is None
        assert body["creator"] is None

    @pytest.mark.parametrize("agent", [None, _agent(is_public=False)])
    def test_published_page_of_private_or_missing_agent_is_not_served(self, client, agent):
        data = {"profile": self._profile(), "agent": agent, "pricing": None, "creator": None}
        with patch(f"{MOD}.AgentPublicProfileService.get_public_profile_full", new_callable=AsyncMock) as full:
            full.return_value = data
            assert client.get("/api/public/agents/s").status_code == 404

    def test_fallback_not_found(self, client, db):
        db.execute.return_value = _result(None)
        with patch(f"{MOD}.AgentPublicProfileService.get_public_profile_full", new_callable=AsyncMock) as full:
            full.return_value = None
            assert client.get("/api/public/agents/s").status_code == 404

    @pytest.mark.parametrize("model,has_pricing", [("PAID", True), ("FREE", False)])
    def test_fallback_agent(self, client, db, model, has_pricing):
        db.execute.side_effect = [_result(_agent(avatar="s3://b/k")), _result(_pricing(model))]
        with (
            patch(f"{MOD}.AgentPublicProfileService.get_public_profile_full", new_callable=AsyncMock) as full,
            patch(f"{MOD}.convert_s3_uri_to_presigned_url", return_value="https://signed"),
        ):
            full.return_value = None
            body = client.get("/api/public/agents/my-slug").json()
        assert body["slug"] == "my-slug"
        assert body["hero_image_url"] == "https://signed"
        assert body["seo_title"] == "Helper"
        assert (body["pricing"] is not None) is has_pricing
        assert body["creator"] is None


class TestEmailSubscribe:
    """The route only resolves the agent; the opt-in flow itself is tested in test_sec3_widgets_portal.py."""

    def test_profile_not_found(self, client, db):
        db.execute.return_value = _result(None)
        resp = client.post("/api/public/agents/s/email-subscribe", json={"email": "a@b.co"})
        assert resp.status_code == 404

    def test_invalid_email_rejected(self, client):
        resp = client.post("/api/public/agents/s/email-subscribe", json={"email": "not-an-email"})
        assert resp.status_code == 422

    def test_hands_the_public_agent_to_the_opt_in_flow(self, client, db):
        agent = _agent()
        db.execute.side_effect = [_result(SimpleNamespace(agent_id=agent.id)), _result(agent)]
        with patch("src.controllers.agent_subscriptions.request_subscription", new_callable=AsyncMock) as flow:
            flow.return_value = {"message": "ok"}
            resp = client.post("/api/public/agents/s/email-subscribe", json={"email": "a@b.co"})
        assert resp.json() == {"message": "ok"}
        assert flow.await_args.args[0] is agent
        assert flow.await_args.args[1] == "a@b.co"

    def test_agent_made_private_is_not_found(self, client, db):
        agent = _agent(is_public=False)
        db.execute.side_effect = [_result(SimpleNamespace(agent_id=agent.id)), _result(agent)]
        with patch("src.controllers.agent_subscriptions.request_subscription", new_callable=AsyncMock) as flow:
            resp = client.post("/api/public/agents/s/email-subscribe", json={"email": "a@b.co"})
        assert resp.status_code == 404
        flow.assert_not_awaited()


class TestViewAndSubscribe:
    def test_record_view(self, client, db):
        with patch(f"{MOD}.AgentPublicProfileService.increment_view_count", new_callable=AsyncMock) as inc:
            resp = client.post("/api/public/agents/s/view")
        assert resp.json() == {"ok": True}
        inc.assert_awaited_once_with("s", db)

    def test_subscribe(self, client, db):
        body = {"pricing_id": str(uuid.uuid4()), "tier": "DAILY"}
        db.execute.return_value = _result(None)
        assert client.post("/api/public/agents/s/subscribe", json=body).status_code == 404

        db.execute.return_value = _result(SimpleNamespace(agent_id=uuid.uuid4()))
        sub_id = uuid.uuid4()
        with patch(f"{MOD}.AgentUserSubscriptionService.subscribe_account_user", new_callable=AsyncMock) as sub:
            sub.return_value = SimpleNamespace(id=sub_id, status="active", expires_at=None)
            resp = client.post("/api/public/agents/s/subscribe", json=body)
            assert resp.json() == {"subscription_id": str(sub_id), "status": "active", "expires_at": None}
            assert sub.await_args.kwargs["subscriber_tenant_id"] == TENANT_ID

            sub.side_effect = PricingNotFoundError("no pricing")
            assert client.post("/api/public/agents/s/subscribe", json=body).status_code == 404

            sub.side_effect = ValueError("insufficient credits")
            resp = client.post("/api/public/agents/s/subscribe", json=body)
            assert resp.status_code == 400
            assert resp.json()["detail"] == "insufficient credits"


class TestCheckout:
    BODY = {"pricing_id": str(uuid.uuid4()), "tier": "MONTHLY", "guest_email": "g@x.co"}

    def test_profile_not_found(self, client, db):
        db.execute.return_value = _result(None)
        assert client.post("/api/public/agents/s/checkout", json=self.BODY).status_code == 404

    def test_success_and_errors(self, client, db):
        db.execute.return_value = _result(SimpleNamespace(agent_id=uuid.uuid4()))
        with (
            patch(f"{MOD}.resolve_checkout_urls", new_callable=AsyncMock, return_value=("ok", "cancel")),
            patch(
                f"{MOD}.AgentUserSubscriptionService.create_stripe_checkout_session", new_callable=AsyncMock
            ) as create,
        ):
            create.return_value = "https://stripe/checkout"
            resp = client.post("/api/public/agents/s/checkout", json=self.BODY)
            assert resp.json() == {"checkout_url": "https://stripe/checkout"}
            assert create.await_args.kwargs["success_url"] == "ok"
            assert create.await_args.kwargs["cancel_url"] == "cancel"

            for exc, code in [(PricingNotFoundError("x"), 404), (ValueError("bad"), 400), (RuntimeError("boom"), 503)]:
                create.side_effect = exc
                assert client.post("/api/public/agents/s/checkout", json=self.BODY).status_code == code


class TestStripeWebhook:
    URL = "/api/webhooks/stripe/agent-subscriptions"

    def _service(self, secret="whsec"):
        svc = MagicMock()
        svc._get_agent_subscriptions_webhook_secret = AsyncMock(return_value=secret)
        return svc

    def test_no_secret_value_error(self, client):
        with patch("src.services.billing.stripe_service.StripeService.create", new_callable=AsyncMock) as create:
            create.side_effect = ValueError("not configured")
            resp = client.post(self.URL, content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.status_code == 503

    def test_missing_signature(self, client):
        with patch("src.services.billing.stripe_service.StripeService.create", new_callable=AsyncMock) as create:
            create.return_value = self._service()
            resp = client.post(self.URL, content=b"{}")
        assert resp.status_code == 400
        assert "stripe-signature" in resp.json()["detail"]

    def test_invalid_signature(self, client):
        svc = self._service()
        svc.construct_webhook_event.side_effect = RuntimeError("bad signature")
        with patch("src.services.billing.stripe_service.StripeService.create", new_callable=AsyncMock) as create:
            create.return_value = svc
            resp = client.post(self.URL, content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "bad signature"

    def test_fulfills_agent_session(self, client, db):
        svc = self._service()
        svc.construct_webhook_event.return_value = {
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_1", "metadata": {"agent_id": "a"}}},
        }
        with (
            patch("src.services.billing.stripe_service.StripeService.create", new_callable=AsyncMock) as create,
            patch(f"{MOD}.AgentUserSubscriptionService.fulfill_guest_subscription", new_callable=AsyncMock) as fulfill,
        ):
            create.return_value = svc
            fulfill.return_value = ("tok", "g@x.co")
            resp = client.post(self.URL, content=b"{}", headers={"stripe-signature": "sig"})
            assert resp.json() == {"received": True}
            fulfill.assert_awaited_once_with("cs_1", db)
            svc.construct_webhook_event.assert_called_once_with(b"{}", "sig", "whsec")

            # Fulfilment failures are logged, the webhook is still acknowledged
            fulfill.side_effect = RuntimeError("db down")
            resp = client.post(self.URL, content=b"{}", headers={"stripe-signature": "sig"})
            assert resp.status_code == 200

    def test_ignores_other_sessions(self, client):
        svc = self._service()
        svc.construct_webhook_event.return_value = {
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_1", "metadata": {}}},
        }
        with (
            patch("src.services.billing.stripe_service.StripeService.create", new_callable=AsyncMock) as create,
            patch(f"{MOD}.AgentUserSubscriptionService.fulfill_guest_subscription", new_callable=AsyncMock) as fulfill,
        ):
            create.return_value = svc
            resp = client.post(self.URL, content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.json() == {"received": True}
        fulfill.assert_not_awaited()
