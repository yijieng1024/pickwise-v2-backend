"""
The weekly pipeline (plan step 11, items 8 to 10): one run of every step, in order.

    python -m app.scripts.weekly_pipeline                      # dry run (default): writes nothing
    python -m app.scripts.weekly_pipeline --limit 5            # dry run, 5 re-scraped pages per site
    python -m app.scripts.weekly_pipeline --apply              # a manual run
    python -m app.scripts.weekly_pipeline --apply --scheduled  # what the daily workflow runs

--scheduled reads the settings (Admin, `pipeline_settings`) first and exits at once,
with no job record, when the pipeline is off or today in Malaysia is not its weekday.
Without it (a manual run) both are ignored. The settings' site switches always apply.

Steps, in order, each one the service function the admin's buttons call:
  lock        another scrape or processing job active: the run is skipped
  crawl       feed crawl of each brand with a site switched on, queueing only those sites
  scrape      bulk scrape of the same sites
  hp_status   HP laptops whose SKUs are all off the store are discontinued; ones the rule
              discontinued that have a SKU on sale again go back to the go-live check
  process     the AI processor over every pending raw row (it runs the go-live check too)
  guides      apply of the latest guide of each kind
  passmark    PassMark CPU and GPU refresh
  go_live     go-live re-check of the held laptops, with this run's benchmarks
  embeddings  laptops the processor wrote, and laptops with no embedding
  pick_scores generate-all, every run

Every run that starts (a skipped or stopped one too) ends with the summary email
(app/pipeline/summary.py) to the report email set in admin; the result says if it went.

One job record (`pipeline.weekly`) holds the whole run: started_by, runs_outside_render
and every step's result. An item that fails (one brand's crawl, one guide, one list) is
recorded and the run goes on; a step that fails as a whole stops the run, and the
result names it and the steps not run.

The dry run reads the database in a read-only transaction, calls no LLM and fetches only
what app/scripts/rescrape_dry_run.py fetches (the re-scraped ROG and HP pages); it prints
what each step would do.

Reads TEST_DATABASE_URL unless WEEKLY_PIPELINE_TARGET=production is set, and checks that
the URL is the database it claims to be (app/common/db_target.py).
"""
import argparse
import asyncio
import collections
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, text
from sqlmodel import Session, select

import app.all_models  # noqa: F401  every table, so a flush can resolve every foreign key
from app.common.db_target import host_of, write_target
from app.common.job_model import BackgroundJob, JobStarter, JobStatus, JobType
from app.pipeline.settings import WEEKDAYS, PipelineSettings, read_settings
from app.pipeline.summary import build_summary, send_summary

MALAYSIA = ZoneInfo("Asia/Kuala_Lumpur")
# The processor's own ceiling per run; a week's pages are far below it.
PROCESS_LIMIT = 1500


# ---------------------------------------------------------------------------
# Whether a scheduled run goes ahead
# ---------------------------------------------------------------------------

def not_due(settings: PipelineSettings, now: datetime, scheduled: bool) -> Optional[str]:
    """Why a run exits before doing anything, or None when it goes ahead. Only a
    scheduled run reads on/off and the weekday; a manual run always goes ahead."""
    if not scheduled:
        return None
    if not settings.enabled:
        return "the pipeline is switched off in admin"
    today = WEEKDAYS[now.astimezone(MALAYSIA).weekday()]
    if today != settings.weekday:
        return f"today is {today} in Malaysia, and the pipeline runs on {settings.weekday}"
    return None


# ---------------------------------------------------------------------------
# The steps of an --apply run
# ---------------------------------------------------------------------------

@dataclass
class Run:
    session: Session
    settings: PipelineSettings
    started_at: datetime
    results: dict = field(default_factory=dict)


class _NoProgress:
    """What PassMark's refresh reports to when the pipeline's job counts steps."""
    cancel_requested = False

    def set_total(self, total: int) -> None:
        pass

    def advance(self, **_: Any) -> None:
        pass


def _brand_id(session: Session, name: str):
    from app.laptops.brand_model import LaptopBrand
    brand = session.exec(select(LaptopBrand).where(func.lower(LaptopBrand.name) == name)).first()
    if brand is None:
        raise ValueError(f"no laptop_brands row named {name!r}")
    return brand.id


def _each(run: Run, items, do: Callable[[Any], dict]) -> dict:
    """*do* for each item; one that raises is recorded as that item's error."""
    out = {}
    for key, item in items:
        try:
            out[key] = do(item)
        except Exception as e:
            run.session.rollback()
            out[key] = {"error": f"{type(e).__name__}: {e}"}
    return out


