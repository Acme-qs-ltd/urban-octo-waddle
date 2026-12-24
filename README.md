# urban-octo-waddle

A Telegram shop bot. Products live in a Google Sheet, buyers pay in Bitcoin,
and the bot runs the shop on its own. The owner's job is packing parcels.

## What runs without you

| Step | Who does it |
| --- | --- |
| Browse, cart, checkout, payment instructions | Bot |
| Spotting the payment on-chain and matching it to the order | Bot, every minute |
| Marking the order paid and telling the buyer | Bot |
| Taking stock when an order is placed; sold-out items leave the menu | Bot |
| Expiring orders nobody paid (24h) and putting their stock back | Bot |
| Forwarding customer questions to you | Bot |
| Morning briefing: what to ship, addresses, low stock (08:00) | Bot |
| Packing and posting | **You** |
| Tapping "Mark shipped" (buyer gets tracking) | **You**, one tap |
| Replying to customer questions | **You**, reply to the forwarded message |
| A payment that matches no order (wrong amount, late) | **You**, the bot alerts you |
| Restocking the Products tab | **You** |

Payments are matched by amount: every order gets a unique number of satoshis,
so the buyer must send the exact figure shown.

## Stock

The `stock` column is a count for fixed-price products and **grams** for
by-weight products (ones with `weight_tiers`). Stock is taken the moment an
order is placed, so the last item can't be sold twice while someone is paying,
and returned if the order is cancelled or expires. Buyers can't add more to
their cart than is left. If your by-weight `stock` column is not in grams,
set `WEIGHTED_STOCK_IN_GRAMS=0` and those items are left alone.

The `Orders` tab gains a 13th column, `stock_items`; the bot adds the header
itself on the first order.

## Carts and prices

Baskets are saved to `carts.json` on every change and restored on startup, so
a restart or redeploy doesn't empty them. A basket untouched for 7 days is
dropped. With Docker both this file and the payment state live in the `/data`
volume, so keep that volume when you redeploy.

The Sheet is the price list. A cart is re-priced from it whenever the buyer
opens the cart and again at checkout, and the buyer is shown any change
(`Logo Tee: £18.00 → £20.00`) before an order is placed. If a price moves
while they are typing their address, no order is placed until they have seen
the new total; their name and address are kept, so going ahead is one tap.

Those details are saved with the cart, encrypted with `SHEET_ENCRYPTION_KEY`
like the Sheet, so they also survive a restart. They are deleted as soon as
the order is placed or the cart is cleared, and expire with an abandoned cart.

A checkout that is half-finished when the bot restarts carries on: the buyer
answers the question still on their screen (name or address) and is not asked
anything twice. A checkout question left unanswered for 60 minutes lapses, so
a message sent later is treated as a message to the shop, not as a name.

"Enter Quantity Manually" on a by-weight product works the same way: if the
bot restarts after asking how many grams, the buyer's number is still taken
as grams. The weight buttons carry their own quantity, so "Add to Cart: 150g"
adds 150g whenever it is tapped. Items you delete from the Sheet, or leave without a price, are
removed from carts with a note to the buyer.

## Admin commands

- `/today` the briefing on demand
- `/shipped <order_id> [tracking]` mark shipped, notify buyer
- `/pending`, `/confirm <order_id>`, `/shipto <order_id>` manual overrides
- `/status`, `/pause [message]`, `/resume` open and close the shop (next section)

## Start and stop it from your phone or your desktop

**Phone, tablet or any computer: Telegram.** The bot's chat is the remote
control, so there is nothing extra to install. From the admin account:

- `/pause Back on Monday.` stops new orders. Buyers who try to browse, add to
  cart or check out are told the shop is closed, with your message.
- `/resume` opens it again.
- `/status` shows which it is, with a one-tap Pause or Resume button.

While paused the bot stays online on purpose: payments for orders already
placed are still detected, buyers can still see and cancel their orders and
message you, and carts are kept. The setting survives a restart.

**Desktop: the control panel.** On the computer the bot runs on:

    python desktop_app.py

A window opens in your browser with Start bot, Stop bot, Pause shop, Resume
shop, the go-live check and the live log. Start and Stop turn the bot program
itself on and off on that computer; Pause and Resume are the same switch as
the Telegram commands, and each shows what the other did. The panel listens
on that computer only (`127.0.0.1`) and is not reachable from the network.

Fully stopping the program can only be undone from that computer: a stopped
bot cannot hear a "start" message. For day-to-day closing, use Pause.

## Setup

1. Google Sheet with two tabs:
   - `Products`: `id, name, description, price_gbp, category, image_url, stock, weight_tiers`
   - `Orders`: `order_id, telegram_user_id, telegram_username, items, total_gbp, btc_amount, btc_address, status, shipping_name, shipping_address, created_at, paid_at, stock_items`
2. Share the Sheet (Editor) with the service account's email.
3. Copy `.env.example` to `.env` and fill it in.
4. `pip install -r requirements.txt`
5. `python preflight.py` checks every setting against Telegram, Google and the
   blockchain, changes nothing, and tells you what to fix.
6. `python bot.py`

The bot messages you "Shop bot is online" when it starts.

## Keeping it on 24/7

It must run somewhere that is always on. Run exactly one copy.

    docker build -t shop-bot .
    docker run -d --restart=always --env-file .env -v shop-bot-data:/data shop-bot

Any small VPS or a "background worker" on a hosting service does the job.
Set the `.env` values as the host's secrets rather than committing them.

## Try it without real money

    python simulate.py        # a full day, printed message by message
    python -m pytest tests    # the same flows as checks

## Known limits

- Edit stock in the Sheet whenever you like; the bot reads the live figure at checkout.
- One receive address is reused for every order.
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
| `/shipped <order_id> [tracking]` | Marks a paid order shipped and tells the buyer |
| `/today` | Sends the daily briefing now |
| `/status`, `/pause [message]`, `/resume` | Shows, closes and reopens the shop for new orders |

Payments are detected automatically; `/confirm` is the manual override for one the bot could not match.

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
| `automation.py` | Payment detection, order expiry, daily briefing |
| `shop_status.py` | The open/paused switch |
| `desktop_app.py` | Desktop control panel: start, stop, pause, resume |
| `preflight.py` | Go-live check of every setting |
| `rotate_encryption_key.py` | Re-encrypts stored shipping details under a new key |

## Known limits

Carts are held in memory and are lost on restart. Prices use CoinGecko's live rate at checkout. Sheets calls block the bot briefly, which is fine for a small shop but would need reworking at volume.
