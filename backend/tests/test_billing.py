"""
test_billing.py — Stripe checkout, webhook and account-deletion billing.

Covers A-2 (no second subscription), A-3 (failed renewals, unknown prices),
A-9 (billing stops when an account is deleted) and M-21 (webhook refuses to
run unsigned, and survives late, repeated and out-of-order events).

Stripe is never contacted: the SDK functions the code calls are replaced on
the ``stripe`` module itself, so every call the code makes is recorded.
"""
import logging
import uuid
from types import SimpleNamespace

import pytest
import stripe
from fastapi import HTTPException

from app.core.config import settings
from app.models.user import User
from tests.conftest import TestSessionLocal

BASIC_M, BASIC_Y, PRO_M, PRO_Y = "price_BASIC_M", "price_BASIC_Y", "price_PRO_M", "price_PRO_Y"
CHECKOUT = "/api/v1/billing/checkout"
WEBHOOK = "/api/v1/billing/webhook"


def make_sub(sub_id="sub_1", status="active", price=BASIC_M, customer="cus_1", item="si_1"):
    return {
        "id": sub_id,
        "status": status,
        "customer": customer,
        "current_period_end": 1893456000,
        "items": {"data": [{"id": item, "price": {"id": price}}]},
    }


class FakeListing:
    """A Stripe list answer: ``data`` is one page, the iterator walks them all."""

    def __init__(self, items: list[dict], limit: int):
        self._items = items
        self.data = items[:limit]
        self.has_more = len(items) > limit

    def auto_paging_iter(self):
        return iter(self._items)


class FakeStripe:
    """Records every SDK call and answers from the state a test sets."""

    def __init__(self):
        self.subscriptions: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail: set[str] = set()
        self.event: dict | None = None

    def add(self, sub: dict) -> dict:
        self.subscriptions[sub["id"]] = sub
        return sub

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def kwargs(self, name: str) -> list[dict]:
        return [kw for n, kw in self.calls if n == name]

    def _record(self, name: str, kw: dict) -> None:
        self.calls.append((name, kw))
        if name in self.fail:
            raise stripe.APIConnectionError(f"{name} unavailable")

    def list_subscriptions(self, **kw):
        self._record("Subscription.list", kw)
        return FakeListing(
            [s for s in self.subscriptions.values() if s["customer"] == kw["customer"]],
            kw.get("limit", 10),
        )

    def retrieve_subscription(self, sub_id, **kw):
        self._record("Subscription.retrieve", {"id": sub_id})
        return self.subscriptions[sub_id]

    def cancel_subscription(self, sub_id, **kw):
        self._record("Subscription.cancel", {"id": sub_id})
        self.subscriptions[sub_id]["status"] = "canceled"
        return self.subscriptions[sub_id]

    def create_checkout(self, **kw):
        self._record("checkout.Session.create", kw)
        return SimpleNamespace(url="https://checkout.test/session")

    def create_portal(self, **kw):
        if "flow_data" in kw and "portal.flow" in self.fail:
            self.calls.append(("billing_portal.Session.create", kw))
            raise stripe.InvalidRequestError("plan changes are not enabled", "flow_data")
        self._record("billing_portal.Session.create", kw)
        return SimpleNamespace(
            url="https://portal.test/confirm" if "flow_data" in kw else "https://portal.test/home"
        )

    def construct_event(self, payload, sig_header, secret, **kw):
        self._record("Webhook.construct_event", {"secret": secret})
        if sig_header != "valid":
            raise stripe.SignatureVerificationError("bad signature", sig_header)
        return self.event


@pytest.fixture
def fake_stripe(monkeypatch):
    from app.routers import billing

    fake = FakeStripe()
    monkeypatch.setattr(stripe.Subscription, "list", fake.list_subscriptions)
    monkeypatch.setattr(stripe.Subscription, "retrieve", fake.retrieve_subscription)
    monkeypatch.setattr(stripe.Subscription, "cancel", fake.cancel_subscription)
    monkeypatch.setattr(stripe.checkout.Session, "create", fake.create_checkout)
    monkeypatch.setattr(stripe.billing_portal.Session, "create", fake.create_portal)
    monkeypatch.setattr(stripe.Webhook, "construct_event", fake.construct_event)

    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(settings, "STRIPE_PRICE_BASIC_MONTHLY", BASIC_M)
    monkeypatch.setattr(settings, "STRIPE_PRICE_BASIC_YEARLY", BASIC_Y)
    monkeypatch.setattr(settings, "STRIPE_PRICE_PRO_MONTHLY", PRO_M)
    monkeypatch.setattr(settings, "STRIPE_PRICE_PRO_YEARLY", PRO_Y)
    for logical, real in {
        "price_basic_monthly": BASIC_M,
        "price_basic_yearly": BASIC_Y,
        "price_pro_monthly": PRO_M,
        "price_pro_yearly": PRO_Y,
    }.items():
        monkeypatch.setitem(billing.PRICE_MAP, logical, real)
    return fake


