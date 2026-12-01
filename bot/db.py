"""SQLite storage for the order bot.

Thread-safe wrapper: one connection guarded by a lock, every statement
parameterised. Money is stored in integer minor units (cents) so nothing
ever rounds through a float.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    sku      TEXT NOT NULL UNIQUE,
    title    TEXT NOT NULL,
    price    INTEGER NOT NULL CHECK (price >= 0),   -- minor units
    currency TEXT NOT NULL DEFAULT 'USD',
    active   INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    user_id     INTEGER NOT NULL,
    username    TEXT,
    status      TEXT NOT NULL DEFAULT 'new',        -- new|confirmed|paid|shipped|cancelled
    total       INTEGER NOT NULL DEFAULT 0,
    currency    TEXT NOT NULL DEFAULT 'USD',
    note        TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS order_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    sku        TEXT NOT NULL,
    title      TEXT NOT NULL,
    price      INTEGER NOT NULL,
    qty        INTEGER NOT NULL CHECK (qty > 0)
);
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER,
    kind       TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_user ON orders(user_id, id DESC);
CREATE INDEX IF NOT EXISTS items_order ON order_items(order_id);
"""

STATUSES = ("new", "confirmed", "paid", "shipped", "cancelled")

# Legal transitions. A status can be set to itself (idempotent retry).
TRANSITIONS = {
    "new": {"confirmed", "cancelled"},
    "confirmed": {"paid", "cancelled"},
    "paid": {"shipped", "cancelled"},
    "shipped": set(),
    "cancelled": set(),
}


class TransitionError(ValueError):
    """Raised when an order status change is not allowed."""


@dataclass(frozen=True)
class Product:
    sku: str
    title: str
    price: int
    currency: str = "USD"

    def fmt(self) -> str:
        return f"{money(self.price, self.currency)}"


def money(minor: int, currency: str = "USD") -> str:
    """Integer minor units -> '12.50 USD'."""
    sign = "-" if minor < 0 else ""
    major, rest = divmod(abs(minor), 100)
    return f"{sign}{major}.{rest:02d} {currency}"


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- products ---------------------------------------------------------
    def add_product(self, sku: str, title: str, price: int, currency: str = "USD") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO products(sku,title,price,currency) VALUES(?,?,?,?)"
                " ON CONFLICT(sku) DO UPDATE SET title=excluded.title, price=excluded.price",
                (sku, title, price, currency),
            )

    def products(self) -> list[Product]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT sku,title,price,currency FROM products WHERE active=1 ORDER BY id"
            ).fetchall()
        return [Product(r["sku"], r["title"], r["price"], r["currency"]) for r in rows]

    def product(self, sku: str) -> Product | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT sku,title,price,currency FROM products WHERE sku=? AND active=1", (sku,)
            ).fetchone()
        return Product(r["sku"], r["title"], r["price"], r["currency"]) if r else None

    # -- orders -----------------------------------------------------------
    def create_order(self, user_id: int, username: str | None, items: list[tuple[str, int]], note: str = "") -> dict:
        """items: [(sku, qty)]. Prices come from the catalogue, never the caller."""
        if not items:
            raise ValueError("an order needs at least one item")
        picked: list[tuple[Product, int]] = []
        for sku, qty in items:
            if qty <= 0:
                raise ValueError(f"quantity for {sku} must be positive")
            p = self.product(sku)
            if p is None:
                raise ValueError(f"unknown or inactive sku: {sku}")
            picked.append((p, qty))
        total = sum(p.price * q for p, q in picked)
        currency = picked[0][0].currency
        now = int(time.time())
        with self._lock, self._conn:
            code = self._next_code()
            cur = self._conn.execute(
                "INSERT INTO orders(code,user_id,username,status,total,currency,note,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (code, user_id, username, "new", total, currency, note, now, now),
            )
            oid = cur.lastrowid
            self._conn.executemany(
                "INSERT INTO order_items(order_id,sku,title,price,qty) VALUES(?,?,?,?,?)",
                [(oid, p.sku, p.title, p.price, q) for p, q in picked],
            )
            self._conn.execute(
                "INSERT INTO events(order_id,kind,detail,created_at) VALUES(?,?,?,?)",
                (oid, "created", f"{len(picked)} item(s)", now),
            )
        return self.order(oid)  # type: ignore[return-value]

    def _next_code(self) -> str:
        row = self._conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM orders").fetchone()
        return f"ORD-{int(row[0]):05d}"

    def order(self, order_id: int) -> dict | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if r is None:
                return None
            items = self._conn.execute(
                "SELECT sku,title,price,qty FROM order_items WHERE order_id=? ORDER BY id", (order_id,)
            ).fetchall()
        d = dict(r)
        d["items"] = [dict(i) for i in items]
        return d

    def orders_for(self, user_id: int, limit: int = 10) -> list[dict]:
        with self._lock:
            ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
                ).fetchall()
            ]
        return [o for o in (self.order(i) for i in ids) if o]

    def open_orders(self, limit: int = 20) -> list[dict]:
        with self._lock:
            ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM orders WHERE status IN ('new','confirmed','paid') ORDER BY id LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
        return [o for o in (self.order(i) for i in ids) if o]

    def set_status(self, order_id: int, status: str, by: str = "") -> dict:
        if status not in STATUSES:
            raise ValueError(f"unknown status: {status}")
        order = self.order(order_id)
        if order is None:
            raise ValueError(f"no such order: {order_id}")
        current = order["status"]
        if status != current and status not in TRANSITIONS[current]:
            raise TransitionError(f"{current} -> {status} is not allowed")
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE orders SET status=?, updated_at=? WHERE id=?", (status, now, order_id)
            )
            self._conn.execute(
                "INSERT INTO events(order_id,kind,detail,created_at) VALUES(?,?,?,?)",
                (order_id, "status", f"{current}->{status} by {by or 'system'}", now),
            )
        return self.order(order_id)  # type: ignore[return-value]

    def events(self, order_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind,detail,created_at FROM events WHERE order_id=? ORDER BY id", (order_id,)
            ).fetchall()
        return [dict(r) for r in rows]


def receipt(order: dict) -> str:
    """Plain-text receipt, the same text the bot sends and a buyer can forward."""
    lines = [f"Order {order['code']}", f"Status: {order['status']}", ""]
    for i in order["items"]:
        lines.append(f"  {i['qty']} x {i['title']} @ {money(i['price'], order['currency'])}")
    lines += ["", f"Total: {money(order['total'], order['currency'])}"]
    if order.get("note"):
        lines += ["", f"Note: {order['note']}"]
    return "\n".join(lines)
