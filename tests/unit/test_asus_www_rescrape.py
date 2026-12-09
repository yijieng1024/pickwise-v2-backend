"""The www.asus.com re-scrape (no SKU): what counts as changed, and what counts as new."""
from types import SimpleNamespace

from tests.unit._adapters import bulk_scraper, plan_asus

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


def test_the_site_is_not_enabled_before_jack_confirms():
    assert not bulk_scraper.rescraped_every_run(PAGE)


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
