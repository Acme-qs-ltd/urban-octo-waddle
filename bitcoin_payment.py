"""
Bitcoin payment helpers.

Every order pays the SAME address (config.BTC_RECEIVE_ADDRESS). To tell orders
apart on-chain, we add a small deterministic satoshi offset — derived from the
order_id — on top of the GBP->BTC converted amount. Two different orders will
essentially never collide on the exact same amount.
"""

import hashlib

import requests

COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
SATS_PER_BTC = 100_000_000
MAX_OFFSET_SATS = 999  # keeps the "extra" negligible in GBP terms


MEMPOOL_PRICES_URL = "https://mempool.space/api/v1/prices"


def get_btc_gbp_rate() -> float:
    """CoinGecko first; mempool.space as a fallback when CoinGecko rate-limits."""
    try:
        resp = requests.get(
            COINGECKO_URL, params={"ids": "bitcoin", "vs_currencies": "gbp"}, timeout=10
        )
        resp.raise_for_status()
        return float(resp.json()["bitcoin"]["gbp"])
    except Exception:  # noqa: BLE001
        resp = requests.get(MEMPOOL_PRICES_URL, timeout=10)
        resp.raise_for_status()
        return float(resp.json()["GBP"])


def deterministic_satoshi_offset(order_id: str, max_offset: int = MAX_OFFSET_SATS) -> int:
    """Same order_id always yields the same offset, 1..max_offset."""
    digest = hashlib.sha256(order_id.encode()).hexdigest()
    return (int(digest, 16) % max_offset) + 1


def gbp_to_btc_amount(total_gbp: float, order_id: str, btc_gbp_rate: float = None, taken_sats=()):
    """
    Returns (btc_amount: float rounded to 8dp, total_sats: int, rate_used: float).

    `taken_sats` is the set of amounts already owed by other open orders. The
    amount is nudged up a satoshi at a time until it is unique, because the
    amount is the only thing that ties an on-chain payment to an order.
    """
    rate = btc_gbp_rate or get_btc_gbp_rate()
    base_sats = round((total_gbp / rate) * SATS_PER_BTC)
    offset_sats = deterministic_satoshi_offset(order_id)
    total_sats = base_sats + offset_sats
    taken = set(taken_sats)
    while total_sats in taken:
        total_sats += 1
    btc_amount = round(total_sats / SATS_PER_BTC, 8)
    return btc_amount, total_sats, rate


def bitcoin_uri(address: str, btc_amount: float, label: str = None) -> str:
    uri = f"bitcoin:{address}?amount={btc_amount:.8f}"
    if label:
        uri += f"&label={label}"
    return uri


def explorer_tx_url(base_url: str, txid: str) -> str:
    return f"{base_url.rstrip('/')}/tx/{txid}"


def fetch_address_txs(base_url: str, address: str) -> list:
    """Recent transactions touching `address` (mempool first, then confirmed)."""
    resp = requests.get(f"{base_url.rstrip('/')}/api/address/{address}/txs", timeout=15)
    resp.raise_for_status()
    return resp.json()


def fetch_tip_height(base_url: str) -> int:
    resp = requests.get(f"{base_url.rstrip('/')}/api/blocks/tip/height", timeout=15)
    resp.raise_for_status()
    return int(resp.text)


def explorer_address_url(base_url: str, address: str) -> str:
    return f"{base_url.rstrip('/')}/address/{address}"
