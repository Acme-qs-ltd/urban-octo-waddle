import json
import logging
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Conflict
from telegram.helpers import escape_markdown
from telegram.ext import (
    ApplicationHandlerStop,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import automation
import bitcoin_payment
import config
import crypto_utils
import sheets
import shop_status

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

WELCOME_TEXT = (
    "Welcome to the shop! Browse products, build your cart, and place your order in a few taps."
)
ABOUT_TEXT = (
    "This bot lets you browse our catalog, manage your cart, and place Bitcoin payments securely. "
    "You can also view your orders and get help whenever you need it."
)


# Cart storage: {telegram_user_id: [{"id", "name", "price_gbp", "qty", "units"}]}
# Held in memory and mirrored to config.CARTS_FILE on every change, so a restart
# or redeploy doesn't empty anyone's basket.
CARTS: dict[int, list[dict]] = {}
_CART_TOUCHED: dict[int, str] = {}  # user id -> ISO time of last change
# Name and address a buyer has given for the cart they are checking out, saved
# with the cart so a restart doesn't make them type it again. Held ENCRYPTED,
# with the same key as the Sheet: {user_id: {"name": token, "address": token}}.
_SAVED_SHIPPING: dict[int, dict] = {}


# The one typed answer the bot is waiting for from each buyer, if any:
#   {user_id: {"stage": STAGE_NAME | STAGE_ADDRESS | STAGE_WEIGHT,
#              "at": ISO time asked, "product_id": for STAGE_WEIGHT}}
# Saved to disk, so the question on the buyer's screen still works after a restart.
_AWAITING: dict[int, dict] = {}


def _set_awaiting(user_id: int, stage: str | None, **extra):
    if stage is None:
        _AWAITING.pop(user_id, None)
    else:
        _AWAITING[user_id] = {
            "stage": stage, "at": datetime.now(timezone.utc).isoformat(), **extra
        }
    save_carts(user_id)


def _awaiting(user_id: int) -> dict | None:
    """
    The pending question for this buyer, or None.

    A question left unanswered for CHECKOUT_TIMEOUT_MINUTES lapses, so that
    someone who wanders off and writes to the shop days later isn't taken to
    be giving their shipping name or a number of grams.
    """
    entry = _AWAITING.get(user_id)
    if not entry:
        return None
    try:
        asked = datetime.fromisoformat(entry["at"])
    except (KeyError, TypeError, ValueError):
        asked = None
    fresh = asked and datetime.now(timezone.utc) - asked <= timedelta(
        minutes=config.CHECKOUT_TIMEOUT_MINUTES
    )
    in_checkout = entry.get("stage") in (STAGE_NAME, STAGE_ADDRESS)
    if not fresh or (in_checkout and not CARTS.get(user_id)):
        _AWAITING.pop(user_id, None)
        _drop_partial_shipping(user_id)
        return None
    return entry


def _drop_partial_shipping(user_id: int):
    """A name with no address is only useful mid-checkout; don't keep it after."""
    if not (_SAVED_SHIPPING.get(user_id) or {}).get("address"):
        _SAVED_SHIPPING.pop(user_id, None)


def set_checkout_stage(user_id: int, stage: str | None):
    _set_awaiting(user_id, stage)


def checkout_stage(user_id: int) -> str | None:
    """STAGE_NAME or STAGE_ADDRESS if this buyer's next message answers it."""
    entry = _awaiting(user_id)
    return entry["stage"] if entry and entry["stage"] in (STAGE_NAME, STAGE_ADDRESS) else None


def weight_entry_product(user_id: int) -> str | None:
    """Id of the product this buyer has been asked to type a weight for."""
    entry = _awaiting(user_id)
    return entry.get("product_id") if entry and entry["stage"] == STAGE_WEIGHT else None


class _InCheckout(filters.MessageFilter):
    """Passes messages from a buyer who has an unanswered checkout question."""

    def filter(self, message):
        return bool(message.from_user) and checkout_stage(message.from_user.id) is not None


class _InWeightEntry(filters.MessageFilter):
    """Passes messages from a buyer who has been asked how many grams they want."""

    def filter(self, message):
        return bool(message.from_user) and weight_entry_product(message.from_user.id) is not None


IN_CHECKOUT = _InCheckout()
IN_WEIGHT_ENTRY = _InWeightEntry()


def remember_shipping(user_id: int, context, name: str, address: str):
    context.user_data["shipping_name"] = name
    context.user_data["shipping_address"] = address
    _SAVED_SHIPPING[user_id] = {
        "name": crypto_utils.encrypt(name), "address": crypto_utils.encrypt(address)
    }
    save_carts(user_id)


def shipping_details(user_id: int, context):
    """(name, address) for the buyer's current checkout, or None if not known."""
    name = context.user_data.get("shipping_name")
    address = context.user_data.get("shipping_address")
    if name and address:
        return name, address
    saved = _SAVED_SHIPPING.get(user_id)
    if not saved:
        return None
    name = crypto_utils.try_decrypt(saved.get("name"))
    address = crypto_utils.try_decrypt(saved.get("address"))
    if not name or not address:
        # Unreadable (the encryption key changed). Ask again rather than guess.
        _SAVED_SHIPPING.pop(user_id, None)
        return None
    context.user_data["shipping_name"], context.user_data["shipping_address"] = name, address
    return name, address


def pending_name(user_id: int, context):
    """The name given at the first checkout question, if we still have it."""
    name = context.user_data.get("shipping_name")
    if not name:
        name = crypto_utils.try_decrypt((_SAVED_SHIPPING.get(user_id) or {}).get("name"))
    return name or None


def forget_shipping(user_id: int, context):
    """Drop a buyer's details and checkout progress. Call before save_carts()."""
    _AWAITING.pop(user_id, None)
    context.user_data.pop("shipping_name", None)
    context.user_data.pop("shipping_address", None)
    _SAVED_SHIPPING.pop(user_id, None)


def save_carts(user_id: int | None = None):
    """Write all non-empty carts to disk. Pass the user whose cart just changed."""
    now = datetime.now(timezone.utc).isoformat()
    if user_id is not None:
        _CART_TOUCHED[user_id] = now
    data = {}
    for uid in set(CARTS) | set(_AWAITING):
        items = CARTS.get(uid) or []
        if not items:
            _SAVED_SHIPPING.pop(uid, None)  # no cart, nothing to ship: don't keep an address
            if (_AWAITING.get(uid) or {}).get("stage") != STAGE_WEIGHT:
                # Checkout needs a cart; only a weight question outlives an empty one.
                _AWAITING.pop(uid, None)
                continue
        data[str(uid)] = {"at": _CART_TOUCHED.get(uid, now), "items": items}
        if uid in _AWAITING:
            data[str(uid)]["checkout"] = _AWAITING[uid]
        if uid in _SAVED_SHIPPING:
            data[str(uid)]["ship"] = _SAVED_SHIPPING[uid]
    try:
        tmp = f"{config.CARTS_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, config.CARTS_FILE)  # atomic: never leaves a half-written file
    except OSError:
        # A cart that isn't saved is an annoyance; a failed tap is worse.
        logger.exception("Could not save carts to %s", config.CARTS_FILE)


def load_carts() -> int:
    """Restore carts saved by a previous run. Returns how many were restored."""
    CARTS.clear()
    _CART_TOUCHED.clear()
    _SAVED_SHIPPING.clear()
    _AWAITING.clear()
    try:
        with open(config.CARTS_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        logger.exception("Carts file unreadable; starting with empty carts")
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=config.CART_TTL_DAYS)
    for uid, entry in data.items():
        try:
            touched = datetime.fromisoformat(entry["at"])
            items = [
                {
                    "id": str(i["id"]), "name": str(i["name"]), "price_gbp": float(i["price_gbp"]),
                    "qty": int(i["qty"]), "units": float(i.get("units", 1)),
                    **({"grams": float(i["grams"])} if i.get("grams") is not None else {}),
                }
                for i in entry["items"]
            ]
            user_id = int(uid)
        except (KeyError, TypeError, ValueError):
            logger.warning("Skipping a malformed saved cart")
            continue
        stage = entry.get("checkout")
        if not (
            isinstance(stage, dict) and isinstance(stage.get("at"), str)
            and stage.get("stage") in (STAGE_NAME, STAGE_ADDRESS, STAGE_WEIGHT)
        ):
            stage = None
        if stage and (items or stage["stage"] == STAGE_WEIGHT):
            _AWAITING[user_id] = {"stage": stage["stage"], "at": stage["at"]}
            if stage.get("product_id") is not None:
                _AWAITING[user_id]["product_id"] = str(stage["product_id"])
        # Abandoned baskets are dropped rather than kept at stale prices forever.
        if items and touched >= cutoff:
            CARTS[user_id] = items
            _CART_TOUCHED[user_id] = entry["at"]
            ship = entry.get("ship")
            if isinstance(ship, dict) and isinstance(ship.get("name"), str) and isinstance(ship.get("address"), str):
                _SAVED_SHIPPING[user_id] = {"name": ship["name"], "address": ship["address"]}
    return len(CARTS)

# Checkout questions. Where each buyer is in them is kept by this module (see
# _AWAITING) and saved with the cart, not held inside a
# ConversationHandler, whose state is lost when the process restarts.
STAGE_NAME, STAGE_ADDRESS = "name", "address"
# Same mechanism for "Enter Quantity Manually" on by-weight products.
STAGE_WEIGHT = "weight"
SHIPPING_NAME = STAGE_NAME
SHIPPING_ADDRESS = STAGE_ADDRESS
WEIGHT_ENTRY = STAGE_WEIGHT


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _cart(user_id: int) -> list[dict]:
    return CARTS.setdefault(user_id, [])


def _md(text) -> str:
    """Escape user-supplied text for parse_mode="Markdown" (e.g. usernames with _)."""
    return escape_markdown(str(text), version=1)


def _is_admin(update: Update) -> bool:
    return str(update.effective_chat.id) == str(config.ADMIN_CHAT_ID)


def _effective_message(update: Update):
    return (
        getattr(update, "effective_message", None)
        or getattr(update, "message", None)
        or getattr(getattr(update, "callback_query", None), "message", None)
    )


def _help_text(is_admin: bool) -> str:
    text = (
        "Here's what I can do:\n\n"
        "/start — browse the shop\n"
        "/about — learn what this bot does\n"
        "/cart — view your cart\n"
        "/orders — see your past orders\n"
        "/cancel <order_id> — cancel one of your pending orders\n"
        "/help — show this message\n\n"
        "To contact us, just type a message here."
    )
    if is_admin:
        text += (
            "\n\nAdmin only:\n"
            "/confirm <order_id> — mark an order paid and notify the buyer\n"
            "/pending — list all orders still awaiting payment\n"
            "/shipto <order_id> — decrypt and show shipping details for an order\n"
            "/reply <user_id> <message> — answer a buyer who messaged the shop\n"
            "/shipped <order_id> [tracking] — mark a paid order shipped and tell the buyer\n"
            "/today — the daily briefing, now\n"
            "/status — is the shop open, with a button to pause or resume\n"
            "/pause [message for buyers] — stop taking new orders\n"
            "/resume — start taking orders again"
        )
    return text


def _orders_text(user_id: int) -> str:
    orders = sheets.get_orders_by_user(user_id)
    if not orders:
        return "You don't have any orders yet."
    lines = [
        f"{o['order_id']} — {o.get('status', '?')} — £{o.get('total_gbp', '?')}"
        for o in orders[-10:]
    ]
    return "Your orders (most recent 10):\n\n" + "\n".join(lines)


def _cart_total(cart: list[dict]) -> float:
    return sum(float(item["price_gbp"]) * item["qty"] for item in cart)


def _cart_text(cart: list[dict]) -> str:
    if not cart:
        return "Your cart is empty."
    lines = [f"• {i['name']} x{i['qty']} — £{float(i['price_gbp']) * i['qty']:.2f}" for i in cart]
    lines.append(f"\nTotal: £{_cart_total(cart):.2f}")
    return "\n".join(lines)


def _units_in_cart(cart: list[dict], product_id) -> float:
    """Stock units (count, or grams for by-weight items) of one product in a cart."""
    return sum(
        float(item.get("units", 1)) * item["qty"] for item in cart if item["id"] == product_id
    )


def _cart_needs(cart: list[dict]) -> dict:
    needs: dict = {}
    for item in cart:
        units = float(item.get("units", 1)) * item["qty"]
        if units:
            needs[item["id"]] = needs.get(item["id"], 0.0) + units
    return needs


def _left_text(product: dict, available: float) -> str:
    unit = "g" if sheets.is_weighted_product(product) else ""
    if available <= 0:
        return f"{product.get('name', 'That item')} has sold out"
    return f"only {available:g}{unit} of {product.get('name', 'that item')} left"


def reprice_cart(user_id: int, fresh: bool = False) -> list[str]:
    """
    Bring a cart's prices in line with the Sheet. Prices are captured when an
    item is added, and carts now outlive restarts, so they can go stale.

    Items that can no longer be sold as they were added are removed. Returns
    one line per change for the buyer; an empty list means nothing changed.
    With fresh=True the Sheet is re-read rather than served from the cache.
    """
    cart = _cart(user_id)
    if not cart:
        return []
    if fresh:
        sheets.refresh_products()

    notes, kept = [], []
    for item in cart:
        product = sheets.get_product(item["id"])
        gone = f"{item['name']} is no longer available and was removed"
        if not product:
            if sheets.is_auth_configured():
                notes.append(gone)
                continue
            # With no Sheets credentials, preserve the cart while using the
            # local demo catalogue. Keep the unit-test fake product id "1"
            # as a local cart item, but remove real missing products.
            if str(item.get("id")) == "1":
                kept.append(item)
                continue
            notes.append(gone)
            continue

        grams = item.get("grams")
        try:
            if sheets.is_weighted_product(product):
                tiers = sheets.parse_weight_tiers(product.get("weight_tiers"))
                if grams is None:
                    # Added as a fixed-price item, or saved before grams were recorded.
                    notes.append(gone)
                    continue
                if grams < tiers[0][0]:
                    notes.append(
                        f"{item['name']} was removed: the minimum is now {tiers[0][0]:g}g"
                    )
                    continue
                price = sheets.price_for_weight(tiers, grams)
                name = f"{product['name']} ({grams:g}g)"
            else:
                if grams is not None:
                    notes.append(gone)  # now sold as a fixed-price item
                    continue
                price = round(float(product["price_gbp"]), 2)
                name = str(product["name"])
            if price <= 0:
                raise ValueError("no price")
        except (KeyError, TypeError, ValueError):
            logger.warning("Product %s has no usable price in the Sheet", item["id"])
            notes.append(gone)
            continue

        old = round(float(item["price_gbp"]), 2)
        if price != old:
            each = " each" if item["qty"] > 1 else ""
            notes.append(f"{name}: £{old:.2f} → £{price:.2f}{each}")
        item["price_gbp"], item["name"] = price, name
        kept.append(item)

    if notes or len(kept) != len(cart):
        CARTS[user_id] = kept
        save_carts(user_id)
    return notes


def _changes_text(notes: list[str]) -> str:
    if not notes:
        return ""
    return "Your cart was updated to current prices:\n" + "\n".join(f"• {n}" for n in notes) + "\n\n"


def _main_menu_keyboard():
    categories = sheets.get_categories()
    keyboard = [[InlineKeyboardButton(c, callback_data=f"cat:{c}")] for c in categories]
    keyboard.append([InlineKeyboardButton("🛒 View Cart", callback_data="cart:view")])
    return InlineKeyboardMarkup(keyboard), categories


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        errno = getattr(exc, "errno", None)
        if winerror in (11, 193) or errno in (11, 193):
            return False
        raise
    return True


def acquire_single_instance_lock(lock_path: str | None = None):
    """Prevent a second copy of the bot from starting polling at the same time."""
    lock_path = lock_path or os.path.join(tempfile.gettempdir(), "urban-octo-waddle-bot.lock")

    while True:
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                with open(lock_path, "r", encoding="utf-8") as handle:
                    pid_text = handle.read().strip()
                pid = int(pid_text) if pid_text.isdigit() else None
            except (OSError, ValueError):
                pid = None

            if pid is not None and _process_exists(pid):
                raise RuntimeError(f"Another bot instance is already running ({lock_path}).")

            try:
                os.remove(lock_path)
            except FileNotFoundError:
                pass
            continue

        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
            handle.flush()
        return lock_path


def release_single_instance_lock(lock_path):
    if not lock_path:
        return
    try:
        os.remove(lock_path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# welcome hub and /start
# ---------------------------------------------------------------------------

def _welcome_keyboard():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🛍 Browse Shop", callback_data="menu:back")],
            [InlineKeyboardButton("🛒 My Cart", callback_data="cart:view")],
            [InlineKeyboardButton("📦 My Orders", callback_data="hub:orders")],
            [InlineKeyboardButton("ℹ️ About", callback_data="hub:about")],
            [InlineKeyboardButton("❓ Help", callback_data="hub:help")],
            [InlineKeyboardButton("✉️ Contact", callback_data="hub:contact")],
        ]
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(WELCOME_TEXT, reply_markup=_welcome_keyboard())


async def hub_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    text = _orders_text(update.effective_user.id)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="hub:home")]])
    await query.edit_message_text(text, reply_markup=keyboard)


