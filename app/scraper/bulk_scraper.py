"""
bulk_scraper.py
---------------
Orchestrates scrape runs over ScrapeTarget rows, in two modes:

  - run_bulk_scrape(brand_id)      — every pending/failed target for one brand
  - run_scrape_for_targets(ids)    — an explicit set of targets the admin picked
                                     out of the crawled queue

Both share the same per-target pipeline (_process_target).

Responsibilities:
  - Query URLs from laptop_scrape_urls
  - Dispatch to the correct brand scraper (Apple / ASUS / Acer / …)
  - Stamp last_scraped_at regardless of outcome
  - Persist successful results to raw_scrap_laptops
  - Write a timestamped failure log file if any URL errors out
  - Return a structured BulkScrapeReport for the API layer
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Awaitable, Callable, Iterable, List, Optional
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import or_, update
from sqlmodel import Session, select

from app.laptops.brand_model import LaptopBrand
from app.processor.apple_name import SPECS_PAGES
from app.laptops.price_guide import sku_key
from app.processor.engine import raw_sku
from app.scraper.apple_options_fetch import run_options_step
from app.scraper.apple_scraper import crawl_apple_specs_links, scrape_apple_buy_page, scrape_official_website
from app.scraper.asus_scraper import _normalise_product_url as page_key, crawl_asus_specs_links, scrape_asus_laptop_specs
from app.scraper.acer_scraper import crawl_acer_specs_links, scrape_acer_laptop_specs
from app.scraper.fetch import fetch_same_page
from app.scraper.hp_scraper import crawl_hp_specs_links, scrape_hp_laptop_specs
from app.scraper.models import RawScrapLaptop, ScrapeStatus, ScrapeTarget

# Brands whose pages are uploaded by an admin and read from `raw_product_htmls`
# rather than fetched live. See app/scraper/acer_scraper.py for why.
HTML_UPLOAD_BRANDS = {"acer"}

# Pause after every live fetch in a bulk run. A browser page load was slow
# enough to need none; plain HTTP would hit a site back to back.
LIVE_FETCH_PAUSE_S = 1.5


Crawl = Callable[[str, Session, UUID], Awaitable[list[str]]]
Scrape = Callable[[str, UUID, Session], Awaitable[list[dict]]]


# The brands' own functions differ, so these give every brand one signature.
# Only Acer uses the session: it reads uploaded pages from raw_product_htmls.

async def _crawl_apple(start_url: str, session: Session, brand_id: UUID) -> list[str]:
    return await crawl_apple_specs_links(start_url)


async def _crawl_asus(start_url: str, session: Session, brand_id: UUID) -> list[str]:
    return await crawl_asus_specs_links(start_url)


async def _crawl_acer(start_url: str, session: Session, brand_id: UUID) -> list[str]:
    return await crawl_acer_specs_links(start_url, session, brand_id)


async def _crawl_hp(start_url: str, session: Session, brand_id: UUID) -> list[str]:
    return await crawl_hp_specs_links(start_url)


async def _scrape_apple(url: str, brand_id: UUID, session: Session) -> list[dict]:
    # Apple's scraper returns a single dict, every other brand a list
    if url in SPECS_PAGES:
        return [await scrape_apple_buy_page(url, str(brand_id))]
    return [await scrape_official_website(url, "Apple", str(brand_id))]


async def _scrape_asus(url: str, brand_id: UUID, session: Session) -> list[dict]:
    return await scrape_asus_laptop_specs(url, brand_id)


async def _scrape_acer(url: str, brand_id: UUID, session: Session) -> list[dict]:
    return await scrape_acer_laptop_specs(url, brand_id, session)


async def _scrape_hp(url: str, brand_id: UUID, session: Session) -> list[dict]:
    return await scrape_hp_laptop_specs(url, brand_id)


# The one place that says which brands exist: lowercase brand name -> (crawl,
# scrape). Both routes and the bulk path read it, so a new brand is one line.
SCRAPERS: dict[str, tuple[Crawl, Scrape]] = {
    "apple": (_crawl_apple, _scrape_apple),
    "asus": (_crawl_asus, _scrape_asus),
    "acer": (_crawl_acer, _scrape_acer),
    "hp": (_crawl_hp, _scrape_hp),
}

# The admin Dashboard uses this to say "No scraper" instead of "never scraped".
SCRAPER_BRANDS = frozenset(SCRAPERS)

# ---------------------------------------------------------------------------
# Log directory (relative to the project root, created on first use)
# ---------------------------------------------------------------------------

_LOG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),  # project root
    "logs",
    "scraper",
)


# ---------------------------------------------------------------------------
# Result dataclass (serialised by the router into the HTTP response)
# ---------------------------------------------------------------------------

@dataclass
class UrlResult:
    url: str
    status: str          # "succeeded" | "skipped" | "failed"
    error: Optional[str] = None


@dataclass
class BulkScrapeReport:
    brand_name: str
    total_pending: int
    processed: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    #: True when the run stopped because the job was cancelled, as opposed to
    #: running out of targets. The counters above are then a partial tally.
    cancelled: bool = False
    log_file: Optional[str] = None
    results: List[UrlResult] = field(default_factory=list)
    #: Step 10c: Apple build-to-order options, fetched after a run that scraped an Apple
    #: buy page. None when no buy page was scraped.
    apple_options: Optional[dict] = None
    #: The SKU of every variant fetched, stored or kept unchanged (the weekly email's
    #: "SKUs no longer on their page").
    skus_seen: List[str] = field(default_factory=list)
    #: Of those, the SKUs of HP pages marked schema.org/Discontinued (the weekly run's check).
    #: Not stored on the raw row: a new key there would make every page "changed".
    discontinued_skus: List[str] = field(default_factory=list)
    #: ROG pages fetched whole: SKUs stored for the page that it no longer lists.
    removed_skus: List[str] = field(default_factory=list)
    #: Laptops whose "Last checked" an unchanged page moved: it showed their stored price.
    prices_confirmed: int = 0


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _write_failure_log(brand_name: str, run_ts: datetime, report: BulkScrapeReport) -> str:
    """
    Write a plain-text failure log and return the absolute path of the file.
    The log directory is created automatically if it does not exist.
    """
    os.makedirs(_LOG_DIR, exist_ok=True)

    # Sanitise brand name for use in a filename (replace spaces with underscores)
    safe_brand = brand_name.replace(" ", "_").lower()
    ts_str = run_ts.strftime("%Y%m%d_%H%M%S")
    log_filename = f"bulk_scrape_{safe_brand}_{ts_str}.log"
    log_path = os.path.join(_LOG_DIR, log_filename)

    failed_results = [r for r in report.results if r.status == "failed"]

    with open(log_path, "w", encoding="utf-8") as f:
        f.write(f"Bulk Scrape Run — {brand_name} — {run_ts.isoformat()}\n")
        f.write(f"Total Pending : {report.total_pending}\n")
        f.write(f"Failed        : {report.failed}\n")
        f.write("-" * 60 + "\n\n")

        for entry in failed_results:
            f.write(f"[FAILED] {entry.url}\n")
            f.write(f"Error  : {entry.error}\n\n")

    return log_path


async def _dispatch_scraper(
    brand_name: str, url: str, brand_id: UUID, session: Session
) -> list[dict]:
    """
    Route a URL to the correct brand scraper.
    Always returns a list — one dict per variant found.
    Raises ValueError for unsupported brands.

    *session* is only used by HTML-upload brands (Acer), which read their page
    out of `raw_product_htmls` instead of fetching it.
    """
    scrapers = SCRAPERS.get(brand_name.lower())
    if scrapers is None:
        raise ValueError(f"Bulk scraping is not supported for brand: {brand_name}")
    _, scrape = scrapers
    return await scrape(url, brand_id, session)


def _success_status(brand_name: str) -> str:
    """
    Terminal status for a successful run.

    HTML-upload brands land on `parsed` rather than `completed`, so the admin UI
    can tell a hand-uploaded page apart from a live scrape.
    """
    return (
        ScrapeStatus.PARSED
        if brand_name.lower() in HTML_UPLOAD_BRANDS
        else ScrapeStatus.COMPLETED
    )


def _update_target(session: Session, target: ScrapeTarget, scrape_status: str) -> None:
    """Set last_scraped_at and scrape_status, then persist."""
    target.last_scraped_at = datetime.now(timezone.utc)
    target.scrape_status = scrape_status
    session.merge(target)
    session.commit()


# Sites whose pages carry the maker's SKU (plan step 11, decision 6): the processor
# finds the same laptop by it, so a re-scrape updates a row and makes no second one.
# www.asus.com (TUF included) has no SKU: only a changed page is processed (NO_SKU_HOSTS),
# matched by specs. Enabled by Jack, 2026-12-10, after the dry run and the baseline.
RESCRAPED_HOSTS = frozenset({"rog.asus.com", "www.hp.com", "www.asus.com"})
# Sites with no SKU, compared by content: a changed page is processed (matched by slug),
# and a variant is unchanged if any stored row of its page says the same, since a new
# variant shifts the ?v=N positions. Their page price is never read, so it is not compared.
NO_SKU_HOSTS = frozenset({"www.asus.com"})


def rescraped_every_run(url: str) -> bool:
    """A page a bulk run fetches again every time, not only when new or failed."""
    return urlsplit(url).netloc.lower() in RESCRAPED_HOSTS


def rescrapable(brand_name: str, url: str) -> bool:
    """A page fetched again although it is stored, the new fetch replacing its raw row.
    Apple specs pages (decided 2026-11-03): the buy page needs today's specs, and a stored
    June page would otherwise be read forever. ROG and HP pages: see RESCRAPED_HOSTS.
    Every other page keeps the skip rule."""
    return (brand_name.lower() == "apple" and url.rstrip("/").endswith("/specs")) or rescraped_every_run(url)


def bulk_targets(session: Session, brand_id: UUID) -> List[ScrapeTarget]:
    """
    What a bulk run of one brand scrapes: targets never scraped, failed, or with newly
    uploaded HTML, and every page that is re-scraped each run. `html_uploaded` is named
    because a target that failed for want of HTML already has last_scraped_at stamped,
    so fresh HTML arriving afterwards would otherwise never be re-picked.
    """
    active = session.exec(
        select(ScrapeTarget)
        .where(ScrapeTarget.brand_id == brand_id, ScrapeTarget.is_active == True)  # noqa: E712
        .order_by(ScrapeTarget.created_at, ScrapeTarget.id)  # type: ignore[arg-type]
    ).all()
    return [
        t for t in active
        if t.last_scraped_at is None
        or t.scrape_status in (ScrapeStatus.FAILED, ScrapeStatus.HTML_UPLOADED)
        or rescraped_every_run(t.url)
    ]


def unchanged(stored: RawScrapLaptop, fresh: RawScrapLaptop) -> bool:
    """
    Whether a re-scrape found what is stored (decision 7): the product name, the prices
    and the specs are equal. Those are everything the processor reads from a raw row, so
    an unchanged row would be extracted into the same laptop: it is not sent again, which
    saves LLM quota and keeps hand fixes on a laptop whose page did not change. Photos
    are left out: a new image URL alone is not a reason to process a laptop again.
    """
    return (
        stored.raw_product_name == fresh.raw_product_name
        and stored.raw_prices == fresh.raw_prices
        and stored.raw_specs_dump == fresh.raw_specs_dump
    )


# Page keys that are promotions or software blurbs, which change without the machine changing.
_NOT_SPECS = frozenset({"Price", "Exclusive Subscription Offers", "MyASUS Features", "MyExpert Features"})


def same_content(stored, fresh) -> bool:
    """`unchanged` for a NO_SKU_HOSTS page: name and specs, price and _NOT_SPECS left out
    (rows stored before 2026-10-27 carry a page price, which the scraper no longer reads)."""
    def specs(row):
        features = (row.raw_specs_dump or {}).get("scraped_features")
        return {k: v for k, v in features.items() if k not in _NOT_SPECS} if isinstance(features, dict) else features
    return stored.raw_product_name == fresh.raw_product_name and specs(stored) == specs(fresh)


def _page_price(raw_prices) -> float:
    """The price a raw row holds ("RM12,999.00"), 0 when it holds none ("N/A", "RM0.00")."""
    first = (raw_prices or [""])[0]
    text = str(first.get("price", "") if isinstance(first, dict) else first)
    try:
        return float(re.sub(r"[^\d.]", "", text) or 0)
    except ValueError:
        return 0.0


def confirm_price(session: Session, fresh: RawScrapLaptop) -> bool:
    """Stamp "Last checked" on the laptop holding *fresh*'s SKU when the page, unchanged and
    so never processed, shows that laptop's stored price, and not 0 (ROG's "unknown").
    Before, only processing stamped it, so a ROG price confirmed every week read as
    months old. A Core UPDATE: a confirmed price is not a catalog change, and the mapper
    event would stamp updated_at and mark every Pick Score stale."""
    from app.laptops.laptop_models import Laptop
    from app.processor.engine import _laptop_by_sku
    sku, price = raw_sku(fresh.raw_specs_dump), _page_price(fresh.raw_prices)
    laptop = _laptop_by_sku(session, sku) if sku and price > 0 else None
    if laptop is None or laptop.price_rm != price:
        return False
    session.execute(update(Laptop).where(Laptop.id == laptop.id).values(price_checked_at=datetime.now(timezone.utc)))
    session.commit()
    return True


def stored_rows_of(url: str):
    """The raw rows of one page: the bare URL, or URL?v=N for a multi-variant page. Not a
    prefix match: .../buy-mac/macbook-pro is a prefix of .../buy-mac/macbook-pro-proled-xdr."""
    return or_(RawScrapLaptop.source_url == url, RawScrapLaptop.source_url.like(f"{url}?v=%"))  # type: ignore[attr-defined]


async def _process_target(
    session: Session,
    target: ScrapeTarget,
    brand: LaptopBrand,
    report: BulkScrapeReport,
    progress=None,
) -> None:
    """
    Scrape a single target and record the outcome in *report*.

    Shared by the whole-brand and admin-selected runs so both stamp statuses
    and persist raw rows identically.
    """
    url = target.url
    report.processed += 1

    # Skip if ANY variant of this URL was already stored
    # (source_url is either bare URL or URL?v=N for multi-variant pages)
    already_scraped = not rescrapable(brand.name, url) and session.exec(
        select(RawScrapLaptop).where(stored_rows_of(url))
    ).first()

    if already_scraped:
        report.skipped += 1
        report.results.append(UrlResult(url=url, status="skipped"))
        _update_target(session, target, ScrapeStatus.SKIPPED)
        # Skipped still counts as processed — the progress bar tracks targets
        # examined, not just those that produced new data.
        if progress:
            progress.advance(succeeded=True, item=url)
        return

    # Release the pooled connection before the scrape. The `already_scraped`
    # read above holds a transaction open, and a Session does not return its
    # connection until that transaction ends -- so without this it sits
    # idle-in-transaction for every page fetch below, for every
    # target in the run. Materialise the brand fields first: commit expires
    # loaded ORM objects, so reading `brand.name` in the call itself would
    # lazy-refresh and re-open the transaction this commit closes.
    brand_name, brand_pk = brand.name, brand.id
    session.commit()

    # Dispatch to the brand scraper (returns list — one item per variant)
    try:
        variant_results = await _dispatch_scraper(brand_name, url, brand_pk, session)
    except Exception as exc:
        _update_target(session, target, ScrapeStatus.FAILED)
        report.failed += 1
        report.results.append(UrlResult(url=url, status="failed", error=str(exc)))
        if progress:
            progress.advance(succeeded=False, item=url, error=str(exc))
        return
    finally:
        if brand_name.lower() not in HTML_UPLOAD_BRANDS:
            await asyncio.sleep(LIVE_FETCH_PAUSE_S)

    # A ROG page that loaded and lists no longer a SKU it was stored with: that SKU is off its page.
    if urlsplit(url).netloc.lower() == "rog.asus.com" and variant_results and all(
        v.get("status") != "failed" for v in variant_results
    ):
        listed = {sku_key(s) for s in (raw_sku({"scraped_features": v.get("raw_specs", [])}) for v in variant_results) if s}
        before = (raw_sku(r.raw_specs_dump) for r in session.exec(select(RawScrapLaptop).where(stored_rows_of(url))).all())
        report.removed_skus += [s for s in before if s and sku_key(s) not in listed]

    # A no-SKU page's rows as stored, copied before the loop replaces any of them.
    no_sku = urlsplit(url).netloc.lower() in NO_SKU_HOSTS and rescraped_every_run(url)
    before_rows = [
        SimpleNamespace(raw_product_name=r.raw_product_name, raw_specs_dump=r.raw_specs_dump,
                        processing_status=r.processing_status)
        for r in session.exec(select(RawScrapLaptop).where(stored_rows_of(url))).all()
    ] if no_sku else []

    # Process each variant result
    url_had_failure = False
    url_variants_saved = 0
    url_variants_kept = 0  # re-scraped, stored row left as it is

    for variant in variant_results:
        if variant.get("status") == "failed":
            error_msg = variant.get("error", "Unknown scraper error")
            report.failed += 1
            report.results.append(UrlResult(url=url, status="failed", error=error_msg))
            url_had_failure = True
            continue

        # Build unique source_url: bare URL for single variants,
        # URL?v=N for pages with multiple variants.
        suffix = variant.get("source_url_suffix", "")
        source_url = f"{url}{suffix}"

        raw_laptop = RawScrapLaptop(
            source_url=source_url,
            brand_id=brand_pk,
            raw_product_name=variant.get("product_name", "Unknown Model"),
            raw_prices=variant.get("raw_prices_list", []),
            image_urls=variant.get("image_urls", []),
            raw_specs_dump={
                "scraped_features": variant.get("raw_specs", []),
                # Apple buy pages: the configurations, part numbers and prices
                **({"buy_page": variant["buy_page"]} if "buy_page" in variant else {}),
            },
            processing_status="pending",
        )
        fetched_sku = raw_sku(raw_laptop.raw_specs_dump)
        if fetched_sku:
            report.skus_seen.append(fetched_sku)
            if variant.get("discontinued"):
                report.discontinued_skus.append(fetched_sku)
        # A re-scraped page replaces its raw row (source_url is unique), as an Apple specs page does.
        stored = rescrapable(brand_name, url) and session.exec(
            select(RawScrapLaptop).where(RawScrapLaptop.source_url == source_url)
        ).first()
        # ROG and HP: the stored row stays when nothing changed, and when the page
        # fetched now has no SKU, because processing it again would then go by the slug.
        # No SKU: a variant any stored row of the page already says is not processed
        # again. One that moved position is stored there under that row's status, or
        # the next run would find it nowhere and send it to the LLM.
        twin = next((r for r in before_rows if same_content(r, raw_laptop)), None)
        if twin:
            raw_laptop.processing_status = twin.processing_status
        if stored and rescraped_every_run(url) and (
            same_content(stored, raw_laptop) if no_sku
            else raw_sku(raw_laptop.raw_specs_dump) is None or unchanged(stored, raw_laptop)
        ):
            url_variants_kept += 1
            report.prices_confirmed += confirm_price(session, raw_laptop)
            continue
        if stored:
            session.delete(stored)
            session.flush()
        session.add(raw_laptop)
        session.commit()
        if twin:
            url_variants_kept += 1
        else:
            url_variants_saved += 1

    # Stamp status based on outcome
    final_status = (
        _success_status(brand_name) if url_variants_saved + url_variants_kept > 0 else ScrapeStatus.FAILED
    )
    _update_target(session, target, final_status)

    if not url_had_failure and url_variants_saved == 0 and url_variants_kept:
        # Fetched, and nothing to process: the page is as stored.
        report.skipped += 1
        report.results.append(UrlResult(url=url, status="skipped", error="unchanged since the last scrape"))
    elif not url_had_failure:
        report.succeeded += 1
        report.results.append(
            UrlResult(
                url=url,
                status="succeeded",
                error=f"{url_variants_saved} variant(s) saved" if url_variants_saved > 1 else None,
            )
        )

    if progress:
        progress.advance(
            succeeded=not url_had_failure,
            item=url,
            error="One or more variants failed — see the run report" if url_had_failure else None,
        )


async def _apple_options_after_buy_pages(session: Session, report: BulkScrapeReport) -> None:
    """Step 10c: after a run that scraped an Apple buy page, fetch every standard config's
    options. Its failure is reported, never the scrape's."""
    if report.cancelled or not any(r.url in SPECS_PAGES and r.status == "succeeded" for r in report.results):
        return
    try:
        report.apple_options = await run_options_step(session)
    except Exception as exc:
        session.rollback()
        report.apple_options = {"error": f"{type(exc).__name__}: {exc}"}