def step_crawl(run: Run) -> dict:
    from app.scraper.bulk_scraper import run_feed_crawl
    sites = run.settings.sites()
    return _each(run, [(brand, (_brand_id(run.session, brand), hosts)) for brand, hosts in sites.items()],
                 lambda b: asyncio.run(run_feed_crawl(b[0], run.session, hosts=b[1])))


def step_scrape(run: Run) -> dict:
    from app.scraper.bulk_scraper import run_bulk_scrape

    def scrape(item) -> dict:
        report = asyncio.run(run_bulk_scrape(item[0], run.session, hosts=item[1]))
        return {"pages": report.total_pending, "succeeded": report.succeeded, "failed": report.failed,
                "skipped": report.skipped,
                "failed_pages": [{"url": r.url, "error": r.error} for r in report.results if r.status == "failed"],
                "skus_seen": sorted(set(report.skus_seen)), "discontinued_skus": sorted(set(report.discontinued_skus)),
                "removed_skus": sorted(set(report.removed_skus)),
                "prices_confirmed": report.prices_confirmed}

    sites = run.settings.sites()
    return _each(run, [(brand, (_brand_id(run.session, brand), hosts)) for brand, hosts in sites.items()], scrape)


def step_process(run: Run) -> dict:
    from app.processor.engine import process_pending_laptops
    result = process_pending_laptops(run.session, limit=PROCESS_LIMIT)
    result.pop("details", None)  # per-record copies of the lists kept below
    result["igpu_unmapped"] = igpu_unmapped(run.session, result)
    return result


def igpu_unmapped(session: Session, process_result: dict) -> list:
    """The laptops this run wrote whose integrated GPU has no CPU entry (the report counts them)."""
    from app.laptops.laptop_models import Laptop
    from app.pickscore.benchmark_service import unmapped_igpu
    ids = {w["laptop_id"] for w in process_result.get("writes", [])
           if w.get("laptop_id") and w["action"] in ("inserted", "updated")}
    laptops = (session.get(Laptop, uuid.UUID(i)) for i in sorted(ids))
    return [{"laptop_id": str(l.id), "name": l.product_name, "cpu": l.processor_model, "gpu": l.gpu_model}
            for l in laptops if l and unmapped_igpu(l.gpu_model, l.processor_model)]


def step_guides(run: Run) -> dict:
    from app.laptops.price_guide_model import PriceGuideKind
    from app.laptops.price_guide_service import apply_guide, latest_guide
    latest = []
    for kind in PriceGuideKind:
        guide = latest_guide(run.session, kind.value)
        if guide is not None:
            latest.append((kind.value, guide.id))
    run.session.commit()
    return _each(run, latest, lambda guide_id: apply_guide(run.session, guide_id))


def step_passmark(run: Run) -> dict:
    from app.benchmark.passmark_scraper import refresh
    return _each(run, [("cpu", "cpu"), ("gpu", "gpu")], lambda source: refresh(source, run.session, _NoProgress()))


def step_go_live(run: Run) -> dict:
    from app.laptops.go_live import run_go_live_check
    return run_go_live_check(run.session)


def embedding_ids(session: Session, process_result: Optional[dict]) -> list:
    """New laptops and laptops whose page changed: every laptop the processor wrote
    (it is sent only new or changed pages), and every laptop with no embedding."""
    from app.laptops.laptop_models import Laptop, LaptopEmbedding
    written = {w["laptop_id"] for w in (process_result or {}).get("writes", [])
               if w.get("laptop_id") and w["action"] in ("inserted", "updated")}
    missing = session.exec(
        select(Laptop.id).outerjoin(LaptopEmbedding, LaptopEmbedding.laptop_id == Laptop.id)
        .where(LaptopEmbedding.id.is_(None))  # type: ignore[union-attr]
    ).all()
    return sorted(written | {str(i) for i in missing})


def step_embeddings(run: Run) -> dict:
    from uuid import UUID
    from app.embeddings.service import generate_single_laptop_embedding
    ids = embedding_ids(run.session, run.results.get("process"))
    run.session.commit()
    failed = []
    for laptop_id in ids:
        result = generate_single_laptop_embedding(run.session, UUID(laptop_id))
        if result.get("status") != "success":
            run.session.rollback()
            failed.append({"laptop_id": laptop_id, "error": result.get("message")})
    return {"embedded": len(ids) - len(failed), "failed": failed}


def went_live(results: dict) -> list[dict]:
    """Every laptop this run made active: at the end of processing, and in the re-check."""
    return [*((results.get("process") or {}).get("go_live") or {}).get("activated", []),
            *(results.get("go_live") or {}).get("activated", [])]


