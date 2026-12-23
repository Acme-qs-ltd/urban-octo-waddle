"""
Google Sheets data layer.

Expected spreadsheet structure (create manually — see README):

Products tab (header row):
    id, name, description, price_gbp, category, image_url, stock, weight_tiers

    weight_tiers is OPTIONAL. Leave it blank for normal single-price items.
    For weight-based items (e.g. tea), fill it in as "grams:price_per_gram"
    pairs separated by semicolons, ascending, e.g.:
        50:0.50;100:0.45;250:0.40;500:0.35;1000:0.30
    price_gbp is ignored for these rows (kept blank or as a fallback display).

Orders tab (header row, bot writes here — create it empty):
    order_id, telegram_user_id, telegram_username, items, total_gbp,
    btc_amount, btc_address, status, shipping_name, shipping_address,
    created_at, paid_at

    shipping_name and shipping_address are stored ENCRYPTED (see crypto_utils.py).
    Use the bot's /shipto <order_id> command to decrypt and view them.
"""

import json
import logging
import os
import time

import gspread
from google.oauth2.service_account import Credentials

import config

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

_client = None
_sheet = None

_FALLBACK_PRODUCTS = [
    {
        "id": "sample-tee",
        "name": "Sample Tee",
        "description": "A placeholder product so the shop menu works while Sheets is unavailable.",
        "price_gbp": "12.00",
        "category": "Apparel",
        "image_url": "",
        "stock": "10",
        "weight_tiers": "",
    },
    {
        "id": "sample-tea",
        "name": "Sample Tea",
        "description": "A weighted product example for the shop menu.",
        "price_gbp": "0.00",
        "category": "Tea",
        "image_url": "",
        "stock": "10",
        "weight_tiers": "50:0.50;100:0.45;250:0.40;500:0.35;1000:0.30",
    },
]


class GoogleAuthNotConfigured(RuntimeError):
    """Raised when neither a service account key nor OAuth client file is set up."""


def check_auth_configured():
    """
    Call this at startup so a missing Google auth setup fails fast with a clear
    message, instead of surfacing as a confusing error the first time a buyer
    browses the menu.
    """
    if config.GOOGLE_SERVICE_ACCOUNT_JSON:
        return

    sa_file = config.GOOGLE_SERVICE_ACCOUNT_FILE
    oauth_client_file = config.GOOGLE_OAUTH_CLIENT_FILE

    has_service_account = bool(sa_file and os.path.exists(sa_file))
    has_oauth_client = bool(oauth_client_file and os.path.exists(oauth_client_file))

    if not has_service_account and not has_oauth_client:
        raise GoogleAuthNotConfigured(
            "No Google Sheets credentials found.\n\n"
            f"Looked for a service account key at '{sa_file}' — not found.\n"
            f"Looked for an OAuth client file at '{oauth_client_file}' — not found.\n\n"
            "Set up ONE of the following:\n"
            f"  1. Service account: save your key as '{sa_file}' next to bot.py.\n"
            f"  2. OAuth (use this if your org blocks service account key creation):\n"
            f"     create a Desktop-app OAuth client in Google Cloud Console, download it,\n"
            f"     and save it as '{oauth_client_file}' next to bot.py.\n"
        )


def _authorize():
    """
    Prefer a service account key if one exists on disk. Otherwise fall back to
    OAuth as your own Google account (opens a browser the first time, then
    reuses a cached token) — useful when an org policy blocks service account
    key creation.
    """
    check_auth_configured()

    # Hosted deployments: the key's JSON pasted into a secret, no file needed.
    if config.GOOGLE_SERVICE_ACCOUNT_JSON:
        info = json.loads(config.GOOGLE_SERVICE_ACCOUNT_JSON)
        return gspread.authorize(Credentials.from_service_account_info(info, scopes=SCOPES))

    sa_file = config.GOOGLE_SERVICE_ACCOUNT_FILE
    if sa_file and os.path.exists(sa_file):
        creds = Credentials.from_service_account_file(sa_file, scopes=SCOPES)
        return gspread.authorize(creds)

    return gspread.oauth(
        scopes=SCOPES,
        credentials_filename=config.GOOGLE_OAUTH_CLIENT_FILE,
        authorized_user_filename=config.GOOGLE_OAUTH_TOKEN_FILE,
    )

ORDER_HEADERS = [
    "order_id", "telegram_user_id", "telegram_username", "items",
    "total_gbp", "btc_amount", "btc_address", "status",
    "shipping_name", "shipping_address", "created_at", "paid_at",
    # What the order took out of stock, as "product_id:units;...", so it can be
    # put back if the order is cancelled or expires. Added to the Sheet's
    # header row automatically the first time an order is written.
    "stock_items",
]


_orders_header_checked = False


def _get_sheet():
    global _client, _sheet
    if _sheet is None:
        _client = _authorize()
        _sheet = _client.open_by_key(config.GOOGLE_SHEET_ID)
    return _sheet


def _products_ws():
    return _get_sheet().worksheet("Products")