def _finalise(report: BulkScrapeReport, run_ts: datetime) -> BulkScrapeReport:
    """Write the failure log (if needed) and emit the console summary."""
    if report.failed > 0:
        log_path = _write_failure_log(report.brand_name, run_ts, report)
        report.log_file = log_path
        print(f"⚠️  Scrape completed with {report.failed} failure(s). Log: {log_path}")
    else:
        print(f"✅ Scrape completed successfully. {report.succeeded} URL(s) scraped.")

    return report


def _on_hosts(url: str, hosts: Optional[Iterable[str]]) -> bool:
    return hosts is None or urlsplit(url).netloc.lower() in hosts


# Sites whose stored pages a bulk run never fetches again, so a page the crawl missed
# is checked by the crawl itself. ASUS answers a removed page with a 200 on its series
# page, which the redirect check catches. ponytail: by host; add one only after
# checking how it answers a removed page (Acer is never fetched, Apple unchecked).
CHECKED_WHEN_MISSING = frozenset({"www.asus.com"})


async def check_missing(urls: list[str]) -> dict[str, str]:
    """{url: error} for the pages on CHECKED_WHEN_MISSING sites whose fetch failed: one GET
    each. A page that loads has no entry; the summary then lists it as still working."""
    fetch = fetch_same_page  # looked up per call, so a test can stand it in
    errors: dict[str, str] = {}
    for i, url in enumerate(u for u in urls if urlsplit(u).netloc.lower() in CHECKED_WHEN_MISSING):
        if i:
            await asyncio.sleep(LIVE_FETCH_PAUSE_S)
        try:
            await asyncio.to_thread(fetch, url)
        except Exception as e:
            errors[url] = str(e)
    return errors


