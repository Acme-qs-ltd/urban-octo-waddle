import bitcoin_payment as bp


def test_offset_is_deterministic_and_in_range():
    a = bp.deterministic_satoshi_offset("abc123")
    assert a == bp.deterministic_satoshi_offset("abc123")
    assert 1 <= a <= bp.MAX_OFFSET_SATS


def test_gbp_to_btc_uses_given_rate_and_adds_offset():
    btc, sats, rate = bp.gbp_to_btc_amount(100.0, "order1", btc_gbp_rate=50_000.0)
    base = 200_000  # £100 at £50k/BTC
    assert rate == 50_000.0
    assert sats == base + bp.deterministic_satoshi_offset("order1")
    assert btc == round(sats / bp.SATS_PER_BTC, 8)


def test_bitcoin_uri():
    assert bp.bitcoin_uri("bc1qx", 0.001, label="order-1") == "bitcoin:bc1qx?amount=0.00100000&label=order-1"
