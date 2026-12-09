"""A laptop's price is the lowest among its SKUs still on sale (Jack, 2026-12-09)."""
from types import SimpleNamespace

from tests.unit._adapters import _lowest_sku_price
from tests.unit._adapters import price_guide, sku_price
from tests.unit._adapters import weekly_pipeline as wp


def test_gone_and_unpriced_skus_are_ignored():
    # DP7W3PA / DP7W4PA are gone at 5,599; D4QK8PA is on sale at 4,799; one SKU has no price.
    assert sku_price.rule_price(4799, [(5599, True), (5599, True), (4799, False), (None, False)]) == 4799
    # The cheap SKU is the one that is gone: the laptop moves up to the cheapest still on sale.
    assert sku_price.rule_price(4499, [(4499, True), (5399, False), (5399, False)]) == 5399


def test_every_sku_gone_keeps_the_current_price_and_a_sku_back_on_sale_counts_again():
    assert sku_price.rule_price(4799, [(5599, True), (4799, True)]) == 4799
    assert sku_price.rule_price(4799, [(None, False)]) == 4799
    assert sku_price.rule_price(5599, [(5599, True), (4499, False)]) == 4499  # gone_at cleared: counts again


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def exec(self, _query):
        return SimpleNamespace(all=lambda: self.rows)


def _sku(sku, price, gone):
    return SimpleNamespace(sku=sku, price_rm=price, gone_at="then" if gone else None)


def test_processing_a_page_uses_the_rule():
    laptop = SimpleNamespace(id=1, model_code="aero", price_rm=4799.0)
    rows = [_sku("DP7W3PA", 5599, True), _sku("D4QK8PA", 4799, False)]
    # DP7W4PA's page, itself gone, now shows 4,000: it does not pull the price down.
    assert _lowest_sku_price(_Rows(rows + [_sku("DP7W4PA", 5599, True)]), laptop, "DP7W4PA", 4000.0)[0] == 4799
    # The same page on sale at 4,000 does.
    assert _lowest_sku_price(_Rows(rows + [_sku("DP7W4PA", 5599, False)]), laptop, "DP7W4PA", 4000.0)[0] == 4000
    # Every SKU gone, including this one: the laptop keeps its price.
    assert _lowest_sku_price(_Rows([_sku("DP7W3PA", 5599, True), _sku("DP7W4PA", 5599, True)]),
                             laptop, "DP7W4PA", 5000.0)[0] == 4799


def test_stamp_sets_gone_once_and_clears_when_back():
    gone_row, back_row, other = _sku("DP7W3PA", 5599, False), _sku("D4QK8PA", 4799, True), _sku("ZZZZZZZ", 1, False)
    scrape = {"skus_seen": ["DP7W3PA", "D4QK8PA", "ZZZZZZZ"], "discontinued_skus": ["DP7W3PA"], "failed_pages": []}

    class S(_Rows):
        def add(self, _r): pass
        def commit(self): pass

    out = wp.stamp_sku_gone(S([gone_row, back_row, other]), scrape, "now")
    assert gone_row.gone_at == "now" and back_row.gone_at is None and other.gone_at is None
    assert out == {"gone": ["DP7W3PA"], "back_on_sale": ["D4QK8PA"]}


def test_rog_skus_off_their_page_are_gone_unless_another_page_lists_them():
    scrape = {"removed_skus": ["G815L-MS9063W", "G835L-WSA154W"], "skus_seen": ["G835L-WSA154W-X", "G815LR-XYZ"]}
    assert len(wp.rog_gone_skus(scrape)) == 2  # neither is listed by another page
    scrape["skus_seen"].append("G815L-MS9063W")
    assert len(wp.rog_gone_skus(scrape)) == 1  # listed again on another page: not gone


def test_stamp_gone_sets_once_and_clears_when_listed_again():
    gone_row, back_row = _sku("A1", 100, False), _sku("B1", 200, True)

    class S(_Rows):
        def add(self, _r): pass
        def commit(self): pass

    out = wp.stamp_gone(S([gone_row, back_row]), {price_guide.sku_key("A1")}, {price_guide.sku_key("B1")}, "now")
    assert gone_row.gone_at == "now" and back_row.gone_at is None
    assert out == {"gone": ["A1"], "back_on_sale": ["B1"]}
