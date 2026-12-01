# Telegram order bot — working reference implementation

A small, complete Telegram ordering bot: catalogue, cart, checkout, receipt,
order history, and an admin side that moves each order through a fixed status
machine and messages the buyer at every step.

Built as a **runnable sample** for the "Telegram bot development: orders,
alerts, notifications, mini-apps" gig. It is deliberately one tight vertical
slice instead of a generic skeleton: everything here runs and is tested.

```
bot/db.py      SQLite storage. Money is integer minor units, never floats.
bot/flow.py    Buyer conversation: browse -> cart -> note -> confirm.
bot/admin.py   Admin transitions + the buyer notification for each one.
bot/main.py    aiogram 3 wiring: thin handlers, throttle middleware.
tests/         38 tests, including an end-to-end run through a real Dispatcher.
```

## Run it

```bash
python -m venv venv && ./venv/bin/pip install aiogram pytest
export TELEGRAM_BOT_TOKEN='123456:ABC...'      # from @BotFather
export BOT_ADMINS='<your numeric telegram id>' # /admin and /setstatus
python -m bot.main
```

The database is created on first run (`BOT_DB`, default `orders.sqlite3`).
Seed the catalogue in Python:

```python
from bot.db import Store
s = Store("orders.sqlite3")
s.add_product("coffee", "Single-origin coffee 250g", 1250)   # price in cents
s.add_product("mug",    "Ceramic mug",               800)
```

## Buyer flow

| command | effect |
|---|---|
| `/menu` | catalogue with prices |
| `/coffee` (any sku as a command) | add one |
| `/cart` | running total |
| `/checkout` | start checkout; the next plain message becomes the order note |
| `/skip` | no note |
| `/confirm` | create the order, send the receipt |
| `/orders`, `/order ORD-00001` | history and a re-sendable receipt |
| `/cancel`, `/clear` | abandon / empty |

## Admin flow

```
/admin                       open orders
/detail <id>                 receipt + full history
/setstatus <id> confirmed    new       -> confirmed | cancelled
/setstatus <id> paid         confirmed -> paid      | cancelled
/setstatus <id> shipped      paid      -> shipped   | cancelled
```

Every status change messages the buyer. Illegal jumps are refused, not
recorded, and reported back to the admin — `new -> shipped` is rejected.

## Three things worth pointing at

**1. Money is never a float.** Prices are integer minor units and
`money()` formats them; a cart total is `sum(price * qty)` in cents.

**2. The price is never trusted from the caller.** `create_order` re-reads
each sku from the catalogue and refuses unknown or inactive ones, so a
stale menu in a chat cannot sell at an old price.

**3. The rate limiter is middleware, not a handler.** This is the bug the
end-to-end test caught. My first version registered a catch-all message
handler that answered over-limit users and returned `True`; aiogram treats
that as "handled", so **every** command was swallowed and the bot was dead
in production — while all 32 unit tests passed. Only driving a real
`Dispatcher` with a fake session showed it.

## Tests

```
$ ./venv/bin/python -m pytest tests -q
38 passed in 2.47s
```

`tests/test_bot.py` covers the money formatter, cart caps, checkout, the
status machine and the limiter directly. `tests/test_e2e.py` feeds synthetic
updates through the real `Dispatcher` with a fake `BaseSession`, asserting
what the bot would actually send: the full purchase, the sku fallback for an
unknown command, the admin gate, an illegal transition, and per-user state.

## What this sample does not do

No payments are taken in-chat (the buyer pays out of band and an admin marks
`paid`); the notification layer is `send_message` only. Both are small
additions, not gaps in the structure — say which provider and I will wire it.