async def set_user(db_session, user: User, **fields) -> None:
    for key, value in fields.items():
        setattr(user, key, value)
    await db_session.commit()


async def reload_user(user_id) -> User:
    async with TestSessionLocal() as session:
        return await session.get(User, user_id)


def post_event(client, fake: FakeStripe, event_type: str, obj: dict, signature="valid"):
    fake.event = {"type": event_type, "data": {"object": obj}}
    return client.post(WEBHOOK, content=b"{}", headers={"stripe-signature": signature})


# ── Checkout: never a second subscription (A-2) ─────────────────────────


class TestCheckout:
    @pytest.mark.asyncio
    async def test_a_new_customer_gets_a_checkout_session(self, request_client, fake_stripe):
        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 200
        assert res.json()["checkout_url"] == "https://checkout.test/session"
        assert fake_stripe.names() == ["checkout.Session.create"]
        assert fake_stripe.kwargs("checkout.Session.create")[0]["line_items"] == [
            {"price": PRO_M, "quantity": 1}
        ]

    @pytest.mark.asyncio
    async def test_a_lapsed_customer_gets_a_checkout_session(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        fake_stripe.add(make_sub(status="canceled"))

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 200
        assert "checkout.Session.create" in fake_stripe.names()
        assert fake_stripe.kwargs("checkout.Session.create")[0]["customer"] == "cus_1"

    @pytest.mark.asyncio
    async def test_a_subscriber_changing_plan_is_sent_to_confirm_the_change(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1", account_type="basic")
        fake_stripe.add(make_sub(price=BASIC_M))

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 200
        assert res.json() == {
            "checkout_url": "https://portal.test/confirm",
            "existing_subscription": True,
        }
        assert "checkout.Session.create" not in fake_stripe.names()
        portal = fake_stripe.kwargs("billing_portal.Session.create")[0]
        assert portal["customer"] == "cus_1"
        assert portal["flow_data"] == {
            "type": "subscription_update_confirm",
            "subscription_update_confirm": {
                "subscription": "sub_1",
                "items": [{"id": "si_1", "price": PRO_M, "quantity": 1}],
            },
        }

    @pytest.mark.asyncio
    async def test_when_the_portal_refuses_the_change_flow_the_plain_portal_opens(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        fake_stripe.add(make_sub(price=BASIC_M))
        fake_stripe.fail.add("portal.flow")

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 200
        assert res.json()["checkout_url"] == "https://portal.test/home"
        assert res.json()["existing_subscription"] is True
        assert "checkout.Session.create" not in fake_stripe.names()

    @pytest.mark.asyncio
    async def test_asking_for_the_plan_already_held_opens_the_plain_portal(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        fake_stripe.add(make_sub(price=PRO_M))

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.json()["checkout_url"] == "https://portal.test/home"
        assert "flow_data" not in fake_stripe.kwargs("billing_portal.Session.create")[0]
        assert "checkout.Session.create" not in fake_stripe.names()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["past_due", "unpaid", "trialing", "incomplete", "paused"])
    async def test_any_subscription_that_can_still_bill_blocks_a_second_one(
        self, status, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        fake_stripe.add(make_sub(status=status, price=BASIC_M))

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 200
        assert res.json()["existing_subscription"] is True
        assert "checkout.Session.create" not in fake_stripe.names()

    @pytest.mark.asyncio
    async def test_a_subscription_past_the_first_page_of_the_listing_still_blocks(
        self, request_client, fake_stripe, db_session, test_user
    ):
        """Stripe lists 100 records a page. Every page is read, not the first."""
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        for n in range(100):
            fake_stripe.add(make_sub(f"sub_old_{n}", status="canceled", item=f"si_old_{n}"))
        fake_stripe.add(make_sub("sub_live", price=BASIC_M, item="si_live"))

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 200
        assert res.json()["existing_subscription"] is True
        assert "checkout.Session.create" not in fake_stripe.names()

    @pytest.mark.asyncio
    async def test_if_stripe_cannot_be_asked_no_checkout_is_created(
        self, request_client, fake_stripe, db_session, test_user
    ):
        """Fails closed: an unknown state must not become a second charge."""
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        fake_stripe.fail.add("Subscription.list")

        res = request_client.post(CHECKOUT, json={"price_id": "price_pro_monthly"})

        assert res.status_code == 502
        assert "checkout.Session.create" not in fake_stripe.names()

    @pytest.mark.asyncio
    async def test_an_unknown_price_is_refused(self, request_client, fake_stripe):
        res = request_client.post(CHECKOUT, json={"price_id": "price_made_up"})

        assert res.status_code == 400
        assert fake_stripe.calls == []


# ── Webhook: refuses unsigned traffic (M-21) ────────────────────────────


class TestWebhookGate:
    @pytest.mark.asyncio
    async def test_without_a_signing_secret_nothing_is_processed(
        self, request_client, fake_stripe, monkeypatch, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1", account_type="free")
        fake_stripe.add(make_sub(price=PRO_M))
        monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")

        res = post_event(
            request_client, fake_stripe, "customer.subscription.updated", make_sub(price=PRO_M)
        )

        assert res.status_code == 503
        assert fake_stripe.calls == []
        assert (await reload_user(test_user.id)).account_type == "free"

    @pytest.mark.asyncio
    async def test_a_bad_signature_is_refused(self, request_client, fake_stripe):
        res = post_event(
            request_client, fake_stripe, "customer.subscription.updated", make_sub(),
            signature="forged",
        )

        assert res.status_code == 400

    @pytest.mark.asyncio
    async def test_an_oversized_body_is_refused_before_verification(
        self, request_client, fake_stripe
    ):
        res = request_client.post(
            WEBHOOK, content=b"x" * (1024 * 1024 + 1), headers={"stripe-signature": "valid"}
        )

        assert res.status_code == 413
        assert fake_stripe.calls == []

    @pytest.mark.asyncio
    async def test_an_event_type_it_does_not_handle_is_acknowledged(
        self, request_client, fake_stripe
    ):
        res = post_event(request_client, fake_stripe, "invoice.created", {"id": "in_1"})

        assert res.status_code == 200
        assert res.json() == {"received": True}


# ── Webhook: subscription state (A-3, M-21) ─────────────────────────────


class TestSubscriptionEvents:
    @pytest.mark.asyncio
    async def test_an_active_subscription_sets_the_plan_and_its_details(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        sub = fake_stripe.add(make_sub(price=PRO_Y))

        res = post_event(request_client, fake_stripe, "customer.subscription.updated", sub)

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.account_type == "pro"
        assert user.stripe_subscription_id == "sub_1"
        assert user.subscription_status == "active"
        assert user.subscription_price_id == PRO_Y
        assert user.subscription_current_period_end is not None

    @pytest.mark.asyncio
    async def test_a_failed_renewal_keeps_the_plan_while_stripe_retries(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="basic",
            stripe_subscription_id="sub_1", subscription_status="active",
        )
        sub = fake_stripe.add(make_sub(status="past_due", price=BASIC_M))

        post_event(request_client, fake_stripe, "customer.subscription.updated", sub)

        user = await reload_user(test_user.id)
        assert user.account_type == "basic"
        assert user.subscription_status == "past_due"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["canceled", "unpaid", "incomplete_expired", "paused"])
    async def test_a_subscription_that_has_ended_drops_the_plan(
        self, status, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="pro",
            stripe_subscription_id="sub_1", subscription_status="active",
        )
        sub = fake_stripe.add(make_sub(status=status, price=PRO_M))

        post_event(request_client, fake_stripe, "customer.subscription.deleted", sub)

        user = await reload_user(test_user.id)
        assert user.account_type == "free"
        assert user.subscription_status == status

    @pytest.mark.asyncio
    async def test_a_price_that_maps_to_no_plan_leaves_the_plan_alone_and_says_so(
        self, request_client, fake_stripe, db_session, test_user, caplog
    ):
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="pro",
            stripe_subscription_id="sub_1", subscription_status="active",
        )
        sub = fake_stripe.add(make_sub(price="price_ROTATED"))

        with caplog.at_level(logging.ERROR):
            res = post_event(request_client, fake_stripe, "customer.subscription.updated", sub)

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.account_type == "pro"
        assert user.subscription_price_id == "price_ROTATED"
        assert any("price_ROTATED" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_the_end_of_another_subscription_does_not_drop_the_plan(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="pro",
            stripe_subscription_id="sub_pro", subscription_status="active",
        )
        fake_stripe.add(make_sub("sub_pro", price=PRO_M))
        old = fake_stripe.add(make_sub("sub_old", status="canceled", price=BASIC_M))

        post_event(request_client, fake_stripe, "customer.subscription.deleted", old)

        user = await reload_user(test_user.id)
        assert user.account_type == "pro"
        assert user.stripe_subscription_id == "sub_pro"
        assert user.subscription_status == "active"

    @pytest.mark.asyncio
    async def test_when_the_recorded_subscription_ends_another_live_one_takes_over(
        self, request_client, fake_stripe, db_session, test_user
    ):
        """An account that already holds two subscriptions keeps its plan."""
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="pro",
            stripe_subscription_id="sub_pro", subscription_status="active",
        )
        ended = fake_stripe.add(make_sub("sub_pro", status="canceled", price=PRO_M))
        fake_stripe.add(make_sub("sub_basic", price=BASIC_M, item="si_2"))

        post_event(request_client, fake_stripe, "customer.subscription.deleted", ended)

        user = await reload_user(test_user.id)
        assert user.account_type == "basic"
        assert user.stripe_subscription_id == "sub_basic"
        assert user.subscription_status == "active"

    @pytest.mark.asyncio
    async def test_a_late_event_cannot_restore_a_cancelled_plan(
        self, request_client, fake_stripe, db_session, test_user
    ):
        """The event says active; Stripe says cancelled. Stripe's state wins."""
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="free",
            stripe_subscription_id="sub_1", subscription_status="canceled",
        )
        fake_stripe.add(make_sub(status="canceled", price=PRO_M))
        stale_event_body = make_sub(status="active", price=PRO_M)

        post_event(request_client, fake_stripe, "customer.subscription.updated", stale_event_body)

        assert (await reload_user(test_user.id)).account_type == "free"

    @pytest.mark.asyncio
    async def test_the_same_event_delivered_twice_changes_nothing_the_second_time(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1")
        sub = fake_stripe.add(make_sub(price=BASIC_Y))

        post_event(request_client, fake_stripe, "customer.subscription.updated", sub)
        first = await reload_user(test_user.id)
        res = post_event(request_client, fake_stripe, "customer.subscription.updated", sub)
        second = await reload_user(test_user.id)

        assert res.status_code == 200
        assert (first.account_type, first.subscription_status, first.stripe_subscription_id) == (
            second.account_type, second.subscription_status, second.stripe_subscription_id,
        ) == ("basic", "active", "sub_1")

    @pytest.mark.asyncio
    async def test_if_the_subscription_cannot_be_read_stripe_is_asked_to_retry(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_1", account_type="basic")
        sub = fake_stripe.add(make_sub(status="canceled"))
        fake_stripe.fail.add("Subscription.retrieve")

        res = post_event(request_client, fake_stripe, "customer.subscription.deleted", sub)

        assert res.status_code == 502
        assert (await reload_user(test_user.id)).account_type == "basic"

    @pytest.mark.asyncio
    async def test_an_event_for_an_unknown_customer_is_acknowledged(
        self, request_client, fake_stripe
    ):
        sub = fake_stripe.add(make_sub(customer="cus_nobody"))

        res = post_event(request_client, fake_stripe, "customer.subscription.updated", sub)

        assert res.status_code == 200


class TestCheckoutCompleted:
    @pytest.mark.asyncio
    async def test_it_links_the_customer_and_sets_the_plan(
        self, request_client, fake_stripe, test_user
    ):
        fake_stripe.add(make_sub(price=PRO_M))

        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": str(test_user.id),
            "customer": "cus_1",
            "subscription": "sub_1",
            "metadata": {"price_id": "price_pro_monthly"},
        })

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.stripe_customer_id == "cus_1"
        assert user.account_type == "pro"
        assert user.stripe_subscription_id == "sub_1"
        assert user.subscription_status == "active"

    @pytest.mark.asyncio
    async def test_if_the_subscription_cannot_be_read_the_plan_is_still_granted(
        self, request_client, fake_stripe, test_user
    ):
        fake_stripe.add(make_sub(price=BASIC_M))
        fake_stripe.fail.add("Subscription.retrieve")

        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": str(test_user.id),
            "customer": "cus_1",
            "subscription": "sub_1",
            "metadata": {"price_id": "price_basic_monthly"},
        })

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.account_type == "basic"
        assert user.stripe_subscription_id == "sub_1"

    @pytest.mark.asyncio
    async def test_a_late_checkout_event_does_not_replace_the_current_subscription(
        self, request_client, fake_stripe, db_session, test_user
    ):
        """Redelivered after its subscription was cancelled and replaced."""
        await set_user(
            db_session, test_user, stripe_customer_id="cus_1", account_type="pro",
            stripe_subscription_id="sub_new", subscription_status="active",
        )
        fake_stripe.add(make_sub("sub_old", status="canceled", price=BASIC_M))
        fake_stripe.add(make_sub("sub_new", price=PRO_M, item="si_2"))

        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": str(test_user.id),
            "customer": "cus_1",
            "subscription": "sub_old",
            "metadata": {"price_id": "price_basic_monthly"},
        })

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.account_type == "pro"
        assert user.stripe_subscription_id == "sub_new"
        assert user.subscription_status == "active"

    @pytest.mark.asyncio
    async def test_a_late_checkout_event_from_an_earlier_customer_changes_nothing(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(
            db_session, test_user, stripe_customer_id="cus_2", account_type="pro",
            stripe_subscription_id="sub_new", subscription_status="active",
        )
        fake_stripe.add(make_sub("sub_old", status="canceled", price=BASIC_M, customer="cus_1"))
        fake_stripe.add(make_sub("sub_new", price=PRO_M, customer="cus_2", item="si_2"))

        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": str(test_user.id),
            "customer": "cus_1",
            "subscription": "sub_old",
            "metadata": {"price_id": "price_basic_monthly"},
        })

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.stripe_customer_id == "cus_2"
        assert user.account_type == "pro"
        assert user.stripe_subscription_id == "sub_new"

    @pytest.mark.asyncio
    async def test_a_late_checkout_event_for_an_ended_subscription_grants_no_plan(
        self, request_client, fake_stripe, test_user
    ):
        fake_stripe.add(make_sub("sub_old", status="canceled", price=PRO_M))

        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": str(test_user.id),
            "customer": "cus_1",
            "subscription": "sub_old",
            "metadata": {"price_id": "price_pro_monthly"},
        })

        assert res.status_code == 200
        user = await reload_user(test_user.id)
        assert user.account_type == "free"
        assert user.subscription_status == "canceled"

    @pytest.mark.asyncio
    async def test_a_checkout_without_our_metadata_does_not_clear_the_plan(
        self, request_client, fake_stripe, db_session, test_user
    ):
        await set_user(db_session, test_user, account_type="basic")
        fake_stripe.add(make_sub(price=BASIC_M))
        fake_stripe.fail.add("Subscription.retrieve")

        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": str(test_user.id),
            "customer": "cus_1",
            "subscription": "sub_1",
            "metadata": None,
        })

        assert res.status_code == 200
        assert (await reload_user(test_user.id)).account_type == "basic"

    @pytest.mark.asyncio
    async def test_a_second_subscription_on_the_same_customer_is_reported(
        self, request_client, fake_stripe, test_user, caplog
    ):
        fake_stripe.add(make_sub("sub_1", price=PRO_M))
        fake_stripe.add(make_sub("sub_2", price=BASIC_M, item="si_2"))

        with caplog.at_level(logging.ERROR):
            res = post_event(request_client, fake_stripe, "checkout.session.completed", {
                "client_reference_id": str(test_user.id),
                "customer": "cus_1",
                "subscription": "sub_1",
                "metadata": {"price_id": "price_pro_monthly"},
            })

        assert res.status_code == 200
        report = [r.getMessage() for r in caplog.records if "more than one" in r.getMessage()]
        assert len(report) == 1
        assert "sub_1" in report[0] and "sub_2" in report[0]

    @pytest.mark.asyncio
    async def test_a_subscription_left_on_an_earlier_customer_is_reported(
        self, request_client, fake_stripe, db_session, test_user, caplog
    ):
        await set_user(db_session, test_user, stripe_customer_id="cus_old", account_type="basic")
        fake_stripe.add(make_sub("sub_old", price=BASIC_M, customer="cus_old"))
        fake_stripe.add(make_sub("sub_new", price=PRO_M, customer="cus_new", item="si_2"))

        with caplog.at_level(logging.ERROR):
            res = post_event(request_client, fake_stripe, "checkout.session.completed", {
                "client_reference_id": str(test_user.id),
                "customer": "cus_new",
                "subscription": "sub_new",
                "metadata": {"price_id": "price_pro_monthly"},
            })

        assert res.status_code == 200
        report = [r.getMessage() for r in caplog.records if "more than one" in r.getMessage()]
        assert len(report) == 1
        assert "sub_old" in report[0] and "sub_new" in report[0]
        assert (await reload_user(test_user.id)).stripe_customer_id == "cus_new"

    @pytest.mark.asyncio
    async def test_one_subscription_after_checkout_reports_nothing(
        self, request_client, fake_stripe, test_user, caplog
    ):
        fake_stripe.add(make_sub(price=PRO_M))

        with caplog.at_level(logging.ERROR):
            post_event(request_client, fake_stripe, "checkout.session.completed", {
                "client_reference_id": str(test_user.id),
                "customer": "cus_1",
                "subscription": "sub_1",
                "metadata": {"price_id": "price_pro_monthly"},
            })

        assert not [r for r in caplog.records if "more than one" in r.getMessage()]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reference", ["not-a-uuid", "", None, str(uuid.uuid4())])
    async def test_a_reference_that_names_no_user_is_acknowledged_not_crashed(
        self, reference, request_client, fake_stripe
    ):
        res = post_event(request_client, fake_stripe, "checkout.session.completed", {
            "client_reference_id": reference,
            "customer": "cus_1",
            "subscription": "sub_1",
            "metadata": {"price_id": "price_pro_monthly"},
        })

        assert res.status_code == 200
        assert res.json() == {"received": True}