def missing_urls(target_urls: Iterable[str], found_urls: Iterable[str]) -> list[str]:
    """The targets the crawl did not find, one per page: /spec, /techspec, a trailing
    slash or a query reach the same page, so both sides are compared through the
    crawler's own normalisation. Chromebooks are left out (decision of 2026-10-27)."""
    found = {page_key(u) for u in found_urls}
    first: dict[str, str] = {}
    for url in target_urls:
        if "chromebook" not in url.lower():
            first.setdefault(page_key(url), url)
    return [url for key, url in first.items() if key not in found]


def _name(text: str) -> str:
    return " ".join(text.replace(",", " ").lower().split())


def page_laptops(session: Session, brand_id: UUID, urls: list[str]) -> dict[str, list[dict]]:
    """The brand's catalog laptops that came from each page, read from its stored raw rows:
    the row's SKU or the longest model code in its name, held as a SKU or named in a
    product name or model code, or a product name the same as the row's. Nothing links a laptop to its
    page, and laptops from before the SKU table carry none, hence the fallbacks."""
    from app.laptops.laptop_models import Laptop, LaptopSku
    from app.processor.engine import _MODEL_CODE_RE
    keys = {page_key(u): u for u in urls}
    if not keys:
        return {}
    raws = session.exec(select(RawScrapLaptop.source_url, RawScrapLaptop.raw_product_name, RawScrapLaptop.raw_specs_dump)
                        .where(or_(*[RawScrapLaptop.source_url.startswith(k.rstrip("/")) for k in keys]))).all()
    laptops = session.exec(select(Laptop).where(Laptop.brand_id == brand_id).order_by(Laptop.model_code)).all()
    skus: dict = {}
    for laptop_id, sku in session.exec(select(LaptopSku.laptop_id, LaptopSku.sku)).all():
        skus.setdefault(laptop_id, set()).add(sku.upper())

    out: dict[str, list[dict]] = {}
    for source_url, raw_name, dump in raws:
        url = keys.get(page_key(source_url))
        if url is None:
            continue
        codes = {c.upper() for c in (raw_sku(dump), max(_MODEL_CODE_RE.findall((raw_name or "").upper()), key=len, default=""))
                 if c}
        named = [re.compile(rf"(?<![A-Z0-9]){re.escape(c)}(?![A-Z0-9])") for c in codes]
        for l in laptops:
            held = {(l.manufacturer_sku or "").upper(), *skus.get(l.id, ())}
            text = f"{l.product_name} {l.model_code}".upper()
            if codes & held or any(n.search(text) for n in named) or _name(l.product_name) == _name(raw_name or ""):
                entry = {"laptop_id": str(l.id), "model_code": l.model_code, "product_name": l.product_name,
                         "status": l.status}
                if entry not in out.setdefault(url, []):
                    out[url].append(entry)
    return out


