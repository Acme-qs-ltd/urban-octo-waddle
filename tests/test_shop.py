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
    assert "TO SHIP TODAY: 1" in digest and "1 High St" in digest and "Logo Tee: 2 left" in digest
