"""
One-off for the weekly run's new HP check (Jack, 2026-12-09): fetch every active HP page,
find the SKUs HP no longer sells (schema.org/Discontinued, or a redirect to
laptops-tablets.html) and move the active laptops whose SKUs are ALL gone to `discontinued`.
The weekly pipeline does the same from its own scrape; this is the first run, from today's pages.

    python -m app.scripts.discontinue_hp            # fetches and prints, writes nothing
    python -m app.scripts.discontinue_hp --apply    # status only, one transaction, snapshot in backups/

Reads and writes TEST_DATABASE_URL unless HP_DISCONTINUE_TARGET=production is set
(app/common/db_target.py). Fetches ~160 pages, about 5 minutes.
"""
import app.all_models  # noqa: F401  every table, so a flush can resolve every foreign key
import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlmodel import Session, select

from app.common.db_target import host_of, write_target
from app.laptops.brand_model import LaptopBrand
from app.processor.engine import raw_sku
from app.scraper.hp_scraper import scrape_hp_laptop_specs
from app.scraper.models import ScrapeTarget
from app.scripts.weekly_pipeline import discontinued_laptops, hp_active_laptops, hp_gone_skus, mark_discontinued

REPO = Path(__file__).resolve().parents[2]


async def fetch_scrape(urls: list[str]) -> dict:
    """What the weekly scrape step reports for HP, for these pages."""
    out = {"skus_seen": [], "discontinued_skus": [], "failed_pages": []}
    for url in urls:
        [r] = await scrape_hp_laptop_specs(url, None)
        if r["status"] == "failed":
            out["failed_pages"].append({"url": url, "error": r.get("error", "")})
            continue
        sku = raw_sku({"scraped_features": r["raw_specs"]})
        if sku:
            out["skus_seen"].append(sku)
            if r.get("discontinued"):
                out["discontinued_skus"].append(sku)
        await asyncio.sleep(1)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write; without it nothing changes")
    args = parser.parse_args()
    load_dotenv()
    url = write_target("HP_DISCONTINUE_TARGET")
    print(f"{'WRITING TO' if args.apply else 'dry run, reading'} {host_of(url)}")
    engine = create_engine(url)
    with Session(engine) as session:
        brand = session.exec(select(LaptopBrand).where(LaptopBrand.name == "HP")).one()
        urls = [u for u in session.exec(select(ScrapeTarget.url).where(
            ScrapeTarget.brand_id == brand.id, ScrapeTarget.is_active == True)).all()  # noqa: E712
            if u.split("/")[2].lower() == "www.hp.com"]
        session.rollback()
        scrape = asyncio.run(fetch_scrape(urls))
        gone = hp_gone_skus(scrape)
        laptops = hp_active_laptops(session)
        changed, kept = discontinued_laptops(laptops, gone)
        held = {s.upper() for l in laptops for s in l["skus"]}
        print(f"{len(urls)} pages: {len(scrape['skus_seen'])} loaded, {len(scrape['discontinued_skus'])} marked Discontinued, "
              f"{len(scrape['failed_pages'])} failed; {len(gone)} SKUs gone")
        print(f"\nDISCONTINUE ({len(changed)}):")
        for l in changed:
            print(f"  {l['model_code']} | {l['product_name'][:60]} | {', '.join(l['skus'])}")
        print(f"\nKEPT ACTIVE, some SKU still on sale ({len(kept)}):")
        for l in kept:
            print(f"  {l['model_code']} | gone {', '.join(l['discontinued_skus'])} | all {', '.join(l['skus'])}")
        print("\nGone SKUs held by no active laptop:", sorted(s for s in gone if s not in held))
        if args.apply and changed:
            path = REPO / "backups" / f"hp_discontinue_{datetime.now():%Y-%m-%d_%H%M%S}_pre.json"
            path.write_text(json.dumps(changed, indent=2), encoding="utf-8")
            print(f"snapshot (ids and status 'active' before): {path}")
            mark_discontinued(session, changed)
        else:
            session.rollback()
    engine.dispose()
    print(f"{len(changed)} laptops, {'written' if args.apply else 'nothing written'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
