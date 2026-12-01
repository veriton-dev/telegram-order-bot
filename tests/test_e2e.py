"""End-to-end: real aiogram Dispatcher, real handlers and filters, fake transport.

A fake session records what the bot would have sent and feeds synthetic
updates through `dp.feed_update`. This proves the routing (command filters,
the /sku fallback, admin gating and the plain-text note path), which a test
of flow.py alone cannot.
"""
import asyncio

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, Update, User

from bot.db import Store
from bot.main import build


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent: list[tuple[int, str]] = []

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage):
            self.sent.append((method.chat_id, method.text))
            return Message(
                message_id=len(self.sent) + 1000,
                date=0,
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
            )
        raise AssertionError(f"unexpected method {method!r}")

    async def stream_content(self, *a, **k):  # pragma: no cover - unused
        raise NotImplementedError

    async def close(self):  # pragma: no cover
        return None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_ADMINS", "900")
    store = Store(tmp_path / "e2e.sqlite3")
    store.add_product("coffee", "Single-origin coffee 250g", 1250)
    store.add_product("mug", "Ceramic mug", 800)
    session = FakeSession()
    bot = Bot("123456:TEST-TOKEN", session=session)
    dp, flow = build(store, bot)
    counter = {"n": 0}

    async def say(uid: int, text: str, username: str = "buyer"):
        counter["n"] += 1
        update = Update(
            update_id=counter["n"],
            message=Message(
                message_id=counter["n"],
                date=0,
                chat=Chat(id=uid, type="private"),
                from_user=User(id=uid, is_bot=False, first_name=username, username=username),
                text=text,
            ),
        )
        await dp.feed_update(bot, update)
        return session.sent

    yield say, session, store, flow
    store.close()


def replies_as(sent, uid):
    return [text for cid, text in sent if cid == uid]


def test_order_placed_through_the_real_dispatcher(env):
    say, session, store, _ = env

    async def scenario():
        await say(1, "/menu")
        await say(1, "/coffee")
        await say(1, "/mug")
        await say(1, "/cart")
        await say(1, "/checkout")
        await say(1, "Deliver to the side door")
        await say(1, "/confirm")

    asyncio.run(scenario())
    out = replies_as(session.sent, 1)
    assert any("/coffee" in t for t in out), "menu lists the sku"
    assert any("Added Single-origin coffee 250g" in t for t in out)
    assert any("Total: 20.50 USD" in t for t in out)
    assert any("/confirm to place the order" in t for t in out)
    # the receipt, and only then the standing notification
    assert any("Order ORD-00001" in t and "Total: 20.50 USD" in t for t in out)
    assert any("Order ORD-00001 received" in t for t in out)
    assert out[-1].startswith("Order ORD-00001 received"), "notification is last"
    orders = store.orders_for(1)
    assert len(orders) == 1 and orders[0]["note"] == "Deliver to the side door"
    assert [i["sku"] for i in orders[0]["items"]] == ["coffee", "mug"]


def test_unknown_command_falls_through_to_sku_lookup(env):
    say, session, _, _ = env

    async def scenario():
        await say(2, "/latte")

    asyncio.run(scenario())
    assert any("No item called latte" in t for t in replies_as(session.sent, 2))


def test_admin_gate_refuses_a_non_admin(env):
    say, session, store, _ = env

    async def scenario():
        await say(3, "/admin")
        await say(3, "/setstatus 1 paid")

    asyncio.run(scenario())
    out = replies_as(session.sent, 3)
    assert out.count("Not available.") == 2


def test_admin_moves_the_order_and_the_buyer_hears_it(env):
    say, session, store, _ = env
    order = store.create_order(4, "buyer", [("mug", 1)])

    async def scenario():
        await say(900, f"/setstatus {order['id']} confirmed", username="owner")
        await say(900, f"/setstatus {order['id']} shipped", username="owner")   # illegal, reported

    asyncio.run(scenario())
    admin_out = replies_as(session.sent, 900)
    assert any("is now confirmed" in t for t in admin_out)
    assert any("Not changed" in t and "not allowed" in t for t in admin_out)
    assert store.order(order["id"])["status"] == "confirmed"
    buyer_out = replies_as(session.sent, 4)
    assert len(buyer_out) == 1 and "is confirmed" in buyer_out[0]


def test_plain_text_without_a_cart_is_not_turned_into_an_order(env):
    say, session, store, _ = env

    async def scenario():
        await say(5, "hello there")

    asyncio.run(scenario())
    assert any("/menu" in t for t in replies_as(session.sent, 5))
    assert store.orders_for(5) == []


def test_state_is_per_user(env):
    say, session, store, _ = env

    async def scenario():
        await say(6, "/mug")
        await say(6, "/checkout")
        await say(6, "/confirm")       # 6 orders a mug
        await say(7, "/confirm")       # 7 never added anything

    asyncio.run(scenario())
    assert len(store.orders_for(6)) == 1
    assert store.orders_for(7) == []
    assert any("empty" in t for t in replies_as(session.sent, 7))
