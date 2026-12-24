"""
Whether the shop is taking new orders.

Kept in a small file, not in memory, so it survives a restart and so the
desktop app and the bot (separate programs) agree on it. Pausing stops new
orders only: payments for orders already placed are still detected.
"""

import json
import logging
import os
from datetime import datetime, timezone

import config

logger = logging.getLogger(__name__)


def _path() -> str:
    return config.SHOP_STATUS_FILE


def read() -> dict:
    """{'open': bool, 'since': ISO time or '', 'note': str}. Open if never set or unreadable."""
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("open"), bool):
            return {
                "open": data["open"],
                "since": str(data.get("since") or ""),
                "note": str(data.get("note") or ""),
            }
    except (OSError, ValueError) as exc:
        # No file yet, or a damaged one: the shop stays open; only /pause closes it.
        if not isinstance(exc, FileNotFoundError):
            logger.warning("Could not read %s, treating the shop as open: %s", _path(), exc)
    return {"open": True, "since": "", "note": ""}


def is_open() -> bool:
    return read()["open"]


def set_open(open_: bool, note: str = "") -> dict:
    status = {
        "open": bool(open_),
        "since": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "note": "" if open_ else note.strip()[:300],
    }
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(status, fh)
    os.replace(tmp, _path())
    return status


def describe() -> str:
    """One line for the owner."""
    status = read()
    if status["open"]:
        return "🟢 Shop is OPEN: taking orders."
    line = "⏸ Shop is PAUSED: no new orders. Payments for existing orders are still watched."
    if status["note"]:
        line += f"\nBuyers are told: {status['note']}"
    return line


def closed_text() -> str:
    """What a buyer sees while the shop is paused."""
    note = read()["note"]
    text = "The shop isn't taking new orders right now."
    if note:
        text += f" {note}"
    return text + (
        "\n\nOrders already placed are still being handled: /orders shows yours. "
        "You can message us here any time."
    )
