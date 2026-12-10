"""The www.asus.com re-scrape (no SKU): what counts as changed, and what counts as new."""
from types import SimpleNamespace

from tests.unit._adapters import asus_www_review_row, bulk_scraper, plan_asus

PAGE = "https://www.asus.com/my/laptops/for-home/vivobook/asus-vivobook-s16-m3607/"


def _row(code, cpu, price="N/A"):
    return SimpleNamespace(
        raw_product_name=f"ASUS Vivobook S16 (M3607) ({code})",
        raw_specs_dump={"scraped_features": {
            "Processor": f"AMD Ryzen {cpu} Processor", "Graphics": "AMD Radeon Graphics", "Memory": "16GB DDR5",
            "Storage": "512GB SSD", "Display": "16.0-inch, FHD OLED", "Price": price}})


def test_an_old_page_price_is_not_a_change():
    assert bulk_scraper.same_content(_row("M3607KA", "AI 5 330", "RM5,300.00"), _row("M3607KA", "AI 5 330"))
    assert not bulk_scraper.same_content(_row("M3607KA", "AI 5 330"), _row("M3607HA", "5 220"))


def test_the_site_is_rescraped_every_run():
    assert bulk_scraper.rescraped_every_run(PAGE)


def test_a_shifted_variant_is_unchanged_and_a_new_chip_is_new():
    laptop = SimpleNamespace(
        id=1, brand_id=1, product_name="ASUS Vivobook S16 (M3607) - AMD Ryzen AI 5 330", model_code="m3607-330",
        status="active", processor_model="AMD Ryzen AI 5 330", gpu_model="AMD Radeon Graphics", ram_gb=16,
        ssd_gb=512, display_size_inch=16.0)
    variants = [SimpleNamespace(page=PAGE, brand_id=1, row=row)
                for row in (_row("M3607HA", "5 220"), _row("M3607KA", "AI 5 330"))]

    new, old = plan_asus(variants, {PAGE: [_row("M3607KA", "AI 5 330", "RM5,300.00")]}, [laptop])

    assert (new["llm"], new["new"]) == (True, True)
    assert (old["llm"], old["new"], old["laptops"]) == (False, False, [laptop])


def test_the_review_list_does_not_offer_a_guide_row_of_another_gpu():
    """FX607VJ (RTX 3050) was listed as in the guide on the FX607VU's (RTX 4050) rows."""
    raw = _row("FX607VJ", "AI 5 330")
    raw.brand_id, raw.source_url, raw.id = 1, PAGE, 1

    def listed(sku):
        guide = SimpleNamespace(model_code="FX607V", sku=sku, cpu="AMD Ryzen AI 5 330", ram_gb=16, ssd_gb=512,
                                price_rm=5000.0, page=1)
        return asus_www_review_row(raw, [], [("rog", guide)])["in_q4_guide"]

    assert (listed("FX607V-URL009W"), listed("FX607V-JRTU318WS")) == ("no", "yes")
