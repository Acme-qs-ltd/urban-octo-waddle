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
