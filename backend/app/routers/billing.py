"""
billing.py — Stripe subscription billing. Creates checkout sessions and
manages the billing portal.

Stripe price IDs must be configured as environment variables. The webhook
endpoint handles subscription lifecycle events and persists full
subscription state (ID, status, price, period end) so the entitlement
service can make plan-limit decisions from local state.

Two rules hold throughout (the reasons are in ``billing_service``):
- A customer who still has a subscription is sent to change it. Checkout
  never opens a second one.
- The webhook acts on the subscription as Stripe reports it at that moment,
  never on the copy inside the event, so a late, repeated or out-of-order
  event cannot leave the wrong plan behind.
"""
import asyncio
import logging
import uuid
from collections.abc import Mapping
from typing import Any, Optional

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.models.user import User
from app.routers.auth import get_current_user
from app.services.billing_service import (
    ENTITLED_STATUSES,
    apply_subscription,
    entitled_subscriptions,
    live_subscriptions,
    retrieve_subscription,
    subscription_price_id,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])

stripe.api_key = settings.STRIPE_SECRET_KEY

# Maps logical plan IDs → Stripe price IDs (set in env)
PRICE_MAP = {
    "price_basic_monthly": settings.STRIPE_PRICE_BASIC_MONTHLY,
    "price_basic_yearly": settings.STRIPE_PRICE_BASIC_YEARLY,
    "price_pro_monthly": settings.STRIPE_PRICE_PRO_MONTHLY,
    "price_pro_yearly": settings.STRIPE_PRICE_PRO_YEARLY,
}


# Stripe's own events are a few kilobytes. Anything far larger is not Stripe.
MAX_WEBHOOK_BYTES = 1024 * 1024

SUBSCRIPTION_EVENTS = frozenset({
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "customer.subscription.paused",
    "customer.subscription.resumed",
})


class CheckoutRequest(BaseModel):
    price_id: str
    cycle: Optional[str] = "monthly"


class PortalRequest(BaseModel):
    return_url: Optional[str] = None


@router.post("/checkout")
async def create_checkout_session(
    payload: CheckoutRequest,
    current_user: User = Depends(get_current_user),
):
    """Start a subscription, or send an existing subscriber to change theirs.

    The response always carries ``checkout_url``, the page to send the
    browser to. ``existing_subscription`` is true when that page is the
    Stripe billing portal, not a new Checkout.
    """
    stripe_price = PRICE_MAP.get(payload.price_id)
    if not stripe_price:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid price ID",
        )

    try:
        if current_user.stripe_customer_id:
            # Ask Stripe, not the local row: the row lags behind a payment
            # until the webhook lands, which is exactly when a second click
            # would otherwise buy a second subscription. If Stripe cannot
            # answer, fail here and create nothing.
            existing = await live_subscriptions(current_user.stripe_customer_id)
            if existing:
                url = await asyncio.to_thread(
                    _plan_change_url, current_user.stripe_customer_id, existing, stripe_price,
                )
                return {"checkout_url": url, "existing_subscription": True}

        checkout_kwargs: dict[str, Any] = {
            "mode": "subscription",
            "payment_method_types": ["card"],
            "line_items": [{"price": stripe_price, "quantity": 1}],
            "client_reference_id": str(current_user.id),
            "success_url": f"{settings.FRONTEND_URL}/home?billing=success",
            "cancel_url": f"{settings.FRONTEND_URL}/pricing",
            "metadata": {
                "user_id": str(current_user.id),
                "price_id": payload.price_id,
            },
        }
        # Reuse existing Stripe customer to avoid duplicates
        if current_user.stripe_customer_id:
            checkout_kwargs["customer"] = current_user.stripe_customer_id
        else:
            checkout_kwargs["customer_email"] = current_user.email
        session = await asyncio.to_thread(
            lambda: stripe.checkout.Session.create(**checkout_kwargs)
        )
    except stripe.StripeError as e:
        logger.error("Stripe checkout error for user %s: %s", current_user.id, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Payment provider error. Please try again.",
        )

    return {"checkout_url": session.url}


