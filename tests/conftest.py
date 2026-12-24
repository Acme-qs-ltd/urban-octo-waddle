import pytest

import config
import crypto_utils
import sheets


@pytest.fixture(autouse=True)
def offline_config(monkeypatch, tmp_path):
    """Keep every test away from real credentials, Sheets and Telegram."""
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", str(tmp_path / "no_sa.json"))
    monkeypatch.setattr(config, "GOOGLE_OAUTH_CLIENT_FILE", str(tmp_path / "no_oauth.json"))
    monkeypatch.setattr(config, "SHEET_ENCRYPTION_KEY", "kV0bA4mI6aV2eQ8R3m2yE0cU1oV9bF7xZ6qT5wP4sN8=")
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", "1")
    monkeypatch.setattr(config, "BTC_RECEIVE_ADDRESS", "bc1qsimulatedshopaddress")
    monkeypatch.setattr(crypto_utils, "_fernet", None)
    monkeypatch.setattr(sheets, "_products_cache", None)
    monkeypatch.setattr(sheets, "_products_cache_at", 0.0)
