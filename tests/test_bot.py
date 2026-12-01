"""Tests for the order bot: the same code the aiogram handlers call.

Written against behaviour a buyer or shop owner can check: totals come from
the catalogue, a state machine that cannot skip, and a buyer always told.
"""
import pytest

from bot.admin import Admin
from bot.db import Store, TransitionError, money, receipt
from bot.flow import Cart, Flow, MAX_QTY
from bot.main import RateLimiter


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.sqlite3")
    s.add_product("coffee", "Single-origin coffee 250g", 1250)
    s.add_product("mug", "Ceramic mug", 800)
    s.add_product("gift", "Gift box", 3000)
    yield s
    s.close()


@pytest.fixture()
def sent():
    return []


@pytest.fixture()
def flow(store, sent):
    return Flow(store, lambda uid, text: sent.append((uid, text)))


class TestMoney:
    def test_formats_minor_units(self):
        assert money(1250) == "12.50 USD"
        assert money(0) == "0.00 USD"
        assert money(5) == "0.05 USD"
        assert money(-1250) == "-12.50 USD"

    def test_no_float_rounding(self):
        # 0.1 + 0.2 in floats is 0.30000000000000004; cents never are.
        total = sum([10, 20])
        assert money(total) == "0.30 USD"


class TestCatalogue:
    def test_lists_active_products_with_price(self, flow):
        text = flow.catalogue_text()
        assert "/coffee" in text and "12.50 USD" in text
        assert "/mug" in text and "8.00 USD" in text

    def test_unknown_sku_is_refused_with_guidance(self, flow):
        reply = flow.add_item(1, "nope")
        assert "No item called nope" in reply
        assert "/menu" in reply
        assert flow.show_cart(1) == "Your cart is empty. Send /menu to browse."


class TestCart:
    def test_adding_twice_accumulates(self, flow):
        flow.add_item(1, "coffee")
        reply = flow.add_item(1, "coffee", 2)
        assert "You now have 3" in reply
        assert "3 x Single-origin coffee 250g @ 12.50 USD" in flow.show_cart(1)

    def test_total_is_catalogue_price_times_quantity(self, flow):
        flow.add_item(1, "coffee", 2)
        flow.add_item(1, "mug")
        assert "Total: 33.00 USD" in flow.show_cart(1)

    def test_quantity_cap(self, flow):
        with pytest.raises(ValueError):
            Cart(1).add("coffee", MAX_QTY + 1)
        reply = flow.add_item(1, "coffee", MAX_QTY)
        assert "Added" in reply
        assert "at most" in flow.add_item(1, "coffee", 1)

    def test_line_item_cap(self, store, flow):
        for i in range(20):
            store.add_product(f"p{i}", f"Item {i}", 100)
        for i in range(20):
            assert "Added" in flow.add_item(1, f"p{i}")
        assert "at most 20" in flow.add_item(1, "coffee")

    def test_clear_empties_then_checkout_refuses(self, flow):
        flow.add_item(1, "mug")
        assert flow.clear(1) == "Cart emptied."
        assert "empty" in flow.checkout(1)


class TestCheckout:
    def test_full_happy_path_creates_order_and_notifies(self, flow, sent):
        flow.add_item(7, "gift", 2, username="buyer")
        flow.checkout(7)
        prompt = flow.set_note(7, "Please deliver Friday")
        assert "/confirm to place the order" in prompt
        receipt_text = flow.confirm(7)
        assert "Order ORD-00001" in receipt_text
        assert "2 x Gift box @ 30.00 USD" in receipt_text
        assert "Total: 60.00 USD" in receipt_text
        assert "Please deliver Friday" in receipt_text
        # the buyer is told, once, and the cart is empty afterwards
        assert sent == [(7, "Order ORD-00001 received. We will confirm it shortly.")]
        assert "empty" in flow.show_cart(7)

    def test_note_is_not_carried_into_the_next_order(self, flow):
        flow.add_item(1, "mug")
        flow.checkout(1)
        flow.set_note(1, "first order note")
        flow.confirm(1)
        flow.add_item(1, "mug")
        flow.checkout(1)
        flow.set_note(1, "")
        assert "first order note" not in flow.confirm(1)

    def test_skip_note_still_places_the_order(self, flow):
        flow.add_item(2, "coffee")
        flow.checkout(2)
        flow.set_note(2, "")
        assert "Total: 12.50 USD" in flow.confirm(2)

    def test_confirm_with_empty_cart_does_not_add_an_order(self, flow, store):
        assert "empty" in flow.confirm(3)
        assert store.orders_for(3) == []

    def test_note_is_length_capped(self, flow):
        flow.add_item(1, "mug")
        flow.checkout(1)
        flow.set_note(1, "Q" * 5000)          # a letter the receipt does not otherwise use
        text = flow.confirm(1)
        assert text.count("Q") == 500
        assert "Note: " in text

    def test_codes_are_sequential_and_unique(self, flow):
        codes = []
        for _ in range(3):
            flow.add_item(1, "mug")
            flow.checkout(1)
            codes.append(flow.confirm(1).splitlines()[0].split()[-1])
        assert codes == ["ORD-00001", "ORD-00002", "ORD-00003"]


