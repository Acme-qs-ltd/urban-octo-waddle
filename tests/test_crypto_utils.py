import config
import crypto_utils


def test_round_trip():
    token = crypto_utils.encrypt("1 High Street")
    assert token != "1 High Street"
    assert crypto_utils.decrypt(token) == "1 High Street"


def test_empty_stays_empty():
    assert crypto_utils.encrypt("") == ""
    assert crypto_utils.decrypt("") == ""


def test_wrong_key_returns_placeholder(monkeypatch):
    token = crypto_utils.encrypt("secret")
    monkeypatch.setattr(config, "SHEET_ENCRYPTION_KEY", "6Yv3qJ0bWm7sN2pX9dR4tK1hL8cF5gZ0aE3uI6oQ2yM=")
    monkeypatch.setattr(crypto_utils, "_fernet", None)
    assert crypto_utils.decrypt(token).startswith("[unable to decrypt")
