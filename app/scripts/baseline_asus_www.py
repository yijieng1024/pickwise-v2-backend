"""
One-off, Jack 2026-12-10: today's www.asus.com pages become the stored raw rows, marked
processed, with no LLM call, so a later re-scrape processes only real changes. Then the
review list of configurations the catalog does not have.

    python -m app.scripts.baseline_asus_www            # fetches and lists, writes no row
    python -m app.scripts.baseline_asus_www --apply    # replaces the raw rows, one transaction

The old rows go to backups/ first. A page that fails keeps its rows. Nothing else is
written: no laptop, no target status. To add a listed variant, process its raw_id
(POST /processor/process/{raw_id}). Production only with DATA_FIX_TARGET=production.
"""
import app.all_models  # noqa: F401
import argparse
import asyncio
import csv
import json
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlmodel import Session, select

from app.common.db_target import host_of, write_target
from app.laptops.price_guide import _NAMED_BASE, _letter_fits
from app.laptops.price_guide_model import PriceGuideKind, PriceGuideRow
from app.laptops.price_guide_service import latest_guide
from app.laptops.sku_match import _cpu, _gb, _inch, _ram_gb, _storage, laptop_specs, model_code, page_specs
from app.scraper.asus_scraper import scrape_asus_laptop_specs
from app.scraper.bulk_scraper import LIVE_FETCH_PAUSE_S, stored_rows_of
from app.scraper.models import RawScrapLaptop, ScrapeTarget
from app.scripts.rescrape_dry_run import in_catalog, read_laptops

REPO = Path(__file__).resolve().parents[2]
LIST = REPO / "docs" / "asus_www_new_variants_2026-12-10.csv"


async def fetch(targets) -> tuple[dict, list]:
    pages, failures = {}, []
    for n, (url, brand_id) in enumerate(targets, start=1):
        print(f"fetching {n}/{len(targets)} {url}", file=sys.stderr)
        results = await scrape_asus_laptop_specs(url, None)
        await asyncio.sleep(LIVE_FETCH_PAUSE_S)
        bad = [r.get("error") for r in results if r.get("status") == "failed"]
        if bad or not results:
            failures.append((url, bad))
            continue
        pages[url] = [RawScrapLaptop(
            id=uuid.uuid4(), source_url=url + r.get("source_url_suffix", ""), brand_id=brand_id,
            raw_product_name=r.get("product_name", "Unknown Model"), raw_prices=r.get("raw_prices_list", []),
            image_urls=r.get("image_urls", []), raw_specs_dump={"scraped_features": r.get("raw_specs", [])},
            processing_status="completed") for r in results]
    return pages, failures


def _clean(value, length=90) -> str:
    return " ".join(re.sub(r"<[^>]*>|[^\x20-\x7e]", " ", str(value or "")).split())[:length]


def _family(text_: str) -> set:
    return set(_NAMED_BASE.findall((text_ or "").upper()))


def review_row(raw, laptops, guide_rows) -> "dict | None":
    """One listed variant, or None when the catalog already has it (or its specs cannot be read)."""
    name, features = raw.raw_product_name, raw.raw_specs_dump["scraped_features"]
    specs = page_specs(features)
    if specs is None or in_catalog(name, features, [l for l in laptops if l.brand_id == raw.brand_id]):
        return None
    code = model_code(name) or ""
    family = _family(code)
    held = [l for l in laptops if family & _family(f"{l.product_name} {l.model_code}")]
    if "chromebook" in name.lower():
        group = "Chromebook"
    elif not held:
        group = "new family"
    elif not any(laptop_specs(l).cpu == specs.cpu for l in held):
        group = "new CPU"
    else:
        group = "same family+CPU"
    # Guide rows state no GPU: the letter after the SKU's hyphen carries it (FX607V-U is not the FX607VJ).
    page = SimpleNamespace(model_code=code, product_name=name)
    listed = [(g, r) for g, r in guide_rows
              if family & _family(r.model_code) and _cpu(r.cpu) == specs.cpu and _letter_fits(r, page)]
    exact = [(g, r) for g, r in listed if (r.ram_gb, _storage(r.ssd_gb)) == (specs.ram_gb, specs.storage_gb)]
    shown = exact or listed
    return {
        "page": raw.source_url, "model_code": code, "cpu": _clean(features.get("Processor")),
        "gpu": _clean(features.get("Graphics")), "ram_gb": specs.ram_gb, "storage_gb": specs.storage_gb,
        "display": _clean(features.get("Display")), "group": group,
        "in_q4_guide": "yes" if exact else "CPU only, other RAM/storage" if listed else "no",
        "q4_price_and_page": "; ".join(
            f"RM{r.price_rm or 0:,.0f} {g} p{r.page} {r.sku} {r.ram_gb}/{r.ssd_gb}" for g, r in shown),
        "raw_id": str(raw.id),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    load_dotenv()
    url = write_target("DATA_FIX_TARGET")
    print(f"{'WRITING TO' if args.apply else 'dry run, reading'} {host_of(url)}")
    engine = create_engine(url)
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        targets = [tuple(r) for r in connection.execute(text(
            "select url, brand_id from laptop_scrape_urls where is_active and url like 'https://www.asus.com/%' order by url"))]
        laptops = read_laptops(connection)
    pages, failures = asyncio.run(fetch(targets))

    with Session(engine) as session:
        guide_rows = []
        for kind in PriceGuideKind:
            guide = latest_guide(session, kind.value)
            if guide:
                guide_rows += [(kind.value, r) for r in session.exec(
                    select(PriceGuideRow).where(PriceGuideRow.guide_id == guide.id).order_by(PriceGuideRow.page)).all()]
        listed = [row for raws in pages.values() for raw in raws if (row := review_row(raw, laptops, guide_rows))]
        if args.apply:
            old = [r for page in pages for r in session.exec(select(RawScrapLaptop).where(stored_rows_of(page))).all()]
            backup = REPO / "backups" / f"asus_www_raw_{datetime.now():%Y-%m-%d_%H%M%S}.json"
            backup.write_text(json.dumps([r.model_dump() for r in old], default=str), encoding="utf-8")
            print(f"backup: {backup} ({len(old)} rows)")
            for r in old:
                session.delete(r)
            session.flush()
            session.add_all([raw for raws in pages.values() for raw in raws])
            LIST.parent.mkdir(exist_ok=True)
            with LIST.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=list(listed[0]))
                writer.writeheader()
                writer.writerows(sorted(listed, key=lambda r: (r["group"], r["model_code"])))
            written = sum(map(len, pages.values()))
            session.commit()
            print(f"baseline: {len(pages)} pages, {written} rows; list: {LIST}")
    counts = {}
    for r in listed:
        key = (r["group"], r["in_q4_guide"])
        counts[key] = counts.get(key, 0) + 1
    print(f"{len(pages)} pages read, {len(failures)} failed; {len(listed)} variants not in the catalog")
    for key, n in sorted(counts.items()):
        print(f"  {key[0]} | in Q4: {key[1]} | {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
