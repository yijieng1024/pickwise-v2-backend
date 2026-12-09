"""
Two gaps in `laptop_skus` for HP, filled from today's pages (Jack, 2026-12-09):

  1. An active laptop with no SKU row gets the SKU of the page that is it: the HP model
     number in the laptop's name (14-hk0035TU) equals the page's, and the five specs
     app/laptops/sku_match.py reads are equal. A page that no longer loads, a SKU another
     laptop holds, or two different SKUs for one laptop are listed and skipped.
  2. A SKU row with no price gets the price its page shows now.

    python -m app.scripts.backfill_hp_sku_prices            # fetches and prints, writes nothing
    python -m app.scripts.backfill_hp_sku_prices --apply    # backup in backups/ first, one transaction

Writes `laptops.manufacturer_sku` (only when null) and `laptop_skus` through Core statements,
as app/scripts/backfill_hp_skus.py does: a SKU changes no score, so updated_at is not stamped.
It never writes a laptop's price: the SKU-price rule has its own step. Reads and writes
TEST_DATABASE_URL unless HP_SKU_PRICES_TARGET=production is set (app/common/db_target.py).
About 5 minutes of fetching. Safe to run again.
"""
import app.all_models  # noqa: F401  every table, so a flush can resolve every foreign key
import argparse
import asyncio
import collections
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, insert, select, update

from app.common.db_target import host_of, write_target
from app.laptops.laptop_models import Laptop, LaptopSku
from app.laptops.price_guide import sku_key
from app.laptops.sku_match import laptop_specs, page_colour, page_specs
from app.processor.engine import raw_sku
from app.scraper.hp_scraper import scrape_hp_laptop_specs
from app.scraper.models import ScrapeTarget
from app.scripts.backfill_hp_skus import model_number, read

_SKUS, _LAPTOPS = LaptopSku.__table__, Laptop.__table__
REPO = Path(__file__).resolve().parents[2]


def _price(text) -> float:
    try:
        return float(re.sub(r"[^\d.]", "", str(text or "")) or 0)
    except ValueError:
        return 0.0


async def fetch_pages(urls: list[str]) -> list[dict]:
    """One entry per HP page: its SKU, price, name, specs and colour, or the error."""
    out = []
    for url in urls:
        [r] = await scrape_hp_laptop_specs(url, None)
        if r["status"] == "failed":
            out.append({"url": url, "error": r.get("error", "")})
            continue
        features = r["raw_specs"]
        out.append({"url": url, "sku": raw_sku({"scraped_features": features}), "price": _price(features.get("Price")),
                    "name": r["product_name"], "specs": page_specs(features), "colour": page_colour(features)})
        await asyncio.sleep(1)
    return out


def plan(laptops: list, held: set[str], pages: list[dict], null_price_skus: list[str]) -> tuple[list, list, list]:
    """(laptop, page) to write, (laptop, why) skipped, (sku, price) to fill. Decides everything."""
    loaded = [p for p in pages if "error" not in p and p["sku"]]
    writes, skips = [], []
    for l in (l for l in laptops if l.status == "active" and not l.has_sku):
        number = model_number(l.product_name)
        fits = [p for p in loaded if number and model_number(p["name"]) == number and p["specs"] == laptop_specs(l)]
        gone = [p for p in pages if "error" in p and number and number in p["url"]]
        skus = {sku_key(p["sku"]) for p in fits}
        if len(skus) > 1:
            skips.append((l, "two matching pages: " + ", ".join(sorted(skus))))
        elif not fits:
            skips.append((l, f"page does not load ({gone[0]['url'].rsplit('/', 1)[-1]}), specs unverifiable" if gone
                          else f"no loaded page with model number {number} and these specs"))
        elif sku_key(fits[0]["sku"]) in held:
            skips.append((l, f"{fits[0]['sku']} is held by another laptop"))
        else:
            writes.append((l, fits[0]))
            held.add(sku_key(fits[0]["sku"]))
    by_sku = {sku_key(p["sku"]): p for p in loaded}
    fills = [(s, by_sku[sku_key(s)]["price"]) for s in null_price_skus
             if sku_key(s) in by_sku and by_sku[sku_key(s)]["price"] > 0]
    return writes, skips, fills


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write; without it nothing changes")
    args = parser.parse_args()
    load_dotenv()
    url = write_target("HP_SKU_PRICES_TARGET")
    print(f"{'WRITING TO' if args.apply else 'dry run, reading'} {host_of(url)}")
    engine = create_engine(url)
    # The fetch takes minutes: read, give the connection back, fetch, and write on a new one
    # (Supabase drops an idle connection).
    with engine.connect() as connection:
        laptops, raws, held = read(connection)
        urls = [r.url for r in connection.execute(select(ScrapeTarget.url).where(ScrapeTarget.is_active == True))  # noqa: E712
                if r.url.startswith("https://www.hp.com/")]
        hp_ids = {l.id for l in laptops}
        null_rows = [r for r in connection.execute(select(_SKUS.c.laptop_id, _SKUS.c.sku, _SKUS.c.price_rm)) if r.price_rm is None and r.laptop_id in hp_ids]
        connection.rollback()
    pages = asyncio.run(fetch_pages(urls))
    writes, skips, fills = plan(laptops, held, pages, [r.sku for r in null_rows])
    print(f"{len(urls)} pages, {sum('error' in p for p in pages)} do not load")
    print(f"\nCREATE SKU ROW ({len(writes)}):")
    for l, p in writes:
        print(f"  {p['sku']:<8} RM{p['price']:>6,.0f}  {l.product_name[:70]}")
    print(f"\nSKIPPED ({len(skips)}):")
    for l, why in skips:
        print(f"  {l.product_name[:70]} | {why}")
    filled = {s for s, _ in fills}
    print(f"\nFILL PRICE ({len(fills)} of {len(null_rows)} null-price HP SKU rows):")
    for s, price in fills:
        print(f"  {s:<8} -> RM{price:,.0f}")
    print("  still null:", [r.sku for r in null_rows if r.sku not in filled])
    if args.apply:
        with engine.begin() as connection:
            backup = REPO / "backups" / f"laptop_skus_{datetime.now():%Y-%m-%d_%H%M%S}_pre-hp-sku-prices.json"
            backup.write_text(json.dumps({
                "laptop_skus": [dict(r._mapping) for r in connection.execute(select(_SKUS.c.id, _SKUS.c.laptop_id, _SKUS.c.sku, _SKUS.c.colour, _SKUS.c.price_rm, _SKUS.c.last_seen_at))],
                "laptops_manufacturer_sku": {str(l.id): l.manufacturer_sku for l, _ in writes},
            }, default=str, indent=1), encoding="utf-8")
            print(f"backup: {backup}")
            for l, p in writes:
                if connection.execute(update(_LAPTOPS).where(_LAPTOPS.c.id == l.id, _LAPTOPS.c.manufacturer_sku.is_(None))
                                      .values(manufacturer_sku=p["sku"])).rowcount:
                    connection.execute(insert(_SKUS).values(id=uuid.uuid4(), laptop_id=l.id, sku=p["sku"],
                                                            colour=p["colour"], price_rm=p["price"]))
            for s, price in fills:
                connection.execute(update(_SKUS).where(_SKUS.c.sku == s, _SKUS.c.price_rm.is_(None))
                                   .values(price_rm=price, updated_at=datetime.now(timezone.utc)))
    engine.dispose()
    print(f"\n{len(writes)} SKU rows, {len(fills)} prices, {'written' if args.apply else 'nothing written'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
