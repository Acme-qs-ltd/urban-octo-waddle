import pytest

import config
import sheets


def test_parse_weight_tiers_sorts_and_skips_bad_chunks():
    assert sheets.parse_weight_tiers("100:0.45; junk ;50:0.50;x:y") == [(50.0, 0.5), (100.0, 0.45)]
    assert sheets.parse_weight_tiers("") == []


def test_price_for_weight_uses_best_tier_met():
    tiers = sheets.parse_weight_tiers("50:0.50;100:0.45;250:0.40")
    assert sheets.price_for_weight(tiers, 50) == 25.0
    assert sheets.price_for_weight(tiers, 99) == 49.5
    assert sheets.price_for_weight(tiers, 100) == 45.0
    assert sheets.price_for_weight(tiers, 300) == 120.0


def test_fallback_catalogue_only_without_credentials():
    assert sheets.get_categories() == ["Apparel", "Tea"]


def test_no_placeholder_products_when_sheet_errors(monkeypatch, tmp_path):
    creds = tmp_path / "sa.json"
    creds.write_text("{}")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", str(creds))

    def boom():
        raise RuntimeError("Sheets down")

    monkeypatch.setattr(sheets, "_products_ws", boom)
    assert sheets.get_products() == []


def test_products_are_cached(monkeypatch, tmp_path):
    creds = tmp_path / "sa.json"
    creds.write_text("{}")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", str(creds))
    calls = []

    class FakeWS:
        def get_all_records(self):
            calls.append(1)
            return [{"id": "1", "name": "Tea", "category": "Tea", "stock": 5, "price_gbp": 3}]

    monkeypatch.setattr(sheets, "_products_ws", lambda: FakeWS())
    sheets.get_products()
    sheets.get_categories()
    sheets.get_product("1")
    assert len(calls) == 1


def test_refresh_products_invalidates_cache_before_uptime_reaches_cache_ttl(monkeypatch, tmp_path):
    creds = tmp_path / "sa.json"
    creds.write_text("{}")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", str(creds))
    rows = [{"id": "1", "name": "Tea", "stock": 5, "price_gbp": 3}]
    calls = []

    class FakeWS:
        def get_all_records(self):
            calls.append(1)
            return [dict(row) for row in rows]

    monkeypatch.setattr(sheets, "_products_ws", lambda: FakeWS())
    monkeypatch.setattr(sheets.time, "monotonic", lambda: 5.0)

    assert sheets.get_product("1")["price_gbp"] == 3
    rows[0]["price_gbp"] = 4
    assert sheets.get_product("1")["price_gbp"] == 3
    assert sheets.refresh_products()[0]["price_gbp"] == 4
    assert len(calls) == 2


def test_append_order_writes_raw_and_raises_on_failure(monkeypatch):
    captured = {}

    class FakeWS:
        def append_row(self, row, value_input_option):
            captured["row"], captured["opt"] = row, value_input_option

    monkeypatch.setattr(sheets, "_orders_ws", lambda: FakeWS())
    sheets.append_order({"order_id": "0123456789", "status": "pending"})
    assert captured["opt"] == "RAW"
    assert captured["row"][0] == "0123456789"

    class BrokenWS:
        def append_row(self, *a, **k):
            raise RuntimeError("quota")

    monkeypatch.setattr(sheets, "_orders_ws", lambda: BrokenWS())
    with pytest.raises(RuntimeError):
        sheets.append_order({"order_id": "x"})


def test_refresh_forces_a_reread_even_just_after_the_machine_booted(monkeypatch):
    """time.monotonic() counts from boot, so 'reset the cache time to 0' is not 'expired'."""
    reads = []

    class Products:
        def get_all_records(self):
            reads.append(1)
            return [{"id": "tee", "price_gbp": str(len(reads))}]

    class Sheet:
        def worksheet(self, name):
            return Products()

    monkeypatch.setattr(sheets.time, "monotonic", lambda: 12.0)   # 12 seconds after boot
    monkeypatch.setattr(sheets, "_get_sheet", Sheet)
    assert sheets.get_product("tee")["price_gbp"] == "1"
    assert sheets.get_product("tee")["price_gbp"] == "1"          # cached
    sheets.refresh_products()
    assert sheets.get_product("tee")["price_gbp"] == "2"