def price_changes(session: Session, since: datetime) -> list[dict]:
    """Every price written since *since* that differs from the laptop's price before it:
    the processor's and the guide apply's, read from laptop_price_history, where both
    record a change. A laptop's first price is not a change."""
    from app.laptops.laptop_models import Laptop, LaptopPriceHistory
    rows = session.exec(
        select(LaptopPriceHistory, Laptop.model_code, Laptop.product_name)
        .join(Laptop, Laptop.id == LaptopPriceHistory.laptop_id)
        .where(LaptopPriceHistory.recorded_at >= since)
        .order_by(LaptopPriceHistory.recorded_at, LaptopPriceHistory.id)  # type: ignore[arg-type]
    ).all()
    changes = []
    for row, model_code, product_name in rows:
        before = session.exec(
            select(LaptopPriceHistory.price_rm).where(
                LaptopPriceHistory.laptop_id == row.laptop_id, LaptopPriceHistory.recorded_at < row.recorded_at)
            .order_by(LaptopPriceHistory.recorded_at.desc())  # type: ignore[attr-defined]
        ).first()
        if before is not None and before != row.price_rm:
            changes.append({"laptop_id": str(row.laptop_id), "model_code": model_code, "product_name": product_name,
                            "old_price": before, "new_price": row.price_rm, "source": row.source})
    return changes


def _sku_host(brand: str, product_name: str) -> Optional[str]:
    """The re-scraped site a laptop's SKUs are read from, or None when its pages are not
    fetched every run. ponytail: ROG by name, since nothing links a laptop to its page;
    a ROG model sold on www.asus.com would be checked against rog.asus.com."""
    if brand == "hp":
        return "www.hp.com"
    if brand == "asus" and product_name.strip().lower().startswith("rog"):
        return "rog.asus.com"
    return None


def gone_laptops(laptops: list[dict], seen: set[str], excluded: set[str], hosts: set[str]) -> list[dict]:
    """Laptops on a site this run scraped, with a SKU, none of it in *seen* (sku_key form),
    and not on a page that failed this run, which "likely gone" covers. Pure."""
    from app.laptops.price_guide import sku_key
    out = []
    for l in laptops:
        if l["host"] not in hosts or not l["skus"] or l["laptop_id"] in excluded:
            continue
        if any(sku_key(s) in seen for s in l["skus"]):
            continue
        last = l.get("last_seen")
        out.append({**{k: l[k] for k in ("laptop_id", "model_code", "product_name", "skus")},
                    "last_seen": last.isoformat() if last else None})
    return out


def skus_gone(session: Session, steps: dict, sites: dict, now: datetime) -> list[dict]:
    """Stamp laptop_skus.last_seen_at for every SKU this run's scrape saw, then list the
    active laptops whose SKUs it did not (Jack, 2026-11-15). Notify only: no status moves."""
    from app.laptops.brand_model import LaptopBrand
    from app.laptops.laptop_models import Laptop, LaptopSku, LaptopStatus
    from app.laptops.price_guide import sku_key
    from app.scraper.bulk_scraper import RESCRAPED_HOSTS, page_laptops
    scrapes = {b: r for b, r in (steps.get("scrape") or {}).items() if "error" not in r}
    seen = {sku_key(s) for r in scrapes.values() for s in r.get("skus_seen") or []}
    hosts = {h for b in scrapes for h in sites.get(b, [])} & RESCRAPED_HOSTS
    if not seen or not hosts:
        return []
    rows = session.exec(select(LaptopSku)).all()
    for row in rows:
        if sku_key(row.sku) in seen:
            row.last_seen_at = now
            session.add(row)
    excluded = {l["laptop_id"] for b, r in scrapes.items()
                for found in page_laptops(session, _brand_id(session, b),
                                          [p["url"] for p in r.get("failed_pages") or []]).values()
                for l in found}
    by_laptop: dict = collections.defaultdict(list)
    for row in rows:
        by_laptop[row.laptop_id].append(row)
    laptops = []
    for l, brand in session.exec(
        select(Laptop, LaptopBrand.name).join(LaptopBrand, LaptopBrand.id == Laptop.brand_id)
        .where(Laptop.status == LaptopStatus.ACTIVE.value).order_by(Laptop.model_code)
    ).all():
        own = by_laptop.get(l.id, [])
        stamps = [r.last_seen_at for r in own if r.last_seen_at]
        laptops.append({"laptop_id": str(l.id), "model_code": l.model_code, "product_name": l.product_name,
                        "skus": sorted({*(r.sku for r in own), *([l.manufacturer_sku] if l.manufacturer_sku else [])}),
                        "last_seen": max(stamps) if stamps else None,
                        "host": _sku_host(brand.lower(), l.product_name)})
    session.commit()
    return gone_laptops(laptops, seen, excluded, hosts)