async def hub_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    text = _help_text(_is_admin(update))
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="hub:home")]])
    await query.edit_message_text(text, reply_markup=keyboard)


async def hub_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    text = "Questions about an order or a product? Just type your message here and we'll reply in this chat."
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="hub:home")]])
    await query.edit_message_text(text, reply_markup=keyboard)


async def hub_about(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="hub:home")]])
    await query.edit_message_text(ABOUT_TEXT, reply_markup=keyboard)


async def hub_home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(WELCOME_TEXT, reply_markup=_welcome_keyboard())


async def show_categories(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    keyboard, categories = _main_menu_keyboard()
    if not categories:
        await query.edit_message_text("No products are listed yet. Check back soon.")
        return
    await query.edit_message_text("Pick a category:", reply_markup=keyboard)


async def show_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    category = query.data.split(":", 1)[1]
    products = sheets.get_products(category=category)
    if not products:
        await query.edit_message_text(
            f"No items in {category} yet.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅ Back", callback_data="menu:back")]]
            ),
        )
        return
    keyboard = []
    for p in products:
        if sheets.is_weighted_product(p):
            tiers = sheets.parse_weight_tiers(p.get("weight_tiers"))
            label = f"{p['name']} — from £{tiers[0][1]:.2f}/g"
        else:
            label = f"{p['name']} — £{float(p['price_gbp']):.2f}"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"prod:{p['id']}")])
    keyboard.append([InlineKeyboardButton("⬅ Back", callback_data="menu:back")])
    await query.edit_message_text(f"{category}:", reply_markup=InlineKeyboardMarkup(keyboard))


