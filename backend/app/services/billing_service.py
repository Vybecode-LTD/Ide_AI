"""
billing_service.py — Subscription rules shared by the billing router and the
Clerk webhook: which Stripe states carry a plan, how a subscription maps to
a plan, and how to find or cancel the subscriptions a customer still has.

The Stripe SDK is synchronous. Every call here runs in a worker thread so a
slow answer from Stripe does not stall the event loop for other requests.
"""
import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import stripe

from app.core.config import settings
from app.models.user import User

logger = logging.getLogger(__name__)

# States in which the customer keeps their plan. ``past_due`` is included on
# purpose: a renewal failed and Stripe is still retrying the card. Stripe
# moves the subscription to ``canceled`` or ``unpaid`` when it gives up, and
# only then does the plan drop.
ENTITLED_STATUSES = frozenset({"active", "trialing", "past_due"})

# States in which the subscription still exists at Stripe and can bill again.
# A customer holding one of these must change it, never buy a second one.
LIVE_STATUSES = ENTITLED_STATUSES | {"unpaid", "paused", "incomplete"}


def plan_for_price(price_id: str | None) -> str | None:
    """Plan name for a Stripe price ID, or None when it maps to no plan."""
    if not price_id:
        return None
    if price_id in (settings.STRIPE_PRICE_PRO_MONTHLY, settings.STRIPE_PRICE_PRO_YEARLY):
        return "pro"
    if price_id in (settings.STRIPE_PRICE_BASIC_MONTHLY, settings.STRIPE_PRICE_BASIC_YEARLY):
        return "basic"
    return None


def _first_item(subscription: Mapping[str, Any]) -> Mapping[str, Any]:
    try:
        return subscription["items"]["data"][0]
    except (KeyError, IndexError, TypeError):
        return {}


def subscription_price_id(subscription: Mapping[str, Any]) -> str | None:
    try:
        return _first_item(subscription)["price"]["id"]
    except (KeyError, TypeError):
        return None


def _period_end(subscription: Mapping[str, Any]) -> datetime | None:
    # Newer Stripe API versions report the period on the item, older ones on
    # the subscription itself.
    stamp = subscription.get("current_period_end") or _first_item(subscription).get(
        "current_period_end"
    )
    return datetime.fromtimestamp(stamp, tz=UTC) if stamp else None


def apply_subscription(user: User, subscription: Mapping[str, Any]) -> None:
    """Record a subscription on the user and set the plan it carries.

    Give it the subscription as Stripe reports it now, not as an event
    described it: events arrive late, twice and out of order.
    """
    sub_status = subscription.get("status") or "canceled"
    price_id = subscription_price_id(subscription)

    if sub_status in ENTITLED_STATUSES:
        plan = plan_for_price(price_id)
        if plan is None:
            # A rotated or misconfigured price must never downgrade a paying
            # customer silently. Leave the plan and make it visible.
            logger.error(
                "Stripe subscription %s (user %s) has price %s, which maps to no plan. "
                "The plan was left as %s. Check the STRIPE_PRICE_* settings.",
                subscription.get("id"), user.id, price_id, user.account_type,
            )
        else:
            user.account_type = plan
    else:
        user.account_type = "free"

    user.stripe_subscription_id = subscription.get("id")
    user.subscription_status = sub_status
    if price_id:
        user.subscription_price_id = price_id
    period_end = _period_end(subscription)
    if period_end or sub_status not in ENTITLED_STATUSES:
        user.subscription_current_period_end = period_end


def _list_subscriptions(customer_id: str, statuses: frozenset[str]) -> list[Mapping[str, Any]]:
    # A customer can hold more records than one page: every ended attempt is
    # kept. Walk all the pages, or a subscription on a later one is missed.
    listing = stripe.Subscription.list(customer=customer_id, status="all", limit=100)
    return [sub for sub in listing.auto_paging_iter() if sub.get("status") in statuses]


async def live_subscriptions(customer_id: str) -> list[Mapping[str, Any]]:
    """The customer's subscriptions that can still bill. Raises StripeError."""
    return await asyncio.to_thread(_list_subscriptions, customer_id, LIVE_STATUSES)


async def entitled_subscriptions(customer_id: str) -> list[Mapping[str, Any]]:
    """The customer's subscriptions that carry a plan. Raises StripeError."""
    return await asyncio.to_thread(_list_subscriptions, customer_id, ENTITLED_STATUSES)


async def retrieve_subscription(subscription_id: str) -> Mapping[str, Any]:
    """The subscription as Stripe has it now. Raises StripeError."""
    return await asyncio.to_thread(stripe.Subscription.retrieve, subscription_id)


async def cancel_live_subscriptions(customer_id: str) -> list[str]:
    """Cancel, at once, every subscription that can still bill the customer.

    Returns the IDs cancelled. Raises StripeError on the first failure, so
    the caller can refuse to record the deletion and let it be retried.
    """
    cancelled: list[str] = []
    for sub in await live_subscriptions(customer_id):
        await asyncio.to_thread(stripe.Subscription.cancel, sub["id"])
        cancelled.append(sub["id"])
    return cancelled