# ---------------------------------------------------------------------------
# HP discontinued (Jack, 2026-12-09)
# ---------------------------------------------------------------------------

# HP's product number is the last word of its page's URL: ...-dj6m3pa.html, ...-bv5x9pt-1.html.
_HP_URL_SKU = re.compile(r"-([a-z0-9]{6,8})(?:-\d)?\.html$", re.I)


def hp_gone_skus(scrape: dict) -> set[str]:
    """sku_key of every HP SKU this scrape found discontinued: a page that loaded with HP's
    schema.org/Discontinued marker, or one that redirects to laptops-tablets.html (its SKU
    is the URL's, as the page never loaded). A SKU whose page loaded without the marker in
    this scrape is live, and wins when two pages share a code. Pure. HP only: ASUS redirects
    are checked by hand."""
    from app.laptops.price_guide import sku_key
    gone = {sku_key(s) for s in scrape.get("discontinued_skus") or []}
    for page in scrape.get("failed_pages") or []:
        code = _HP_URL_SKU.search(page["url"])
        if code and "laptops-tablets.html" in (page.get("error") or ""):
            gone.add(sku_key(code.group(1)))
    live = {sku_key(s) for s in scrape.get("skus_seen") or []} - {sku_key(s) for s in scrape.get("discontinued_skus") or []}
    return gone - live


def discontinued_laptops(laptops: list[dict], gone: set[str]) -> tuple[list[dict], list[dict]]:
    """(to discontinue, kept active). A laptop is discontinued only when it has SKUs and
    every one is in *gone* (sku_key form); one with a SKU still on sale stays active and is
    listed with the SKUs that are gone. A laptop with no SKU is never touched. Pure."""
    from app.laptops.price_guide import sku_key
    changed, kept = [], []
    for l in laptops:
        keys = {sku_key(s) for s in l["skus"]}
        down = sorted(s for s in l["skus"] if sku_key(s) in gone)
        entry = {k: l[k] for k in ("laptop_id", "model_code", "product_name", "skus")}
        if keys and keys <= gone:
            changed.append(entry)
        elif down:
            kept.append({**entry, "discontinued_skus": down})
    return changed, kept


def hp_active_laptops(session: Session) -> list[dict]:
    """Every active HP laptop with its SKUs (laptop_skus and manufacturer_sku). Only active
    ones: a suspended, inactive or already discontinued laptop is never touched."""
    from app.laptops.brand_model import LaptopBrand
    from app.laptops.laptop_models import Laptop, LaptopSku, LaptopStatus
    skus: dict = collections.defaultdict(set)
    for laptop_id, sku in session.exec(select(LaptopSku.laptop_id, LaptopSku.sku)).all():
        skus[laptop_id].add(sku)
    out = []
    for l in session.exec(
        select(Laptop).join(LaptopBrand, LaptopBrand.id == Laptop.brand_id)
        .where(func.lower(LaptopBrand.name) == "hp", Laptop.status == LaptopStatus.ACTIVE.value)
        .order_by(Laptop.model_code)
    ).all():
        out.append({"laptop_id": str(l.id), "model_code": l.model_code, "product_name": l.product_name,
                    "skus": sorted({*skus.get(l.id, ()), *([l.manufacturer_sku] if l.manufacturer_sku else [])})})
    return out


def hp_live_skus(scrape: dict) -> set[str]:
    """sku_key of every HP SKU whose page loaded this scrape without the Discontinued marker. Pure."""
    from app.laptops.price_guide import sku_key
    return {sku_key(s) for s in scrape.get("skus_seen") or []} - {sku_key(s) for s in scrape.get("discontinued_skus") or []}


def reactivated_laptops(laptops: list[dict], live: set[str]) -> list[dict]:
    """The laptops (discontinued by the HP rule, with their SKUs) that have at least one SKU in *live*. Pure."""
    from app.laptops.price_guide import sku_key
    return [{k: l[k] for k in ("laptop_id", "model_code", "product_name", "skus")}
            for l in laptops if any(sku_key(s) in live for s in l["skus"])]


HP_RULE = "hp_rule"  # laptops.discontinued_by: set by this rule, and the only thing it ever undoes


def hp_discontinued_by_rule(session: Session) -> list[dict]:
    """HP laptops the rule discontinued and an admin has not touched since (PUT clears the marker)."""
    from app.laptops.laptop_models import Laptop, LaptopSku, LaptopStatus
    skus: dict = collections.defaultdict(set)
    for laptop_id, sku in session.exec(select(LaptopSku.laptop_id, LaptopSku.sku)).all():
        skus[laptop_id].add(sku)
    return [{"laptop_id": str(l.id), "model_code": l.model_code, "product_name": l.product_name,
             "skus": sorted({*skus.get(l.id, ()), *([l.manufacturer_sku] if l.manufacturer_sku else [])})}
            for l in session.exec(select(Laptop).where(
                Laptop.status == LaptopStatus.DISCONTINUED.value, Laptop.discontinued_by == HP_RULE)).all()]