# ── Account deletion stops billing (A-9) ────────────────────────────────


class TestAccountDeletion:
    @pytest.mark.asyncio
    async def test_every_subscription_that_can_still_bill_is_cancelled(
        self, fake_stripe, db_session, test_user
    ):
        from app.routers.clerk_webhook import _handle_user_deleted

        await set_user(
            db_session, test_user, clerk_user_id="user_clerk_1", stripe_customer_id="cus_1",
            account_type="pro", stripe_subscription_id="sub_a", subscription_status="active",
        )
        fake_stripe.add(make_sub("sub_a", price=PRO_M))
        fake_stripe.add(make_sub("sub_b", status="past_due", price=BASIC_M, item="si_2"))
        fake_stripe.add(make_sub("sub_gone", status="canceled", item="si_3"))

        await _handle_user_deleted({"id": "user_clerk_1"}, db_session)

        assert sorted(kw["id"] for kw in fake_stripe.kwargs("Subscription.cancel")) == [
            "sub_a", "sub_b",
        ]
        assert test_user.clerk_user_id is None
        assert test_user.account_type == "free"
        assert test_user.subscription_status == "canceled"

    @pytest.mark.asyncio
    async def test_if_stripe_fails_the_deletion_is_not_recorded_so_it_can_be_retried(
        self, fake_stripe, db_session, test_user
    ):
        from app.routers.clerk_webhook import _handle_user_deleted

        await set_user(
            db_session, test_user, clerk_user_id="user_clerk_1", stripe_customer_id="cus_1",
            account_type="pro",
        )
        fake_stripe.add(make_sub("sub_a", price=PRO_M))
        fake_stripe.fail.add("Subscription.cancel")

        with pytest.raises(HTTPException) as raised:
            await _handle_user_deleted({"id": "user_clerk_1"}, db_session)

        assert raised.value.status_code == 502
        assert test_user.clerk_user_id == "user_clerk_1"
        assert test_user.account_type == "pro"

    @pytest.mark.asyncio
    async def test_an_account_that_never_paid_makes_no_stripe_calls(
        self, fake_stripe, db_session, test_user
    ):
        from app.routers.clerk_webhook import _handle_user_deleted

        await set_user(db_session, test_user, clerk_user_id="user_clerk_1")

        await _handle_user_deleted({"id": "user_clerk_1"}, db_session)

        assert fake_stripe.calls == []
        assert test_user.clerk_user_id is None
