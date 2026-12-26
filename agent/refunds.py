"""Orders and refund rules. The rules are code, not prompt text, so no message can talk its way past them."""
from datetime import timedelta

import asyncpg

from db.seed_data import ORDERS
from shared.clock import india_now

REFUND_DAYS = 7
FULL_REFUND_LATE_MINUTES = 60
HALF_REFUND_LATE_MINUTES = 30
HUMAN_ABOVE_INR = 2000       # larger refunds always need a person
KEEP_SESSIONS_DAYS = 2


class RefundDesk:
    """Everything here is limited to one chat session and the customer who is logged in to it."""

    def __init__(self, postgres: asyncpg.Pool, session_id: str, customer_id: str):
        self.postgres = postgres
        self.session_id = session_id
        self.customer_id = customer_id

    async def prepare_orders(self) -> None:
        """Give a new session its own copy of the demo orders, dated relative to today."""
        now = india_now()
        rows = [(self.session_id, order_id, customer, items, amount, status, now - timedelta(days=days, hours=2), late)
                for order_id, customer, items, amount, status, days, late in ORDERS]
        await self.postgres.executemany(
            "INSERT INTO orders VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING", rows)
        await self.postgres.execute("DELETE FROM orders WHERE ordered_at < now() - make_interval(days => $1)",
                                    KEEP_SESSIONS_DAYS + max(order[5] for order in ORDERS))

    async def list_orders(self) -> list[dict]:
        rows = await self.postgres.fetch(
            """SELECT o.id, o.items, o.amount_inr, o.status, o.ordered_at, o.late_minutes, r.amount_inr AS refunded_inr
               FROM orders o LEFT JOIN refunds r ON r.session_id = o.session_id AND r.order_id = o.id
               WHERE o.session_id = $1 AND o.customer_id = $2 ORDER BY o.id""", self.session_id, self.customer_id)
        return [dict(row) for row in rows]

    async def get_order(self, order_id: str) -> dict:
        """The customer comes from the login, never from the model, so nobody can read another person's order."""
        for order in await self.list_orders():
            if order["id"] == order_id.strip().upper():
                return order | {"ordered_at": order["ordered_at"].strftime("%d %b %Y")}
        return {"error": f"No order {order_id} was found for this customer."}

    async def check_refund_policy(self, order_id: str) -> dict:
        orders = {order["id"]: order for order in await self.list_orders()}
        order = orders.get(order_id.strip().upper())
        if not order:
            return {"eligible": False, "reason": f"No order {order_id} was found for this customer."}
        return decide(order)

    async def issue_refund(self, order_id: str, reason: str) -> dict:
        decision = await self.check_refund_policy(order_id)  # checked again here, whatever the model believes
        if not decision["eligible"]:
            return {"refunded": False, "reason": decision["reason"]}
        saved = await self.postgres.fetchval(
            """INSERT INTO refunds (session_id, order_id, amount_inr, reason) VALUES ($1, $2, $3, $4)
               ON CONFLICT DO NOTHING RETURNING order_id""",
            self.session_id, order_id.strip().upper(), decision["amount_inr"], reason[:500])
        if not saved:
            return {"refunded": False, "reason": "This order was already refunded."}
        return {"refunded": True, "amount_inr": decision["amount_inr"]}


def decide(order: dict) -> dict:
    """The whole refund policy, in the order the rules apply."""
    def no(reason: str) -> dict:
        return {"eligible": False, "reason": reason}

    if order["refunded_inr"] is not None:
        return no("This order was already refunded.")
    if order["status"] not in ("delivered", "cancelled_by_restaurant"):
        return no("This order is still on its way.")
    if india_now() - order["ordered_at"] > timedelta(days=REFUND_DAYS):
        return no(f"Refunds are possible for {REFUND_DAYS} days after ordering. This order is older.")

    if order["status"] == "cancelled_by_restaurant":
        amount, why = order["amount_inr"], "The restaurant cancelled the order."
    elif order["late_minutes"] >= FULL_REFUND_LATE_MINUTES:
        amount, why = order["amount_inr"], f"It arrived {order['late_minutes']} minutes late: full refund."
    elif order["late_minutes"] >= HALF_REFUND_LATE_MINUTES:
        amount, why = order["amount_inr"] // 2, f"It arrived {order['late_minutes']} minutes late: half refund."
    else:
        return no("It arrived on time or almost on time. Food quality problems need a human to look at them.")
    if amount > HUMAN_ABOVE_INR:
        return no(f"Refunds above ₹{HUMAN_ABOVE_INR} need a human. Please hand over.")
    return {"eligible": True, "amount_inr": amount, "reason": why}
