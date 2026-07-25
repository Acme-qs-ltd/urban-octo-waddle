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

# Fallback: OAuth as your own Google account — no service-account key needed.
# Used automatically if GOOGLE_SERVICE_ACCOUNT_FILE doesn't exist on disk.
GOOGLE_OAUTH_CLIENT_FILE = os.getenv("GOOGLE_OAUTH_CLIENT_FILE", "client_secret.json")
GOOGLE_OAUTH_TOKEN_FILE = os.getenv("GOOGLE_OAUTH_TOKEN_FILE", "authorized_user.json")

# Encrypts shipping name/address before they're written to the Sheet.
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
SHEET_ENCRYPTION_KEY = os.getenv("SHEET_ENCRYPTION_KEY")

REQUIRED = ["TELEGRAM_BOT_TOKEN", "BTC_RECEIVE_ADDRESS", "ADMIN_CHAT_ID", "GOOGLE_SHEET_ID", "SHEET_ENCRYPTION_KEY"]


def validate():
    """Raise a clear error if any required .env value is missing."""
    missing = [name for name in REQUIRED if not globals().get(name)]
    if missing:
        raise RuntimeError(
            f"Missing required .env values: {', '.join(missing)}. "
            f"Copy .env.example to .env and fill them in."
        )
