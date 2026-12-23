"""
Everything that used to need a person watching the bot:

* check_payments  - watches the receive address, matches payments to orders by
                    their unique amount, marks them paid, tells the buyer, and
                    sends the admin a ready-to-ship card.
* expire_orders   - closes orders nobody paid for.
* send_digest     - one morning briefing: what to pack, what's waiting, what's
                    running low.

The admin's remaining job is packing parcels and tapping "Mark shipped".
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import bitcoin_payment
import config
import crypto_utils
import sheets

logger = logging.getLogger(__name__)

# A block's timestamp can sit a little before the moment the buyer actually
# paid, so allow some slack when asking "was this paid after the order existed?"
CLOCK_SLACK = timedelta(minutes=30)


# ---------------------------------------------------------------------------
# state: which transactions have already been dealt with
# ---------------------------------------------------------------------------

def load_state() -> dict:
    state = {"claimed": {}, "seen": {}, "alerted": [], "baselined": False}
    try:
        with open(config.STATE_FILE, "r", encoding="utf-8") as handle:
            state.update(json.load(handle))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        logger.exception("State file unreadable; starting fresh")
    return state


def save_state(state: dict):
    tmp = f"{config.STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, config.STATE_FILE)


# ---------------------------------------------------------------------------
# pure helpers (unit tested)
# ---------------------------------------------------------------------------

def order_sats(order: dict) -> int:
    try:
        return round(float(order.get("btc_amount") or 0) * bitcoin_payment.SATS_PER_BTC)
    except (TypeError, ValueError):
        return 0


def parse_ts(value):
    try:
        ts = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def received_sats(tx: dict, address: str) -> list[int]:
    """Value of each output in `tx` that pays `address`."""
    return [
        int(out.get("value", 0))
        for out in tx.get("vout", [])
        if out.get("scriptpubkey_address") == address
    ]


def confirmations(tx: dict, tip_height: int) -> int:
    status = tx.get("status") or {}
    if not status.get("confirmed"):
        return 0
    return max(1, tip_height - int(status.get("block_height", tip_height)) + 1)


def tx_time(tx: dict):
    block_time = (tx.get("status") or {}).get("block_time")
    return datetime.fromtimestamp(block_time, tz=timezone.utc) if block_time else None


def match_payments(pending_orders: list, txs: list, address: str, claimed: dict) -> list:
    """
    Pair each pending order with the transaction that pays it.

    A transaction pays an order when one of its outputs to our address is
    exactly the order's amount, it was not mined before the order existed, and
    it has not already been used for a different order.
    Returns [(order, tx), ...].
    """
    matches = []
    used = set()
    for order in pending_orders:
        sats = order_sats(order)
        if sats <= 0:
            continue
        created = parse_ts(order.get("created_at"))
        order_id = str(order.get("order_id"))
        for tx in txs:
            txid = tx.get("txid")
            if txid in used or claimed.get(txid, order_id) != order_id:
                continue
            if sats not in received_sats(tx, address):
                continue
            when = tx_time(tx)
            if created and when and when < created - CLOCK_SLACK:
                continue
            matches.append((order, tx))
            used.add(txid)
            break
    return matches


def is_expired(order: dict, now: datetime, max_age_hours: float) -> bool:
    created = parse_ts(order.get("created_at"))
    return bool(created) and now - created > timedelta(hours=max_age_hours)


def shipping_block(order: dict) -> str:
    name = crypto_utils.decrypt(str(order.get("shipping_name", "")))
    address = crypto_utils.decrypt(str(order.get("shipping_address", "")))
    return f"{name}\n{address}".strip()


def ship_keyboard(order_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📦 Mark shipped", callback_data=f"ship:{order_id}")]]
    )


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------

async def _notify(bot, chat_id, text, **kwargs) -> bool:
    try:
        await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not message %s: %s", chat_id, exc)
        return False


async def check_payments(context):
    """Match incoming payments to pending orders. Runs every minute."""
    bot = context.bot
    address = config.BTC_RECEIVE_ADDRESS
    base = config.BLOCK_EXPLORER_BASE_URL

    pending = await asyncio.to_thread(sheets.get_pending_orders)
    txs = await asyncio.to_thread(bitcoin_payment.fetch_address_txs, base, address)
    state = load_state()

    # First ever run: whatever is already on the address predates the bot's
    # watch, so never alert on it.
    if not state["baselined"]:
        state["alerted"] = [tx["txid"] for tx in txs]
        state["baselined"] = True

    matches = match_payments(pending, txs, address, state["claimed"])
    tip = None
    if any((tx.get("status") or {}).get("confirmed") for _, tx in matches):
        tip = await asyncio.to_thread(bitcoin_payment.fetch_tip_height, base)

    for order, tx in matches:
        order_id = str(order["order_id"])
        txid = tx["txid"]
        buyer = order.get("telegram_user_id")
        state["claimed"][txid] = order_id
        confs = confirmations(tx, tip) if tip is not None else 0

        if confs < config.PAYMENT_MIN_CONFIRMATIONS:
            if state["seen"].get(order_id) != txid:
                state["seen"][order_id] = txid
                await _notify(
                    bot, buyer,
                    f"👀 Payment for order {order_id} spotted. "
                    f"We'll confirm as soon as the network does (usually 10 to 30 minutes).",
                )
            continue

        paid_at = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(sheets.update_order_status, order_id, "paid", paid_at)
        state["seen"].pop(order_id, None)
        await _notify(
            bot, buyer,
            f"🎉 Payment for order {order_id} confirmed! We're preparing your shipment.",
        )
        await _notify(
            bot, config.ADMIN_CHAT_ID,
            f"💰 PAID: order {order_id}, £{order.get('total_gbp', '?')}\n"
            f"Items: {order.get('items', '')}\n\n"
            f"Ship to:\n{shipping_block(order)}\n\n"
            f"{bitcoin_payment.explorer_tx_url(base, txid)}",
            reply_markup=ship_keyboard(order_id),
            disable_web_page_preview=True,
        )

    # Money that arrived but matches no open order (wrong amount, late payment
    # on an expired order). This is the one case that needs a human.
    handled = set(state["claimed"]) | set(state["alerted"])
    for tx in txs:
        txid = tx["txid"]
        amounts = received_sats(tx, address)
        if txid in handled or not amounts:
            continue
        state["alerted"].append(txid)
        await _notify(
            bot, config.ADMIN_CHAT_ID,
            f"⚠️ Unmatched payment: {sum(amounts)} sats arrived but no open order is for that amount.\n"
            f"{bitcoin_payment.explorer_tx_url(base, txid)}\n"
            f"Check /pending. If it belongs to an order, run /confirm <order_id>.",
            disable_web_page_preview=True,
        )

    state["alerted"] = state["alerted"][-500:]
    save_state(state)
    await expire_orders(bot, pending, state)


async def expire_orders(bot, pending: list, state: dict):
    """Close orders that were never paid, unless a payment is already in flight."""
    now = datetime.now(timezone.utc)
    for order in pending:
        order_id = str(order["order_id"])
        if order_id in state["seen"] or order_id in state["claimed"].values():
            continue
        if not is_expired(order, now, config.ORDER_EXPIRY_HOURS):
            continue
        await asyncio.to_thread(sheets.update_order_status, order_id, "expired")
        try:
            await asyncio.to_thread(sheets.release_stock, order.get("stock_items"))
        except Exception:  # noqa: BLE001
            logger.exception("Could not return stock for expired order %s", order_id)
        await _notify(
            bot, order.get("telegram_user_id"),
            f"⌛ Order {order_id} expired because no payment arrived. "
            f"Please don't pay it now. Send /start to place a fresh order.",
        )


def build_digest(orders: list, low_stock: list, now: datetime) -> str:
    to_ship = [o for o in orders if o.get("status") == "paid"]
    pending = [o for o in orders if o.get("status") == "pending"]
    since = now - timedelta(hours=24)
    recent = [
        o for o in orders
        if o.get("status") in ("paid", "shipped")
        and (parse_ts(o.get("paid_at")) or datetime.min.replace(tzinfo=timezone.utc)) >= since
    ]

    def total(rows):
        value = 0.0
        for row in rows:
            try:
                value += float(row.get("total_gbp") or 0)
            except (TypeError, ValueError):
                pass
        return value

    lines = [f"☀️ Daily briefing, {now.strftime('%a %d %b')}", ""]
    lines.append(f"Last 24h: {len(recent)} paid orders, £{total(recent):.2f}")
    lines.append(f"Awaiting payment: {len(pending)} (£{total(pending):.2f})")
    lines.append("")
    if to_ship:
        lines.append(f"📦 TO SHIP TODAY: {len(to_ship)}")
        for order in to_ship:
            lines.append("")
            lines.append(f"{order['order_id']}: {order.get('items', '')}")
            lines.append(shipping_block(order))
            lines.append(f"Done? /shipped {order['order_id']}")
    else:
        lines.append("📦 Nothing to ship. Day off.")
    if low_stock:
        lines.append("")
        lines.append("🔻 Low stock:")
        lines.extend(
            f"{p.get('name')}: {sheets.stock_of(p):g}{'g' if sheets.is_weighted_product(p) else ''} left"
            for p in low_stock
        )
    return "\n".join(lines)


async def send_digest(context):
    orders = await asyncio.to_thread(sheets.get_all_orders)
    low = await asyncio.to_thread(sheets.get_low_stock_products, config.LOW_STOCK_THRESHOLD)
    text = build_digest(orders, low, datetime.now(timezone.utc))
    # Telegram caps a message at 4096 characters.
    for start in range(0, len(text), 4000):
        await _notify(context.bot, config.ADMIN_CHAT_ID, text[start:start + 4000])
