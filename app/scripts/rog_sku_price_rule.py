"""
Dry run of the ROG SKU rules (Jack, 2026-12-09): which ROG SKUs are no longer listed on their
page, and which ROG laptops would change price when the lowest price among SKUs on sale applies.
Writes nothing, ever.

    python -m app.scripts.rog_sku_price_rule

Fetches every active rog.asus.com page (a few minutes). Selects named columns, so it works on any
schema version. Reads TEST_DATABASE_URL unless ROG_SKU_RULE_TARGET=production is set.
"""
import app.all_models  # noqa: F401  every table, so a flush can resolve every foreign key
import asyncio
import sys

from dotenv import load_dotenv
from sqlalchemy import create_engine, select

from app.common.db_target import host_of, write_target
from app.laptops.brand_model import LaptopBrand
from app.laptops.laptop_models import Laptop, LaptopSku
from app.laptops.price_guide import sku_key
from app.processor.engine import raw_sku
from app.scraper.asus_scraper import scrape_asus_laptop_specs
from app.scraper.models import RawScrapLaptop, ScrapeTarget
from app.scripts.sku_price_rule import changes
from app.scripts.weekly_pipeline import _sku_host


async def fetch(urls: list[str]) -> tuple[dict, list[str]]:
    """{page url: SKUs it lists}, and the pages that failed. ROG pages carry the SKU in specs."""
    listed, failed = {}, []
    for url in urls:
        rows = await scrape_asus_laptop_specs(url, None)
        if not rows or any(r.get("status") == "failed" for r in rows):
            failed.append(url)
            continue
        listed[url] = [s for s in (raw_sku({"scraped_features": r.get("raw_specs", [])}) for r in rows) if s]
        await asyncio.sleep(1)
    return listed, failed


def main() -> int:
    load_dotenv()
    url = write_target("ROG_SKU_RULE_TARGET")
    print(f"dry run, reading {host_of(url)}")
    engine = create_engine(url)
    with engine.connect() as c:
        urls = [u for u in c.execute(select(ScrapeTarget.url).where(ScrapeTarget.is_active == True)).scalars()  # noqa: E712
                if "://rog.asus.com/" in u]
        stored = [(r.source_url, r.raw_specs_dump) for r in c.execute(
            select(RawScrapLaptop.source_url, RawScrapLaptop.raw_specs_dump).where(RawScrapLaptop.source_url.like("https://rog.asus.com/%")))]
        laptops = [tuple(r) for r in c.execute(
            select(Laptop.id, Laptop.model_code, Laptop.product_name, Laptop.price_rm, LaptopBrand.name)
            .join(LaptopBrand, LaptopBrand.id == Laptop.brand_id).where(Laptop.status == "active").order_by(Laptop.model_code))]
        skus = [tuple(r) for r in c.execute(select(LaptopSku.laptop_id, LaptopSku.sku, LaptopSku.price_rm, LaptopSku.gone_at))]
        c.rollback()
    listed, failed = asyncio.run(fetch(urls))
    now_listed = {sku_key(s) for v in listed.values() for s in v}
    removed = set()
    for source_url, dump in stored:
        page = source_url.split("?")[0]
        sku = raw_sku(dump)
        if page in listed and sku and sku_key(sku) not in {sku_key(s) for s in listed[page]} and sku_key(sku) not in now_listed:
            removed.add(sku_key(sku))
    rog = [(i, code, name, price) for i, code, name, price, brand in laptops if _sku_host(brand.lower(), name) == "rog.asus.com"]
    ids = {i for i, *_ in rog}
    print(f"{len(urls)} ROG pages, {len(failed)} failed, {len(rog)} active ROG laptops, "
          f"{sum(sku_key(s) in removed for _, s, *_ in skus)} SKU rows would be marked gone")
    for _, s, _p, _g in skus:
        if sku_key(s) in removed:
            print(f"  GONE {s}")
    result = changes(rog, [(i, s, p) for i, s, p, g in skus if i in ids and not g], removed)
    print(f"\n{len(result)} of {len(rog)} active ROG laptops would change price:")
    for r in result:
        print(f"  RM{r['old']:,.0f} -> RM{r['new']:,.0f}  {r['model_code']}")
        print("      SKUs: " + ", ".join(f"{s} {('RM%d' % p) if p else 'no price'}{' GONE' if g else ''}" for s, p, g in r["skus"]))
    print("\nnothing written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
