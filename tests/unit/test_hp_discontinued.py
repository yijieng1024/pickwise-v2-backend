"""The weekly run's HP discontinued rule (Jack, 2026-12-09)."""
from tests.unit._adapters import pipeline_summary
from tests.unit._adapters import weekly_pipeline as wp

build_summary, discontinued_laptops, hp_gone_skus = (
    pipeline_summary.build_summary, wp.discontinued_laptops, wp.hp_gone_skus)


def _laptop(code, *skus):
    return {"laptop_id": code, "model_code": code, "product_name": code, "skus": list(skus)}


def test_gone_skus_are_marker_pages_and_laptops_tablets_redirects_only():
    scrape = {
        "skus_seen": ["DP7W3PA", "D4QK8PA", "BV5X9PT"],
        "discontinued_skus": ["DP7W3PA"],
        "failed_pages": [
            {"url": "https://www.hp.com/my-en/shop/hp-laptop-14-em0289au-dj6m3pa.html",
             "error": "Redirected to https://www.hp.com/my-en/shop/laptops-tablets.html"},
            {"url": "https://www.hp.com/my-en/shop/hp-probook-4-g1i-bv5x9pt-2.html",
             "error": "Redirected to https://www.hp.com/my-en/shop/laptops-tablets.html"},
            {"url": "https://www.hp.com/my-en/shop/hp-laptop-x-aaaaaaa.html", "error": "HTTP 500 from it"},
        ],
    }
    # BV5X9PT's other page loaded live, so the redirect of its -2 page does not make it gone.
    assert hp_gone_skus(scrape) == {"DP7W3PA", "DJ6M3PA"}


def test_a_laptop_with_one_sku_on_sale_stays_active():
    gone = {"DP7W3PA", "DP7W4PA", "DN6Z4PA"}
    laptops = [_laptop("aero", "DP7W3PA", "DP7W4PA", "D4QK8PA"), _laptop("om3", "DN6Z4PA"), _laptop("none")]
    changed, kept = discontinued_laptops(laptops, gone)
    assert [l["model_code"] for l in changed] == ["om3"]
    assert [(l["model_code"], l["discontinued_skus"]) for l in kept] == [("aero", ["DP7W3PA", "DP7W4PA"])]


class _Session:
    """Just enough Session for the mark_* writers: get() by id, add(), commit()."""
    def __init__(self, *laptops):
        self.rows = {l.id: l for l in laptops}
        self.commits = 0

    def get(self, _model, key):
        return self.rows.get(str(key))

    def add(self, _row):
        pass

    def commit(self):
        self.commits += 1


def _row(id_, status, by=None):
    from types import SimpleNamespace
    return SimpleNamespace(id=id_, status=status, discontinued_by=by, go_live_held=False, go_live_failures=["x"])


UUID_A, UUID_B = "00000000-0000-0000-0000-00000000000a", "00000000-0000-0000-0000-00000000000b"


def test_a_sku_back_on_sale_sends_only_the_rules_own_laptop_to_the_go_live_check():
    live = wp.hp_live_skus({"skus_seen": ["DP7W3PA", "D4QK8PA"], "discontinued_skus": ["DP7W3PA"]})
    assert live == {"D4QK8PA"}
    laptops = [_laptop(UUID_A, "D4QK8PA", "DP7W3PA"), _laptop(UUID_B, "DP7W3PA")]
    back = wp.reactivated_laptops(laptops, live)
    assert [l["laptop_id"] for l in back] == [UUID_A]  # B has no SKU on sale

    by_rule, by_hand = _row(UUID_A, "discontinued", wp.HP_RULE), _row(UUID_B, "discontinued")
    wp.mark_reactivated(_Session(by_rule, by_hand), [_laptop(UUID_A), _laptop(UUID_B)])
    # Back through the go-live check, not straight to active, and the marker is spent.
    assert (by_rule.status, by_rule.go_live_held, by_rule.go_live_failures, by_rule.discontinued_by) == ("inactive", True, None, None)
    # Discontinued by hand: never touched, even if a caller names it.
    assert (by_hand.status, by_hand.go_live_held) == ("discontinued", False)


def test_the_rule_records_that_it_discontinued_a_laptop_and_only_from_active():
    active, suspended = _row(UUID_A, "active"), _row(UUID_B, "suspended")
    wp.mark_discontinued(_Session(active, suspended), [_laptop(UUID_A), _laptop(UUID_B)])
    assert (active.status, active.discontinued_by) == ("discontinued", wp.HP_RULE)
    assert (suspended.status, suspended.discontinued_by) == ("suspended", None)


def test_summary_status_changes_list_both():
    result = {"steps": {"hp_status": {
        "discontinued": [_laptop("om3", "DN6Z4PA")],
        "reactivated": [_laptop("back", "DP7W3PA")],
        "kept": [{**_laptop("aero", "DP7W3PA", "D4QK8PA"), "discontinued_skus": ["DP7W3PA"]}]}}}
    _, text, _ = build_summary(result, 10)
    assert "Status changes" in text and "Discontinued: om3" in text and "Re-activated: back" in text
    assert "Kept active, some SKUs still on sale: 1" in text
