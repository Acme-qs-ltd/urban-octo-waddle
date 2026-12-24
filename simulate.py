"""
A full day of the shop, run offline: no Telegram, no Google, no Bitcoin network.

    python simulate.py

The real handlers and the real automation run against an in-memory sheet, a
fake Telegram, and a fake blockchain, and every message anyone would receive
is printed. Use it to see what the bot does before pointing it at real money.
The test suite drives the same harness (tests/test_shop.py).
"""

import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "0:simulation")
os.environ["BTC_RECEIVE_ADDRESS"] = "bc1qsimulatedshopaddress"
os.environ["ADMIN_CHAT_ID"] = "1"
os.environ["GOOGLE_SHEET_ID"] = "simulation"
os.environ["STATE_FILE"] = os.path.join(tempfile.mkdtemp(), "state.json")
os.environ["CARTS_FILE"] = os.path.join(os.path.dirname(os.environ["STATE_FILE"]), "carts.json")

from cryptography.fernet import Fernet  # noqa: E402

os.environ["SHEET_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

import automation  # noqa: E402
import bitcoin_payment  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import sheets  # noqa: E402

ADMIN = 1
ADDRESS = os.environ["BTC_RECEIVE_ADDRESS"]

# Some test modules import config before simulate. Keep the offline globals
# synchronized with the environment set above.
config.TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
config.GOOGLE_SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
config.ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"]


class World:
    """In-memory stand-ins for the Sheet, Telegram and the blockchain."""

    def __init__(self, verbose=False):
        for state_path in (config.STATE_FILE, os.environ.get("STATE_FILE")):
            if state_path and os.path.exists(state_path):
                os.remove(state_path)
        self.verbose = verbose
        self.orders = []
        self.products = [
            {"id": "tee", "name": "Logo Tee", "description": "", "price_gbp": "18.00",
             "category": "Apparel", "image_url": "", "stock": "2", "weight_tiers": ""},
            {"id": "tea", "name": "Assam Tea", "description": "", "price_gbp": "",
             "category": "Tea", "image_url": "", "stock": "400",
             "weight_tiers": "50:0.50;100:0.45;250:0.40"},
        ]
        self.txs = []
        self.tip = 900_000
        self.sent = []  # (chat_id, text, has_button)
        self.names = {ADMIN: "ADMIN"}
        self.bot = SimpleNamespace(send_message=self._send)
        self.bot_data = {}
        self.user_data = {}

        sheets.get_all_orders = lambda: [dict(o) for o in self.orders]
        sheets.get_pending_orders = lambda: [dict(o) for o in self.orders if o["status"] == "pending"]
        sheets.get_orders_by_user = lambda uid: [dict(o) for o in self.orders if o["telegram_user_id"] == uid]
        sheets.get_order = lambda oid: next((dict(o) for o in self.orders if o["order_id"] == oid), None)
        sheets.append_order = lambda order: self.orders.append(dict(order))
        sheets.update_order_status = self._update
        sheets._get_products_rows = lambda: self.products
        sheets.adjust_stock = self._adjust_stock
        sheets.reserve_stock = self._reserve_stock
        sheets.release_stock = self._release_stock
        sheets.retake_stock = self._retake_stock
        sheets.get_product = lambda pid: next((p for p in self.products if p["id"] == pid), None)
        bitcoin_payment.get_btc_gbp_rate = lambda: 80_000.0
        bitcoin_payment.fetch_address_txs = lambda base, addr: list(self.txs)
        bitcoin_payment.fetch_tip_height = lambda base: self.tip

    # -- fakes ------------------------------------------------------------
    def _update(self, order_id, status, paid_at=None):
        for order in self.orders:
            if order["order_id"] == order_id:
                order["status"] = status
                if paid_at:
                    order["paid_at"] = paid_at
                return True
        return False

    def _adjust_stock(self, deltas, strict=True):
        shortfalls, levels = sheets.plan_stock_change(self.products, deltas, strict)
        if shortfalls:
            return shortfalls
        for product in self.products:
            if product["id"] in levels:
                product["stock"] = str(levels[product["id"]])
        return []

    def _reserve_stock(self, deltas):
        negative_deltas = {
            product_id: -float(amount)
            for product_id, amount in deltas.items()
        }
        shortfalls, levels = sheets.plan_stock_change(self.products, negative_deltas, strict=True)
        if shortfalls:
            return shortfalls
        for product in self.products:
            if product["id"] in levels:
                product["stock"] = str(levels[product["id"]])
        return []

    def _release_stock(self, stock_items):
        deltas = {
            product_id: amount
            for product_id, amount in sheets.parse_stock_items(stock_items).items()
        }
        _, levels = sheets.plan_stock_change(self.products, deltas, strict=False)
        for product in self.products:
            if product["id"] in levels:
                product["stock"] = str(levels[product["id"]])

    def _retake_stock(self, stock_items):
        return self._reserve_stock(sheets.parse_stock_items(stock_items))

    def stock(self, product_id):
        return sheets.stock_of(sheets.get_product(product_id))

    async def _send(self, chat_id, text, **kwargs):
        chat_id = int(chat_id)
        self.sent.append((chat_id, text, "reply_markup" in kwargs and kwargs["reply_markup"] is not None))
        if self.verbose:
            who = self.names.get(chat_id, f"user {chat_id}")
            button = "   [📦 Mark shipped]" if self.sent[-1][2] else ""
            print(f"\n  → to {who}:\n" + "\n".join(f"      {line}" for line in text.split("\n")) + button)

    def context(self, user_id, args=()):
        return SimpleNamespace(
            bot=self.bot, bot_data=self.bot_data, args=list(args),
            user_data=self.user_data.setdefault(user_id, {}),
        )

    def message(self, user_id, username, text="", reply_to=None):
        async def reply_text(body, **kwargs):
            await self._send(user_id, body, **kwargs)

        self.names.setdefault(user_id, f"@{username}")
        msg = SimpleNamespace(text=text, reply_text=reply_text, reply_to_message=reply_to)
        return SimpleNamespace(
            message=msg,
            effective_message=msg,
            effective_user=SimpleNamespace(id=user_id, username=username, full_name=username),
            effective_chat=SimpleNamespace(id=user_id),
        )

    def messages_to(self, chat_id):
        return [text for cid, text, _ in self.sent if cid == chat_id]

    # -- actions ----------------------------------------------------------
    async def place_order(self, user_id, username, cart, name, address):
        bot.CARTS[user_id] = [dict(item) for item in cart]
        ctx = self.context(user_id)
        ctx.user_data.update(shipping_name=name, shipping_address=address)
        await bot.finalize_order(self.message(user_id, username), ctx)
        return self.orders[-1] if self.orders and self.orders[-1]["telegram_user_id"] == user_id else None

    def pay(self, sats, confirmed=False, txid=None):
        txid = txid or f"tx{len(self.txs) + 1:04d}"
        status = {"confirmed": False}
        if confirmed:
            status = {"confirmed": True, "block_height": self.tip,
                      "block_time": int(datetime.now(timezone.utc).timestamp())}
        self.txs.insert(0, {"txid": txid, "status": status,
                            "vout": [{"scriptpubkey_address": ADDRESS, "value": sats}]})
        return txid

    def confirm_tx(self, txid):
        self.tip += 1
        for tx in self.txs:
            if tx["txid"] == txid:
                tx["status"] = {"confirmed": True, "block_height": self.tip,
                                "block_time": int(datetime.now(timezone.utc).timestamp())}

    def age_order(self, order_id, hours):
        for order in self.orders:
            if order["order_id"] == order_id:
                created = automation.parse_ts(order["created_at"]) - timedelta(hours=hours)
                order["created_at"] = created.isoformat()

    async def tick(self):
        await automation.check_payments(SimpleNamespace(bot=self.bot))


def say(text):
    print(f"\n\033[1m{text}\033[0m")


async def main():
    w = World(verbose=True)
    await w.tick()  # first run: baseline, nothing to do

    say("09:12  Alice checks out a tee. Nobody at the shop is awake.")
    alice = await w.place_order(101, "alice", [{"id": "tee", "name": "Logo Tee", "price_gbp": 18.0, "qty": 1}],
                                "Alice Smith", "1 High St, Leeds LS1 1AA")

    print(f"\n      Stock now: Logo Tee {w.stock('tee'):g}, Assam Tea {w.stock('tea'):g}g")

    say("09:15  Alice pays. The bot sees it in the mempool on its next one-minute check.")
    tx = w.pay(automation.order_sats(alice))
    await w.tick()

    say("09:31  The payment confirms. Order is marked paid; admin gets a ship card.")
    w.confirm_tx(tx)
    await w.tick()

    say("11:40  Bob orders 100g of tea, then asks a question.")
    bob = await w.place_order(202, "bob", [{"id": "tea", "name": "Assam Tea (100g)", "price_gbp": 45.0, "qty": 1, "units": 100, "grams": 100.0}],
                              "Bob Jones", "2 Low Rd, York YO1 2BB")
    await bot.relay_message(w.message(202, "bob", "Do you ship to Ireland?"), w.context(202))

    print(f"\n      Stock now: Logo Tee {w.stock('tee'):g}, Assam Tea {w.stock('tea'):g}g (100g held for Bob)")

    say("12:05  Admin replies to that message from their phone.")
    forwarded = SimpleNamespace(text=w.messages_to(ADMIN)[-1])
    await bot.relay_message(w.message(ADMIN, "admin", "Yes, 3 to 5 days.", reply_to=forwarded), w.context(ADMIN))

    say("14:00  Someone sends a random amount that matches no order.")
    w.pay(12_345, confirmed=True)
    await w.tick()

    say("Next day 11:40  Bob never paid. His order expires and his tea goes back on sale.")
    w.age_order(bob["order_id"], 25)
    await w.tick()
    print(f"\n      Stock now: Logo Tee {w.stock('tee'):g}, Assam Tea {w.stock('tea'):g}g")

    say("08:00  The morning briefing: this is the admin's whole to-do list.")
    await automation.send_digest(SimpleNamespace(bot=w.bot))

    say("08:40  Parcel packed. Admin taps Mark shipped (or sends /shipped with tracking).")
    await bot.shipped_command(w.message(ADMIN, "admin"), w.context(ADMIN, [alice["order_id"], "RM123456789GB"]))

    say("Final order book:")
    for order in w.orders:
        print(f"      {order['order_id']}  {order['status']:<8}  £{order['total_gbp']:.2f}  {order['items']}")
    print(f"      Stock: Logo Tee {w.stock('tee'):g}, Assam Tea {w.stock('tea'):g}g")


if __name__ == "__main__":
    asyncio.run(main())