def mark_discontinued(session: Session, changed: list[dict]) -> None:
    """Status and who did it, through the ORM so updated_at is stamped."""
    from uuid import UUID
    from app.laptops.laptop_models import Laptop, LaptopStatus
    for entry in changed:
        laptop = session.get(Laptop, UUID(entry["laptop_id"]))
        if laptop is not None and laptop.status == LaptopStatus.ACTIVE.value:
            laptop.status = LaptopStatus.DISCONTINUED.value
            laptop.discontinued_by = HP_RULE
            session.add(laptop)
    session.commit()


def mark_reactivated(session: Session, back: list[dict]) -> None:
    """Back into the go-live check, not straight to active: inactive and held, so the check
    decides (price, benchmarks) in this run or the next. Only a laptop the rule discontinued."""
    from uuid import UUID
    from app.laptops.laptop_models import Laptop, LaptopStatus
    for entry in back:
        laptop = session.get(Laptop, UUID(entry["laptop_id"]))
        if laptop is not None and laptop.status == LaptopStatus.DISCONTINUED.value and laptop.discontinued_by == HP_RULE:
            laptop.status = LaptopStatus.INACTIVE.value
            laptop.go_live_held = True
            laptop.go_live_failures = None
            laptop.discontinued_by = None
            session.add(laptop)
    session.commit()


def stamp_sku_gone(session: Session, scrape: dict, now: datetime) -> dict:
    """laptop_skus.gone_at from this scrape: set (once) on a SKU found gone, cleared on one
    on sale again. The SKU-price rule reads it. A SKU this scrape did not fetch is left as it is."""
    return stamp_gone(session, hp_gone_skus(scrape), hp_live_skus(scrape), now)


def rog_gone_skus(scrape: dict) -> set[str]:
    """ROG SKUs a fetched page no longer lists, unless another page lists them now."""
    from app.laptops.price_guide import sku_key
    return {sku_key(s) for s in scrape.get("removed_skus") or []} - {sku_key(s) for s in scrape.get("skus_seen") or []}


def rog_live_skus(scrape: dict) -> set[str]:
    from app.laptops.price_guide import sku_key
    return {sku_key(s) for s in scrape.get("skus_seen") or []}


def stamp_gone(session: Session, gone: set[str], live: set[str], now: datetime) -> dict:
    from app.laptops.laptop_models import LaptopSku
    from app.laptops.price_guide import sku_key
    went, back = [], []
    for row in session.exec(select(LaptopSku)).all():
        key = sku_key(row.sku)
        if key in gone and row.gone_at is None:
            row.gone_at = now
            went.append(row.sku)
        elif key in live and key not in gone and row.gone_at is not None:
            row.gone_at = None
            back.append(row.sku)
        else:
            continue
        session.add(row)
    session.commit()
    return {"gone": went, "back_on_sale": back}


def sku_price_changes(session: Session, apply: bool, gone: frozenset = frozenset(),
                      host: str = "www.hp.com") -> list[dict]:
    """Active laptops of one re-scraped site (HP, or ROG: rog.asus.com) whose price is not the lowest of their SKUs still on sale (rule_price),
    old and new. With *apply*, writes the new price and a price-history row (source page), like
    any other price change; *gone* adds SKUs (sku_key form) to treat as gone, for a dry run that
    has not stamped them."""
    from app.laptops.brand_model import LaptopBrand
    from app.laptops.laptop_models import Laptop, LaptopPriceHistory, LaptopSku, LaptopStatus, PriceSource
    from app.laptops.price_guide import sku_key
    from app.laptops.sku_price import rule_price
    skus: dict = collections.defaultdict(list)
    for row in session.exec(select(LaptopSku)).all():
        skus[row.laptop_id].append((row.price_rm, bool(row.gone_at) or sku_key(row.sku) in gone))
    changes = []
    for l, brand in session.exec(
        select(Laptop, LaptopBrand.name).join(LaptopBrand, LaptopBrand.id == Laptop.brand_id)
        .where(Laptop.status == LaptopStatus.ACTIVE.value).order_by(Laptop.model_code)
    ).all():
        if _sku_host(brand.lower(), l.product_name) != host:
            continue
        new = rule_price(l.price_rm, skus.get(l.id, []))
        if new and new != l.price_rm:
            changes.append({"laptop_id": str(l.id), "model_code": l.model_code, "product_name": l.product_name,
                            "old_price": l.price_rm, "new_price": new, "source": PriceSource.PAGE.value})
            if apply:
                l.price_rm = new
                session.add(l)
                session.add(LaptopPriceHistory(laptop_id=l.id, price_rm=new, source=PriceSource.PAGE.value))
    if apply:
        session.commit()
    return changes


