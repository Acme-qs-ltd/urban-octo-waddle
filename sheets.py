"""
Google Sheets data layer.

Expected spreadsheet structure (create manually, see README):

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

import logging
import os
import time

import gspread
from google.oauth2.service_account import Credentials

import config

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Every menu tap reads the Products tab. Caching it briefly keeps the bot well
# inside the Sheets API read quota (60 reads/min/user) when several buyers are
# browsing at once. Stock edits in the Sheet show up within this many seconds.
PRODUCTS_CACHE_SECONDS = 60

_client = None
_sheet = None
_products_cache: list[dict] | None = None
_products_cache_at = float("-inf")  # never read: time.monotonic() can be under a minute after boot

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
        "stock": "400",
        "weight_tiers": "50:0.50;100:0.45;250:0.40;500:0.35;1000:0.30",
    },
]


class GoogleAuthNotConfigured(RuntimeError):
    """Raised when neither a service account key nor OAuth client file is set up."""


def is_auth_configured() -> bool:
    sa_file = config.GOOGLE_SERVICE_ACCOUNT_FILE
    oauth_client_file = config.GOOGLE_OAUTH_CLIENT_FILE
    return bool(
        (sa_file and os.path.exists(sa_file))
        or (oauth_client_file and os.path.exists(oauth_client_file))
    )


def check_auth_configured():
    """
    Call this at startup so a missing Google auth setup fails fast with a clear
    message, instead of surfacing as a confusing error the first time a buyer
    browses the menu.
    """
    sa_file = config.GOOGLE_SERVICE_ACCOUNT_FILE
    oauth_client_file = config.GOOGLE_OAUTH_CLIENT_FILE

    if not is_auth_configured():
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
    "stock_items",
]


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


def _get_products_rows():
    """
    Products from the Sheet, cached for PRODUCTS_CACHE_SECONDS.

    The sample catalogue is only used when no Google credentials exist at all
    (local demo mode). If credentials exist but the Sheet can't be read, buyers
    see an empty shop rather than placeholder items they could pay for.
    """
    global _products_cache, _products_cache_at

    if not is_auth_configured():
        now = time.monotonic()
        if _products_cache is not None and now - _products_cache_at < PRODUCTS_CACHE_SECONDS:
            return _products_cache
        try:
            rows = _products_ws().get_all_records()
            _products_cache, _products_cache_at = rows, time.monotonic()
            return rows
        except Exception:  # noqa: BLE001
            return _products_cache or list(_FALLBACK_PRODUCTS)

    now = time.monotonic()
    if _products_cache is not None and now - _products_cache_at < PRODUCTS_CACHE_SECONDS:
        return _products_cache

    try:
        rows = _products_ws().get_all_records()
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the Products tab")
        # Serve the last good copy if there is one; otherwise show nothing.
        return _products_cache or []

    _products_cache, _products_cache_at = rows, now
    return rows


def _get_orders_rows():
    try:
        return _orders_ws().get_all_records()
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the Orders tab")
        return []


def _to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_products(category=None):
    """Return in-stock products, optionally filtered by category."""
    rows = _get_products_rows()
    products = []
    for r in rows:
        if stock_of(r) <= 0:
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
        if stock_of(r) > 0 and cat and cat not in seen:
            seen.append(cat)
    return seen


def get_product(product_id):
    for r in _get_products_rows():
        if str(r.get("id")) == str(product_id):
            return r
    return None


def refresh_products():
    """Force the next Products read while preserving the last good copy on outage."""
    global _products_cache_at
    _products_cache_at = float("-inf")
    return _get_products_rows()


def _to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def tracks_stock(product: dict) -> bool:
    if not product:
        return False
    if is_weighted_product(product):
        return bool(config.WEIGHTED_STOCK_IN_GRAMS)
    return "stock" in product


def stock_of(product: dict) -> float:
    if not product:
        return 0.0
    stock = _to_float(product.get("stock"))
    if is_weighted_product(product):
        if not config.WEIGHTED_STOCK_IN_GRAMS:
            return max(stock, 0.0)
        tiers = parse_weight_tiers(product.get("weight_tiers"))
        if tiers and stock < tiers[0][0]:
            return 0.0
    return max(stock, 0.0)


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


def parse_stock_items(value):
    if not value:
        return {}
    items = {}
    for chunk in str(value).split(";"):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        product_id, amount = chunk.split(":", 1)
        try:
            items[product_id.strip()] = float(amount)
        except ValueError:
            continue
    return items


def format_stock_items(items):
    if not items:
        return ""
    parts = []
    for product_id, amount in items.items():
        amount = float(amount)
        rendered = f"{amount:g}"
        parts.append(f"{product_id}:{rendered}")
    return ";".join(parts)


def plan_stock_change(rows, deltas, strict=True):
    shortfalls = []
    levels = {}
    row_by_id = {str(row.get("id")): row for row in rows}
    for product_id, delta in deltas.items():
        row = row_by_id.get(str(product_id))
        if not row:
            continue
        current = stock_of(row)
        change = float(delta)
        next_level = max(current + change, 0.0)
        if change < 0 and strict and -change > current:
            shortfalls.append((row, current))
            continue
        levels[str(product_id)] = next_level
    if strict and shortfalls:
        levels = {}
    return shortfalls, levels


def reserve_stock(deltas):
    try:
        ws = _products_ws()
    except GoogleAuthNotConfigured:
        return []
    values = ws.get_all_values()
    if not values:
        return []
    headers = [str(v).strip() for v in values[0]]
    try:
        id_col = headers.index("id")
        stock_col = headers.index("stock")
    except ValueError:
        return []

    rows = []
    for row in values[1:]:
        padded = row + [""] * (len(headers) - len(row))
        record = dict(zip(headers, padded))
        rows.append(record)

    negative_deltas = {product_id: -float(amount) for product_id, amount in deltas.items()}
    shortfalls, levels = plan_stock_change(rows, negative_deltas, strict=True)
    if shortfalls:
        return shortfalls

    updates = []
    for row_number, row in enumerate(values[1:], start=2):
        padded = row + [""] * (len(headers) - len(row))
        product_id = str(padded[id_col])
        if product_id not in levels:
            continue
        value = levels[product_id]
        rendered = int(value) if value.is_integer() else value
        updates.append({
            "range": f"{_column_letter(stock_col + 1)}{row_number}",
            "values": [[rendered]],
        })
        padded[stock_col] = rendered
        values[row_number - 1] = padded

    if updates:
        ws.batch_update(updates)
    return []


def release_stock(stock_items):
    deltas = {product_id: amount for product_id, amount in parse_stock_items(stock_items).items()}
    if not deltas:
        return
    ws = _products_ws()
    values = ws.get_all_values()
    if not values:
        return
    headers = [str(v).strip() for v in values[0]]
    try:
        id_col = headers.index("id")
        stock_col = headers.index("stock")
    except ValueError:
        return
    rows = []
    for row in values[1:]:
        padded = row + [""] * (len(headers) - len(row))
        rows.append(dict(zip(headers, padded)))
    shortfalls, levels = plan_stock_change(
        rows,
        {product_id: amount for product_id, amount in deltas.items()},
        strict=False,
    )
    updates = []
    for row_number, row in enumerate(values[1:], start=2):
        padded = row + [""] * (len(headers) - len(row))
        product_id = str(padded[id_col])
        if product_id not in levels:
            continue
        value = levels[product_id]
        rendered = int(value) if value.is_integer() else value
        updates.append({
            "range": f"{_column_letter(stock_col + 1)}{row_number}",
            "values": [[rendered]],
        })
    if updates:
        ws.batch_update(updates)


def retake_stock(stock_items):
    deltas = parse_stock_items(stock_items)
    return reserve_stock(deltas)


def _column_letter(column_number):
    result = ""
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def append_order(order: dict):
    """
    Write a new row to the Orders tab. `order` keys should match ORDER_HEADERS.

    Raises on failure: the caller must not show payment instructions for an
    order that was never recorded.

    RAW stops Sheets reinterpreting values. With USER_ENTERED an order id such
    as "0123456789" or "12e4567890" was turned into a number, after which
    /confirm and /cancel could no longer find the order.
    """
    ws = _orders_ws()
    try:
        values = ws.get_all_values()
    except AttributeError:
        values = []
    headers = [str(v).strip() for v in values[0]] if values else []

    for column_number, header in enumerate(ORDER_HEADERS, start=1):
        if header not in headers:
            headers.append(header)
            if hasattr(ws, "update_cell"):
                ws.update_cell(1, len(headers), header)

    row = [order.get(h, "") for h in ORDER_HEADERS]
    ws.append_row(row, value_input_option="RAW")


def get_all_orders():
    return _get_orders_rows()


def get_orders_by_user(user_id):
    return [o for o in get_all_orders() if str(o.get("telegram_user_id")) == str(user_id)]


def get_pending_orders():
    return [o for o in get_all_orders() if o.get("status") == "pending"]


def get_low_stock_products(threshold):
    low = []
    threshold = max(_to_float(threshold, 0.0), 0.0)
    for product in _get_products_rows():
        if tracks_stock(product) and stock_of(product) <= threshold:
            low.append(product)
    return low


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
    if order.get("stock_items"):
        release_stock(order["stock_items"])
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
    try:
        headers = ws.row_values(1)
    except AttributeError:
        headers = ORDER_HEADERS
    if not headers:
        headers = ORDER_HEADERS
    headers += [""] * (len(values) - len(headers))
    values += [""] * (len(headers) - len(values))
    return dict(zip(headers, values))


def update_order_status(order_id, status, paid_at=None):
    ws, row = _find_order_row(order_id)
    if row is None:
        return False
    ws.update_cell(row, ORDER_HEADERS.index("status") + 1, status)
    if paid_at:
        ws.update_cell(row, ORDER_HEADERS.index("paid_at") + 1, paid_at)
    return True
