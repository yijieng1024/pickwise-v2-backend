"""
List the HP laptops whose price the SKU-price rule would change (Jack, 2026-12-09): a laptop's
price is the lowest among its SKUs still on sale. Writes nothing, ever; the weekly run applies
the rule (app/scripts/weekly_pipeline.py::sku_price_changes) and records each change in
price history.

    python -m app.scripts.sku_price_rule

Fetches every active HP page (about 5 minutes) to see which SKUs are gone, as the weekly scrape
does. Selects only named columns, so it works before laptop_skus.gone_at exists. Reads
TEST_DATABASE_URL unless SKU_PRICE_RULE_TARGET=production is set (app/common/db_target.py).
"""
import app.all_models  # noqa: F401  every table, so a flush can resolve every foreign key
import asyncio
import collections
import json
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, func, select

from app.common.db_target import host_of, write_target
from app.laptops.brand_model import LaptopBrand
from app.laptops.laptop_models import Laptop, LaptopSku
from app.laptops.price_guide import sku_key
from app.laptops.sku_price import rule_price
from app.scraper.models import ScrapeTarget
from app.scripts.discontinue_hp import fetch_scrape
from app.scripts.weekly_pipeline import hp_gone_skus

REPO = Path(__file__).resolve().parents[2]


def changes(laptops: list, skus: list, gone: set[str]) -> list[dict]:
    """Pure. laptops: (id, model_code, product_name, price_rm); skus: (laptop_id, sku, price_rm)."""
    by_laptop: dict = collections.defaultdict(list)
    for laptop_id, sku, price in skus:
        by_laptop[laptop_id].append((price, sku_key(sku) in gone))
    out = []
    for laptop_id, code, name, price in laptops:
        new = rule_price(price, by_laptop.get(laptop_id, []))
        if new and new != price:
            out.append({"model_code": code, "product_name": name, "old": price, "new": new,
                        "skus": [(s, p, sku_key(s) in gone) for lid, s, p in skus if lid == laptop_id]})
    return out


def main() -> int:
    load_dotenv()
    url = write_target("SKU_PRICE_RULE_TARGET")
    print(f"dry run, reading {host_of(url)}")
    engine = create_engine(url)
    with engine.connect() as c:
        c.exec_driver_sql("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        urls = [u for u in c.execute(select(ScrapeTarget.url).join(
            LaptopBrand, LaptopBrand.id == ScrapeTarget.brand_id).where(
            func.lower(LaptopBrand.name) == "hp", ScrapeTarget.is_active == True)).scalars()]  # noqa: E712
        laptops = [tuple(r) for r in c.execute(
            select(Laptop.id, Laptop.model_code, Laptop.product_name, Laptop.price_rm)
            .join(LaptopBrand, LaptopBrand.id == Laptop.brand_id)
            .where(func.lower(LaptopBrand.name) == "hp", Laptop.status == "active").order_by(Laptop.model_code))]
        skus = [tuple(r) for r in c.execute(select(LaptopSku.laptop_id, LaptopSku.sku, LaptopSku.price_rm))]
        stamp = datetime.now()
        backup = REPO / "backups" / f"hp_laptop_prices_{stamp:%Y-%m-%d_%H%M%S}_pre-sku-price-rule.json"
        backup.write_text(json.dumps({"laptops": [[str(i), code, price] for i, code, _n, price in laptops],
                                      "laptop_skus": [[str(i), s, p] for i, s, p in skus]}, indent=1), encoding="utf-8")
        print(f"backup of every active HP laptop price and SKU price: {backup}")
        gone = hp_gone_skus(asyncio.run(fetch_scrape(urls)))
        c.rollback()
    result = changes(laptops, skus, gone)
    print(f"\n{len(result)} of {len(laptops)} active HP laptops would change price:")
    for r in result:
        print(f"  RM{r['old']:,.0f} -> RM{r['new']:,.0f}  {r['model_code']}")
        print("      SKUs: " + ", ".join(f"{s} {('RM%d' % p) if p else 'no price'}{' GONE' if g else ''}" for s, p, g in r["skus"]))
    print("\nnothing written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