def hp_status_changes(session: Session, scrape: dict) -> dict:
    """The HP rule on one scrape: discontinue active laptops whose SKUs are all gone, send
    back the ones the rule discontinued that have a SKU on sale again. Never touches a
    laptop discontinued by hand."""
    stamp_sku_gone(session, scrape, datetime.now(timezone.utc))
    sku_price_changes(session, apply=True)  # history rows carry them into the email's price changes
    changed, kept = discontinued_laptops(hp_active_laptops(session), hp_gone_skus(scrape))
    back = reactivated_laptops(hp_discontinued_by_rule(session), hp_live_skus(scrape))
    mark_discontinued(session, changed)
    mark_reactivated(session, back)
    return {"discontinued": changed, "kept": kept, "reactivated": back}


def step_hp_status(run: Run) -> dict:
    """After the scrape and before processing, so a re-activated laptop meets this run's go-live
    check. {} when the HP scrape did not run or failed."""
    scrape = (run.results.get("scrape") or {}).get("hp")
    if not scrape or "error" in scrape or "www.hp.com" not in run.settings.sites().get("hp", []):
        return {}
    return hp_status_changes(run.session, scrape)


def step_rog_status(run: Run) -> dict:
    """ROG SKUs off their page get gone_at (back on a page: cleared), then ROG laptops take the
    lowest price among their SKUs on sale. {} when the ASUS scrape did not run or failed."""
    scrape = (run.results.get("scrape") or {}).get("asus")
    if not scrape or "error" in scrape or "rog.asus.com" not in run.settings.sites().get("asus", []):
        return {}
    out = stamp_gone(run.session, rog_gone_skus(scrape), rog_live_skus(scrape), datetime.now(timezone.utc))
    out["price_changes"] = len(sku_price_changes(run.session, apply=True, host="rog.asus.com"))
    return out


def step_pick_scores(run: Run, generate: Optional[Callable[[Session], dict]] = None) -> dict:
    """Generate-all on every run (Jack, 2026-11-15): processing can change a scored spec
    with no price change and nothing going live (job 96e4fef1), and one run a week is cheap."""
    if generate is None:
        from app.laptops.pickscore_general import generate_all_pick_scores as generate
    return generate(run.session)


STEPS: tuple[tuple[str, Callable[[Run], dict]], ...] = (
    ("crawl", step_crawl),
    ("scrape", step_scrape),
    ("hp_status", step_hp_status),
    ("rog_status", step_rog_status),
    ("process", step_process),
    ("guides", step_guides),
    ("passmark", step_passmark),
    ("go_live", step_go_live),
    ("embeddings", step_embeddings),
    ("pick_scores", step_pick_scores),
)


def run_steps(run: Run, steps=STEPS, on_step: Optional[Callable[[str], None]] = None) -> dict:
    """Each step in order. One that raises stops the run: the result names it, its
    error, and the steps after it, which did not run."""
    run.results = {}
    for i, (name, step) in enumerate(steps):
        try:
            run.results[name] = step(run)
        except Exception as e:
            run.session.rollback()
            return {"steps": run.results, "stopped_at": name, "error": f"{type(e).__name__}: {e}",
                    "not_run": [later for later, _ in steps[i + 1:]]}
        if on_step:
            on_step(name)
    return {"steps": run.results, "stopped_at": None}


def busy_job(session: Session) -> Optional[str]:
    """The id of an active scrape or processing job, which skips the run; None if free.
    The lock check the admin's buttons use, dead-worker rule included."""
    from app.common.job_service import refuse_if_running
    try:
        refuse_if_running(session, JobType.SCRAPE_AND_PROCESS, "another scrape or processing job is active")
    except HTTPException as refused:
        return refused.detail["job_id"]
    return None