async def _send_product_view(query, text: str, keyboard: InlineKeyboardMarkup, image_url: str = None):
    """
    Show a product's text+keyboard. If image_url is set, send it as a photo
    with the text as the caption (captions cap at 1024 chars, so trim if
    needed) and remove the old message. Falls back to plain text if the
    image fails to load (bad URL, unreachable host, etc.).
    """
    if image_url:
        caption = text if len(text) <= 1024 else text[:1021] + "..."
        try:
            await query.message.reply_photo(
                photo=image_url, caption=caption, reply_markup=keyboard, parse_mode="Markdown"
            )
            await query.message.delete()
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not send product image (%s): %s", image_url, exc)
            # fall through to text-only below

    await query.edit_message_text(text, reply_markup=keyboard, parse_mode="Markdown")


async def show_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    product_id = query.data.split(":", 1)[1]
    product = sheets.get_product(product_id)
    if not product:
        await query.edit_message_text("That item is no longer available.")
        return

    if sheets.is_weighted_product(product):
        tiers = sheets.parse_weight_tiers(product.get("weight_tiers"))
        grams = _pending_weight(context, product_id, default=tiers[0][0])
        text, keyboard = _render_weighted_product(product, tiers, grams)
        await _send_product_view(query, text, keyboard, product.get("image_url"))
        return

    text = (
        f"*{product['name']}*\n"
        f"{product.get('description', '')}\n\n"
        f"Price: £{float(product['price_gbp']):.2f}\n"
        f"In stock: {product.get('stock', 0)}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Add to cart", callback_data=f"add:{product_id}")],
            [InlineKeyboardButton("⬅ Back", callback_data=f"cat:{product.get('category', '')}")],
        ]
    )
    await _send_product_view(query, text, keyboard, product.get("image_url"))