def _orders_ws():
    return _get_sheet().worksheet("Orders")


# Products are read on almost every button press. Cache them briefly so a busy
# shop doesn't hit the Sheets API quota (60 reads/min) and so menus stay fast.
PRODUCTS_CACHE_SECONDS = 60
_products_cache = {"at": 0.0, "rows": None}


def _get_products_rows():
    now = time.monotonic()
    if _products_cache["rows"] is not None and now - _products_cache["at"] < PRODUCTS_CACHE_SECONDS:
        return _products_cache["rows"]
    try:
        rows = _products_ws().get_all_records()
    except Exception:
        logger.exception("Could not read Products tab")
        # Serve the last good copy if we have one; only fall back to the
        # sample catalog when Sheets has never worked in this run.
        if _products_cache["rows"] is not None:
            return _products_cache["rows"]
        return list(_FALLBACK_PRODUCTS)
    _products_cache.update(at=now, rows=rows)
    return rows


def refresh_products():
    """Forget the cached Products tab so the next read comes from the Sheet."""
    _products_cache["at"] = float("-inf")


def _get_orders_rows():
    return _orders_ws().get_all_records()


def _to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def stock_of(product: dict) -> float:
    """Units in stock: a count for normal items, grams for by-weight items."""
    try:
        return float(product.get("stock") or 0)
    except (TypeError, ValueError):
        return 0.0


def tracks_stock(product: dict) -> bool:
    """False only for by-weight items when their stock column isn't in grams."""
    return config.WEIGHTED_STOCK_IN_GRAMS or not is_weighted_product(product)


def is_available(product: dict) -> bool:
    stock = stock_of(product)
    if stock <= 0:
        return False
    if is_weighted_product(product) and config.WEIGHTED_STOCK_IN_GRAMS:
        # Less than the smallest sellable amount is as good as sold out.
        return stock >= parse_weight_tiers(product.get("weight_tiers"))[0][0]
    return True


def get_products(category=None):
    """Return in-stock products, optionally filtered by category."""
    rows = _get_products_rows()
    products = []
    for r in rows:
        if not is_available(r):
            continue
        if category and r.get("category") != category:
            continue
        products.append(r)
    return products


def get_categories():
    """Return the distinct categories that currently have in-stock items."""
    rows = _get_products_rows()
    seen = []
    for r in rows:
        cat = r.get("category")
        if is_available(r) and cat and cat not in seen:
            seen.append(cat)
    return seen


def get_product(product_id):
    for r in _get_products_rows():
        if str(r.get("id")) == str(product_id):
            return r
    return None


def parse_weight_tiers(tier_str):
    """
    Parse a 'weight_tiers' cell like '50:0.50;100:0.45;250:0.40;500:0.35;1000:0.30'
    into a sorted list of (threshold_grams, price_per_gram) tuples.
    Returns [] if the string is empty or malformed.
    """
    if not tier_str:
        return []
    tiers = []
    for chunk in str(tier_str).split(";"):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        grams_str, price_str = chunk.split(":", 1)
        try:
            tiers.append((float(grams_str), float(price_str)))
        except ValueError:
            continue
    tiers.sort(key=lambda t: t[0])
    return tiers


def is_weighted_product(product: dict) -> bool:
    return bool(parse_weight_tiers(product.get("weight_tiers")))


def price_for_weight(tiers, grams):
    """
    Given parsed tiers and a target weight in grams, return the total price
    using the best (highest-threshold-met) per-gram rate, rounded to 2dp.
    """
    if not tiers:
        return 0.0
    rate = tiers[0][1]
    for threshold, price_per_gram in tiers:
        if grams >= threshold:
            rate = price_per_gram
    return round(rate * grams, 2)


def append_order(order: dict):
    """Write a new row to the Orders tab. `order` keys should match ORDER_HEADERS."""
    row = [order.get(h, "") for h in ORDER_HEADERS]
    ws = _orders_ws()
    global _orders_header_checked
    if not _orders_header_checked:
        header = ws.row_values(1)
        if len(header) < len(ORDER_HEADERS):
            ws.update_cell(1, len(ORDER_HEADERS), ORDER_HEADERS[-1])
        _orders_header_checked = True
    # RAW keeps ids and BTC amounts exactly as written (USER_ENTERED lets Sheets
    # reinterpret them). Errors propagate: the caller must not tell a buyer to
    # pay for an order that was never recorded.
    ws.append_row(row, value_input_option="RAW")


def get_all_orders():
    return _get_orders_rows()


def get_orders_by_user(user_id):
    return [o for o in get_all_orders() if str(o.get("telegram_user_id")) == str(user_id)]


def get_pending_orders():
    return [o for o in get_all_orders() if o.get("status") == "pending"]