def _plan_change_url(
    customer_id: str, subscriptions: list[Mapping[str, Any]], new_price: str,
) -> str:
    """Billing-portal URL for a customer who already has a subscription.

    With one healthy subscription on a different price, the portal opens on
    a page that shows the new price and the prorated charge and asks the
    customer to confirm. That page needs plan changes switched on in the
    Stripe portal settings; when Stripe refuses it, and in every other case
    (same plan, a failed payment to settle, more than one subscription),
    the ordinary portal opens.
    """
    return_url = f"{settings.FRONTEND_URL}/profile"

    if len(subscriptions) == 1:
        sub = subscriptions[0]
        items = sub["items"]["data"]
        if (
            sub.get("status") in ("active", "trialing")
            and len(items) == 1
            and subscription_price_id(sub) != new_price
        ):
            try:
                return stripe.billing_portal.Session.create(
                    customer=customer_id,
                    return_url=return_url,
                    flow_data={
                        "type": "subscription_update_confirm",
                        "subscription_update_confirm": {
                            "subscription": sub["id"],
                            "items": [{"id": items[0]["id"], "price": new_price, "quantity": 1}],
                        },
                    },
                ).url
            except stripe.InvalidRequestError as e:
                logger.warning(
                    "Stripe refused the plan-change page for customer %s (%s); "
                    "opening the ordinary billing portal.", customer_id, e,
                )

    return stripe.billing_portal.Session.create(
        customer=customer_id, return_url=return_url,
    ).url


@router.post("/portal")
async def create_billing_portal(
    payload: PortalRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a Stripe Billing Portal session for managing subscriptions."""
    if not current_user.stripe_customer_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active subscription found",
        )

    try:
        session = stripe.billing_portal.Session.create(
            customer=current_user.stripe_customer_id,
            return_url=payload.return_url or f"{settings.FRONTEND_URL}/settings",
        )
    except stripe.StripeError as e:
        logger.error("Stripe portal error for user %s: %s", current_user.id, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Payment provider error. Please try again.",
        )

    return {"portal_url": session.url}


@router.post("/webhook")
async def stripe_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Handle Stripe webhook events for subscription lifecycle."""
    # An empty secret would make the signature check pass for anyone who
    # signs with an empty key. Refuse to run until it is configured.
    if not settings.STRIPE_WEBHOOK_SECRET:
        logger.error("Stripe webhook called but STRIPE_WEBHOOK_SECRET is not set; refusing.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook is not configured",
        )

    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    payload = await request.body()
    if len(payload) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")

    sig_header = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, settings.STRIPE_WEBHOOK_SECRET,
        )
    except (ValueError, stripe.SignatureVerificationError):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    event_type = event["type"]
    data = event["data"]["object"]

    try:
        if event_type == "checkout.session.completed":
            await _on_checkout_completed(data, db)
        elif event_type in SUBSCRIPTION_EVENTS:
            await _on_subscription_event(data, db)
    except stripe.StripeError as e:
        # A non-2xx answer makes Stripe deliver the event again later.
        logger.error("Stripe webhook %s could not be completed: %s", event_type, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Payment provider error",
        )

    return {"received": True}