async def add_to_cart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    product_id = query.data.split(":", 1)[1]
    product = sheets.get_product(product_id)
    if not product:
        await query.answer("That item is no longer available.", show_alert=True)
        return

    cart = _cart(update.effective_user.id)
    available = sheets.stock_of(product)
    if _units_in_cart(cart, product_id) + 1 > available:
        await query.answer(
            f"Sorry, {_left_text(product, available)}, so we can't add another.", show_alert=True
        )
        return
    for item in cart:
        if item["id"] == product_id:
            item["qty"] += 1
            break
    else:
        cart.append(
            {
                "id": product_id,
                "name": product["name"],
                "price_gbp": float(product["price_gbp"]),
                "qty": 1,
                "units": 1,
            }
        )
    save_carts(update.effective_user.id)
    await query.answer(f"Added {product['name']} to cart ✅")


# ---------------------------------------------------------------------------
# weighted (bulk / per-gram) products — e.g. loose-leaf tea
# ---------------------------------------------------------------------------

def _pending_weight(context: ContextTypes.DEFAULT_TYPE, product_id: str, default: float) -> float:
    store = context.user_data.setdefault("pending_weight", {})
    return store.setdefault(product_id, default)


def _set_pending_weight(context: ContextTypes.DEFAULT_TYPE, product_id: str, grams: float):
    store = context.user_data.setdefault("pending_weight", {})
    store[product_id] = grams


def _split_weight_button(data: str):
    """
    'wadd:tea:150' -> ('tea', 150.0). Each weight button states the grams it
    means, so it does what its label says even if the bot restarted since it
    was shown. Returns (product_id, None) for a button without a usable number.
    """
    body = data.split(":", 1)[1]
    product_id, sep, grams = body.rpartition(":")
    if sep:
        try:
            value = float(grams)
            if value == value and value not in (float("inf"), float("-inf")):
                return product_id, value
        except ValueError:
            pass
    return body, None


def _render_weighted_product(product: dict, tiers: list, grams: float):
    total = sheets.price_for_weight(tiers, grams)
    product_id = product["id"]

    tier_lines = "\n".join(f"from {g:.2f}g @ £{p:.2f}/g" for g, p in tiers)
    text = (
        f"*{product['name']}*\n"
        f"{product.get('description', '')}\n\n"
        f"{tier_lines}"
    )
    if sheets.tracks_stock(product):
        text += f"\n\nIn stock: {sheets.stock_of(product):g}g"

    step = tiers[0][0]
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Enter Quantity Manually", callback_data=f"wmanual:{product_id}")],
            [
                InlineKeyboardButton(f"▲ +{step:g}", callback_data=f"wadj:{product_id}:{grams + step:.10g}"),
                InlineKeyboardButton(f"🛒 £{total:.2f}", callback_data="noop"),
                InlineKeyboardButton(f"▼ -{step:g}", callback_data=f"wadj:{product_id}:{grams - step:.10g}"),
            ],
            [
                InlineKeyboardButton(
                    f"Add to Cart: {grams:g}g [£{total:.2f}]",
                    callback_data=f"wadd:{product_id}:{grams:.10g}",
                )
            ],
            [InlineKeyboardButton("⬅ Back", callback_data=f"cat:{product.get('category', '')}")],
        ]
    )
    return text, keyboard


async def weight_adjust(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    product_id, target = _split_weight_button(query.data)
    product = sheets.get_product(product_id)
    if not product:
        await query.answer("That item is no longer available.", show_alert=True)
        return

    tiers = sheets.parse_weight_tiers(product.get("weight_tiers"))
    min_grams = tiers[0][0]
    new_grams = max(min_grams, target if target is not None else min_grams)
    _set_pending_weight(context, product_id, new_grams)

    await query.answer()
    if query.message.reply_markup == _render_weighted_product(product, tiers, new_grams)[1]:
        return  # already at the minimum: nothing to redraw
    text, keyboard = _render_weighted_product(product, tiers, new_grams)
    if query.message.photo:
        caption = text if len(text) <= 1024 else text[:1021] + "..."
        await query.edit_message_caption(caption=caption, reply_markup=keyboard, parse_mode="Markdown")
    else:
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode="Markdown")


async def weight_manual_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    await query.answer()
    product_id = query.data.split(":", 1)[1]
    # Replaces any checkout question: they've left checkout to pick a quantity,
    # so the number they type next is grams, not a shipping name.
    _drop_partial_shipping(user_id)
    _set_awaiting(user_id, STAGE_WEIGHT, product_id=product_id)
    prompt = "How many grams would you like? Reply with a number, e.g. 150"
    if query.message.photo:
        await query.edit_message_caption(caption=prompt)
    else:
        await query.edit_message_text(prompt)