def apply(engine, settings: PipelineSettings, scheduled: bool) -> dict:
    """An --apply run under one job record. Returns the job's result."""
    from app.common.job_service import JobProgress, create_job

    steps = STEPS  # read once: the job's total and the steps run must be the same list
    with Session(engine) as session:
        started_at = datetime.now(timezone.utc)
        busy = busy_job(session)
        job = create_job(
            session, job_type=JobType.WEEKLY_PIPELINE, total_count=0 if busy else len(steps),
            params={"scheduled": scheduled, "sites": settings.sites()},
            started_by=JobStarter.SCHEDULE if scheduled else JobStarter.ADMIN, runs_outside_render=True,
        )
        job_id = job.id
        # End this session's transaction before JobProgress writes the job in its own
        # sessions: a skipped run never uses this one again, and a transaction left
        # open here is rolled back on close, over those writes when they share a
        # connection (the integration tier).
        session.commit()
        progress = JobProgress(job_id)
        progress.mark_processing()
        try:
            if busy:
                result = {"skipped": f"another scrape or processing job is active (job {busy})"}
            else:
                result = run_steps(Run(session, settings, started_at), steps, on_step=lambda name: progress.advance(item=name))
                result["went_live"] = went_live(result["steps"])
                result["price_changes"] = price_changes(session, started_at)
                result["skus_gone"] = skus_gone(session, result["steps"], settings.sites(), datetime.now(timezone.utc))
                session.commit()
        except Exception as e:
            progress.mark_failed(f"{type(e).__name__}: {e}")
            raise
        result["email"] = send_summary(result, settings.report_email, settings.price_jump_percent, job_id=str(job_id))
        if result.get("stopped_at"):
            progress.mark_failed(f"stopped at {result['stopped_at']}: {result['error']}", result)
        else:
            progress.mark_completed(result)
        return {"job_id": str(job_id), **result}


# ---------------------------------------------------------------------------
# The dry run
# ---------------------------------------------------------------------------