def get_low_stock_products(threshold):
    """Fixed-price items at or below `threshold`; by-weight items with fewer
    than five minimum-size portions left."""
    low = []
    for r in _get_products_rows():
        if is_weighted_product(r):
            if config.WEIGHTED_STOCK_IN_GRAMS:
                min_grams = parse_weight_tiers(r.get("weight_tiers"))[0][0]
                if stock_of(r) < 5 * min_grams:
                    low.append(r)
        elif stock_of(r) <= threshold:
            low.append(r)
    return low


# ---------------------------------------------------------------------------
# stock
# ---------------------------------------------------------------------------

def format_stock_items(needs: dict) -> str:
    return ";".join(f"{pid}:{units:g}" for pid, units in needs.items() if units)


def parse_stock_items(text) -> dict:
    needs = {}
    for chunk in str(text or "").split(";"):
        pid, sep, units = chunk.strip().rpartition(":")
        if not sep:
            continue
        try:
            needs[pid] = needs.get(pid, 0.0) + float(units)
        except ValueError:
            continue
    return needs


def plan_stock_change(rows: list, deltas: dict, strict: bool):
    """
    Work out new stock levels without touching the Sheet.

    `deltas` maps product id to a change in units (negative to take stock).
    Returns (shortfalls, new_levels). With strict=True, any product that can't
    cover its change is listed in shortfalls as (row, available) and nothing
    should be written. With strict=False levels are simply floored at zero.
    """
    by_id = {str(r.get("id")): r for r in rows}
    shortfalls, new_levels = [], {}
    for pid, delta in deltas.items():
        row = by_id.get(str(pid))
        if row is None:
            if strict and delta < 0:
                shortfalls.append(({"id": pid, "name": str(pid)}, 0.0))
            continue
        have = stock_of(row)
        if strict and have + delta < -1e-9:
            shortfalls.append((row, have))
            continue
        level = max(0.0, round(have + delta, 3))
        new_levels[str(pid)] = int(level) if level == int(level) else level
    return shortfalls, new_levels


def adjust_stock(deltas: dict, strict: bool = True) -> list:
    """
    Apply `deltas` to the Products tab in one write. Reads the Sheet fresh
    (not the cache) so the check is against the true level.
    Returns shortfalls; an empty list means the change was applied.
    """
    deltas = {pid: d for pid, d in deltas.items() if d}
    if not deltas:
        return []
    ws = _products_ws()
    values = ws.get_all_values()
    header = values[0]
    id_col, stock_col = header.index("id"), header.index("stock")
    rows, row_numbers = [], {}
    for number, line in enumerate(values[1:], start=2):
        line = line + [""] * (len(header) - len(line))
        rows.append({"id": line[id_col], "stock": line[stock_col], "name": line[header.index("name")]})
        row_numbers.setdefault(str(line[id_col]), number)

    shortfalls, new_levels = plan_stock_change(rows, deltas, strict)
    if shortfalls:
        return shortfalls
    if new_levels:
        ws.batch_update([
            {"range": gspread.utils.rowcol_to_a1(row_numbers[pid], stock_col + 1), "values": [[level]]}
            for pid, level in new_levels.items()
        ])
    _products_cache["rows"] = None  # menus must show the new levels straight away
    return []


def reserve_stock(needs: dict) -> list:
    """Take stock for a new order. Returns shortfalls; empty means reserved."""
    return adjust_stock({pid: -units for pid, units in needs.items()}, strict=True)


def release_stock(stock_items) -> None:
    """Put an order's stock back (cancelled or expired)."""
    adjust_stock(parse_stock_items(stock_items), strict=False)


def retake_stock(stock_items) -> None:
    """Take stock again for an order revived after its stock was released."""
    adjust_stock({pid: -u for pid, u in parse_stock_items(stock_items).items()}, strict=False)


def cancel_order(order_id, user_id):
    """
    Cancel an order if it's still pending and belongs to user_id.
    Returns (success: bool, reason: str) where reason is one of:
    "ok", "not_found", "not_pending", "not_owner".
    """
    order = get_order(order_id)
    if not order:
        return False, "not_found"
    if str(order.get("telegram_user_id")) != str(user_id):
        return False, "not_owner"
    if order.get("status") != "pending":
        return False, "not_pending"
    update_order_status(order_id, "cancelled")
    try:
        release_stock(order.get("stock_items"))
    except Exception:  # noqa: BLE001
        logger.exception("Could not return stock for cancelled order %s", order_id)
    return True, "ok"


def _find_order_row(order_id):
    ws = _orders_ws()
    cell = ws.find(order_id, in_column=1)
    return ws, (cell.row if cell else None)


def get_order(order_id):
    ws, row = _find_order_row(order_id)
    if row is None:
        return None
    values = ws.row_values(row)
    values += [""] * (len(ORDER_HEADERS) - len(values))
    return dict(zip(ORDER_HEADERS, values))


def update_order_status(order_id, status, paid_at=None):
    ws, row = _find_order_row(order_id)
    if row is None:
        return False
    ws.update_cell(row, ORDER_HEADERS.index("status") + 1, status)
    if paid_at:
        ws.update_cell(row, ORDER_HEADERS.index("paid_at") + 1, paid_at)
    return True
