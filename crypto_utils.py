"""
Encrypts/decrypts sensitive fields (shipping name & address) before they're
written to the Google Sheet, so the data sitting at rest in the spreadsheet
isn't plain text.

This does NOT encrypt Telegram messages themselves — Telegram bots have no
access to end-to-end encrypted "Secret Chats" (a platform limitation, not
something any code change can work around). What this DOES protect: if your
Google Sheet were ever leaked, shared too broadly, or accessed by someone who
shouldn't see it, the shipping data in it is unreadable without the key in
your .env.

Uses Fernet (AES128 in CBC mode + HMAC) via the `cryptography` package.
"""

from cryptography.fernet import Fernet, InvalidToken

import config

_fernet = None


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        if not config.SHEET_ENCRYPTION_KEY:
            raise RuntimeError(
                "SHEET_ENCRYPTION_KEY is not set in .env. "
                "Generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )
        _fernet = Fernet(config.SHEET_ENCRYPTION_KEY.encode())
    return _fernet


def encrypt(plaintext: str) -> str:
    """Encrypt a string for storage. Empty strings stay empty (nothing to protect)."""
    if not plaintext:
        return ""
    token = _get_fernet().encrypt(plaintext.encode())
    return token.decode()


def decrypt(ciphertext: str) -> str:
    """
    Decrypt a string that was encrypted with encrypt().
    Returns a placeholder instead of raising if the value can't be decrypted
    (e.g. it was stored before encryption was turned on, or the key changed).
    """
    if not ciphertext:
        return ""
    try:
        return _get_fernet().decrypt(ciphertext.encode()).decode()
    except (InvalidToken, ValueError):
        return "[unable to decrypt — wrong key or unencrypted legacy value]"


def try_decrypt(ciphertext):
    """Like decrypt(), but returns None when the value can't be read, for
    callers that must never act on a placeholder (e.g. ship to it)."""
    if not ciphertext:
        return None
    try:
        return _get_fernet().decrypt(str(ciphertext).encode()).decode()
    except (InvalidToken, ValueError):
        return None
