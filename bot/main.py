"""aiogram 3 wiring: thin handlers, all logic in flow.py / admin.py.

Run with TELEGRAM_BOT_TOKEN in the environment:
    python -m bot.main
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import defaultdict

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from .admin import Admin
from .db import Store
from .flow import Flow

log = logging.getLogger("bot")

RATE_LIMIT = 10          # messages
RATE_WINDOW = 60.0       # seconds


class RateLimiter:
    """Per-user token bucket: cheap, and the failure is a polite retry hint."""

    def __init__(self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW):
        self.limit = limit
        self.window = window
        self.hits: dict[int, list[float]] = defaultdict(list)

    def allow(self, user_id: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        seen = [t for t in self.hits[user_id] if now - t < self.window]
        if len(seen) >= self.limit:
            self.hits[user_id] = seen
            return False
        seen.append(now)
        self.hits[user_id] = seen
        return True


def build(store: Store, bot: Bot | None) -> tuple[Dispatcher, Flow]:
    async def notifier(user_id: int, text: str) -> None:
        if bot is None:
            return
        try:
            await bot.send_message(user_id, text)
        except Exception:                     # a blocked user must not kill a hop
            log.warning("could not notify %s", user_id, exc_info=True)

    def sync_notify(user_id: int, text: str) -> None:
        if bot is None:
            return
        asyncio.create_task(notifier(user_id, text))

    flow = Flow(store, sync_notify)
    admin = Admin(store, sync_notify)
    router = Router()
    limiter = RateLimiter()
    admins = {int(x) for x in os.getenv("BOT_ADMINS", "").replace(" ", "").split(",") if x.isdigit()}

    # A middleware, not a message handler: a catch-all handler that answers
    # would also mark the update handled and no command would ever be routed
    # (caught by test_e2e). This runs before routing and only refuses.
    class Throttle(BaseMiddleware):
        async def __call__(self, handler, event, data):
            user = data.get("event_from_user")
            if isinstance(event, Message) and user is not None:
                if not limiter.allow(user.id):
                    await event.answer("You are sending that fast. Give it a minute and try again.")
                    return None
            return await handler(event, data)

    router.message.middleware(Throttle())

    async def is_admin(message: Message) -> bool:
        return bool(message.from_user and message.from_user.id in admins)

    @router.message(Command("start"))
    async def start(message: Message) -> None:
        u = message.from_user
        await message.answer(flow.start(u.id, u.username))

    @router.message(Command("menu", "catalogue", "catalog"))
    async def menu(message: Message) -> None:
        await message.answer(flow.catalogue_text())

    @router.message(Command("cart"))
    async def cart(message: Message) -> None:
        await message.answer(flow.show_cart(message.from_user.id))

    @router.message(Command("clear"))
    async def clear(message: Message) -> None:
        await message.answer(flow.clear(message.from_user.id))

    @router.message(Command("checkout"))
    async def checkout(message: Message) -> None:
        await message.answer(flow.checkout(message.from_user.id))

    @router.message(Command("skip"))
    async def skip(message: Message) -> None:
        await message.answer(flow.set_note(message.from_user.id, ""))

    @router.message(Command("confirm"))
    async def confirm(message: Message) -> None:
        await message.answer(flow.confirm(message.from_user.id))

    @router.message(Command("cancel"))
    async def cancel(message: Message) -> None:
        await message.answer(flow.clear(message.from_user.id) + " Nothing was ordered.")

    @router.message(Command("orders"))
    async def orders(message: Message) -> None:
        await message.answer(flow.orders(message.from_user.id))

    @router.message(Command("order"))
    async def order(message: Message, command: CommandObject) -> None:
        code = (command.args or "").strip()
        if not code:
            await message.answer("Send /order <code>, for example /order ORD-00001")
            return
        text = flow.order_detail(message.from_user.id, code)
        await message.answer(text or f"No order {code} on your account.")

    @router.message(Command("help"))
    async def help_(message: Message) -> None:
        await message.answer(
            "/menu browse, /cart check, /checkout finish, /orders history.\n"
            "Add an item by sending its /sku, e.g. /coffee.\n"
            "Send any plain message during checkout and it becomes the order note."
        )

    # -- admin -----------------------------------------------------------
    @router.message(Command("admin"))
    async def admin_home(message: Message) -> None:
        if not await is_admin(message):
            await message.answer("Not available.")
            return
        await message.answer(admin.open_orders_text())

    @router.message(Command("setstatus"))
    async def setstatus(message: Message, command: CommandObject) -> None:
        if not await is_admin(message):
            await message.answer("Not available.")
            return
        parts = (command.args or "").split()
        if len(parts) != 2 or not parts[0].isdigit():
            await message.answer("Send /setstatus <order id> <new|confirmed|paid|shipped|cancelled>")
            return
        try:
            order, _ = admin.set_status(int(parts[0]), parts[1], by=str(message.from_user.id))
        except Exception as exc:                        # noqa: BLE001 - reported to the admin
            await message.answer(f"Not changed: {exc}")
            return
        await message.answer(f"{order['code']} is now {order['status']}. Buyer notified.")

    @router.message(Command("detail"))
    async def detail(message: Message, command: CommandObject) -> None:
        if not await is_admin(message):
            await message.answer("Not available.")
            return
        arg = (command.args or "").strip()
        await message.answer(admin.detail(int(arg)) if arg.isdigit() else "Send /detail <order id>")

    # -- plain text: product shortcut, else the order note ----------------
    @router.message(F.text & ~F.text.startswith("/"))
    async def plain(message: Message) -> None:
        uid = message.from_user.id
        pend = flow._pending(uid, message.from_user.username)  # noqa: SLF001 - same module family
        if pend.cart.lines:
            await message.answer(flow.set_note(uid, message.text or ""))
            return
        await message.answer("Send /menu to see what is available.")

    # any /sku that is not a known command adds that product
    @router.message(F.text.startswith("/"))
    async def sku_shortcut(message: Message) -> None:
        sku = (message.text or "").split()[0].lstrip("/").split("@")[0]
        reply = flow.add_item(message.from_user.id, sku, 1, message.from_user.username)
        await message.answer(reply)

    dp = Dispatcher()
    dp.include_router(router)
    return dp, flow


async def run() -> None:  # pragma: no cover - needs a live token
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    db_path = os.getenv("BOT_DB", "orders.sqlite3")
    store = Store(db_path)
    bot = Bot(token, default=DefaultBotProperties(parse_mode=None))
    dp, _ = build(store, bot)
    logging.basicConfig(level=logging.INFO)
    log.info("starting; db=%s", db_path)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        store.close()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(run())
