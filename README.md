# urban-octo-waddle

A Telegram shop bot. Products live in a Google Sheet, buyers pay in Bitcoin,
and the bot runs the shop on its own. The owner's job is packing parcels.

## What runs without you

| Step | Who does it |
| --- | --- |
| Browse, cart, checkout, payment instructions | Bot |
| Spotting the payment on-chain and matching it to the order | Bot, every minute |
| Marking the order paid and telling the buyer | Bot |
| Expiring orders nobody paid (24h) | Bot |
| Forwarding customer questions to you | Bot |
| Morning briefing: what to ship, addresses, low stock (08:00) | Bot |
| Packing and posting | **You** |
| Tapping "Mark shipped" (buyer gets tracking) | **You**, one tap |
| Replying to customer questions | **You**, reply to the forwarded message |
| A payment that matches no order (wrong amount, late) | **You**, the bot alerts you |
| Restocking the Products tab | **You** |

Payments are matched by amount: every order gets a unique number of satoshis,
so the buyer must send the exact figure shown.

## Admin commands

- `/today` the briefing on demand
- `/shipped <order_id> [tracking]` mark shipped, notify buyer
- `/pending`, `/confirm <order_id>`, `/shipto <order_id>` manual overrides

## Setup

1. Google Sheet with two tabs:
   - `Products`: `id, name, description, price_gbp, category, image_url, stock, weight_tiers`
   - `Orders`: `order_id, telegram_user_id, telegram_username, items, total_gbp, btc_amount, btc_address, status, shipping_name, shipping_address, created_at, paid_at`
2. Share the Sheet (Editor) with the service account's email.
3. Copy `.env.example` to `.env` and fill it in.
4. `pip install -r requirements.txt` then `python bot.py`.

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

- Carts are held in memory and reset if the bot restarts.
- Stock is not reduced automatically when an order is paid.
- One receive address is reused for every order.