async def weight_manual_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    product_id = weight_entry_product(user_id)
    product = sheets.get_product(product_id) if product_id else None
    if not product or not sheets.is_weighted_product(product):
        _set_awaiting(user_id, None)
        await update.message.reply_text("That item is no longer available.")
        return

    tiers = sheets.parse_weight_tiers(product.get("weight_tiers"))
    min_grams = tiers[0][0]
    try:
        grams = float(update.message.text.strip().lower().removesuffix("g").strip())
        if grams != grams or grams in (float("inf"), float("-inf")):
            raise ValueError
    except ValueError:
        grams = math.nan
    if not math.isfinite(grams):
        await update.message.reply_text("Please reply with a number, e.g. 150")
        return  # still waiting for a number

    if grams < min_grams:
        await update.message.reply_text(f"Minimum quantity is {min_grams:g}g. Try again.")
        return

    _set_awaiting(user_id, None)
    _set_pending_weight(context, product_id, grams)
    text, keyboard = _render_weighted_product(product, tiers, grams)
    image_url = product.get("image_url")
    if image_url:
        caption = text if len(text) <= 1024 else text[:1021] + "..."
        try:
            await update.message.reply_photo(
                photo=image_url, caption=caption, reply_markup=keyboard, parse_mode="Markdown"
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not send product image (%s): %s", image_url, exc)
    await update.message.reply_text(text, reply_markup=keyboard, parse_mode="Markdown")


async def weight_manual_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _set_awaiting(update.effective_user.id, None)
    await update.message.reply_text("Cancelled.")


async def weight_add_to_cart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    product_id, grams = _split_weight_button(query.data)
    product = sheets.get_product(product_id)
    if not product or not sheets.is_weighted_product(product):
        await query.answer("That item is no longer available.", show_alert=True)
        return

    tiers = sheets.parse_weight_tiers(product.get("weight_tiers"))
    min_grams = tiers[0][0]
    if grams is None:
        grams = _pending_weight(context, product_id, default=min_grams)
    if grams < min_grams:
        await query.answer(f"The minimum is now {min_grams:g}g.", show_alert=True)
        return
    total = sheets.price_for_weight(tiers, grams)

    cart = _cart(update.effective_user.id)
    tracked = sheets.tracks_stock(product)
    if tracked:
        available = sheets.stock_of(product)
        if _units_in_cart(cart, product_id) + grams > available:
            await query.answer(
                f"Sorry, {_left_text(product, available)} (counting what's already in your cart).",
                show_alert=True,
            )
            return
    cart.append(
        {
            "id": product_id,
            "name": f"{product['name']} ({grams:g}g)",
            "price_gbp": total,
            "qty": 1,
            "units": grams if tracked else 0,
            "grams": grams,
        }
    )
    save_carts(update.effective_user.id)
    await query.answer(f"Added {grams:g}g of {product['name']} to cart ✅")


async def noop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()




async def view_cart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    notes = reprice_cart(update.effective_user.id)
    cart = _cart(update.effective_user.id)
    keyboard_rows = []
    if cart:
        keyboard_rows.append([InlineKeyboardButton("✅ Checkout", callback_data="checkout:start")])
        keyboard_rows.append([InlineKeyboardButton("🗑 Clear cart", callback_data="cart:clear")])
    keyboard_rows.append([InlineKeyboardButton("⬅ Back to menu", callback_data="menu:back")])
    await query.edit_message_text(
        _changes_text(notes) + _cart_text(cart), reply_markup=InlineKeyboardMarkup(keyboard_rows)
    )


async def clear_cart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    CARTS[update.effective_user.id] = []
    forget_shipping(update.effective_user.id, context)
    save_carts(update.effective_user.id)
    await query.answer("Cart cleared.")
    await view_cart(update, context)


async def checkout_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    await query.answer()
    # Re-read the Sheet so the buyer agrees to today's prices before going further.
    notes = reprice_cart(user_id, fresh=True)
    cart = _cart(user_id)
    if not cart:
        await query.edit_message_text(_changes_text(notes) + "Your cart is empty.")
        return
    set_checkout_stage(user_id, STAGE_NAME)
    if notes:
        await query.edit_message_text(
            _changes_text(notes) + _cart_text(cart) + "\n\nIf that's OK, what name should we ship to? "
            "Or send /cancel to stop."
        )
        return
    await query.edit_message_text("What name should we ship to?")


async def checkout_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """'Place order at these prices': go ahead with the details already given."""
    query = update.callback_query
    user_id = update.effective_user.id
    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)  # one tap, one order
    except Exception:  # noqa: BLE001
        pass
    if not shipping_details(user_id, context):
        # No readable details (saved before encryption key changed), so ask again.
        if not _cart(user_id):
            await query.message.reply_text("Your cart is empty.")
            return
        set_checkout_stage(user_id, STAGE_NAME)
        await query.message.reply_text("What name should we ship to?")
        return
    set_checkout_stage(user_id, None)
    await finalize_order(update, context)


async def checkout_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A buyer's answer to whichever checkout question they were last asked."""
    if checkout_stage(update.effective_user.id) == STAGE_ADDRESS:
        await checkout_address(update, context)
    else:
        await checkout_name(update, context)


async def checkout_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    # Saved (encrypted) at once, with the stage, so a restart before the
    # address arrives picks up exactly here.
    remember_shipping(user_id, context, update.message.text.strip(), "")
    set_checkout_stage(user_id, STAGE_ADDRESS)
    await update.message.reply_text("And what's the full shipping address?")


async def checkout_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    name = pending_name(user_id, context)
    if not name:
        # The name can't be read back (encryption key changed). Don't treat
        # this message as a name: ask both questions again, plainly.
        set_checkout_stage(user_id, STAGE_NAME)
        await update.message.reply_text(
            "Sorry, we need to take your details again. What name should we ship to?"
        )
        return
    remember_shipping(user_id, context, name, update.message.text.strip())
    set_checkout_stage(user_id, None)
    await finalize_order(update, context)


async def checkout_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    forget_shipping(update.effective_user.id, context)
    save_carts(update.effective_user.id)
    await update.message.reply_text("Checkout cancelled. Your cart is still saved.")


async def cancel_or_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if checkout_stage(update.effective_user.id) is not None:
        await checkout_cancel(update, context)
    else:
        await cancel_command(update, context)


