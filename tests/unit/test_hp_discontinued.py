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


def test_summary_lists_both():
    result = {"hp_discontinued": {"changed": [_laptop("om3", "DN6Z4PA")],
                                  "kept": [{**_laptop("aero", "DP7W3PA", "D4QK8PA"), "discontinued_skus": ["DP7W3PA"]}]}}
    _, text, _ = build_summary(result, 10)
    assert "Marked discontinued" in text and "om3" in text and "Kept active" in text and "gone DP7W3PA" in text
