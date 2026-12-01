"""Order cart + checkout flow, independent of aiogram's transport.

Keeping the flow in a plain class means the tests drive the exact code the
bot runs, with a fake notifier instead of Telegram. Nothing here calls the
network directly.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .db import Store, money, receipt

MAX_QTY = 99
MAX_LINE_ITEMS = 20


@dataclass
class Cart:
    user_id: int
    username: str | None = None
    lines: dict[str, int] = field(default_factory=dict)

    def add(self, sku: str, qty: int = 1) -> None:
        if qty <= 0:
            raise ValueError("quantity must be positive")
        total = self.lines.get(sku, 0) + qty
        if total > MAX_QTY:
            raise ValueError(f"at most {MAX_QTY} of one item")
        if sku not in self.lines and len(self.lines) >= MAX_LINE_ITEMS:
            raise ValueError(f"at most {MAX_LINE_ITEMS} different items in one order")
        self.lines[sku] = total

    def clear(self) -> None:
        self.lines.clear()

    def items(self) -> list[tuple[str, int]]:
        return list(self.lines.items())


@dataclass
class Pending:
    """Everything the flow holds for one user between messages."""
    cart: Cart
    note: str = ""


class Flow:
    """The bot's conversation logic: browse -> cart -> note -> confirm."""

    def __init__(self, store: Store, notifier):
        self.store = store
        self.notify = notifier           # callable(user_id: int, text: str)
        self.pending: dict[int, Pending] = {}

    # -- helpers ----------------------------------------------------------
    def _pending(self, user_id: int, username: str | None = None) -> Pending:
        p = self.pending.get(user_id)
        if p is None:
            p = Pending(Cart(user_id, username))
            self.pending[user_id] = p
        return p

    def catalogue_text(self) -> str:
        products = self.store.products()
        if not products:
            return "The catalogue is empty right now."
        out = ["Catalogue:", ""]
        for p in products:
            out.append(f"  /{p.sku}  {p.title} — {p.fmt()}")
        out += ["", "Tap an item to add it, or send /cart to check out."]
        return "\n".join(out)

    def cart_text(self, cart: Cart) -> str:
        if not cart.lines:
            return "Your cart is empty. Send /menu to browse."
        rows, total, currency = [], 0, "USD"
        for sku, qty in cart.items():
            p = self.store.product(sku)
            if p is None:
                continue
            currency = p.currency
            total += p.price * qty
            rows.append(f"  {qty} x {p.title} @ {p.fmt()}")
        rows += ["", f"Total: {money(total, currency)}", "", "/checkout to continue, /clear to empty."]
        return "\n".join(rows)

    # -- commands ---------------------------------------------------------
    def start(self, user_id: int, username: str | None = None) -> str:
        self._pending(user_id, username)
        return (
            "Welcome. I take orders here and keep you posted on each one.\n\n"
            "/menu — what is available\n"
            "/cart — what you have picked\n"
            "/orders — your past orders\n"
            "/help — how this works"
        )

    def add_item(self, user_id: int, sku: str, qty: int = 1, username: str | None = None) -> str:
        p = self.store.product(sku)
        if p is None:
            return f"No item called {sku}. Send /menu for the list."
        pend = self._pending(user_id, username)
        try:
            pend.cart.add(sku, qty)
        except ValueError as exc:
            return f"Not added: {exc}."
        have = pend.cart.lines[sku]
        return f"Added {p.title}. You now have {have} in the cart.\n/checkout to finish, /menu to add more."

    def show_cart(self, user_id: int) -> str:
        return self.cart_text(self._pending(user_id).cart)

    def clear(self, user_id: int) -> str:
        self._pending(user_id).cart.clear()
        return "Cart emptied."

    def checkout(self, user_id: int) -> str:
        pend = self._pending(user_id)
        if not pend.cart.lines:
            return "Your cart is empty. Send /menu to browse."
        pend.note = ""
        return (
            self.cart_text(pend.cart)
            + "\n\nSend a note for the order (delivery details, timing), or /skip for none."
        )

    def set_note(self, user_id: int, note: str) -> str:
        pend = self._pending(user_id)
        if not pend.cart.lines:
            return "Your cart is empty. Send /menu to browse."
        pend.note = note.strip()[:500]
        return self.confirm_prompt(user_id)

    def confirm_prompt(self, user_id: int) -> str:
        pend = self._pending(user_id)
        body = self.cart_text(pend.cart)
        if pend.note:
            body += f"\n\nNote: {pend.note}"
        return body + "\n\n/confirm to place the order, /cancel to keep shopping."

    def confirm(self, user_id: int) -> str:
        pend = self._pending(user_id)
        if not pend.cart.lines:
            return "Your cart is empty. Send /menu to browse."
        order = self.store.create_order(
            user_id, pend.cart.username, pend.cart.items(), pend.note
        )
        pend.cart.clear()
        pend.note = ""
        self.notify(user_id, f"Order {order['code']} received. We will confirm it shortly.")
        return receipt(order) + "\n\nWe will message you at each step. /orders to see it again."

    def orders(self, user_id: int) -> str:
        rows = self.store.orders_for(user_id)
        if not rows:
            return "You have no orders yet. Send /menu to start one."
        out = ["Your recent orders:", ""]
        for o in rows:
            out.append(f"  {o['code']} — {o['status']} — {money(o['total'], o['currency'])}")
        out += ["", "Send /order <code> for the full receipt."]
        return "\n".join(out)

    def order_detail(self, user_id: int, code: str) -> str | None:
        for o in self.store.orders_for(user_id, limit=50):
            if o["code"].lower() == code.strip().lower():
                return receipt(o)
        return None
