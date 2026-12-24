import os
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BTC_RECEIVE_ADDRESS = os.getenv("BTC_RECEIVE_ADDRESS")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")
BLOCK_EXPLORER_BASE_URL = os.getenv("BLOCK_EXPLORER_BASE_URL", "https://mempool.space")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")

# Preferred: a service account key (requires org permission to create).
GOOGLE_SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account1.json")

# Alternative for hosted deployments: the whole key JSON in one secret variable.
GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")

# Fallback: OAuth as your own Google account — no service-account key needed.
# Used automatically if GOOGLE_SERVICE_ACCOUNT_FILE doesn't exist on disk.
GOOGLE_OAUTH_CLIENT_FILE = os.getenv("GOOGLE_OAUTH_CLIENT_FILE", "client_secret.json")
GOOGLE_OAUTH_TOKEN_FILE = os.getenv("GOOGLE_OAUTH_TOKEN_FILE", "authorized_user.json")

# Encrypts shipping name/address before they're written to the Sheet.
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
SHEET_ENCRYPTION_KEY = os.getenv("SHEET_ENCRYPTION_KEY")

# --- Automation (all optional; defaults are sensible) ---------------------
# How often to look for incoming payments on-chain.
PAYMENT_POLL_SECONDS = int(os.getenv("PAYMENT_POLL_SECONDS", "60"))
# Confirmations required before an order is marked paid.
PAYMENT_MIN_CONFIRMATIONS = int(os.getenv("PAYMENT_MIN_CONFIRMATIONS", "1"))
# Unpaid orders are expired after this many hours.
ORDER_EXPIRY_HOURS = float(os.getenv("ORDER_EXPIRY_HOURS", "24"))
# Daily admin briefing: local hour (0-23) and timezone.
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "8"))
TIMEZONE = os.getenv("TIMEZONE", "Europe/London")
# Products at or below this stock level are flagged in the briefing.
LOW_STOCK_THRESHOLD = int(os.getenv("LOW_STOCK_THRESHOLD", "3"))
# By-weight products: is their `stock` column in grams? Leave on to have stock
# reduced by the grams sold. Set to 0 if that column is not grams; by-weight
# items are then never reduced or checked.
WEIGHTED_STOCK_IN_GRAMS = os.getenv("WEIGHTED_STOCK_IN_GRAMS", "1").lower() not in ("0", "false", "no")
# Small local file remembering which transactions have been handled.
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")
# Where baskets are kept so they survive a restart, and how long an untouched
# basket is kept before it is dropped.
CARTS_FILE = os.getenv("CARTS_FILE", "carts.json")
# Whether the shop is taking new orders (set with /pause and /resume, or the desktop app).
# Defaults to sitting next to the carts file.
SHOP_STATUS_FILE = os.getenv("SHOP_STATUS_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(CARTS_FILE)), "shop_status.json"
)
# A question the bot asked (name, address, grams) lapses if left unanswered
# this long. The cart is kept.
CHECKOUT_TIMEOUT_MINUTES = float(os.getenv("CHECKOUT_TIMEOUT_MINUTES", "60"))
CART_TTL_DAYS = float(os.getenv("CART_TTL_DAYS", "7"))

REQUIRED = ["TELEGRAM_BOT_TOKEN", "BTC_RECEIVE_ADDRESS", "ADMIN_CHAT_ID", "GOOGLE_SHEET_ID", "SHEET_ENCRYPTION_KEY"]


def validate():
    """Raise a clear error if any required .env value is missing."""
    missing = [name for name in REQUIRED if not globals().get(name)]
    if missing:
        raise RuntimeError(
            f"Missing required .env values: {', '.join(missing)}. "
            f"Copy .env.example to .env and fill them in."
        )