def dry_run(session: Session, settings: PipelineSettings, limit: Optional[int]) -> dict:
    """What each step would do, printed as it goes. Reads only; the caller's transaction
    is read-only, so a write anywhere below fails instead of happening."""
    from app.benchmark.model import CPUBenchmark, GPUBenchmark
    from app.laptops.go_live import failed_conditions
    from app.laptops.laptop_models import Laptop, LaptopStatus
    from app.laptops.price_guide_model import PriceGuideKind
    from app.laptops.price_guide_service import latest_guide, preview
    from app.scraper.bulk_scraper import bulk_targets
    from app.scraper.models import RawScrapLaptop
    from app.scripts import rescrape_dry_run as rescrape

    sites = settings.sites()
    hosts = {h for hs in sites.values() for h in hs}
    out: dict = {"steps": {}}

    active = session.exec(
        select(BackgroundJob).where(BackgroundJob.job_type.in_(JobType.SCRAPE_AND_PROCESS))  # type: ignore[attr-defined]
        .where(BackgroundJob.status.in_(JobStatus.ACTIVE))  # type: ignore[attr-defined]
    ).first()
    print(f"lock        {'BUSY: job ' + str(active.id) + ' (' + active.job_type + '), the run would be skipped' if active else 'free'}")
    if active:
        out["skipped"] = f"another scrape or processing job is active (job {active.id})"

    print("crawl       " + "; ".join(f"{b} ({', '.join(h)})" for b, h in sites.items())
          + ". Not fetched in a dry run")

    queued = {}
    for brand, brand_hosts in sites.items():
        targets = [t for t in bulk_targets(session, _brand_id(session, brand))
                   if t.url.split("/")[2].lower() in brand_hosts]
        queued[brand] = len(targets)
    print("scrape      " + ", ".join(f"{b} {n} pages" for b, n in queued.items())
          + " (already queued; the crawl may add more)")

    connection = session.connection()
    targets = [t for t in rescrape.read_targets(connection) if t.url.split("/")[2].lower() in hosts]
    if limit:
        by_site: dict = collections.defaultdict(list)
        for t in targets:
            by_site[t.url.split("/")[2].lower()].append(t)
        targets = [t for site in by_site.values() for t in site[:limit]]
    stored, laptops = rescrape.read_stored(connection), rescrape.read_laptops(connection)
    # The fetch takes minutes: give the connection back for it, or Supabase drops it
    # idle, then read on in a new read-only transaction.
    session.rollback()
    variants, failures = asyncio.run(rescrape.fetch(targets, stored))
    session.execute(text("SET TRANSACTION READ ONLY"))
    rows = rescrape.plan(variants, laptops)
    counts = collections.Counter(r["outcome"] for r in rows)
    print(f"            re-scrape of {len(targets)} ROG/HP pages: {len(rows)} variants, {len(failures)} failed fetches | "
          + ", ".join(f"{k} {counts[k]}" for k in ("unchanged", "no SKU", "SKU", "attach", "insert", "slug")))
    # Per brand, the shape the real run's scrape step has, which the email reads.
    out["steps"]["scrape"] = {brand: {"pages": queued[brand], "failed_pages": [
        {"url": u, "error": e} for u, e in failures if u.split("/")[2].lower() in sites[brand]]} for brand in sites}
    out["rescrape"] = dict(counts)

    pending = session.exec(
        select(func.count()).select_from(RawScrapLaptop).where(RawScrapLaptop.processing_status.in_(("pending", "failed")))
    ).one()
    to_process = sum(counts[k] for k in ("SKU", "attach", "insert", "slug"))
    print(f"process     {pending} raw rows pending or failed now, plus {to_process} re-scraped variants that changed"
          f" ({counts['insert']} would insert, {counts['attach']} attach a SKU). No LLM in a dry run")
    out["steps"]["process"] = {
        "pending_now": pending, "rescraped_changed": to_process,
        "sku_price_differences": [
            {"laptop_id": str(d["laptop"].id), "model_code": d["laptop"].model_code, "kept_price": d["kept"],
             "other_skus": d["prices"]} for d in rescrape.price_differences(rows)],
    }

    fills: list[dict] = []
    guides = {}
    for kind in PriceGuideKind:
        guide = latest_guide(session, kind.value)
        if guide is None:
            continue
        p = preview(session, guide)
        fill = [m for m in p["matched"] if m["action"] == "fill"]
        fills += [{"laptop_id": m["id"], "model_code": m["model_code"], "product_name": m["product_name"],
                   "old_price": m["price_rm"], "new_price": m["guide_price_rm"], "source": "guide"}
                  for m in fill if m["price_rm"]]
        guides[kind.value] = {"guide": guide.filename, "filled": len(fill), **p["counts"]}
        print(f"guides      {kind.value}: {guide.filename} ({guide.uploaded_at:%Y-%m-%d}) would fill {len(fill)},"
              f" {p['counts']['differs_from_guide']} differ, {p['counts']['ambiguous'] + p['counts']['conflict']} unclear")
    out["steps"]["guides"] = guides
    out["price_changes"] = fills

    print("passmark    would refresh the CPU and GPU lists. Not fetched in a dry run")

    held = session.exec(select(Laptop).where(Laptop.go_live_held == True)  # noqa: E712
                        .where(Laptop.status == LaptopStatus.INACTIVE.value)).all()
    cpu = [(r.cpu_name, r.cpu_mark) for r in session.exec(select(CPUBenchmark)).all()]
    gpu = [(r.gpu_name, r.gpu_mark) for r in session.exec(select(GPUBenchmark)).all()]
    go = {"checked": len(held), "activated": [], "held": [], "no_family": []}
    for laptop in held:
        entry = {"laptop_id": str(laptop.id), "model_code": laptop.model_code, "product_name": laptop.product_name}
        failed = failed_conditions(laptop, 0, cpu, gpu)
        (go["held"].append({**entry, "failed": failed}) if failed else go["activated"].append(entry))
    print(f"go_live     {len(held)} held now: {len(go['activated'])} would go live, {len(go['held'])} stay held"
          " (before this run's new laptops and benchmarks)")
    out["steps"]["go_live"] = go
    out["went_live"] = go["activated"]

    missing = len(embedding_ids(session, None))
    print(f"embeddings  {missing} laptops have no embedding, plus every laptop the processor writes")

    print("pick_scores generate-all, every run")

    subject, body, _ = build_summary(out, settings.price_jump_percent)
    to = settings.report_email or "nobody: no report email is set in admin, so none is sent"
    print(f"\nemail to {to}\nSubject: {subject}\n\n{body}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="do the run (default: dry run, writes nothing)")
    parser.add_argument("--scheduled", action="store_true", help="exit unless switched on and today is the weekday")
    parser.add_argument("--limit", type=int, help="dry run only: the first N re-scraped pages of each site")
    args = parser.parse_args()

    from dotenv import load_dotenv
    load_dotenv()
    url = write_target("WEEKLY_PIPELINE_TARGET")
    # Every service reads app.database.engine, built from settings.database_url on first
    # use: point it at the checked URL before anything touches it.
    os.environ["DATABASE_URL"] = url
    from app.database import engine

    print(f"{'run' if args.apply else 'dry run'} against {host_of(url)}"
          f"{'' if args.apply else '; nothing is written'}")
    with Session(engine) as session:
        settings = read_settings(session)
        session.expunge_all()
    reason = not_due(settings, datetime.now(timezone.utc), args.scheduled)
    if reason:
        print(f"not today: {reason}. Exiting with no job record")
        return 0

    if args.apply:
        result = apply(engine, settings, args.scheduled)
        print(f"job {result['job_id']}: " + (result.get("skipped") or (
            f"stopped at {result['stopped_at']}" if result.get("stopped_at") else "completed")))
        return 1 if result.get("stopped_at") else 0

    with Session(engine) as session:
        session.execute(text("SET TRANSACTION READ ONLY"))
        dry_run(session, settings, args.limit)
        session.rollback()
    return 0


if __name__ == "__main__":
    sys.exit(main())
