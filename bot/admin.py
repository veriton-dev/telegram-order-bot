"""Admin operations shared by the bot handlers and the CLI.

The admin decides an order's next status; the buyer is told about it. Every
call re-reads the order inside the store so a stale copy can never be used
to skip a transition.
"""
from __future__ import annotations

from .db import Store, TransitionError, money, receipt

BUYER_TEXT = {
    "confirmed": "Your order {code} is confirmed. Total {total}.",
    "paid": "Payment for {code} received. Thank you — we are preparing it.",
    "shipped": "Order {code} is on its way.",
    "cancelled": "Order {code} was cancelled. Nothing has been charged.",
}


class Admin:
    def __init__(self, store: Store, notifier):
        self.store = store
        self.notify = notifier

    def set_status(self, order_id: int, status: str, by: str = "admin") -> tuple[dict, str | None]:
        """Returns (order, buyer message or None if the buyer was not told)."""
        order = self.store.set_status(order_id, status, by)
        template = BUYER_TEXT.get(status)
        if not template:
            return order, None
        text = template.format(code=order["code"], total=money(order["total"], order["currency"]))
        self.notify(order["user_id"], text)
        return order, text

    def open_orders_text(self) -> str:
        rows = self.store.open_orders()
        if not rows:
            return "No open orders."
        out = ["Open orders:", ""]
        for o in rows:
            who = f"@{o['username']}" if o["username"] else str(o["user_id"])
            out.append(f"  #{o['id']} {o['code']} — {o['status']} — {money(o['total'], o['currency'])} — {who}")
        out += ["", "Set one with: /setstatus <id> <new|confirmed|paid|shipped|cancelled>"]
        return "\n".join(out)

    def detail(self, order_id: int) -> str:
        o = self.store.order(order_id)
        if o is None:
            return f"No order {order_id}."
        history = "\n".join(f"  {e['kind']}: {e['detail']}" for e in self.store.events(order_id))
        return receipt(o) + "\n\nHistory:\n" + (history or "  (none)")