async def run_feed_crawl(brand_id: UUID, session: Session, hosts: Optional[Iterable[str]] = None) -> dict:
    """
    Crawl one brand's site from its own `base_scrape_url` and queue every URL
    not yet in laptop_scrape_urls. Returns the counts, in total and per site
    (one ASUS crawl covers www.asus.com and rog.asus.com).

    *hosts* limits what is queued to those sites (the weekly pipeline's switches):
    the crawl itself is the brand's, so one ASUS crawl still walks both sites.
    `missing_pages` lists the brand's active targets on the sites the crawl found pages
    on (and switched on) that it did not find, one per page and no Chromebooks, each with
    the catalog laptops that came from it (plan step 11, decision 8: reported, never a
    status change) and, for a CHECKED_WHEN_MISSING page whose check failed, the `error`; empty when
    the crawl found nothing, which is a failed crawl and not a catalog with no pages.
    """
    brand: Optional[LaptopBrand] = session.get(LaptopBrand, brand_id)
    if brand is None:
        raise ValueError(f"Brand with id={brand_id} not found.")
    brand_name, start_url = brand.name, (brand.base_scrape_url or "").strip()
    scrapers = SCRAPERS.get(brand_name.lower())
    if scrapers is None:
        raise ValueError(f"Crawling is not supported for brand: {brand_name}")
    # Release the pooled connection before the crawl: a brand-wide crawl walks
    # every listing page, and the read above left a transaction open.
    session.commit()

    crawl, _ = scrapers
    found_urls = [url for url in await crawl(start_url, session, brand_id) if _on_hosts(url, hosts)]

    sites: dict[str, dict[str, int]] = {}
    added = 0
    for url in found_urls:
        site = sites.setdefault(urlsplit(url).netloc, {"pages_found": 0, "targets_added": 0})
        site["pages_found"] += 1
        if not session.exec(select(ScrapeTarget).where(ScrapeTarget.url == url)).first():
            session.add(ScrapeTarget(url=url, brand_id=brand_id))
            site["targets_added"] += 1
            added += 1
    session.commit()

    covered = {h.lower() for h in sites}
    targets = session.exec(
        select(ScrapeTarget.url).where(ScrapeTarget.brand_id == brand_id, ScrapeTarget.is_active == True)  # noqa: E712
        .order_by(ScrapeTarget.url)
    ).all() if found_urls else []
    # Only the sites this crawl covered: a target on another host is not one it
    # could have found, so it has not disappeared.
    urls = missing_urls([u for u in targets if _on_hosts(u, covered)], found_urls)
    laptops = page_laptops(session, brand_id, urls)
    session.commit()
    # After the commit: the GETs below hold no pooled connection.
    errors = await check_missing(urls)
    missing = [{"url": u, "laptops": laptops.get(u, []), **({"error": errors[u]} if u in errors else {})}
               for u in urls]
    return {"brand": brand_name, "total_found": len(found_urls), "added_to_queue": added, "sites": sites,
            "missing_pages": missing}


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def run_bulk_scrape(
    brand_id: UUID, session: Session, progress=None, hosts: Optional[Iterable[str]] = None
) -> BulkScrapeReport:
    """
    Perform a full bulk scrape for all pending (last_scraped_at IS NULL)
    ScrapeTarget rows that belong to *brand_id*. *hosts* limits it to those sites
    (the weekly pipeline's switches); None is every site of the brand.

    Returns a BulkScrapeReport describing the outcome of every URL processed.
    """
    run_ts = datetime.now(timezone.utc)

    # 1. Validate brand
    brand: Optional[LaptopBrand] = session.get(LaptopBrand, brand_id)
    if brand is None:
        raise ValueError(f"Brand with id={brand_id} not found.")

    # 2. Pending, previously failed and newly uploaded URLs, and the pages re-scraped every run
    pending_targets = [t for t in bulk_targets(session, brand_id) if _on_hosts(t.url, hosts)]

    report = BulkScrapeReport(
        brand_name=brand.name,
        total_pending=len(pending_targets),
    )

    if progress:
        progress.set_total(len(pending_targets))

    if not pending_targets:
        return report

    # 3. Iterate and scrape
    for target in pending_targets:
        await _process_target(session, target, brand, report, progress)
        # _process_target advances `progress` for every outcome including
        # skips, so the flag is fresh here. The current page is always
        # finished and stamped before stopping.
        if progress and progress.cancel_requested:
            report.cancelled = True
            break

    await _apple_options_after_buy_pages(session, report)
    # 4. Write failure log if any URLs failed
    return _finalise(report, run_ts)