async def _on_checkout_completed(data: Mapping[str, Any], db: AsyncSession) -> None:
    """Link the Stripe customer to our user and record the new subscription."""
    customer_id = data.get("customer")
    reference = data.get("client_reference_id")
    try:
        user_id = uuid.UUID(str(reference))
    except (ValueError, TypeError, AttributeError):
        logger.error("Stripe checkout completed with an unusable reference: %r", reference)
        return
    if not customer_id:
        return

    user = await db.get(User, user_id)
    if user is None:
        logger.error("Stripe checkout completed for a user that does not exist: %s", user_id)
        return

    previous_customer_id = user.stripe_customer_id
    subscription_id = data.get("subscription")
    subscription: Mapping[str, Any] | None = None
    if subscription_id:
        try:
            subscription = await retrieve_subscription(subscription_id)
        except stripe.StripeError as e:
            # The customer has paid: keep the plan the checkout was for. The
            # subscription events that follow fill in price and period end.
            logger.warning("Could not read subscription %s after checkout: %s", subscription_id, e)

    if subscription is not None and subscription.get("status") not in ENTITLED_STATUSES:
        # This checkout's subscription has ended, so the event is a late
        # delivery. If the account has moved on to another subscription,
        # that one stands, on the customer it belongs to.
        current = await _entitled_subscription(
            [previous_customer_id, customer_id],
            preferred_id=user.stripe_subscription_id, exclude_id=subscription_id,
        )
        if current is not None:
            user.stripe_customer_id, current_subscription = current
            apply_subscription(user, current_subscription)
            return

    user.stripe_customer_id = customer_id
    # Metadata is ours, set in /checkout. A checkout that lacks it says
    # nothing about the plan, so it must not clear one.
    plan = _plan_from_metadata(data.get("metadata") or {})
    if plan != "free":
        user.account_type = plan

    if subscription_id:
        user.stripe_subscription_id = subscription_id
        user.subscription_status = "active"
        if subscription is not None:
            apply_subscription(user, subscription)

    await _report_extra_subscriptions(user, {customer_id, previous_customer_id})


async def _entitled_subscription(
    customer_ids: list[str | None], preferred_id: str | None, exclude_id: str,
) -> tuple[str, Mapping[str, Any]] | None:
    """A subscription that carries a plan, other than ``exclude_id``.

    Looks through the customers in order and returns the customer it was
    found on with it. The one the account has recorded is preferred.
    Raises StripeError.
    """
    found: list[tuple[str, Mapping[str, Any]]] = []
    for customer_id in dict.fromkeys(cid for cid in customer_ids if cid):
        found += [
            (customer_id, sub) for sub in await entitled_subscriptions(customer_id)
            if sub["id"] != exclude_id
        ]
    recorded = [pair for pair in found if pair[1]["id"] == preferred_id]
    return (recorded or found or [None])[0]


async def _report_extra_subscriptions(user: User, customer_ids: set[str | None]) -> None:
    """Say so, loudly, when an account can be billed by more than one subscription.

    /checkout refuses to start a second subscription, but two Checkout pages
    opened before either was paid can both complete. Nothing is cancelled
    here: which one to keep, and whether to refund, is a person's decision.
    """
    found: list[str] = []
    try:
        for customer_id in sorted(cid for cid in customer_ids if cid):
            found += [
                f"{sub['id']} (customer {customer_id})"
                for sub in await live_subscriptions(customer_id)
            ]
    except stripe.StripeError as e:
        logger.warning("Could not check user %s for extra subscriptions: %s", user.id, e)
        return
    if len(found) > 1:
        logger.error(
            "User %s can be billed by more than one subscription: %s. "
            "Cancel or refund the extra one in Stripe.", user.id, ", ".join(found),
        )


async def _on_subscription_event(data: Mapping[str, Any], db: AsyncSession) -> None:
    """Bring the user's plan in line with what Stripe holds right now."""
    subscription_id = data.get("id")
    customer_id = data.get("customer")
    if not subscription_id or not customer_id:
        return

    result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
    user = result.scalar_one_or_none()
    if user is None:
        logger.info("Stripe subscription event for an unknown customer: %s", customer_id)
        return

    subscription = await retrieve_subscription(subscription_id)

    if subscription.get("status") not in ENTITLED_STATUSES:
        # This subscription carries no plan any more. Before dropping the
        # plan, check whether the customer has another one that does: an
        # account can hold two, and ending either must not cost the other.
        other = await _entitled_subscription(
            [customer_id], preferred_id=user.stripe_subscription_id, exclude_id=subscription_id,
        )
        if other is not None:
            subscription = other[1]

    apply_subscription(user, subscription)


def _plan_from_metadata(metadata: Mapping[str, Any]) -> str:
    """Derive plan name from checkout metadata (set by us in /checkout)."""
    price_id = metadata.get("price_id", "") or ""
    if "pro" in price_id:
        return "pro"
    if "basic" in price_id:
        return "basic"
    return "free"