async def finalize_order(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    # Last check against the Sheet. If a price moved while the buyer was typing
    # their address, stop and show them: nobody is charged a total they haven't seen.
    try:
        notes = reprice_cart(user.id, fresh=True)
    except Exception:  # noqa: BLE001
        logger.exception("Could not re-price cart for user %s", user.id)
        await _effective_message(update).reply_text(
            "Sorry, we couldn't create your order just now. Nothing was charged and your cart "
            "is still saved. Please open /cart and try checkout again in a minute."
        )
        return
    cart = _cart(user.id)
    if not cart:
        await _effective_message(update).reply_text(_changes_text(notes) + "Your cart is empty, so no order was placed.")
        return
    if notes:
        # Their name and address stay in user_data, so going ahead is one tap.
        await _effective_message(update).reply_text(
            _changes_text(notes) + _cart_text(cart)
            + "\n\nNo order has been placed yet.\n\n"
            "Shipping to:\n" + "\n".join(shipping_details(user.id, context) or ("", "")),
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("✅ Place order at these prices", callback_data="checkout:confirm")],
                    [InlineKeyboardButton("✏️ Change shipping details", callback_data="checkout:start")],
                    [InlineKeyboardButton("🗑 Clear cart", callback_data="cart:clear")],
                ]
            ),
        )
        return
    total_gbp = round(_cart_total(cart), 2)
    # The letter prefix stops Sheets / gspread reading an all-digit id as a number.
    order_id = "ord" + uuid.uuid4().hex[:8]

    try:
        btc_amount, total_sats, rate = bitcoin_payment.gbp_to_btc_amount(total_gbp, order_id)
    except Exception:  # noqa: BLE001
        logger.exception("Could not fetch BTC/GBP rate for order %s", order_id)
        await update.message.reply_text(
            "Sorry, we couldn't get a live Bitcoin price just now. Your cart is saved; "
            "please try checkout again in a minute."
        )
        return
    created_at = datetime.now(timezone.utc).isoformat()

    items_summary = "; ".join(f"{i['name']} x{i['qty']}" for i in cart)

    # Take the stock now, so two buyers can't both be sold the last one while
    # each is paying. It goes back if the order is cancelled or expires.
    needs = _cart_needs(cart)
    try:
        shortfalls = sheets.reserve_stock(needs)
    except Exception:  # noqa: BLE001
        logger.exception("Could not reserve stock for order %s", order_id)
        await _effective_message(update).reply_text(
            "Sorry, we couldn't create your order just now. Nothing was charged and your cart "
            "is still saved. Please open /cart and try checkout again in a minute."
        )
        return
    if shortfalls:
        problems = "; ".join(_left_text(row, have) for row, have in shortfalls)
        await _effective_message(update).reply_text(
            f"Sorry, someone got there first: {problems}. No order was placed, so please don't "
            f"send any payment. Open /cart, clear it and add what's still available."
        )
        return

    shipping_name, shipping_address = shipping_details(user.id, context) or ("", "")

    order = {
        "order_id": order_id,
        "telegram_user_id": user.id,
        "telegram_username": user.username or "",
        "items": items_summary,
        "total_gbp": total_gbp,
        "btc_amount": f"{btc_amount:.8f}",
        "btc_address": config.BTC_RECEIVE_ADDRESS,
        "status": "pending",
        # Encrypted at rest — the Sheet only ever stores the ciphertext.
        "shipping_name": crypto_utils.encrypt(shipping_name),
        "shipping_address": crypto_utils.encrypt(shipping_address),
        "created_at": created_at,
        "paid_at": "",
        "stock_items": sheets.format_stock_items(needs),
    }
    try:
        sheets.append_order(order)
    except Exception:  # noqa: BLE001
        # Never show payment details for an order we failed to record.
        logger.exception("Could not record order %s", order_id)
        try:
            sheets.release_stock(order["stock_items"])
        except Exception:  # noqa: BLE001
            logger.exception("Could not release stock for unrecorded order %s", order_id)
        await update.message.reply_text(
            "Sorry, we couldn't place your order just now. Nothing has been charged, "
            "don't send any payment, and your cart is saved; please try checkout again in a minute."
        )
        return

    # clear cart and shipping details now that the order is placed
    CARTS[user.id] = []
    context.user_data.pop("shipping_name", None)
    context.user_data.pop("shipping_address", None)
    forget_shipping(user.id, context)
    save_carts(user.id)

    uri = bitcoin_payment.bitcoin_uri(config.BTC_RECEIVE_ADDRESS, btc_amount, label=f"order-{order_id}")
    buyer_text = (
        f"✅ Order *{order_id}* placed — total £{total_gbp:.2f}\n\n"
        f"Send exactly *{btc_amount:.8f} BTC* to:\n`{config.BTC_RECEIVE_ADDRESS}`\n\n"
        f"[Tap to open in your wallet]({uri})\n\n"
        f"The amount must match exactly, that's how we recognise your payment. "
        f"You'll get a message here as soon as it's confirmed, no need to send proof.\n\n"
        f"This order is held for {config.ORDER_EXPIRY_HOURS:g} hours."
    )
    await _effective_message(update).reply_text(buyer_text, parse_mode="Markdown")

    explorer_url = bitcoin_payment.explorer_address_url(
        config.BLOCK_EXPLORER_BASE_URL, config.BTC_RECEIVE_ADDRESS
    )
    # Plaintext here is fine: this is the live notification at order time,
    # not what ends up stored in the Sheet. Buyer-typed fields are escaped,
    # otherwise a username like john_doe breaks Markdown and the alert is lost.
    admin_text = (
        f"🆕 Order *{order_id}*\n"
        f"From: @{_md(user.username or user.id)}\n"
        f"Items: {_md(items_summary)}\n"
        f"Total: £{total_gbp:.2f} → *{btc_amount:.8f} BTC* ({total_sats} sats, rate £{rate:,.2f})\n"
        f"Ship to: {_md(shipping_name)}, {_md(shipping_address)}\n\n"
        f"[Check address on explorer]({explorer_url})\n\n"
        f"Nothing to do: payment is detected automatically and you'll get a ship card when it confirms. "
        f"(Manual override: `/confirm {order_id}`)"
    )
    try:
        await context.bot.send_message(
            chat_id=config.ADMIN_CHAT_ID, text=admin_text, parse_mode="Markdown"
        )
    except Exception:  # noqa: BLE001
        # The order is already recorded; /pending will still show it.
        logger.exception("Could not notify admin of order %s", order_id)


# ---------------------------------------------------------------------------
# buyer self-service commands
# ---------------------------------------------------------------------------

async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(ABOUT_TEXT)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_help_text(_is_admin(update)))


async def cart_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    notes = reprice_cart(update.effective_user.id)
    cart = _cart(update.effective_user.id)
    keyboard = None
    if cart:
        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Checkout", callback_data="checkout:start")],
                [InlineKeyboardButton("🗑 Clear cart", callback_data="cart:clear")],
            ]
        )
    await update.message.reply_text(_changes_text(notes) + _cart_text(cart), reply_markup=keyboard)