async def run_scrape_for_targets(
    target_ids: List[UUID], session: Session, progress=None
) -> BulkScrapeReport:
    """
    Scrape an explicit set of ScrapeTarget rows — the laptops an admin ticked
    in the crawled queue.

    Unlike run_bulk_scrape this ignores scrape_status entirely: if the admin
    selected a row, they want it scraped. Already-stored URLs still report as
    "skipped" so nothing is duplicated.

    Raises ValueError if any requested id does not exist.
    """
    run_ts = datetime.now(timezone.utc)

    if not target_ids:
        raise ValueError("No target_ids provided.")

    targets: List[ScrapeTarget] = list(
        session.exec(
            select(ScrapeTarget).where(ScrapeTarget.id.in_(target_ids))  # type: ignore[attr-defined]
        ).all()
    )

    found_ids = {t.id for t in targets}
    missing = [str(tid) for tid in target_ids if tid not in found_ids]
    if missing:
        raise ValueError(f"ScrapeTarget id(s) not found: {', '.join(missing)}")

    # Resolve each target's brand once — a selection may span brands
    brand_cache: dict[UUID, LaptopBrand] = {}
    for target in targets:
        if target.brand_id not in brand_cache:
            brand = session.get(LaptopBrand, target.brand_id)
            if brand is None:
                raise ValueError(
                    f"Brand with id={target.brand_id} (referenced by target "
                    f"{target.id}) not found."
                )
            brand_cache[target.brand_id] = brand

    brand_names = sorted({b.name for b in brand_cache.values()})
    report = BulkScrapeReport(
        brand_name=brand_names[0] if len(brand_names) == 1 else "+".join(brand_names),
        total_pending=len(targets),
    )

    if progress:
        progress.set_total(len(targets))

    # Preserve the caller's ordering rather than the DB's
    order = {tid: i for i, tid in enumerate(target_ids)}
    for target in sorted(targets, key=lambda t: order[t.id]):
        await _process_target(
            session, target, brand_cache[target.brand_id], report, progress
        )
        if progress and progress.cancel_requested:
            report.cancelled = True
            break

    await _apple_options_after_buy_pages(session, report)
    return _finalise(report, run_ts)
