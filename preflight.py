"""
Go-live check. Run this after filling in .env and before starting the bot:

    python preflight.py

It tests every setting the bot depends on against the real services, changes
nothing, and says in plain words what to fix. Exit code 0 means ready.
"""

import os
import sys

import requests

import config

PRODUCT_COLUMNS = ["id", "name", "description", "price_gbp", "category", "image_url", "stock", "weight_tiers"]
results = []


def check(name):
    def wrap(fn):
        try:
            detail = fn()
            results.append((True, name, detail or ""))
        except Exception as exc:  # noqa: BLE001
            results.append((False, name, str(exc)))
        return fn
    return wrap


def fail(message):
    raise RuntimeError(message)


def telegram(method, **params):
    reply = requests.get(
        f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/{method}", params=params, timeout=15
    ).json()
    return reply


@check("Settings present")
def _():
    missing = [n for n in config.REQUIRED if not getattr(config, n)]
    if missing:
        fail(f"Missing in .env: {', '.join(missing)}")


token_ok = False


@check("Telegram bot token")
def _():
    if not config.TELEGRAM_BOT_TOKEN:
        fail("TELEGRAM_BOT_TOKEN is empty.")
    reply = telegram("getMe")
    if not reply.get("ok"):
        fail("Telegram rejected the token. In @BotFather send /token (or /revoke first) "
             "and put the new value in TELEGRAM_BOT_TOKEN.")
    global token_ok
    token_ok = True
    return f"@{reply['result']['username']}"


@check("Only one copy of the bot")
def _():
    if not token_ok:
        fail("Skipped: fix the bot token first.")
    info = telegram("getWebhookInfo")
    if info.get("ok") and info["result"].get("url"):
        fail("A webhook is set on this bot, so polling will not receive messages. "
             "Remove it (BotFather or deleteWebhook) first.")


@check("Admin chat reachable")
def _():
    if not token_ok:
        fail("Skipped: fix the bot token first.")
    reply = telegram("getChat", chat_id=config.ADMIN_CHAT_ID)
    if not reply.get("ok"):
        fail(f"The bot cannot message ADMIN_CHAT_ID ({reply.get('description', 'no reason given')}). "
             "Open the bot in Telegram from your own account and press Start, and check the id "
             "with @userinfobot.")
    chat = reply["result"]
    return chat.get("username") and f"@{chat['username']}" or chat.get("first_name", "")


@check("Encryption key")
def _():
    from cryptography.fernet import Fernet
    try:
        Fernet((config.SHEET_ENCRYPTION_KEY or "").encode())
    except Exception:  # noqa: BLE001
        fail("SHEET_ENCRYPTION_KEY is not a valid key. Keep using your existing key; only "
             "generate a new one for a brand-new shop, or old orders' addresses become unreadable.")


sheet = None


@check("Google Sheet access")
def _():
    global sheet
    import sheets
    try:
        sheet = sheets._get_sheet()
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "invalid_grant" in text or "JWT" in text:
            fail("Google rejected the service account key (revoked or deleted). Create a new key "
                 "for the service account in Google Cloud and replace the key file.")
        if "PERMISSION_DENIED" in text or "403" in text:
            fail("The Sheet is not shared with the service account. Share it, as Editor, with the "
                 "client_email in the key file.")
        if "404" in text or "not found" in text.lower():
            fail("GOOGLE_SHEET_ID does not match a spreadsheet. Copy the long id from the Sheet's URL.")
        fail(f"Could not open the Sheet: {text[:200]}")
    return sheet.title


@check("Sheet tabs and columns")
def _():
    import sheets
    if sheet is None:
        fail("Skipped: fix Google Sheet access first.")
    tabs = [w.title for w in sheet.worksheets()]
    for tab in ("Products", "Orders"):
        if tab not in tabs:
            fail(f"No tab called '{tab}'. Tabs found: {', '.join(tabs)}")
    header = sheet.worksheet("Products").row_values(1)
    missing = [c for c in PRODUCT_COLUMNS if c not in header]
    if missing:
        fail(f"Products tab is missing column(s): {', '.join(missing)}")
    header = sheet.worksheet("Orders").row_values(1)
    expected = sheets.ORDER_HEADERS[:-1]  # the bot adds stock_items itself
    if header[:len(expected)] != expected:
        fail("Orders tab header row must start, in this order, with: " + ", ".join(expected))
    if len(header) > len(expected) and header[len(expected)] != sheets.ORDER_HEADERS[-1]:
        fail(f"Orders column M holds '{header[len(expected)]}'. The bot needs that column for "
             "'stock_items'; move yours further right.")


@check("Products")
def _():
    import sheets
    if sheet is None:
        fail("Skipped: fix Google Sheet access first.")
    rows = sheet.worksheet("Products").get_all_records()
    if not rows:
        fail("The Products tab has no products.")
    problems, on_sale, seen = [], 0, set()
    for number, row in enumerate(rows, start=2):
        label = f"row {number} ({row.get('name') or row.get('id') or 'unnamed'})"
        if not str(row.get("id", "")).strip():
            problems.append(f"{label}: no id")
        elif str(row["id"]) in seen:
            problems.append(f"{label}: id '{row['id']}' is used twice")
        seen.add(str(row.get("id")))
        weighted = sheets.is_weighted_product(row)
        if str(row.get("weight_tiers", "")).strip() and not weighted:
            problems.append(f"{label}: weight_tiers is not in the form 50:0.50;100:0.45")
        if not weighted:
            try:
                if float(row.get("price_gbp")) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                problems.append(f"{label}: price_gbp '{row.get('price_gbp')}' is not a price")
        if not str(row.get("category", "")).strip():
            problems.append(f"{label}: no category, so it will not appear in the menu")
        if sheets.is_available(row):
            on_sale += 1
        elif weighted and config.WEIGHTED_STOCK_IN_GRAMS and sheets.stock_of(row) > 0:
            minimum = sheets.parse_weight_tiers(row["weight_tiers"])[0][0]
            problems.append(
                f"{label}: stock {sheets.stock_of(row):g} is below its smallest portion "
                f"({minimum:g}g), so it shows as sold out. Stock for by-weight items is in grams; "
                f"if yours is not, set WEIGHTED_STOCK_IN_GRAMS=0")
    if problems:
        fail("; ".join(problems[:8]) + (f"; and {len(problems) - 8} more" if len(problems) > 8 else ""))
    if not on_sale:
        fail("No product has stock, so the shop menu will be empty.")
    return f"{on_sale} of {len(rows)} on sale"


@check("Bitcoin address and price feed")
def _():
    import bitcoin_payment
    try:
        bitcoin_payment.fetch_address_txs(config.BLOCK_EXPLORER_BASE_URL, config.BTC_RECEIVE_ADDRESS)
    except Exception:  # noqa: BLE001
        fail("The block explorer does not recognise BTC_RECEIVE_ADDRESS. Check it for typos.")
    rate = bitcoin_payment.get_btc_gbp_rate()
    return f"1 BTC = £{rate:,.0f}"


@check("Storage for carts and payment state")
def _():
    for path in (config.CARTS_FILE, config.STATE_FILE):
        folder = os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(folder) or not os.access(folder, os.W_OK):
            fail(f"Cannot write to {folder}. Carts and payment state must be saved there.")


def main():
    width = max(len(name) for _, name, _ in results)
    for ok, name, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{width}}  {detail}")
    failed = sum(1 for ok, _, _ in results if not ok)
    print()
    print("Ready. Start the bot with: python bot.py" if not failed
          else f"{failed} thing(s) to fix before going live.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