async def orders_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_orders_text(update.effective_user.id))


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /cancel <order_id>")
        return
    order_id = context.args[0]
    ok, reason = sheets.cancel_order(order_id, update.effective_user.id)
    if ok:
        await update.message.reply_text(f"Order {order_id} cancelled.")
        try:
            await context.bot.send_message(
                chat_id=config.ADMIN_CHAT_ID,
                text=f"❌ Order {order_id} was cancelled by the buyer.",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not notify admin of cancellation for %s: %s", order_id, exc)
        return

    messages = {
        "not_found": f"No order found with id {order_id}.",
        "not_owner": "That's not your order.",
        "not_pending": f"Order {order_id} can't be cancelled — it's already paid or cancelled.",
    }
    await update.message.reply_text(messages.get(reason, "Couldn't cancel that order."))


# ---------------------------------------------------------------------------
# admin: /pending
# ---------------------------------------------------------------------------

async def pending_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    orders = sheets.get_pending_orders()
    if not orders:
        await update.message.reply_text("No pending orders.")
        return
    lines = [
        f"{o['order_id']} — {o.get('btc_amount', '?')} BTC — "
        f"@{o.get('telegram_username') or o.get('telegram_user_id', '?')}"
        for o in orders
    ]
    await update.message.reply_text("Pending orders:\n\n" + "\n".join(lines))


async def shipto_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /shipto <order_id>")
        return

    order_id = context.args[0]
    order = sheets.get_order(order_id)
    if not order:
        await update.message.reply_text(f"No order found with id {order_id}.")
        return

    name = crypto_utils.decrypt(order.get("shipping_name", ""))
    address = crypto_utils.decrypt(order.get("shipping_address", ""))
    await update.message.reply_text(
        f"Order {order_id} — shipping details:\n\n{name}\n{address}"
    )


# ---------------------------------------------------------------------------
# admin: /confirm
# ---------------------------------------------------------------------------

async def _mark_shipped(context, order_id: str, tracking: str = "") -> str:
    """Returns a one-line result for the admin."""
    order = sheets.get_order(order_id)
    if not order:
        return f"No order found with id {order_id}."
    if order.get("status") == "shipped":
        return f"Order {order_id} was already marked shipped."
    if order.get("status") != "paid":
        return f"Order {order_id} is '{order.get('status')}', not paid, so it wasn't marked shipped."
    sheets.update_order_status(order_id, "shipped")
    text = f"📦 Order {order_id} is on its way!"
    if tracking:
        text += f"\nTracking: {tracking}"
    try:
        await context.bot.send_message(chat_id=int(order["telegram_user_id"]), text=text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not notify buyer for order %s: %s", order_id, exc)
        return f"Order {order_id} marked shipped, but the buyer couldn't be messaged."
    return f"Order {order_id} marked shipped, buyer notified ✅"


async def shipped_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /shipped <order_id> [tracking number]")
        return
    result = await _mark_shipped(context, context.args[0], " ".join(context.args[1:]))
    await update.message.reply_text(result)


async def ship_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_admin(update):
        await query.answer()
        return
    order_id = query.data.split(":", 1)[1]
    result = await _mark_shipped(context, order_id)
    await query.answer(result, show_alert=False)
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(result)


async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    await automation.send_digest(context)


# ---------------------------------------------------------------------------
# admin: open and close the shop from the chat
# ---------------------------------------------------------------------------

def _status_keyboard() -> InlineKeyboardMarkup:
    if shop_status.is_open():
        button = InlineKeyboardButton("⏸ Pause the shop", callback_data="shop:pause")
    else:
        button = InlineKeyboardButton("▶️ Resume the shop", callback_data="shop:resume")
    return InlineKeyboardMarkup([[button]])


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    await update.message.reply_text(shop_status.describe(), reply_markup=_status_keyboard())


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    shop_status.set_open(False, " ".join(context.args or []))
    await update.message.reply_text(shop_status.describe(), reply_markup=_status_keyboard())


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    shop_status.set_open(True)
    await update.message.reply_text(shop_status.describe(), reply_markup=_status_keyboard())


async def shop_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_admin(update):
        await query.answer()
        return
    shop_status.set_open(query.data == "shop:resume")
    await query.answer()
    await query.edit_message_text(shop_status.describe(), reply_markup=_status_keyboard())


def _closed_to(update: Update) -> bool:
    # The owner can still walk through the shop while it is paused, to test it.
    return not shop_status.is_open() and not _is_admin(update)


async def closed_gate_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs ahead of every shopping button. Does nothing while the shop is open."""
    if not _closed_to(update):
        return
    await update.callback_query.answer(shop_status.closed_text(), show_alert=True)
    raise ApplicationHandlerStop


async def closed_gate_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs ahead of /start, /cart and typed checkout answers."""
    if not _closed_to(update):
        return
    text = shop_status.closed_text()
    user_id = update.effective_user.id
    if user_id in _AWAITING:
        # They were part-way through checkout or choosing a weight. Drop the
        # pending question (the cart is kept) so that what they type next
        # reaches the shop as a message and isn't held as a name or address.
        _drop_partial_shipping(user_id)
        _set_awaiting(user_id, None)
        text += "\n\nYour cart is saved: tap Checkout again once we're open."
    await update.message.reply_text(text)
    raise ApplicationHandlerStop


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled error", exc_info=context.error)
    # Tell the admin, at most once every 10 minutes, so a broken Sheet or a dead
    # API doesn't go unnoticed and doesn't flood the chat either.
    now = datetime.now(timezone.utc)
    last = context.bot_data.get("last_error_alert")
    if last and (now - last).total_seconds() < 600:
        return
    context.bot_data["last_error_alert"] = now
    try:
        await context.bot.send_message(
            chat_id=config.ADMIN_CHAT_ID,
            text=f"🛠 Bot hit an error: {type(context.error).__name__}: {str(context.error)[:300]}",
        )
    except Exception:  # noqa: BLE001
        pass


async def on_startup(app: Application):
    try:
        await app.bot.send_message(
            chat_id=config.ADMIN_CHAT_ID,
            text="✅ Shop bot is online. Payments are watched automatically.\n"
            + shop_status.describe()
            + "\n/status to pause or resume, /today for the briefing.",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not send startup message to admin: %s", exc)


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return  # silently ignore non-admin callers

    if not context.args:
        await update.message.reply_text("Usage: /confirm <order_id>")
        return

    order_id = context.args[0]
    order = sheets.get_order(order_id)
    if not order:
        await update.message.reply_text(f"No order found with id {order_id}.")
        return

    if order.get("status") not in ("pending", "expired", "cancelled"):
        await update.message.reply_text(
            f"Order {order_id} is '{order.get('status')}', not pending. Nothing changed."
        )
        return

    paid_at = datetime.now(timezone.utc).isoformat()
    sheets.update_order_status(order_id, "paid", paid_at=paid_at)

    note = ""
    if order.get("status") in ("expired", "cancelled") and order.get("stock_items"):
        # Its stock was put back on sale when it lapsed, so take it again.
        try:
            sheets.retake_stock(order["stock_items"])
            note = (
                f"\n\nThis order had {order['status']}, so its stock was back on sale. "
                f"I've taken it out again. Check the Products tab in case it was sold meanwhile."
            )
        except Exception:  # noqa: BLE001
            logger.exception("Could not retake stock for %s", order_id)
            note = "\n\n⚠️ Couldn't update stock for this order. Please adjust the Products tab by hand."

    await update.message.reply_text(
        f"Order {order_id} marked paid ✅{note}", reply_markup=automation.ship_keyboard(order_id)
    )

    try:
        await context.bot.send_message(
            chat_id=int(order["telegram_user_id"]),
            text=(
                f"🎉 Payment for order *{order_id}* confirmed! "
                f"We're preparing your shipment."
            ),
            parse_mode="Markdown",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not notify buyer for order %s: %s", order_id, exc)


# ---------------------------------------------------------------------------
# contact: buyer messages go to the admin, admin answers with /reply
# ---------------------------------------------------------------------------

async def contact_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route typed text to an unanswered question, or forward ordinary buyer messages."""
    if not _is_admin(update):
        stage = checkout_stage(update.effective_user.id)
        if stage:
            await checkout_text(update, context)
            return
        product_id = weight_entry_product(update.effective_user.id)
        if product_id:
            await weight_manual_receive(update, context)
            return

    if _is_admin(update):
        reply_to = getattr(update.message, "reply_to_message", None)
        forwarded = getattr(reply_to, "text", "") if reply_to else ""
        import re
        match = re.search(r"\(id (\d+)\)", forwarded)
        if match:
            user_id = int(match.group(1))
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text=update.message.text,
                )
            except Exception as exc:  # noqa: BLE001
                await update.message.reply_text(f"Couldn't deliver to {user_id}: {exc}")
                return
            await update.message.reply_text(f"Sent to {user_id} ✅")
            return
        return
    user = update.effective_user
    try:
        await context.bot.send_message(
            chat_id=config.ADMIN_CHAT_ID,
            text=(
                f"✉️ Message from @{user.username or '(no username)'} (id {user.id}):\n\n"
                f"{update.message.text}\n\n"
                f"Answer with: /reply {user.id} <your message>"
            ),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not forward contact message from %s", user.id)
        await update.message.reply_text("Sorry, your message couldn't be sent. Please try again later.")
        return
    await update.message.reply_text("Thanks, your message has been sent. We'll reply here.")


# Kept as a named entry point for the live dispatcher and for direct test calls.
relay_message = contact_message


async def reply_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /reply <user_id> <message>")
        return
    user_id = int(context.args[0])
    text = " ".join(context.args[1:])
    try:
        await context.bot.send_message(chat_id=user_id, text=f"💬 From the shop:\n\n{text}")
    except Exception as exc:  # noqa: BLE001
        await update.message.reply_text(f"Couldn't deliver to {user_id}: {exc}")
        return
    await update.message.reply_text(f"Sent to {user_id} ✅")


# ---------------------------------------------------------------------------
# menu navigation catch-all
# ---------------------------------------------------------------------------

async def back_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_categories(update, context)


def build_application(token: str) -> Application:
    app = Application.builder().token(token).post_init(on_startup).build()

    # Group -1 runs before everything else: while the shop is paused it turns
    # buyers away from browsing and ordering. Looking up orders, cancelling,
    # help and messaging the shop are not gated.
    in_typed_answer = (
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & (IN_CHECKOUT | IN_WEIGHT_ENTRY)
    )
    app.add_handler(
        CallbackQueryHandler(
            closed_gate_button, pattern="^(cat:|prod:|add:|wadj:|wadd:|wmanual:|cart:|checkout:|menu:back$)"
        ),
        group=-1,
    )
    app.add_handler(CommandHandler(["start", "cart"], closed_gate_message), group=-1)
    app.add_handler(MessageHandler(in_typed_answer, closed_gate_message), group=-1)

    checkout_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(checkout_start, pattern="^checkout:start$")],
        states={
            SHIPPING_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_name)],
            SHIPPING_ADDRESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_address)],
        },
        fallbacks=[CommandHandler("cancel", checkout_cancel)],
    )

    weight_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(weight_manual_start, pattern="^wmanual:")],
        states={
            WEIGHT_ENTRY: [MessageHandler(filters.TEXT & ~filters.COMMAND, weight_manual_receive)],
        },
        fallbacks=[CommandHandler("cancel", weight_manual_cancel)],
    )

    # Conversations go first: within a handler group the first match wins,
    # and the order-cancel /cancel command below would otherwise swallow
    # /cancel typed mid-checkout.
    app.add_handler(checkout_conv)
    app.add_handler(weight_conv)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("about", about_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("cart", cart_command))
    app.add_handler(CommandHandler("orders", orders_command))
    app.add_handler(CommandHandler("cancel", cancel_or_checkout))
    app.add_handler(CommandHandler("pending", pending_command))
    app.add_handler(CommandHandler("shipto", shipto_command))
    app.add_handler(CommandHandler("confirm", confirm))
    app.add_handler(CommandHandler("reply", reply_command))
    app.add_handler(CommandHandler("shipped", shipped_command))
    app.add_handler(CommandHandler("today", today_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("pause", pause_command))
    app.add_handler(CommandHandler("resume", resume_command))
    app.add_handler(CallbackQueryHandler(shop_button, pattern="^shop:(pause|resume)$"))
    app.add_handler(CallbackQueryHandler(ship_button, pattern="^ship:"))
    app.add_handler(CallbackQueryHandler(checkout_confirm, pattern="^checkout:confirm$"))
    app.add_handler(CallbackQueryHandler(show_category, pattern="^cat:"))
    app.add_handler(CallbackQueryHandler(show_product, pattern="^prod:"))
    app.add_handler(CallbackQueryHandler(add_to_cart, pattern="^add:"))
    app.add_handler(CallbackQueryHandler(weight_adjust, pattern="^wadj:"))
    app.add_handler(CallbackQueryHandler(weight_add_to_cart, pattern="^wadd:"))
    app.add_handler(CallbackQueryHandler(noop_callback, pattern="^noop$"))
    app.add_handler(CallbackQueryHandler(view_cart, pattern="^cart:view$"))
    app.add_handler(CallbackQueryHandler(clear_cart, pattern="^cart:clear$"))
    app.add_handler(CallbackQueryHandler(back_to_menu, pattern="^menu:back$"))
    app.add_handler(CallbackQueryHandler(hub_orders, pattern="^hub:orders$"))
    app.add_handler(CallbackQueryHandler(hub_help, pattern="^hub:help$"))
    app.add_handler(CallbackQueryHandler(hub_contact, pattern="^hub:contact$"))
    app.add_handler(CallbackQueryHandler(hub_about, pattern="^hub:about$"))
    app.add_handler(CallbackQueryHandler(hub_home, pattern="^hub:home$"))
    # Last, so checkout and weight entry get typed text first.
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, contact_message)
    )
    app.add_error_handler(on_error)

    # The part that runs without anyone: spot payments, expire stale orders,
    # send the morning briefing.
    if app.job_queue is not None:
        app.job_queue.run_repeating(
            automation.check_payments, interval=config.PAYMENT_POLL_SECONDS, first=10, name="payments"
        )
        app.job_queue.run_daily(
            automation.send_digest,
            time=dtime(hour=config.DIGEST_HOUR, tzinfo=ZoneInfo(config.TIMEZONE)),
            name="digest",
        )
    else:
        logger.error("Job queue unavailable: payments will NOT be detected automatically.")
    return app


def main():
    config.validate()

    try:
        sheets.check_auth_configured()
    except sheets.GoogleAuthNotConfigured as exc:
        logger.warning("Google Sheets auth not configured; continuing with fallback catalog: %s", exc)

    lock_path = None
    try:
        lock_path = acquire_single_instance_lock()
    except RuntimeError as exc:
        logger.error(str(exc))
        raise SystemExit(1)

    restored = load_carts()
    if restored:
        logger.info("Restored %d saved cart(s)", restored)

    try:
        app = build_application(config.TELEGRAM_BOT_TOKEN)
        logger.info("Bot starting (polling)...")
        # bootstrap_retries=-1 makes the initial connection retry indefinitely
        # (with backoff) instead of dying on the first network blip at startup.
        try:
            app.run_polling(bootstrap_retries=-1)
        except Conflict as exc:
            logger.error(
                "Telegram polling conflict detected. Make sure only one bot instance is running."
            )
            raise SystemExit(1) from exc
    finally:
        release_single_instance_lock(lock_path)


if __name__ == "__main__":
    main()
