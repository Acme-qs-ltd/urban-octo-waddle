# urban-octo-waddle

Author: Tommy Renyard

A Telegram shop bot. Buyers browse a catalogue held in Google Sheets, build a cart (fixed-price or per-gram items), and pay in Bitcoin to a single address. Each order gets a unique satoshi amount so payments can be matched on-chain. Shipping names and addresses are encrypted before they reach the Sheet.

## Setup

1. Install Python 3.10 or later.
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and fill in every value. Generate the encryption key with:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

4. Create a Google Cloud service account, download its JSON key, save it next to `bot.py` under the name set in `GOOGLE_SERVICE_ACCOUNT_FILE`, and share the Sheet with the service account's email as an Editor. If your organisation blocks service account keys, save a Desktop OAuth client as `client_secret.json` instead; the bot opens a browser to sign in on first run.
5. Run it:

   ```bash
   python bot.py
   ```

   You should see `Bot starting (polling)...`. Leave it running; on a server use a process manager (systemd, tmux, or a Windows scheduled task) so it survives closing the terminal. Only one copy can poll Telegram at a time; the bot refuses to start a second.
6. Open Telegram, find your bot, send `/start`.

Without any Google credentials the bot runs in demo mode with two sample products, useful for testing the menus. Orders cannot be recorded in demo mode.

## Google Sheet layout

**Products** tab, header row:

`id, name, description, price_gbp, category, image_url, stock, weight_tiers`

Leave `weight_tiers` blank for fixed-price items. For per-gram items, list `grams:price_per_gram` pairs separated by semicolons, for example `50:0.50;100:0.45;250:0.40`. The buyer gets the best rate whose threshold they meet. Items with `stock` of 0 are hidden. Edits show up in the bot within 60 seconds.

**Orders** tab, header row (the bot fills this in):

`order_id, telegram_user_id, telegram_username, items, total_gbp, btc_amount, btc_address, status, shipping_name, shipping_address, created_at, paid_at`

## Commands

Buyers: `/start`, `/about`, `/cart`, `/orders`, `/cancel <order_id>`, `/help`. Any other text a buyer types is forwarded to the admin.

Admin (only from `ADMIN_CHAT_ID`):

| Command | Does |
| ------- | ---- |
| `/pending` | Lists orders awaiting payment |
| `/confirm <order_id>` | Marks a pending order paid and tells the buyer |
| `/shipto <order_id>` | Decrypts and shows the shipping details |
| `/reply <user_id> <message>` | Answers a buyer who messaged the shop |

Payment checking is manual: the admin alert links to the block explorer; confirm once the exact amount has arrived.

## Changing the encryption key

Changing `SHEET_ENCRYPTION_KEY` makes existing shipping details unreadable unless they are re-encrypted. Stop the bot, move the current key to `SHEET_ENCRYPTION_KEY_OLD` in `.env`, add a new `SHEET_ENCRYPTION_KEY`, then:

```bash
python rotate_encryption_key.py
```

That is a dry run. If the counts look right:

```bash
python rotate_encryption_key.py apply
```

Check `/shipto` on an old order, delete `SHEET_ENCRYPTION_KEY_OLD`, and restart the bot.

## Development

```bash
pip install -r requirements-dev.txt
```

```bash
python -m pytest
```

Tests run offline; they never touch Telegram, Google or the network. CI runs them on every push.

## Files

| File | Purpose |
| ---- | ------- |
| `bot.py` | Telegram handlers and startup |
| `sheets.py` | Google Sheets reads and writes, weight pricing |
| `bitcoin_payment.py` | GBP to BTC conversion and per-order amount offset |
| `crypto_utils.py` | Encrypts shipping details at rest |
| `config.py` | Loads `.env` |
| `rotate_encryption_key.py` | Re-encrypts stored shipping details under a new key |

## Known limits

Carts are held in memory and are lost on restart. Prices use CoinGecko's live rate at checkout. Sheets calls block the bot briefly, which is fine for a small shop but would need reworking at volume.