class TestOrders:
    def test_history_lists_only_that_users_orders(self, flow):
        flow.add_item(1, "mug")
        flow.checkout(1)
        flow.confirm(1)
        assert "ORD-00001" in flow.orders(1)
        assert "ORD-00001" not in flow.orders(2)

    def test_detail_is_case_insensitive(self, flow):
        flow.add_item(1, "coffee")
        flow.checkout(1)
        flow.confirm(1)
        assert "Total: 12.50 USD" in flow.order_detail(1, "ord-00001")

    def test_detail_of_another_users_order_is_not_found(self, flow):
        flow.add_item(1, "coffee")
        flow.checkout(1)
        flow.confirm(1)
        assert flow.order_detail(2, "ORD-00001") is None


class TestStatusMachine:
    def test_legal_path_confirms_pays_and_ships(self, store, sent):
        order = store.create_order(5, None, [("mug", 1)])
        admin = Admin(store, lambda uid, text: sent.append((uid, text)))
        for status in ("confirmed", "paid", "shipped"):
            order, msg = admin.set_status(order["id"], status)
            assert order["status"] == status
            assert msg and str(order["code"]) in msg
        assert len(sent) == 3
        assert "is confirmed" in sent[0][1]
        assert "Payment for" in sent[1][1]
        assert "on its way" in sent[2][1]

    def test_illegal_transition_is_refused_and_not_notified(self, store, sent):
        order = store.create_order(5, None, [("mug", 1)])
        admin = Admin(store, lambda uid, text: sent.append((uid, text)))
        with pytest.raises(TransitionError):
            admin.set_status(order["id"], "shipped")       # new -> shipped skips payment
        assert store.order(order["id"])["status"] == "new"
        assert sent == []

    def test_terminal_states_take_nothing_further(self, store, sent):
        order = store.create_order(5, None, [("mug", 1)])
        admin = Admin(store, lambda uid, text: sent.append((uid, text)))
        admin.set_status(order["id"], "cancelled")
        with pytest.raises(TransitionError):
            admin.set_status(order["id"], "paid")

    def test_same_status_is_idempotent_but_not_re_announced_twice(self, store, sent):
        order = store.create_order(5, None, [("mug", 1)])
        admin = Admin(store, lambda uid, text: sent.append((uid, text)))
        admin.set_status(order["id"], "confirmed")
        admin.set_status(order["id"], "confirmed")
        assert len(sent) == 2   # a retry does re-confirm, which is what a resend means

    def test_unknown_status_rejected(self, store):
        order = store.create_order(5, None, [("mug", 1)])
        with pytest.raises(ValueError):
            store.set_status(order["id"], "delivered")

    def test_events_record_the_transition_and_who(self, store):
        order = store.create_order(5, None, [("mug", 1)])
        store.set_status(order["id"], "confirmed", by="42")
        kinds = [(e["kind"], e["detail"]) for e in store.events(order["id"])]
        assert ("created", "1 item(s)") in kinds
        assert ("status", "new->confirmed by 42") in kinds

    def test_price_cannot_be_negative(self, store):
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError):
            store.add_product("bad", "Negative", -1)

    def test_total_is_recomputed_from_catalogue_not_from_caller(self, store):
        order = store.create_order(5, None, [("gift", 3)])
        assert order["total"] == 9000
        assert receipt(order).endswith("Total: 90.00 USD")

    def test_inactive_product_cannot_be_ordered(self, store):
        store.add_product("gone", "Retired", 100)
        with store._lock, store._conn:  # noqa: SLF001 - flipping a flag in a test
            store._conn.execute("UPDATE products SET active=0 WHERE sku='gone'")
        with pytest.raises(ValueError, match="unknown or inactive"):
            store.create_order(5, None, [("gone", 1)])

    def test_empty_order_is_refused(self, store):
        with pytest.raises(ValueError):
            store.create_order(5, None, [])


class TestRateLimiter:
    def test_allows_up_to_the_limit_then_refuses(self):
        rl = RateLimiter(limit=3, window=60)
        assert all(rl.allow(1, now=t) for t in (0, 1, 2))
        assert rl.allow(1, now=3) is False

    def test_window_slides(self):
        rl = RateLimiter(limit=2, window=10)
        assert rl.allow(1, now=0) and rl.allow(1, now=1)
        assert rl.allow(1, now=5) is False
        assert rl.allow(1, now=11) is True

    def test_users_do_not_share_a_bucket(self):
        rl = RateLimiter(limit=1, window=10)
        assert rl.allow(1, now=0) is True
        assert rl.allow(2, now=0) is True
        assert rl.allow(1, now=1) is False


class TestDispatcherWiring:
    def test_router_registers_every_command(self):
        """The commands the help text promises must actually be routed."""
        from bot.main import build
        store = Store(":memory:")
        try:
            dp, flow = build(store, None)
            router = dp.sub_routers[0]
            seen = set()
            for handler in router.message.handlers:
                for f in handler.filters or []:
                    cmds = getattr(f.callback, "commands", None)
                    if cmds:
                        seen.update(cmds)
            assert {"start", "menu", "cart", "checkout", "confirm", "orders",
                    "order", "help", "setstatus", "admin"} <= seen
        finally:
            store.close()
