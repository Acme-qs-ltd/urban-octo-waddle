import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.ext import CommandHandler, ConversationHandler, MessageHandler

import bitcoin_payment
import bot
import sheets


def _handlers():
    return bot.build_application("123456:TEST-token-not-real").handlers[0]


def test_conversations_registered_before_order_cancel_command():
    handlers = _handlers()
    first_cancel = next(
        i for i, h in enumerate(handlers) if isinstance(h, CommandHandler) and "cancel" in h.commands
    )
    conv_positions = [i for i, h in enumerate(handlers) if isinstance(h, ConversationHandler)]
    assert len(conv_positions) == 2
    assert all(i < first_cancel for i in conv_positions)


def test_contact_text_handler_is_last():
    last = _handlers()[-1]
    assert isinstance(last, MessageHandler) and last.callback is bot.contact_message


def _fake_order_context(username="john_doe"):
    user = SimpleNamespace(id=42, username=username)
    update = SimpleNamespace(effective_user=user, message=SimpleNamespace(reply_text=AsyncMock()))
    context = SimpleNamespace(
        user_data={"shipping_name": "A_B", "shipping_address": "1 High St"},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    bot.CARTS[user.id] = [{"id": "1", "name": "Tea", "price_gbp": 5.0, "qty": 2}]
    return update, context


def test_failed_sheet_write_shows_no_payment_details(monkeypatch):
    monkeypatch.setattr(bitcoin_payment, "gbp_to_btc_amount", lambda *a: (0.0002, 20000, 50000.0))

    def fail(order):
        raise RuntimeError("Sheets down")

    monkeypatch.setattr(sheets, "append_order", fail)
    update, context = _fake_order_context()

    asyncio.run(bot.finalize_order(update, context))

    reply = update.message.reply_text.call_args.args[0]
    assert "couldn't place your order" in reply
    assert "BTC" not in reply
    assert bot.CARTS[42]  # cart kept for retry
    context.bot.send_message.assert_not_called()


def test_admin_alert_escapes_buyer_text(monkeypatch):
    monkeypatch.setattr(bitcoin_payment, "gbp_to_btc_amount", lambda *a: (0.0002, 20000, 50000.0))
    stored = []
    monkeypatch.setattr(sheets, "append_order", stored.append)
    update, context = _fake_order_context(username="john_doe")

    asyncio.run(bot.finalize_order(update, context))

    assert stored and stored[0]["shipping_name"] != "A_B"  # encrypted at rest
    admin_text = context.bot.send_message.call_args.kwargs["text"]
    assert "@john\\_doe" in admin_text
    assert "A\\_B" in admin_text
    assert bot.CARTS[42] == []
    assert "shipping_name" not in context.user_data
