"""Run with:  python -m pytest tests"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulate  # noqa: E402  (sets up a safe offline environment on import)
from simulate import ADDRESS, ADMIN, World  # noqa: E402

import automation  # noqa: E402
import bitcoin_payment  # noqa: E402
import bot  # noqa: E402

TEE = [{"id": "tee", "name": "Logo Tee", "price_gbp": 18.0, "qty": 1}]


def run(coro):
    return asyncio.run(coro)


def fresh_world():
    if os.path.exists(os.environ["STATE_FILE"]):
        os.remove(os.environ["STATE_FILE"])
    return World()


def tx(txid, sats, when=None, address=ADDRESS):
    status = {"confirmed": False}
    if when:
        status = {"confirmed": True, "block_height": 100, "block_time": int(when.timestamp())}
    return {"txid": txid, "status": status, "vout": [{"scriptpubkey_address": address, "value": sats}]}


def order(order_id, sats, created):
    return {"order_id": order_id, "btc_amount": f"{sats / 1e8:.8f}", "created_at": created.isoformat()}


NOW = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def test_exact_amount_matches_and_near_miss_does_not():
    orders = [order("a", 50_000, NOW)]
    assert automation.match_payments(orders, [tx("t1", 49_999)], ADDRESS, {}) == []
    assert len(automation.match_payments(orders, [tx("t1", 50_000)], ADDRESS, {})) == 1


def test_payment_to_someone_else_is_ignored():
    assert automation.match_payments([order("a", 50_000, NOW)], [tx("t1", 50_000, address="other")], ADDRESS, {}) == []


def test_old_transaction_cannot_pay_a_new_order():
    stale = tx("t1", 50_000, when=NOW - timedelta(days=2))
    assert automation.match_payments([order("a", 50_000, NOW)], [stale], ADDRESS, {}) == []


def test_one_transaction_pays_only_one_order():
    orders = [order("a", 50_000, NOW), order("b", 50_000, NOW)]
    matches = automation.match_payments(orders, [tx("t1", 50_000)], ADDRESS, {})
    assert [o["order_id"] for o, _ in matches] == ["a"]
    assert automation.match_payments([orders[1]], [tx("t1", 50_000)], ADDRESS, {"t1": "a"}) == []


def test_amount_survives_sheets_turning_it_into_a_number():
    assert automation.order_sats({"btc_amount": 0.00023386}) == 23386
    assert automation.order_sats({"btc_amount": "0.00023386"}) == 23386


def test_two_open_orders_never_share_an_amount():
    _, first, _ = bitcoin_payment.gbp_to_btc_amount(18.0, "same", btc_gbp_rate=80_000)
    _, second, _ = bitcoin_payment.gbp_to_btc_amount(18.0, "same", btc_gbp_rate=80_000, taken_sats={first})
    assert second != first


def test_order_is_paid_only_after_confirmation():
    w = fresh_world()
    run(w.tick())
    placed = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    txid = w.pay(automation.order_sats(placed))
    run(w.tick())
    assert w.orders[0]["status"] == "pending"
    assert any("spotted" in m for m in w.messages_to(101))
    run(w.tick())
    assert sum("spotted" in m for m in w.messages_to(101)) == 1  # told once, not every minute
    w.confirm_tx(txid)
    run(w.tick())
    assert w.orders[0]["status"] == "paid" and w.orders[0]["paid_at"]
    card = [(t, b) for c, t, b in w.sent if c == ADMIN and "PAID" in t]
    assert len(card) == 1 and card[0][1] and "1 High St" in card[0][0]
    run(w.tick())
    assert sum("PAID" in m for m in w.messages_to(ADMIN)) == 1  # no repeats


def test_shipping_details_are_encrypted_in_the_sheet():
    w = fresh_world()
    placed = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    assert "High St" not in placed["shipping_address"] and placed["shipping_address"]


def test_unmatched_payment_alerts_admin_once():
    w = fresh_world()
    run(w.tick())
    w.pay(777, confirmed=True)
    run(w.tick())
    run(w.tick())
    assert sum("Unmatched" in m for m in w.messages_to(ADMIN)) == 1


def test_history_on_the_address_before_first_run_is_not_alerted():
    w = fresh_world()
    w.pay(777, confirmed=True)
    run(w.tick())
    assert w.messages_to(ADMIN) == []


def test_unpaid_order_expires_but_one_with_payment_in_flight_does_not():
    w = fresh_world()
    run(w.tick())
    a = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    b = run(w.place_order(202, "bob", TEE, "Bob", "2 Low Rd"))
    w.pay(automation.order_sats(b))
    w.age_order(a["order_id"], 25)
    w.age_order(b["order_id"], 25)
    run(w.tick())
    statuses = {o["order_id"]: o["status"] for o in w.orders}
    assert statuses[a["order_id"]] == "expired" and statuses[b["order_id"]] == "pending"


def test_buyer_is_not_told_to_pay_when_the_order_was_not_recorded():
    w = fresh_world()

    def broken(_):
        raise RuntimeError("Sheets is down")

    simulate.sheets.append_order = broken
    assert run(w.place_order(101, "alice", TEE, "Alice", "1 High St")) is None
    text = " ".join(w.messages_to(101))
    assert "don't send any payment" in text and "Send exactly" not in text
    assert w.messages_to(ADMIN) == [] and bot.CARTS[101]  # cart kept


def test_only_paid_orders_can_be_marked_shipped_and_only_by_admin():
    w = fresh_world()
    placed = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    oid = placed["order_id"]
    run(bot.shipped_command(w.message(ADMIN, "admin"), w.context(ADMIN, [oid])))
    assert w.orders[0]["status"] == "pending"
    w.orders[0]["status"] = "paid"
    run(bot.shipped_command(w.message(101, "alice"), w.context(101, [oid])))
    assert w.orders[0]["status"] == "paid"
    run(bot.shipped_command(w.message(ADMIN, "admin"), w.context(ADMIN, [oid, "TRACK1"])))
    assert w.orders[0]["status"] == "shipped"
    assert any("TRACK1" in m for m in w.messages_to(101))


def test_customer_message_reaches_admin_and_reply_reaches_customer():
    w = fresh_world()
    run(bot.relay_message(w.message(202, "bob", "Do you ship to Ireland?"), w.context(202)))
    forwarded = w.messages_to(ADMIN)[-1]
    assert "Ireland" in forwarded
    reply = w.message(ADMIN, "admin", "Yes.", reply_to=SimpleNamespace(text=forwarded))
    run(bot.relay_message(reply, w.context(ADMIN)))
    assert "Yes." in w.messages_to(202)


def test_digest_lists_what_to_ship_with_decrypted_address():
    w = fresh_world()
    run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    w.orders[0].update(status="paid", paid_at=datetime.now(timezone.utc).isoformat())
    run(automation.send_digest(SimpleNamespace(bot=w.bot)))
    digest = w.messages_to(ADMIN)[-1]
    assert "TO SHIP TODAY: 1" in digest and "1 High St" in digest and "Logo Tee: 1 left" in digest  # one of two reserved


# ---------------------------------------------------------------------------
# stock
# ---------------------------------------------------------------------------

TEA_100G = [{"id": "tea", "name": "Assam Tea (100g)", "price_gbp": 45.0, "qty": 1, "units": 100, "grams": 100.0}]


class Tap:
    """A buyer tapping an inline button."""

    def __init__(self, world, user_id, data):
        self.alerts = []
        query = SimpleNamespace(data=data, answer=self._answer)
        self.update = SimpleNamespace(
            callback_query=query, effective_user=SimpleNamespace(id=user_id, username="u"),
            effective_chat=SimpleNamespace(id=user_id),
        )
        self.context = world.context(user_id)

    async def _answer(self, text=None, **kwargs):
        self.alerts.append(text)


def test_checkout_takes_stock_and_last_unit_cannot_be_sold_twice():
    w = fresh_world()
    w.products[0]["stock"] = "1"
    assert run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    assert w.stock("tee") == 0 and w.orders[0]["stock_items"] == "tee:1"
    assert run(w.place_order(202, "bob", TEE, "Bob", "2 Low Rd")) is None
    text = " ".join(w.messages_to(202))
    assert "sold out" in text and "don't" in text and "Send exactly" not in text
    assert len(w.orders) == 1 and bot.CARTS[202]


def test_sold_out_product_leaves_the_menu():
    w = fresh_world()
    w.products[0]["stock"] = "1"
    run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    assert "Apparel" not in simulate.sheets.get_categories()
    assert simulate.sheets.get_products("Apparel") == []


def test_cannot_add_more_to_cart_than_is_in_stock():
    w = fresh_world()  # two tees in stock
    bot.CARTS[101] = []
    for _ in range(3):
        tap = Tap(w, 101, "add:tee")
        run(bot.add_to_cart(tap.update, tap.context))
    assert bot.CARTS[101][0]["qty"] == 2 and "only 2" in tap.alerts[-1]


def test_weighted_item_is_stocked_in_grams():
    w = fresh_world()  # 400g of tea
    bot.CARTS[101] = []
    tap = Tap(w, 101, "wadd:tea")
    tap.context.user_data["pending_weight"] = {"tea": 250.0}
    run(bot.weight_add_to_cart(tap.update, tap.context))
    run(bot.weight_add_to_cart(tap.update, tap.context))  # 500g > 400g
    assert len(bot.CARTS[101]) == 1 and "only 400g" in tap.alerts[-1]
    ctx = w.context(101)
    ctx.user_data.update(shipping_name="A", shipping_address="B")
    run(bot.finalize_order(w.message(101, "alice"), ctx))
    assert w.stock("tea") == 150 and w.orders[0]["stock_items"] == "tea:250"


def test_weighted_item_below_smallest_portion_counts_as_sold_out():
    w = fresh_world()
    w.products[1]["stock"] = "40"  # smallest tier is 50g
    assert "Tea" not in simulate.sheets.get_categories()


def test_weighted_stock_can_be_switched_off():
    w = fresh_world()
    simulate.config.WEIGHTED_STOCK_IN_GRAMS = False
    try:
        w.products[1]["stock"] = "10"  # a unit count, not grams
        bot.CARTS[101] = []
        tap = Tap(w, 101, "wadd:tea")
        tap.context.user_data["pending_weight"] = {"tea": 250.0}
        run(bot.weight_add_to_cart(tap.update, tap.context))
        assert bot.CARTS[101][0]["units"] == 0 and "Tea" in simulate.sheets.get_categories()
        ctx = w.context(101)
        ctx.user_data.update(shipping_name="A", shipping_address="B")
        run(bot.finalize_order(w.message(101, "alice"), ctx))
        assert w.stock("tea") == 10 and w.orders[0]["stock_items"] == ""
    finally:
        simulate.config.WEIGHTED_STOCK_IN_GRAMS = True


def test_cancelled_and_expired_orders_give_their_stock_back():
    w = fresh_world()
    run(w.tick())
    a = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    b = run(w.place_order(202, "bob", TEA_100G, "Bob", "2 Low Rd"))
    assert (w.stock("tee"), w.stock("tea")) == (1, 300)
    run(bot.cancel_command(w.message(101, "alice"), w.context(101, [a["order_id"]])))
    assert w.stock("tee") == 2
    w.age_order(b["order_id"], 25)
    run(w.tick())
    assert w.stock("tea") == 400
    run(w.tick())
    assert w.stock("tea") == 400  # given back once, not every minute


def test_paid_order_keeps_its_stock():
    w = fresh_world()
    run(w.tick())
    placed = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    w.pay(automation.order_sats(placed), confirmed=True)
    w.age_order(placed["order_id"], 25)
    run(w.tick())
    run(w.tick())
    assert w.orders[0]["status"] == "paid" and w.stock("tee") == 1


def test_stock_goes_back_if_the_order_could_not_be_recorded():
    w = fresh_world()

    def broken(_):
        raise RuntimeError("Sheets is down")

    simulate.sheets.append_order = broken
    run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    assert w.stock("tee") == 2


def test_manually_confirming_an_expired_order_takes_its_stock_again():
    w = fresh_world()
    run(w.tick())
    placed = run(w.place_order(101, "alice", TEE, "Alice", "1 High St"))
    w.age_order(placed["order_id"], 25)
    run(w.tick())
    assert w.stock("tee") == 2
    run(bot.confirm(w.message(ADMIN, "admin"), w.context(ADMIN, [placed["order_id"]])))
    assert w.stock("tee") == 1 and "back on sale" in w.messages_to(ADMIN)[-1]


def test_stock_items_round_trip_and_never_go_negative():
    s = simulate.sheets
    assert s.parse_stock_items(s.format_stock_items({"tee": 2, "tea": 150.5})) == {"tee": 2.0, "tea": 150.5}
    assert s.parse_stock_items("") == {} and s.parse_stock_items(None) == {}
    rows = [{"id": "tee", "name": "Tee", "stock": "1"}]
    assert s.plan_stock_change(rows, {"tee": -5}, strict=False) == ([], {"tee": 0})
    short, levels = s.plan_stock_change(rows, {"tee": -5}, strict=True)
    assert short[0][1] == 1 and levels == {}


class FakeWorksheet:
    def __init__(self, values):
        self.values = values
        self.writes = 0

    def get_all_values(self):
        return [list(r) for r in self.values]

    def row_values(self, row):
        return list(self.values[row - 1])

    def batch_update(self, updates):
        from gspread.utils import a1_to_rowcol
        self.writes += 1
        for u in updates:
            row, col = a1_to_rowcol(u["range"])
            self.values[row - 1][col - 1] = u["values"][0][0]

    def update_cell(self, row, col, value):
        line = self.values[row - 1]
        line.extend([""] * (col - len(line)))
        line[col - 1] = value

    def append_row(self, row, value_input_option=None):
        self.values.append(list(row))


def real_sheets(monkeypatch, products=None, orders=None):
    """The genuine sheets module, talking to fake worksheets."""
    import importlib
    import sheets as module
    module = importlib.reload(module)
    monkeypatch.setattr(module, "_products_ws", lambda: products)
    monkeypatch.setattr(module, "_orders_ws", lambda: orders)
    return module


def test_real_stock_write_updates_only_the_stock_cell(monkeypatch):
    ws = FakeWorksheet([
        ["id", "name", "description", "price_gbp", "category", "image_url", "stock", "weight_tiers"],
        ["tee", "Logo Tee", "", "18.00", "Apparel", "", "2", ""],
        ["tea", "Assam Tea", "", "", "Tea", "", "400", "50:0.50"],
    ])
    s = real_sheets(monkeypatch, products=ws)
    assert s.reserve_stock({"tee": 1, "tea": 150.5}) == []
    assert ws.values[1] == ["tee", "Logo Tee", "", "18.00", "Apparel", "", 1, ""]
    assert ws.values[2][6] == 249.5 and ws.writes == 1
    short = s.reserve_stock({"tee": 1, "tea": 300})  # tea is short: nothing at all is taken
    assert [row["id"] for row, _ in short] == ["tea"] and ws.values[1][6] == 1 and ws.writes == 1
    s.release_stock("tee:1;tea:150.5")
    assert (ws.values[1][6], ws.values[2][6]) == (2, 400)


def test_real_order_write_adds_the_stock_column_header_once(monkeypatch):
    import sheets as module
    ws = FakeWorksheet([list(module.ORDER_HEADERS[:-1])])
    s = real_sheets(monkeypatch, orders=ws)
    s.append_order({"order_id": "ord1", "stock_items": "tee:1"})
    assert ws.values[0][-1] == "stock_items" and len(ws.values[0]) == 13
    assert ws.values[1][0] == "ord1" and ws.values[1][12] == "tee:1"


# ---------------------------------------------------------------------------
# carts survive a restart
# ---------------------------------------------------------------------------

def restart():
    """What a process restart does to carts: memory is gone, the file is read."""
    bot.CARTS.clear()
    bot._CART_TOUCHED.clear()
    return bot.load_carts()


def clean_carts():
    bot.CARTS.clear()
    bot._CART_TOUCHED.clear()
    bot._SAVED_SHIPPING.clear()
    bot._AWAITING.clear()
    if os.path.exists(simulate.config.CARTS_FILE):
        os.remove(simulate.config.CARTS_FILE)


def test_cart_survives_a_restart_and_still_checks_out():
    w = fresh_world()
    clean_carts()
    tap = Tap(w, 101, "add:tee")
    run(bot.add_to_cart(tap.update, tap.context))
    run(bot.add_to_cart(tap.update, tap.context))
    tap = Tap(w, 101, "wadd:tea")
    tap.context.user_data["pending_weight"] = {"tea": 150.0}
    run(bot.weight_add_to_cart(tap.update, tap.context))
    before = [dict(i) for i in bot.CARTS[101]]

    assert restart() == 1
    assert bot.CARTS[101] == before and bot.CARTS[101][0]["qty"] == 2

    ctx = w.context(101)
    ctx.user_data.update(shipping_name="A", shipping_address="B")
    run(bot.finalize_order(w.message(101, "alice"), ctx))
    assert w.orders[0]["total_gbp"] == 36.0 + 67.5 and (w.stock("tee"), w.stock("tea")) == (0, 250)


def test_cleared_and_checked_out_carts_do_not_come_back():
    w = fresh_world()
    clean_carts()
    for user in (101, 202):
        tap = Tap(w, user, "add:tee")
        run(bot.add_to_cart(tap.update, tap.context))
    ctx = w.context(101)
    ctx.user_data.update(shipping_name="A", shipping_address="B")
    run(bot.finalize_order(w.message(101, "alice"), ctx))  # 101 checks out
    bot.CARTS[202] = []
    bot.save_carts(202)  # 202 clears
    assert restart() == 0 and bot.CARTS == {}


def test_abandoned_cart_is_dropped_after_the_ttl():
    w = fresh_world()
    clean_carts()
    for user in (101, 202):
        tap = Tap(w, user, "add:tee")
        run(bot.add_to_cart(tap.update, tap.context))
    bot._CART_TOUCHED[101] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    bot.save_carts()
    assert restart() == 1 and list(bot.CARTS) == [202]


def test_corrupt_or_missing_carts_file_starts_empty_instead_of_crashing():
    clean_carts()
    assert restart() == 0
    with open(simulate.config.CARTS_FILE, "w") as handle:
        handle.write('{"101": {"at": "2026-01-01T00:00:00+00:00", "items": [{"id": "tee"')
    assert restart() == 0
    with open(simulate.config.CARTS_FILE, "w") as handle:
        handle.write('{"x": {"items": 5}, "303": "nonsense"}')
    assert restart() == 0


def test_unwritable_carts_file_does_not_break_the_buyer(monkeypatch):
    w = fresh_world()
    clean_carts()
    monkeypatch.setattr(simulate.config, "CARTS_FILE", "/nonexistent-dir/carts.json")
    tap = Tap(w, 101, "add:tee")
    run(bot.add_to_cart(tap.update, tap.context))
    assert bot.CARTS[101][0]["qty"] == 1 and "Added" in tap.alerts[-1]


# ---------------------------------------------------------------------------
# carts are re-priced from the Sheet
# ---------------------------------------------------------------------------

class Button(Tap):
    """A tap on a button whose handler rewrites the message."""

    def __init__(self, world, user_id, data):
        super().__init__(world, user_id, data)
        self.shown = []
        self.update.callback_query.edit_message_text = self._edit

    async def _edit(self, text, **kwargs):
        self.shown.append(text)


def fill_cart(w, user_id=101, tees=1, tea_grams=None):
    clean_carts()
    for _ in range(tees):
        tap = Tap(w, user_id, "add:tee")
        run(bot.add_to_cart(tap.update, tap.context))
    if tea_grams:
        tap = Tap(w, user_id, "wadd:tea")
        tap.context.user_data["pending_weight"] = {"tea": float(tea_grams)}
        run(bot.weight_add_to_cart(tap.update, tap.context))


def checkout(w, user_id=101):
    ctx = w.context(user_id)
    ctx.user_data.update(shipping_name="A", shipping_address="B")
    run(bot.finalize_order(w.message(user_id, "alice"), ctx))


def test_unchanged_prices_check_out_without_any_fuss():
    w = fresh_world()
    fill_cart(w, tees=2, tea_grams=150)
    assert bot.reprice_cart(101) == []
    checkout(w)
    assert len(w.orders) == 1 and w.orders[0]["total_gbp"] == 36.0 + 67.5


def test_price_rise_is_shown_before_the_buyer_commits():
    w = fresh_world()
    fill_cart(w, tees=2)
    w.products[0]["price_gbp"] = "20.00"
    start = Button(w, 101, "checkout:start")
    run(bot.checkout_start(start.update, start.context))
    assert bot.checkout_stage(101) == bot.STAGE_NAME
    assert "£18.00 → £20.00 each" in start.shown[-1] and "Total: £40.00" in start.shown[-1]
    checkout(w)  # they carry on: charged the price they were shown
    assert w.orders[0]["total_gbp"] == 40.0 and "£40.00" in w.messages_to(101)[-1]


def test_price_change_while_typing_the_address_stops_the_order():
    w = fresh_world()
    fill_cart(w)
    start = Button(w, 101, "checkout:start")
    run(bot.checkout_start(start.update, start.context))  # sees £18
    w.products[0]["price_gbp"] = "25.00"                  # owner edits the Sheet
    checkout(w)
    assert w.orders == [] and w.stock("tee") == 2          # nothing placed, nothing reserved
    text = w.messages_to(101)[-1]
    assert "£18.00 → £25.00" in text and "No order has been placed" in text and "Send exactly" not in text
    assert w.messages_to(ADMIN) == []
    checkout(w)                                            # second go, now informed
    assert w.orders[0]["total_gbp"] == 25.0


def test_price_drop_is_passed_on():
    w = fresh_world()
    fill_cart(w)
    w.products[0]["price_gbp"] = "15.00"
    view = Button(w, 101, "cart:view")
    run(bot.view_cart(view.update, view.context))
    assert "£18.00 → £15.00" in view.shown[-1] and "Total: £15.00" in view.shown[-1]
    assert bot.reprice_cart(101) == []  # told once, not on every view


def test_weighted_item_follows_new_tier_prices():
    w = fresh_world()
    fill_cart(w, tees=0, tea_grams=150)  # 150g at the 100g tier, £0.45/g = £67.50
    w.products[1]["weight_tiers"] = "50:0.60;100:0.50;250:0.40"
    notes = bot.reprice_cart(101)
    assert notes == ["Assam Tea (150g): £67.50 → £75.00"]
    checkout(w)
    assert w.orders[0]["total_gbp"] == 75.0 and w.stock("tea") == 250


def test_weighted_item_below_a_raised_minimum_is_removed():
    w = fresh_world()
    fill_cart(w, tees=1, tea_grams=60)
    w.products[1]["weight_tiers"] = "100:0.45;250:0.40"
    notes = bot.reprice_cart(101)
    assert "minimum is now 100g" in notes[0] and [i["id"] for i in bot.CARTS[101]] == ["tee"]


def test_delisted_or_unpriced_product_is_removed_and_empty_cart_places_no_order():
    w = fresh_world()
    fill_cart(w, tees=1, tea_grams=100)
    del w.products[1]                    # tea row deleted from the Sheet
    w.products[0]["price_gbp"] = ""      # tee price blanked
    checkout(w)
    assert w.orders == [] and bot.CARTS[101] == []
    text = w.messages_to(101)[-1]
    assert text.count("no longer available") == 2 and "no order was placed" in text


def test_renamed_product_updates_quietly():
    w = fresh_world()
    fill_cart(w)
    w.products[0]["name"] = "Logo T-Shirt"
    assert bot.reprice_cart(101) == [] and bot.CARTS[101][0]["name"] == "Logo T-Shirt"


def test_restored_cart_is_repriced_and_grams_survive_the_restart():
    w = fresh_world()
    fill_cart(w, tees=1, tea_grams=150)
    restart()
    assert bot.CARTS[101][1]["grams"] == 150.0 and "grams" not in bot.CARTS[101][0]
    w.products[0]["price_gbp"] = "21.00"
    assert bot.reprice_cart(101) == ["Logo Tee: £18.00 → £21.00"]
    restart()
    assert bot.CARTS[101][0]["price_gbp"] == 21.0  # the new price was saved


def test_checkout_rereads_the_sheet_instead_of_trusting_the_cache(monkeypatch):
    ws = FakeWorksheet([["id", "name", "price_gbp", "stock", "weight_tiers"], ["tee", "Tee", "18.00", "5", ""]])
    ws.get_all_records = lambda: [dict(zip(ws.values[0], r)) for r in ws.values[1:]]
    s = real_sheets(monkeypatch, products=ws)
    assert s.get_product("tee")["price_gbp"] == "18.00"
    ws.values[1][2] = "20.00"
    assert s.get_product("tee")["price_gbp"] == "18.00"   # still cached
    s.refresh_products()
    assert s.get_product("tee")["price_gbp"] == "20.00"
    ws.get_all_records = lambda: (_ for _ in ()).throw(RuntimeError("Sheets down"))
    s.refresh_products()
    assert s.get_product("tee")["price_gbp"] == "20.00"   # outage: last good copy, not the sample catalog


# ---------------------------------------------------------------------------
# a mid-checkout price change keeps the name and address
# ---------------------------------------------------------------------------

class Confirm(Button):
    """A tap on a button under a message the bot sent."""

    def __init__(self, world, user_id, data):
        super().__init__(world, user_id, data)
        self.keyboard_removed = False
        query = self.update.callback_query

        async def reply_text(body, **kwargs):
            await world._send(user_id, body, **kwargs)

        async def edit_markup(reply_markup=None):
            self.keyboard_removed = reply_markup is None

        query.message = SimpleNamespace(reply_text=reply_text)
        query.edit_message_reply_markup = edit_markup
        self.update.message = None  # a button tap carries no typed message
        self.update.effective_message = query.message


def type_details_then_price_changes(w, name="Alice Smith", address="1 High St, Leeds"):
    """Buyer gives name and address; the price moves before the order is placed."""
    fill_cart(w)
    ctx = w.context(101)
    ctx.user_data.update(shipping_name=name, shipping_address=address)
    w.products[0]["price_gbp"] = "25.00"
    run(bot.finalize_order(w.message(101, "alice"), ctx))
    assert w.orders == []
    return ctx


def test_one_tap_places_the_order_with_the_details_already_given():
    w = fresh_world()
    ctx = type_details_then_price_changes(w)
    stopped = w.messages_to(101)[-1]
    assert "Alice Smith" in stopped and "1 High St, Leeds" in stopped and "£18.00 → £25.00" in stopped

    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert bot.checkout_stage(101) is None
    assert tap.keyboard_removed and len(w.orders) == 1 and w.orders[0]["total_gbp"] == 25.0
    assert not any("What name" in m for m in w.messages_to(101))  # never asked again
    card = w.messages_to(ADMIN)[-1]
    assert "Alice Smith, 1 High St, Leeds" in card
    import crypto_utils
    assert crypto_utils.decrypt(w.orders[0]["shipping_address"]) == "1 High St, Leeds"
    assert "shipping_address" not in ctx.user_data  # forgotten once used


def test_second_tap_on_the_same_button_does_not_order_twice():
    w = fresh_world()
    type_details_then_price_changes(w)
    for _ in range(2):
        tap = Confirm(w, 101, "checkout:confirm")
        run(bot.checkout_confirm(tap.update, tap.context))
    assert len(w.orders) == 1 and w.stock("tee") == 1


def test_price_moving_again_before_the_tap_stops_again_and_still_keeps_details():
    w = fresh_world()
    type_details_then_price_changes(w)
    w.products[0]["price_gbp"] = "30.00"
    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert w.orders == [] and "£25.00 → £30.00" in w.messages_to(101)[-1]
    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert w.orders[0]["total_gbp"] == 30.0


def test_confirm_with_no_details_on_record_asks_rather_than_shipping_to_nobody():
    w = fresh_world()
    ctx = type_details_then_price_changes(w)
    ctx.user_data.clear()  # what a restart does to in-memory details
    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert bot.checkout_stage(101) == bot.STAGE_NAME
    assert w.orders == [] and "What name" in w.messages_to(101)[-1]


def test_details_are_not_carried_over_to_a_later_order_or_a_cleared_cart():
    w = fresh_world()
    ctx = type_details_then_price_changes(w)
    clear = Button(w, 101, "cart:clear")
    run(bot.clear_cart(clear.update, clear.context))
    assert "shipping_name" not in ctx.user_data and "shipping_address" not in ctx.user_data


# ---------------------------------------------------------------------------
# name and address survive a restart
# ---------------------------------------------------------------------------

def give_details_then_price_changes(w, name="Alice Smith", address="1 High St, Leeds LS1 1AA"):
    """The real handlers: buyer types name, then address; the price moves first."""
    fill_cart(w)
    ctx = w.context(101)
    run(bot.checkout_name(w.message(101, "alice", name), ctx))
    w.products[0]["price_gbp"] = "25.00"
    run(bot.checkout_address(w.message(101, "alice", address), ctx))
    assert w.orders == [] and "No order has been placed" in w.messages_to(101)[-1]


def restart_everything(w):
    """A process restart: carts come back from disk, in-memory user data does not."""
    w.user_data.clear()
    return restart()


def test_details_survive_a_restart_and_one_tap_still_places_the_order():
    w = fresh_world()
    give_details_then_price_changes(w)
    assert restart_everything(w) == 1

    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert bot.checkout_stage(101) is None
    assert len(w.orders) == 1 and w.orders[0]["total_gbp"] == 25.0
    assert not any("What name" in m for m in w.messages_to(101))
    import crypto_utils
    assert crypto_utils.decrypt(w.orders[0]["shipping_name"]) == "Alice Smith"
    assert crypto_utils.decrypt(w.orders[0]["shipping_address"]) == "1 High St, Leeds LS1 1AA"
    assert "Alice Smith, 1 High St, Leeds LS1 1AA" in w.messages_to(ADMIN)[-1]


def test_address_is_never_written_to_disk_in_the_clear():
    w = fresh_world()
    give_details_then_price_changes(w)
    raw = open(simulate.config.CARTS_FILE).read()
    assert "ship" in raw
    for secret in ("Alice", "Smith", "High St", "Leeds", "LS1"):
        assert secret not in raw


def test_saved_details_are_wiped_from_disk_once_the_order_is_placed():
    w = fresh_world()
    give_details_then_price_changes(w)
    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert len(w.orders) == 1 and bot._SAVED_SHIPPING == {}
    assert open(simulate.config.CARTS_FILE).read() == "{}"
    assert restart_everything(w) == 0


def test_saved_details_are_wiped_when_the_cart_is_cleared_or_emptied():
    w = fresh_world()
    give_details_then_price_changes(w)
    clear = Button(w, 101, "cart:clear")
    run(bot.clear_cart(clear.update, clear.context))
    assert bot._SAVED_SHIPPING == {} and "ship" not in open(simulate.config.CARTS_FILE).read()

    w = fresh_world()
    give_details_then_price_changes(w)
    del w.products[0]                      # product withdrawn: cart empties itself
    bot.reprice_cart(101)
    assert bot.CARTS[101] == [] and bot._SAVED_SHIPPING == {}
    assert "ship" not in open(simulate.config.CARTS_FILE).read()


def test_details_saved_under_a_different_key_are_asked_for_again(monkeypatch):
    w = fresh_world()
    give_details_then_price_changes(w)
    restart_everything(w)
    from cryptography.fernet import Fernet
    import crypto_utils
    monkeypatch.setattr(crypto_utils, "_fernet", Fernet(Fernet.generate_key()))  # key was rotated
    tap = Confirm(w, 101, "checkout:confirm")
    run(bot.checkout_confirm(tap.update, tap.context))
    assert bot.checkout_stage(101) == bot.STAGE_NAME
    assert w.orders == [] and "What name" in w.messages_to(101)[-1]


def test_abandoned_details_expire_with_the_cart():
    w = fresh_world()
    give_details_then_price_changes(w)
    bot._CART_TOUCHED[101] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    bot.save_carts()
    assert restart_everything(w) == 0 and bot._SAVED_SHIPPING == {}


def test_normal_checkout_leaves_nothing_behind():
    w = fresh_world()
    fill_cart(w)
    ctx = w.context(101)
    run(bot.checkout_name(w.message(101, "alice", "Alice Smith"), ctx))
    run(bot.checkout_address(w.message(101, "alice", "1 High St"), ctx))
    assert len(w.orders) == 1 and bot._SAVED_SHIPPING == {} and ctx.user_data.get("shipping_address") is None
    assert open(simulate.config.CARTS_FILE).read() == "{}"


# ---------------------------------------------------------------------------
# a half-finished checkout resumes after a restart
# ---------------------------------------------------------------------------

def says(w, user_id, text):
    """Buyer types a message. Routed the way the live bot routes it: to the
    checkout if they have an unanswered checkout question, else to the relay."""
    update, ctx = w.message(user_id, "alice", text), w.context(user_id)
    update.message.from_user = update.effective_user
    if bot.IN_CHECKOUT.filter(update.message):
        run(bot.checkout_text(update, ctx))
    else:
        run(bot.relay_message(update, ctx))


def tap_checkout(w, user_id=101):
    start = Button(w, user_id, "checkout:start")
    run(bot.checkout_start(start.update, start.context))
    return start


def test_restart_before_the_name_is_typed():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)                      # "What name should we ship to?"
    restart_everything(w)
    says(w, 101, "Alice Smith")
    assert "full shipping address" in w.messages_to(101)[-1]
    says(w, 101, "1 High St, Leeds")
    assert len(w.orders) == 1 and "Alice Smith, 1 High St, Leeds" in w.messages_to(ADMIN)[-1]
    assert not any("Message from" in m or "✉" in m for m in w.messages_to(ADMIN))


def test_restart_between_name_and_address_does_not_ask_for_the_name_again():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")          # "And what's the full shipping address?"
    restart_everything(w)
    assert bot.checkout_stage(101) == bot.STAGE_ADDRESS
    says(w, 101, "1 High St, Leeds LS1 1AA")
    assert len(w.orders) == 1
    import crypto_utils
    assert crypto_utils.decrypt(w.orders[0]["shipping_name"]) == "Alice Smith"
    assert crypto_utils.decrypt(w.orders[0]["shipping_address"]) == "1 High St, Leeds LS1 1AA"
    assert sum("What name" in m for m in w.messages_to(101)) == 0


def test_address_typed_after_a_restart_is_not_forwarded_as_a_customer_message():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")
    restart_everything(w)
    says(w, 101, "1 High St, Leeds")
    assert not any("Reply to this message" in m for m in w.messages_to(ADMIN))
    assert not any("passed on" in m for m in w.messages_to(101))


def test_half_given_name_is_encrypted_on_disk_and_gone_after_the_order():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")
    raw = open(simulate.config.CARTS_FILE).read()
    assert '"checkout"' in raw and "Alice" not in raw and "Smith" not in raw
    says(w, 101, "1 High St")
    assert open(simulate.config.CARTS_FILE).read() == "{}" and bot._AWAITING == {}


def test_ordinary_messages_still_reach_the_admin_when_not_checking_out():
    w = fresh_world()
    fill_cart(w)
    says(w, 101, "Do you ship to Ireland?")
    assert "Ireland" in w.messages_to(ADMIN)[-1] and w.orders == []


def test_unanswered_question_lapses_so_a_later_message_is_not_taken_as_a_name():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")
    bot._AWAITING[101]["at"] = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat()
    bot.save_carts()
    restart_everything(w)
    says(w, 101, "Is my parcel on its way?")
    assert w.orders == [] and "parcel" in w.messages_to(ADMIN)[-1]
    assert bot._SAVED_SHIPPING == {}             # the lone name is dropped too
    assert bot.CARTS[101]                        # but the cart is kept


def test_cancel_mid_checkout_forgets_progress_and_survives_restart_as_cancelled():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")
    run(bot.checkout_cancel(w.message(101, "alice", "/cancel"), w.context(101)))
    restart_everything(w)
    assert bot.checkout_stage(101) is None and bot._SAVED_SHIPPING == {} and bot.CARTS[101]
    says(w, 101, "1 High St")                    # now just a message to the shop
    assert w.orders == []


def test_leaving_checkout_to_type_a_weight_does_not_file_the_number_as_a_name():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    manual = Button(w, 101, "wmanual:tea")
    manual.update.callback_query.message = SimpleNamespace(photo=None)
    run(bot.weight_manual_start(manual.update, manual.context))
    assert bot.checkout_stage(101) is None


def test_name_unreadable_after_key_change_asks_both_questions_again(monkeypatch):
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")
    restart_everything(w)
    from cryptography.fernet import Fernet
    import crypto_utils
    monkeypatch.setattr(crypto_utils, "_fernet", Fernet(Fernet.generate_key()))
    says(w, 101, "1 High St")
    assert w.orders == [] and "What name" in w.messages_to(101)[-1]
    says(w, 101, "Alice Smith")
    says(w, 101, "1 High St")
    assert len(w.orders) == 1 and "Alice Smith, 1 High St" in w.messages_to(ADMIN)[-1]


def test_two_buyers_mid_checkout_resume_independently():
    w = fresh_world()
    clean_carts()
    for user in (101, 202):
        tap = Tap(w, user, "add:tee")
        run(bot.add_to_cart(tap.update, tap.context))
        tap_checkout(w, user)
    says(w, 202, "Bob Jones")
    restart_everything(w)
    assert (bot.checkout_stage(101), bot.checkout_stage(202)) == (bot.STAGE_NAME, bot.STAGE_ADDRESS)
    says(w, 202, "2 Low Rd")
    says(w, 101, "Alice Smith")
    says(w, 101, "1 High St")
    assert [(o["telegram_user_id"]) for o in w.orders] == [202, 101]
    cards = [m for m in w.messages_to(ADMIN) if "Ship to" in m]
    assert "Bob Jones, 2 Low Rd" in cards[0] and "Alice Smith, 1 High St" in cards[1]


# ---------------------------------------------------------------------------
# the same, through the real dispatcher: real handlers, real filters, real order
# ---------------------------------------------------------------------------

import json  # noqa: E402

from telegram import Update  # noqa: E402
from telegram.ext import Application  # noqa: E402
from telegram.request import BaseRequest  # noqa: E402


class FakeTelegram(BaseRequest):
    """Answers the Bot API locally and records what the bot sent."""

    def __init__(self):
        self.sent = []  # (chat_id, text)

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    @property
    def read_timeout(self):
        return 1

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        name = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        if name == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Shop", "username": "shopbot"}
        elif name in ("sendMessage", "editMessageText"):
            self.sent.append((int(params.get("chat_id", 0)), params.get("text", "")))
            result = {"message_id": len(self.sent), "date": 0, "text": params.get("text", ""),
                      "chat": {"id": int(params.get("chat_id", 0)), "type": "private"}}
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


class LiveBot:
    """bot.main() exactly as in production, minus the network."""

    def __init__(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(Application, "run_polling", lambda app, **kw: captured.update(app=app))
        bot.main()  # registers every handler, loads saved carts, as on a real start
        self.app = captured["app"]
        self.telegram = FakeTelegram()
        self.app.bot._request = (self.telegram, self.telegram)
        self.loop = asyncio.new_event_loop()
        self.loop.run_until_complete(self.app.initialize())
        self.n = 0

    def _feed(self, payload):
        self.n += 1
        update = Update.de_json({"update_id": self.n, **payload}, self.app.bot)
        self.loop.run_until_complete(self.app.process_update(update))

    @staticmethod
    def _who(user_id):
        return {"id": user_id, "is_bot": False, "first_name": "Buyer", "username": f"u{user_id}"}

    def text(self, user_id, text):
        message = {"message_id": self.n + 1, "date": 0, "text": text, "from": self._who(user_id),
                   "chat": {"id": user_id, "type": "private"}}
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        self._feed({"message": message})

    def tap(self, user_id, data):
        self._feed({"callback_query": {
            "id": str(self.n), "from": self._who(user_id), "chat_instance": "x", "data": data,
            "message": {"message_id": 1, "date": 0, "text": "…", "chat": {"id": user_id, "type": "private"}},
        }})

    def to(self, chat_id):
        return [text for cid, text in self.telegram.sent if cid == chat_id]

    def stop(self):
        self.loop.run_until_complete(self.app.shutdown())
        self.loop.close()


def test_live_dispatch_checkout_resumes_across_a_real_restart(monkeypatch):
    w = fresh_world()   # fake Sheet and blockchain; Telegram is faked at the wire instead
    clean_carts()

    first = LiveBot(monkeypatch)
    first.tap(101, "add:tee")
    first.tap(101, "checkout:start")
    assert "What name" in first.to(101)[-1]
    first.text(101, "Alice Smith")
    assert "full shipping address" in first.to(101)[-1]
    first.stop()

    second = LiveBot(monkeypatch)              # the process restarted
    second.text(101, "1 High St, Leeds")       # buyer simply answers the question on their screen
    assert len(w.orders) == 1 and "Send exactly" in second.to(101)[-1]
    assert any("Alice Smith, 1 High St, Leeds" in m for m in second.to(ADMIN))
    assert not any("Reply to this message" in m for m in second.to(ADMIN))

    second.text(101, "When will it arrive?")   # checkout is over: this is a customer message
    assert "When will it arrive?" in second.to(ADMIN)[-1] and len(w.orders) == 1
    second.stop()


def test_live_dispatch_cancel_means_checkout_inside_it_and_order_outside_it(monkeypatch):
    w = fresh_world()
    clean_carts()
    live = LiveBot(monkeypatch)
    live.tap(101, "add:tee")
    live.tap(101, "checkout:start")
    live.text(101, "/cancel")
    assert "Checkout cancelled" in live.to(101)[-1] and bot.checkout_stage(101) is None
    live.text(101, "/cancel")
    assert "Usage: /cancel <order_id>" in live.to(101)[-1]
    live.stop()


# ---------------------------------------------------------------------------
# custom weight entry resumes after a restart
# ---------------------------------------------------------------------------

def test_live_dispatch_weight_entry_resumes_across_a_real_restart(monkeypatch):
    w = fresh_world()
    clean_carts()

    first = LiveBot(monkeypatch)
    first.tap(101, "wmanual:tea")              # cart is empty: nothing else to hang this on
    assert "How many grams" in first.to(101)[-1]
    first.stop()

    second = LiveBot(monkeypatch)              # restarted while they were deciding
    assert bot.weight_entry_product(101) == "tea"
    second.text(101, "150")
    assert "Assam Tea" in second.to(101)[-1]
    assert not any("Reply to this message" in m for m in second.to(ADMIN))   # not relayed as a query
    second.stop()

    third = LiveBot(monkeypatch)               # and again before they tap Add
    third.tap(101, "wadd:tea:150")             # the button states its own grams
    assert bot.CARTS[101][0]["grams"] == 150.0 and bot.CARTS[101][0]["price_gbp"] == 67.5
    third.text(101, "150")                     # entry is finished: now just a message
    assert "150" in third.to(ADMIN)[-1] and len(bot.CARTS[101]) == 1
    third.stop()


def test_weight_button_adds_what_its_label_says_even_with_no_memory():
    w = fresh_world()
    clean_carts()
    product = simulate.sheets.get_product("tea")
    tiers = simulate.sheets.parse_weight_tiers(product["weight_tiers"])
    _, keyboard = bot._render_weighted_product(product, tiers, 150.0)
    add = next(b for row in keyboard.inline_keyboard for b in row if b.text.startswith("Add to Cart"))
    assert "150g" in add.text and "£67.50" in add.text
    tap = Tap(w, 101, add.callback_data)       # fresh context: no remembered weight at all
    run(bot.weight_add_to_cart(tap.update, tap.context))
    assert bot.CARTS[101][0]["grams"] == 150.0 and bot.CARTS[101][0]["price_gbp"] == 67.5


def test_plus_and_minus_buttons_are_absolute_and_never_go_below_the_minimum():
    product = simulate.sheets.get_product("tea")
    tiers = simulate.sheets.parse_weight_tiers(product["weight_tiers"])
    _, keyboard = bot._render_weighted_product(product, tiers, 150.0)
    data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert "wadj:tea:200" in data and "wadj:tea:100" in data
    assert all(len(d.encode()) <= 64 for d in data)   # Telegram's limit on button data
    assert bot._split_weight_button("wadd:tea:150") == ("tea", 150.0)
    assert bot._split_weight_button("wadd:tea") == ("tea", None)
    assert bot._split_weight_button("wadd:tea:nan") == ("tea:nan", None)


def test_weight_button_below_a_raised_minimum_is_refused():
    w = fresh_world()
    clean_carts()
    w.products[1]["weight_tiers"] = "100:0.45;250:0.40"
    tap = Tap(w, 101, "wadd:tea:60")
    run(bot.weight_add_to_cart(tap.update, tap.context))
    assert not bot.CARTS.get(101) and "minimum is now 100g" in tap.alerts[-1]


def start_weight_entry(w, user_id=101, product="tea"):
    manual = Button(w, user_id, f"wmanual:{product}")
    manual.update.callback_query.message = SimpleNamespace(photo=None)
    run(bot.weight_manual_start(manual.update, manual.context))


def types_weight(w, user_id, text):
    update, ctx = w.message(user_id, "alice", text), w.context(user_id)
    update.message.from_user = update.effective_user
    if bot.IN_WEIGHT_ENTRY.filter(update.message):
        run(bot.weight_manual_receive(update, ctx))
        return True
    return False


def test_bad_or_too_small_number_keeps_waiting_across_a_restart():
    w = fresh_world()
    clean_carts()
    start_weight_entry(w)
    assert types_weight(w, 101, "lots") and "reply with a number" in w.messages_to(101)[-1]
    restart_everything(w)
    assert types_weight(w, 101, "10") and "Minimum quantity is 50g" in w.messages_to(101)[-1]
    restart_everything(w)
    assert types_weight(w, 101, "150g") and "Assam Tea" in w.messages_to(101)[-1]
    assert not types_weight(w, 101, "150")     # answered: no longer waiting


def test_weight_question_lapses_and_cancel_clears_it():
    w = fresh_world()
    clean_carts()
    start_weight_entry(w)
    bot._AWAITING[101]["at"] = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat()
    bot.save_carts()
    restart_everything(w)
    assert not types_weight(w, 101, "150")

    start_weight_entry(w)
    run(bot.weight_manual_cancel(w.message(101, "alice", "/cancel"), w.context(101)))
    restart_everything(w)
    assert bot.weight_entry_product(101) is None
    assert open(simulate.config.CARTS_FILE).read() == "{}"


def test_weight_entry_for_a_withdrawn_product_ends_cleanly():
    w = fresh_world()
    clean_carts()
    start_weight_entry(w)
    restart_everything(w)
    del w.products[1]
    assert types_weight(w, 101, "150") and "no longer available" in w.messages_to(101)[-1]
    assert bot.weight_entry_product(101) is None


def test_checkout_and_weight_entry_do_not_steal_each_others_answers():
    w = fresh_world()
    fill_cart(w)
    tap_checkout(w)
    says(w, 101, "Alice Smith")                # checkout now wants the address
    start_weight_entry(w)                      # buyer goes off to add tea instead
    restart_everything(w)
    assert bot.checkout_stage(101) is None and bot.weight_entry_product(101) == "tea"
    assert bot._SAVED_SHIPPING == {}           # the lone name is not kept
    assert types_weight(w, 101, "150") and w.orders == []
    tap_checkout(w)                            # back to checkout: weight question is replaced
    assert bot.weight_entry_product(101) is None and bot.checkout_stage(101) == bot.STAGE_NAME


# ---------------------------------------------------------------------------
# pausing and resuming the shop from the chat
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

import shop_status  # noqa: E402


@pytest.fixture
def shop_file(monkeypatch, tmp_path):
    monkeypatch.setattr(simulate.config, "SHOP_STATUS_FILE", str(tmp_path / "shop_status.json"))
    return tmp_path / "shop_status.json"


def test_shop_is_open_until_paused_and_the_choice_survives_a_restart(shop_file):
    assert shop_status.is_open()                       # no file yet: open
    shop_status.set_open(False, "Back on Monday.")
    assert not shop_status.is_open() and "Back on Monday." in shop_status.closed_text()
    assert json.loads(shop_file.read_text())["open"] is False   # on disk, not in memory
    shop_status.set_open(True)
    assert shop_status.is_open() and shop_status.read()["note"] == ""
    shop_file.write_text("not json")                   # a damaged file must not close the shop
    assert shop_status.is_open()


def test_live_dispatch_pause_turns_buyers_away_and_resume_lets_them_back(monkeypatch, shop_file):
    w = fresh_world()
    clean_carts()
    live = LiveBot(monkeypatch)
    live.tap(101, "add:tee")
    live.tap(101, "checkout:start")                    # buyer is mid-checkout when the owner pauses
    assert bot.checkout_stage(101) == bot.STAGE_NAME

    live.text(101, "/pause")                           # a buyer cannot pause the shop
    assert shop_status.is_open()
    live.text(ADMIN, "/pause Back on Monday.")
    assert not shop_status.is_open() and "PAUSED" in live.to(ADMIN)[-1]

    live.text(101, "Alice Smith")                      # not taken as a name, not forwarded
    assert "isn't taking new orders" in live.to(101)[-1] and "Back on Monday." in live.to(101)[-1]
    assert "cart is saved" in live.to(101)[-1]
    assert bot.checkout_stage(101) is None and w.orders == [] and bot.CARTS[101]
    before = len(bot.CARTS[101])
    live.tap(101, "add:tee")
    live.tap(101, "checkout:start")
    assert len(bot.CARTS[101]) == before and w.orders == []
    live.text(101, "/start")
    assert "isn't taking new orders" in live.to(101)[-1]

    live.text(101, "Is my last order on its way?")     # contacting the shop still works
    assert "Is my last order on its way?" in live.to(ADMIN)[-1]
    live.text(101, "/orders")
    assert "isn't taking new orders" not in live.to(101)[-1]
    live.stop()

    again = LiveBot(monkeypatch)                       # still paused after a restart
    assert not shop_status.is_open()
    again.tap(ADMIN, "shop:resume")
    assert shop_status.is_open() and "OPEN" in again.to(ADMIN)[-1]
    again.tap(101, "checkout:start")                   # cart was kept; checkout starts afresh
    again.text(101, "Alice Smith")
    again.text(101, "1 High St, Leeds")
    assert len(w.orders) == 1
    again.stop()


def test_live_dispatch_owner_can_still_test_the_shop_while_paused(monkeypatch, shop_file):
    fresh_world()
    clean_carts()
    live = LiveBot(monkeypatch)
    live.text(ADMIN, "/pause")
    live.tap(ADMIN, "add:tee")
    assert bot.CARTS.get(ADMIN)
    live.text(ADMIN, "/status")
    assert "PAUSED" in live.to(ADMIN)[-1]
    live.stop()


def test_live_bot_schedules_payments_and_briefing_and_has_admin_commands(monkeypatch, shop_file):
    fresh_world()
    clean_carts()
    live = LiveBot(monkeypatch)
    assert {j.name for j in live.app.job_queue.jobs()} == {"payments", "digest"}
    commands = {c for h in live.app.handlers[0] if hasattr(h, "commands") for c in h.commands}
    assert {"shipped", "today", "status", "pause", "resume", "confirm", "reply"} <= commands
    assert live.app.error_handlers
    live.stop()
