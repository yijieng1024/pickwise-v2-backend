from datetime import datetime, timezone
import json
import re
import time
from functools import lru_cache
from typing import List, Optional, cast

from sqlalchemy import func
from sqlmodel import Session, select

from app.common import llm_config
from app.common.llm import build_llm
from app.common.llm_config import MODEL_OPTIONS
from app.common.llm_usage import LLMFeature
from app.common.rate_limit import build_gemma_limiter
from langchain_core.prompts import ChatPromptTemplate

from app.logger import get_logger
from app.laptops.family_service import resolve_family_id
from app.laptops.go_live import run_go_live_check
from app.laptops.laptop_models import Laptop, LaptopPriceHistory, LaptopSku, LaptopStatus, PriceSource
from app.laptops.sku_price import rule_price
from app.laptops.sku_match import MODEL_CODE_RE as _MODEL_CODE_RE, choose_without_sku, model_code, names_code, page_colour, page_specs, same_machines
from app.laptops.price_guide import sku_key
from app.laptops.laptop_category_model import LaptopCategory
from app.scraper.models import RawScrapLaptop
from app.laptops.brand_model import LaptopBrand
from app.processor import apple_buy, apple_fields
from app.processor.apple_name import (
    SECTION_LIMIT,
    SplitFailed,
    UnknownLine,
    brightness,
    build_name,
    chip_of,
    processor_name,
    product_and_line,
    size_sections,
)
from app.processor.schemas import ExtractedLaptopCategories, ExtractedLaptopFamily
from app.taxonomy.category_model import Category

_SIZE_TOKEN_RE = re.compile(r"(\d{2})[-_]inch")


logger = get_logger(__name__)


def _filter_variant_images(
    image_urls: Optional[List[str]], display_size_inch: Optional[float]
) -> List[str]:
    """
    One raw scrape can cover a whole family (e.g. MacBook Air 13" + 15"), but
    each Laptop variant should only carry its own size's images. Keep URLs
    whose size token matches the variant's display_size_inch (13.6 → "13"),
    keep size-agnostic URLs, and drop /meta/…_og.png social-preview cards
    still present in older raw rows.
    """
    size_token = str(int(display_size_inch)) if display_size_inch else None
    filtered = []
    for url in image_urls or []:
        url_lower = url.lower()
        if "/meta/" in url_lower or "_og." in url_lower:
            continue
        sizes_in_url = _SIZE_TOKEN_RE.findall(url_lower)
        if sizes_in_url and size_token and size_token not in sizes_in_url:
            continue
        filtered.append(url)
    # Vendors reuse a photo across sizes (HP ships the 14" file on the 16"
    # OmniBook 5), so a size filter that drops everything is wrong, not strict.
    return filtered or [u for u in image_urls or [] if "/meta/" not in u.lower() and "_og." not in u.lower()]


def _resolve_category(
    session: Session, name: str, category_map: dict[str, Category]
) -> Optional[Category]:
    """
    Case-insensitive lookup against the categories already in the DB;
    creates the category when the model proposed a tag that doesn't exist
    yet. category_map is shared across all variants of a run so a tag
    created for variant 1 is reused (not duplicated) by variant 2.
    """
    cleaned = name.strip()
    if not cleaned:
        return None
    key = cleaned.lower()
    if key in category_map:
        return category_map[key]

    category = Category(name=cleaned)
    session.add(category)
    session.commit()
    session.refresh(category)
    category_map[key] = category
    return category


def _sync_laptop_categories(
    session: Session,
    laptop_id,
    tag_names: List[str],
    category_map: dict[str, Category],
) -> int:
    """
    Attach the model-chosen tags to the laptop via the laptop_categories
    junction. Additive on purpose: links added manually by admins are never
    removed when a raw row is re-processed.
    """
    existing_ids = {
        link.category_id
        for link in session.exec(
            select(LaptopCategory).where(LaptopCategory.laptop_id == laptop_id)
        ).all()
    }

    added = 0
    for name in tag_names:
        category = _resolve_category(session, name, category_map)
        if category is None or category.id in existing_ids:
            continue
        session.add(LaptopCategory(laptop_id=laptop_id, category_id=category.id))
        existing_ids.add(category.id)
        added += 1

    if added:
        session.commit()
    return added


# Where a scraper leaves the maker's SKU in a raw row: ROG pages as "SKU", HP pages
# as the part number in their own spec table.
_SKU_KEYS = ("SKU", "Product Info / Sku")


def raw_sku(raw_specs_dump: Optional[dict]) -> Optional[str]:
    """The maker's SKU in a raw row, if its scraper found one (see _SKU_KEYS)."""
    features = (raw_specs_dump or {}).get("scraped_features")
    if not isinstance(features, dict):
        return None
    for key in _SKU_KEYS:
        sku = features.get(key)
        if isinstance(sku, str) and sku.strip():
            return sku.strip()
    return None


# The model wrote "Ryzen™ 5" back as "Ryzen⁵" and "Ryzen™ 9" as "Ryzen⁴ 9", so the marks
# are taken out of what it reads. A space stays where there was none ("Ryzen™5"), so a
# digit after the mark is still its own word.
# \x99, or a ’ straight after a brand word, is a mis-decoded ™.
_MARKS = re.compile(r"(?:[™®℠\x99]|(?<=Ryzen)’|(?<=Radeon)’|(?<=Core)’|(?<=Intel)’|(?<=XDNA)’|(?<=NVMe)’|(?<=DisplayPort)’)+(\s*)")
_SUPERSCRIPT_DIGIT = re.compile("[\u00b9\u00b2\u00b3\u2070-\u2079]")


def strip_marks(text: str) -> str:
    return _MARKS.sub(lambda m: m.group(1) or " ", text)


def superscript_fields(fields: dict) -> dict:
    """The CPU and GPU values that still hold a superscript digit. Reported, never converted:
    in "Ryzen⁴ 9" the digit is not part of the model, so there is no safe rule."""
    return {k: fields[k] for k in ("processor_model", "gpu_model")
            if isinstance(fields.get(k), str) and _SUPERSCRIPT_DIGIT.search(fields[k])}


# An ASUS or Acer model code or SKU: S5406SAL, G615L-MS5068W, A715-59G-54Q6.
# Three digits at least, so a line name such as "S14" is not read as a code.


def check_model_code(
    product_name: str, raw_name: str, sku: Optional[str], raw_specs: str
) -> tuple[str, list[str]]:
    """
    `product_name` with any code the LLM invented swapped for the raw one, and
    the invented codes. A code found in the raw name or SKU stands; so does one
    found in the specs, because names also carry parts (N4500, RTX5070). A raw
    row with no code has nothing to check against, so the name is left alone.
    """
    name_codes = _MODEL_CODE_RE.findall(raw_name)
    sku_codes = _MODEL_CODE_RE.findall(sku or "")
    if not name_codes and not sku_codes:
        return product_name, []

    # "RTX™ 5070" in the specs is "RTX5070" in a name
    stated = re.sub(r"[\s®™]", "", raw_specs)
    invented = [
        code for code in dict.fromkeys(_MODEL_CODE_RE.findall(product_name))
        if code not in name_codes and code not in sku_codes and code not in stated
    ]
    raw_code = max(name_codes or sku_codes, key=len)
    for code in invented:
        product_name = re.sub(rf"\b{re.escape(code)}\b", raw_code, product_name)
    return product_name, invented


def _variant_fields(variant, brand_id, image_urls, raw_specs_dump) -> dict:
    """An extracted variant as Laptop columns. Shared by the generic path and the Apple
    buy-page path, which overrides the identity fields."""
    return dict(
            # Part 1: Core Identifiers
            brand_id=brand_id,
            model_code=variant.model_code.lower(),
            product_name=variant.product_name,
            release_year=variant.release_year,
            price_rm=variant.price_rm,

            # Part 2: Processor & AI Engine
            processor_brand=variant.processor_brand,
            processor_model=variant.processor_model,
            processor_ghz=variant.processor_ghz,
            cpu_cores=variant.cpu_cores,
            cpu_threads=variant.cpu_threads,
            npu_model=variant.npu_model,
            npu_tops=variant.npu_tops,
            ai_ready=variant.ai_ready,
            ai_features=variant.ai_features,

            # Part 3: Graphics & Hardware Acceleration
            gpu_brand=variant.gpu_brand,
            gpu_model=variant.gpu_model,
            gpu_cores=variant.gpu_cores,
            media_engine_details=variant.media_engine_details,

            # Part 4: Memory & Storage
            ram_gb=variant.ram_gb,
            ram_type=variant.ram_type,
            ram_upgradable=variant.ram_upgradable,
            max_ram_gb=variant.max_ram_gb,
            ssd_gb=variant.ssd_gb,
            storage_type=variant.storage_type,
            storage_upgradable=variant.storage_upgradable,
            expansion_slots_summary=variant.expansion_slots_summary,

            # Part 5: Display & External Video
            display_size_inch=variant.display_size_inch,
            display_resolution=variant.display_resolution,
            display_type=variant.display_type,
            display_refresh_rate_hz=variant.display_refresh_rate_hz,
            display_brightness_nits=variant.display_brightness_nits,
            touchscreen=variant.touchscreen,
            external_display_support=variant.external_display_support,

            # Part 6: Build, Battery & Connectivity
            weight_kg=variant.weight_kg,
            dimensions_cm=variant.dimensions_cm,
            battery_wh=variant.battery_wh,
            power_supply_details=variant.power_supply_details,
            os=variant.os,
            colors=variant.colors,
            ports_summary=variant.ports_summary,
            wifi_standard=variant.wifi_standard,
            bluetooth_version=variant.bluetooth_version,

            # Part 7: Peripherals, Input & Audio
            keyboard_touchpad_details=variant.keyboard_touchpad_details,
            audio_details=variant.audio_details,
            camera_details=variant.camera_details,
            facial_recognition=variant.facial_recognition,
            fingerprint_reader=variant.fingerprint_reader,

            # Part 8: Security, Certifications & Extras
            security_features=variant.security_features,
            materials_and_certifications=variant.materials_and_certifications,
            microsoft_office_included=variant.microsoft_office_included,
            bundled_accessories=variant.bundled_accessories,
            warranty_details=variant.warranty_details,

            # Part 9: External/Raw Assets
            raw_specs=variant.unmapped_specs if variant.unmapped_specs else {"ai_extraction_source": raw_specs_dump},
            image_urls=_filter_variant_images(
                image_urls, variant.display_size_inch
            ),
    )


# Lists a record's result may carry, collected into the bulk job's result as they are.
_RESULT_LISTS = (
    "identity_conflicts", "split_failures", "field_parse_failures", "fields_kept", "apple_configs_skipped",
    "not_on_buy_page", "matched_suspended", "relisted", "price_changes", "prices_not_overwritten", "unresolved_configs",
    "writes", "skus_attached", "sku_price_differences", "spec_text_to_check", "pages_matching_several",
)


def _write(raw_id, laptop_id, action: str, old_price=None, new_price=None) -> dict:
    """One entry of a result's `writes`: what a raw row did to one laptop. The prices
    are there only for an update that changed the price."""
    entry = {"raw_id": str(raw_id), "laptop_id": str(laptop_id) if laptop_id else None, "action": action}
    if action == "updated" and old_price != new_price:
        entry.update(old_price=old_price, new_price=new_price)
    return entry

# Prepended to each specs-page size section on a buy-page run: the configurations are
# the buy page's, so the LLM is asked only what each chip option of that size is like.
_APPLE_TEMPLATE_TASK = (
    "[TASK FOR THIS PAGE] This text is ONE screen size of an Apple Mac. Output exactly one "
    "variant per chip option it lists (each chip with its own CPU and GPU core counts), with "
    "that chip's own weight, battery, power adapter, media engine and memory bandwidth. Use "
    "the smallest memory and storage it lists for that chip; they are replaced later.\n\n"
)


def _process_apple_buy_page(session, raw_data, raw_id, buy, product, line, extract, category_map) -> dict:
    """
    One Apple buy page: its configurations, matched and priced by apple_buy.plan before
    any LLM call, then written with the shared specs the LLM extracted from the specs
    page, one call per size section. New rows are inactive and held for the go-live check.
    """
    def fail(message: str, **lists) -> dict:
        raw_data.processing_status = "failed"
        session.add(raw_data)
        session.commit()
        return {"status": "skipped", "message": message, **lists}

    specs_url = buy["specs_url"]
    specs_raw = session.exec(
        select(RawScrapLaptop).where(RawScrapLaptop.source_url == specs_url)
        .order_by(RawScrapLaptop.created_at.desc())  # type: ignore[attr-defined]
    ).first()
    if specs_raw is None:
        return fail(f"No specs page stored for {specs_url}: scrape it first")
    features = (specs_raw.raw_specs_dump or {}).get("scraped_features") or []
    try:
        sections = size_sections("\n".join(f for f in features if isinstance(f, str)), product)
    except SplitFailed as e:
        return fail(str(e), split_failures=[{"raw_id": str(specs_raw.id), "source_url": specs_url, "reason": str(e)}])

    configs, unresolved = apple_buy.resolve(buy["configs"], sections)
    rows, latest_source = apple_buy_rows(session)
    planned = apple_buy.plan(configs, product, line, rows, latest_source)
    brand_id, image_urls, specs_dump = raw_data.brand_id, specs_raw.image_urls, specs_raw.raw_specs_dump
    session.commit()  # the LLM calls below hold no connection

    writes: list[dict] = []  # outside the try: each laptop is committed as it is written
    try:
        templates: dict = {}
        for section in sections:
            blob = _APPLE_TEMPLATE_TASK + _bounded_json({"scraped_features": [section]}, SECTION_LIMIT + 200)
            for variant in extract(blob):
                key = apple_buy.template_key(variant.display_size_inch, chip_of(variant.processor_model),
                                             variant.cpu_cores, variant.gpu_cores)
                templates.setdefault(key, variant)

        now = datetime.now(timezone.utc)
        saved = updated = categories_linked = 0
        fields_kept: list[dict] = []
        parse_failures: list[dict] = []
        skipped: list[dict] = []
        for kind, entries in (("insert", planned["inserts"]), ("update", planned["updates"])):
            for entry in entries:
                config = entry["config"]
                template = templates.get(apple_buy.template_key(
                    config["size"], config["chip"], config["cpu_cores"], config["gpu_cores"]))
                if template is None:
                    skipped.append({"raw_id": raw_id, "source_url": buy["url"], "model_code": entry["model_code"],
                                    "reason": "no specs extracted for this size and chip"})
                    continue
                data = _variant_fields(template, brand_id, image_urls, specs_dump)
                chip = f"Apple {config['chip']}"
                data.update(
                    model_code=apple_buy.code_of(config, product, line),
                    product_name=build_name(product, line, config["size"], chip, config["cpu_cores"],
                                            config["gpu_cores"], config["ram_gb"], config["ssd_gb"]),
                    processor_model=processor_name(chip, config["cpu_cores"]),
                    cpu_cores=config["cpu_cores"], gpu_cores=config["gpu_cores"],
                    ram_gb=config["ram_gb"], ssd_gb=config["ssd_gb"],
                    display_brightness_nits=brightness(line, template.display_brightness_nits),
                )
                # 10a: read by code, never by the LLM. A failed field is null; on an update the
                # stored value is kept like any other empty field (decided 2026-11-04).
                parsed, failed = apple_fields.parse(apple_fields.section_for(sections, config["size"]), config, product)
                data.update(parsed)
                if failed:
                    parse_failures.append({"raw_id": raw_id, "source_url": buy["url"],
                                           "model_code": data["model_code"], "failures": failed})
                price = config.get("price_rm") or 0.0
                data.pop("price_rm", None)
                if kind == "insert":
                    laptop = Laptop(**data, price_rm=price, status="inactive", go_live_held=True)
                    laptop.part_numbers = config.get("part_numbers")
                    laptop.price_checked_at = now if price else None
                    laptop.family_id = resolve_family_id(session, laptop.product_name)
                    session.add(laptop)
                    session.flush()
                    if price:
                        session.add(LaptopPriceHistory(laptop_id=laptop.id, price_rm=price,
                                                       source=PriceSource.APPLE_BUY_PAGE.value))
                    saved += 1
                    write = _write(raw_id, laptop.id, "inserted")
                else:
                    laptop = session.get(Laptop, entry["laptop_id"])
                    old_price = laptop.price_rm
                    data.pop("model_code")  # the lookup key, never overwritten
                    kept = []
                    for key, value in data.items():
                        if _empty(value) and not _empty(getattr(laptop, key)):
                            kept.append(key)
                            continue
                        setattr(laptop, key, value)
                    if kept:
                        fields_kept.append({"laptop_id": str(laptop.id), "model_code": laptop.model_code, "fields": kept})
                    laptop.part_numbers = list(dict.fromkeys((laptop.part_numbers or []) + (config.get("part_numbers") or [])))
                    if entry["relist"]:
                        laptop.status = LaptopStatus.ACTIVE.value  # an unpriced row still drops to inactive
                    if entry["write_price"]:
                        laptop.price_rm = price
                        session.add(LaptopPriceHistory(laptop_id=laptop.id, price_rm=price,
                                                       source=PriceSource.APPLE_BUY_PAGE.value))
                    if price and price == laptop.price_rm:
                        laptop.price_checked_at = now
                    session.add(laptop)
                    updated += 1
                    write = _write(raw_id, laptop.id, "updated", old_price, laptop.price_rm)
                session.commit()
                writes.append(write)
                categories_linked += _sync_laptop_categories(session, laptop.id, template.categories, category_map)

        raw_data.processing_status = "completed"
        session.add(raw_data)
        session.commit()
        return {
            "status": "success",
            "variants_extracted": len(templates),
            "variants_saved": saved,
            "variants_updated": updated,
            "categories_linked": categories_linked,
            "fields_kept": fields_kept,
            "field_parse_failures": parse_failures,
            "apple_configs_skipped": skipped,
            "unresolved_configs": [{**c, "raw_id": raw_id} for c in unresolved],
            "writes": writes,
            **{key: planned[key] for key in ("not_on_buy_page", "matched_suspended", "relisted", "identity_conflicts",
                                              "price_changes", "prices_not_overwritten")},
        }
    except Exception as e:
        session.rollback()
        return {**fail(str(e), writes=writes), "status": "error"}


def apple_buy_rows(session) -> tuple[list[dict], dict]:
    """Every Apple laptop as apple_buy.plan reads it, and each one's latest price source.
    Also what the read-only prediction calls."""
    rows = [dict(r._mapping) for r in session.exec(
        select(Laptop.id, Laptop.model_code, Laptop.status, Laptop.part_numbers, Laptop.price_rm,  # type: ignore[call-overload]
               Laptop.display_size_inch, Laptop.processor_model)
        .join(LaptopBrand, LaptopBrand.id == Laptop.brand_id)
        .where(func.lower(LaptopBrand.name) == "apple")
    )]
    latest_source = dict(session.exec(
        select(LaptopPriceHistory.laptop_id, LaptopPriceHistory.source)  # type: ignore[call-overload]
        .where(LaptopPriceHistory.laptop_id.in_([r["id"] for r in rows]))  # type: ignore[attr-defined]
        .order_by(LaptopPriceHistory.recorded_at)
    ).all())
    return rows, latest_source


def _empty(value) -> bool:
    """None, "", [] or {}. Not 0 or False: those are values (price has its own rule)."""
    return value is None or (isinstance(value, (str, list, dict)) and not (value.strip() if isinstance(value, str) else value))


def _laptop_by_sku(session: Session, sku: str) -> Optional[Laptop]:
    """
    The laptop holding this SKU. A slug is the LLM's wording, so one machine can come
    back under a new one; the SKU is the maker's. -W and -WP read as one SKU, as in the
    guides, and the exact form wins when both are stored.
    """
    key = sku_key(sku)
    forms = [key, f"{key}P"] if key.endswith("W") else [key]
    holders = session.exec(select(Laptop).where(func.upper(Laptop.manufacturer_sku).in_(forms))).all()
    found = next((l for l in holders if l.manufacturer_sku.upper() == sku.upper()), holders[0] if holders else None)
    if found is not None:
        return found
    # A laptop carries several SKUs (decision 15): the others are in laptop_skus.
    rows = session.exec(select(LaptopSku).where(func.upper(LaptopSku.sku).in_(forms))).all()
    row = next((r for r in rows if r.sku.upper() == sku.upper()), rows[0] if rows else None)
    return session.get(Laptop, row.laptop_id) if row is not None else None


def _lowest_sku_price(session: Session, laptop: Laptop, sku: str, price: float) -> tuple[float, Optional[dict]]:
    """
    The price *laptop* keeps when its SKU *sku* shows *price* (decision 16, changed
    2026-12-09): the lowest among its SKUs still on sale, and the difference to report when
    they do not all show the same. A SKU with no price read, or one that is gone, is left
    out; when none is left the laptop keeps its price.
    """
    rows = session.exec(select(LaptopSku).where(LaptopSku.laptop_id == laptop.id)).all()
    own = next((r for r in rows if r.sku.upper() == sku.upper()), None)
    others = {r.sku: r.price_rm for r in rows if r.sku.upper() != sku.upper() and r.price_rm and not r.gone_at}
    lowest = rule_price(laptop.price_rm or price, [(price, bool(own and own.gone_at)), *((p, False) for p in others.values())])
    if all(other == price for other in others.values()):
        return lowest, None
    return lowest, {"laptop_id": str(laptop.id), "model_code": laptop.model_code, "sku": sku,
                    "sku_price": price, "kept_price": lowest, "other_skus": others}


def _store_sku(session: Session, laptop_id, sku: str, colour: Optional[str], price: float) -> None:
    """This SKU's row: its laptop, its colour and the price its page shows now."""
    row = session.exec(select(LaptopSku).where(func.upper(LaptopSku.sku) == sku.upper())).first()
    if row is None:
        row = LaptopSku(laptop_id=laptop_id, sku=sku)
    row.colour = colour or row.colour
    row.price_rm = price or row.price_rm  # no price read: the last one stands
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()


def process_raw_laptop_data(raw_laptop_id: str, session: Session) -> dict:
    """
    Process one raw row. The result's `writes` has one entry per laptop the row wrote
    (raw_id, laptop_id, inserted or updated, and the old and new price of an update that
    changed it). A row that wrote no laptop has one entry: skipped, laptop_id null. The
    go-live check and the summary email read it (plan step 11, commit 4).
    """
    result = _process_raw_laptop_data(raw_laptop_id, session)
    if not result.get("writes"):
        result["writes"] = [_write(raw_laptop_id, None, "skipped")]
    return result


def _process_raw_laptop_data(
    raw_laptop_id: str,
    session: Session,
) -> dict:
    """
    Reads raw unstructured data, uses an LLM to parse it into strict
    Pydantic models, and saves the cleaned variants into the main
    Laptops table.
    """

    raw_data = session.exec(
        select(RawScrapLaptop).where(RawScrapLaptop.id == raw_laptop_id)
    ).first()

    if not raw_data:
        return {
            "status": "error",
            "message": "Raw laptop data not found",
        }

    brand = session.exec(
        select(LaptopBrand).where(LaptopBrand.id == raw_data.brand_id)
    ).first()

    brand_name = brand.name if brand else "Unknown"

    # Apple (decided 2026-11-03): configurations and prices come from the buy page,
    # specs from its specs page. A specs page on its own would let the LLM choose the
    # configurations, so it is read only by its buy page's run.
    is_apple = brand_name.lower() == "apple"
    apple_buy = apple_product = apple_line = None
    if is_apple:
        apple_buy = (raw_data.raw_specs_dump or {}).get("buy_page")
        if apple_buy is None:
            raw_data.processing_status = "completed"
            session.add(raw_data)
            session.commit()
            return {"status": "success", "variants_saved": 0, "variants_updated": 0,
                    "message": "Apple specs pages are processed through their buy page"}
        try:
            apple_product, apple_line = product_and_line(apple_buy["specs_url"])
        except UnknownLine as e:
            # Failed, not completed: once the line is added to apple_name.py, the
            # next bulk run picks the row up again.
            raw_data.processing_status = "failed"
            session.add(raw_data)
            session.commit()
            return {
                "status": "skipped",
                "message": str(e),
                "identity_conflicts": [{
                    "laptop_id": None,
                    "model_code": None,
                    "existing": None,
                    "incoming": None,
                    "raw_id": str(raw_laptop_id),
                    "source_url": apple_buy["specs_url"],
                    "reason": str(e),
                }],
            }

    # Cached, and on a miss read on its own short session -- not this one.
    chosen_models = resolve_extraction_models()

    system_prompt = """
        You are an expert hardware data engineer.

        Your task is to extract highly structured laptop specifications from scraped website text into a list of flat, distinct SKU configurations (ExtractedLaptopVariant).

        CRITICAL RULES FOR GENERATING SKUS (Combinatorial Safety):
        1. Base Models First: Identify the distinct base processors listed (e.g., M5 Pro 14-core vs M5 Max 16-core). 
        2. Configurable Upgrades: The text will list "Configurable to" options (RAM/SSD) under each base model. You must generate a new, distinct SKU object for EVERY valid upgrade combination mentioned for that specific processor.
        3. ISOLATE THE PRICING MATRIX:
           - The raw text provides a sequential list of prices (e.g., RM 6,999, RM 7,849, RM 8,999).
           - Do NOT guess the price of upgraded SKUs by blindly assigning them numbers from this list.
           - ONLY assign a price to a SKU if the text explicitly pairs that price with a specific RAM/SSD configuration.
           - If you generate an upgraded SKU (e.g., a 48GB RAM variant) but the exact total price is NOT explicitly stated in the text, you MUST output 0.0 for `price_rm`. Do not hallucinate prices.
        4. INFERRING SKUS (model_code): Ensure the `model_code` you generate uniquely reflects the hardware.
           - Apple Format: apple-macbook-pro-[size]-m5-[tier]-[cpu]c-[gpu]g-[ram]gb-[ssd]gb. (e.g., apple-macbook-pro-14-m5-pro-14c-16g-24gb-1024gb).
           - PC Format: brand-product-cpumodel-gpumodel-ram-ssd.
           - In `product_name`, copy the model code from Raw Product Name exactly, letter for letter. Never shorten it, change it or make one up.
        5. SDXC card slot at Macbook is a port to let creators use SD cards for media transfer, not for storage expansion. So it should not be considered as an expansion slot for storage.
        6. MULTI-OPTION FIELDS: When one spec field lists several options for the same model (e.g. two Memory lines, each with its own "Max up to"), generate one separate variant per option, with every field not tied to an option copied unchanged. Each variant takes its own option's values for every field tied to that option, including `max_ram_gb` ("Max Total system memory up to: 48GB" belongs to the 48GB variant). Each variant gets its own `model_code` per rule 4. When memory is written as "N GB x 2" (or x 4), `ram_gb` is the total (32GB x 2 = 64).

        STANDARD EXTRACTION RULES:
        7. Separate all identified variants into distinct configuration objects.
        8. Pay close attention to RAM, SSD, CPU, GPU, display size, refresh rate.
        9. Deduce implicit Apple information if applicable:
           - os = "macOS"
           - gpu_brand = "Apple"
           - processor_brand = "Apple"
           - ai_ready = true
        10. Only extract information that can reasonably be inferred or calculated from the supplied data.
        11. Any leftover technical specifications, limitations, or legal footnotes MUST be collected and placed into the `unmapped_specs` JSON object.
        12. CATEGORY TAGS: For each variant, pick 1-3 use-case tags in `categories`, judged from the hardware
            (e.g. dedicated GPU + high refresh rate -> Gaming; light weight + long battery -> Business;
            strong media engine / color-accurate display -> Creator). You MUST reuse exact names from
            [AVAILABLE CATEGORIES] whenever one fits; only propose a new tag when none fit, and keep it a
            short Title Case use-case word — never a spec, chip, or brand name.
    """

    prompt_template = ChatPromptTemplate.from_messages(
        [
            ("system", system_prompt),
            (
                "human",
                """
                Brand: {brand_name}

                Raw Product Name:
                {product_name}

                [Current System Year] 
                {current_year}

                [RAW PRICE MATRIX]
                {raw_prices}

                [RAW HARDWARE SPECS]
                {raw_specs}

                [AVAILABLE CATEGORIES]
                {available_categories}

                Extract all distinct laptop configurations found in this data.
                """,
            ),
        ]
    )

    chain = prompt_template | _build_processor_llm(
        chosen_models, LLMFeature.PROCESSOR_EXTRACT, _EXTRACTION_TOKENS_PER_CALL, ExtractedLaptopFamily,
    )

    # Category tagging: the model chooses from what's in the DB and may
    # propose new tags. The map includes inactive categories too, so a
    # deactivated tag is relinked rather than duplicated — but only active
    # ones are advertised in the prompt.
    all_categories = session.exec(select(Category)).all()
    category_map: dict[str, Category] = {
        c.name.strip().lower(): c for c in all_categories
    }
    available_categories = (
        ", ".join(sorted(c.name for c in all_categories if c.is_active))
        or "(none defined yet — propose suitable tags)"
    )

    # RELEASE THE POOLED CONNECTION ACROSS THE LLM CALL.
    #
    # Everything above is a read, but a read holds a transaction open, and a
    # Session does not return its connection to the pool until that transaction
    # ends. chain.invoke below is a Gemini call paced by _EXTRACTION_LIMITER --
    # seconds to tens of seconds -- and the bulk loop repeats it per record. A
    # connection sat idle-in-transaction for all of it, which is half of what
    # exhausts the pool (QueuePool limit of size 10 overflow 20).
    #
    # The prompt inputs are materialised into plain locals FIRST. commit()
    # expires every loaded ORM object, so reading `raw_data.raw_prices` inside
    # the invoke call below would lazy-refresh and re-open the very transaction
    # this commit closes -- immediately before the slow call, defeating it.
    # `category_map` is deliberately not materialised: it is used only after
    # the call returns, where a refresh costs a short query on a fresh
    # connection.
    if apple_buy is not None:
        buy_name, buy_prices = raw_data.raw_product_name, json.dumps(raw_data.raw_prices, ensure_ascii=False)

        def extract(spec_blob: str) -> list:
            return cast(ExtractedLaptopFamily, chain.invoke({
                "brand_name": brand_name, "product_name": buy_name, "current_year": datetime.now().year,
                "raw_prices": buy_prices, "raw_specs": spec_blob, "available_categories": available_categories,
            })).variants

        return _process_apple_buy_page(
            session, raw_data, str(raw_laptop_id), apple_buy, apple_product, apple_line, extract, category_map,
        )

    _product_name = raw_data.raw_product_name
    _raw_prices_json = json.dumps(raw_data.raw_prices, ensure_ascii=False, indent=2)
    _raw_specs_json = _bounded_json(raw_data.raw_specs_dump)
    _raw_sku = raw_sku(raw_data.raw_specs_dump)
    _spec_blobs = [_raw_specs_json]
    session.commit()

    writes: list[dict] = []  # outside the try: each laptop is committed as it is written
    try:
        variants = []
        for spec_blob in _spec_blobs:
            variants += cast(
                ExtractedLaptopFamily,
                chain.invoke(
                    {
                        "brand_name": brand_name,
                        # Marks out of the prompt only: the raw row keeps the page as it
                        # was, so a re-scrape still compares like with like (decision 7).
                        "product_name": strip_marks(_product_name),
                        "current_year": datetime.now().year,
                        "raw_prices": strip_marks(_raw_prices_json),
                        "raw_specs": strip_marks(spec_blob),
                        "available_categories": available_categories,
                    }
                ),
            ).variants

        saved_count = 0
        updated_count = 0
        categories_linked = 0
        # model_codes whose extraction found no price, where a real stored price
        # was KEPT instead of overwritten. Returned (and so persisted in the
        # background job's result), because keeping the old price silently would
        # hide the failed extraction as completely as erasing it hid the price.
        prices_not_extracted: list[str] = []
        # Names whose code the LLM invented, swapped for the raw code. Returned
        # for the job's result, the one place an admin can find them later.
        model_codes_replaced: list[dict] = []
        # Stored values kept because the extraction came back empty for them.
        fields_kept: list[dict] = []
        # SKUs attached to a laptop that already existed, and laptops whose SKUs show
        # different prices (decisions 15 and 16).
        skus_attached: list[dict] = []
        # Pages whose specs fit more than one laptop: written nowhere, for a person.
        pages_matching_several: list[dict] = []
        sku_price_differences: list[dict] = []
        # CPU or GPU text that still holds a superscript digit after extraction.
        spec_text_to_check: list[dict] = []
        _features = (raw_data.raw_specs_dump or {}).get("scraped_features")
        _brand_id = raw_data.brand_id

        # 5. Map the AI output to your SQLModel (Laptop) and upsert to DB
        # With several variants, which one is the SKU would be a guess.
        sku = _raw_sku if len(variants) == 1 else None

        for variant in variants:
            checked_name, invented = check_model_code(
                variant.product_name, _product_name, _raw_sku, _raw_specs_json
            )
            if invented:
                logger.warning(
                    "raw %s: LLM wrote %s in %r; used the raw code",
                    raw_laptop_id, invented, variant.product_name,
                )
                model_codes_replaced.append({
                    "raw_id": str(raw_laptop_id),
                    "invented": invented,
                    "llm_name": variant.product_name,
                    "product_name": checked_name,
                })

            laptop_data = _variant_fields(variant, raw_data.brand_id, raw_data.image_urls, raw_data.raw_specs_dump)
            laptop_data["product_name"] = checked_name
            spec_text_to_check += [{"raw_id": str(raw_laptop_id), "product_name": checked_name, "field": field,
                                    "value": value} for field, value in superscript_fields(laptop_data).items()]

            existing = _laptop_by_sku(session, sku) if sku else None
            found_by = "sku" if existing else None
            # No laptop holds the SKU. One machine is sold under several (HP's colour
            # pages, a renamed ROG SKU), so look for the laptop this page is another SKU
            # of: same brand, product line and specs, read from the page's own spec
            # table. None when the specs cannot be read: then the slug decides, as before.
            specs = page_specs(_features) if sku and existing is None else None
            if specs is not None:
                matches = same_machines(
                    _product_name, specs, session.exec(select(Laptop).where(Laptop.brand_id == _brand_id)).all()
                )
                if len(matches) > 1:
                    # Neither the model code nor the status settled it: a guess here put
                    # one page's name on another laptop. Nothing is written, and the row
                    # stays failed so every run reports it until a person decides.
                    pages_matching_several.append({
                        "raw_id": str(raw_laptop_id), "url": raw_data.source_url, "page_name": _product_name,
                        "sku": sku, "laptops": [{"laptop_id": str(l.id), "model_code": l.model_code,
                                                 "product_name": l.product_name, "status": l.status}
                                                for l in matches],
                    })
                    continue
                existing = matches[0] if matches else None
                if existing is not None:
                    found_by = "specs"
                    skus_attached.append({
                        "raw_id": str(raw_laptop_id), "laptop_id": str(existing.id),
                        "model_code": existing.model_code, "sku": sku, "colour": page_colour(_features),
                    })
            if existing is None and _raw_sku is None:
                # No SKU on the page: the slug, then the specs, before any insert.
                slug = laptop_data["model_code"]
                by_slug = session.exec(select(Laptop).where(Laptop.model_code == slug)).first()
                existing, several, laptop_data["model_code"] = choose_without_sku(
                    _product_name, variant, slug, by_slug,
                    list(session.exec(select(Laptop).where(Laptop.brand_id == _brand_id)).all()),
                )
                if several:
                    pages_matching_several.append({
                        "raw_id": str(raw_laptop_id), "url": raw_data.source_url, "page_name": _product_name,
                        "sku": None, "laptops": [{"laptop_id": str(l.id), "model_code": l.model_code,
                                                  "product_name": l.product_name, "status": l.status}
                                                 for l in several],
                    })
                    continue
                if existing is not None:
                    found_by = "slug" if existing is by_slug else "specs"
            elif existing is None:
                by_slug = session.exec(
                    select(Laptop).where(Laptop.model_code == laptop_data["model_code"])
                ).first()
                # A slug spells out specs, so two SKUs of one spec can share it. The page
                # is another machine when the SKU lookup missed and either its specs were
                # read and fit no laptop, or the slug's laptop holds a SKU of its own.
                if by_slug and sku and (specs is not None or by_slug.manufacturer_sku):
                    laptop_data["model_code"] = f"{laptop_data['model_code']}-{sku.lower()}"
                else:
                    existing = by_slug
                    found_by = "slug"

            # The price the laptop takes from this page: the page's own, or the lowest of
            # the laptop's SKUs when it has several (decision 16).
            price = variant.price_rm
            if existing and sku and price > 0:
                price, difference = _lowest_sku_price(session, existing, sku, price)
                if difference:
                    sku_price_differences.append(difference)
                laptop_data["price_rm"] = price

            if existing:
                old_price = existing.price_rm
                # Price history: only record if price actually changed and is non-zero
                price_changed = price > 0 and price != existing.price_rm

                # 0.0 is the schema's "price unknown", not a price. Writing it over
                # a real one turned a laptop that HAD a price into one that reads as
                # never priced (scored a neutral 50), and left it active.
                if variant.price_rm == 0 and existing.price_rm:
                    laptop_data.pop("price_rm")
                    prices_not_extracted.append(existing.model_code)
                    logger.warning(
                        "re-processing %s found no price; kept stored RM%s",
                        existing.model_code, existing.price_rm,
                    )

                # The name is the laptop's own page's. Another colour's page (a second
                # SKU, or attached by specs) found the laptop but is not its page: its
                # name put 14-em0298AU on the 14-em0306AU laptop.
                own_page = (
                    found_by == "slug"
                    or (found_by == "sku" and (not existing.manufacturer_sku
                                               or sku_key(existing.manufacturer_sku) == sku_key(sku)))
                    or names_code(model_code(_product_name), existing)
                )
                kept = []
                for key, value in laptop_data.items():
                    if key == "model_code":  # the lookup key — never overwrite
                        continue
                    if key == "product_name" and not own_page:
                        continue
                    # An empty extraction is "not found", not a value: writing it over a
                    # stored one erases data, like the 0 price above.
                    if _empty(value) and not _empty(getattr(existing, key)):
                        kept.append(key)
                        continue
                    setattr(existing, key, value)
                if kept:
                    fields_kept.append({"laptop_id": str(existing.id), "model_code": existing.model_code, "fields": kept})
                # The scrape confirmed a price, changed or not: that is "Last
                # Checked". A no-price extraction confirmed nothing.
                if variant.price_rm > 0:
                    existing.price_checked_at = datetime.now(timezone.utc)
                if sku and not existing.manufacturer_sku:
                    existing.manufacturer_sku = sku

                session.add(existing)
                session.commit()

                if price_changed:
                    session.add(LaptopPriceHistory(
                        laptop_id=existing.id, price_rm=price, source=PriceSource.PAGE.value,
                    ))
                    session.commit()
                if sku:
                    _store_sku(session, existing.id, sku, page_colour(_features), variant.price_rm)

                categories_linked += _sync_laptop_categories(
                    session, existing.id, variant.categories, category_map
                )
                updated_count += 1
                writes.append(_write(raw_laptop_id, existing.id, "updated", old_price, existing.price_rm))
            else:
                # Inactive and held: a new laptop goes live only through the go-live
                # check (app/laptops/go_live.py), whatever started the scrape.
                new_laptop = Laptop(**laptop_data, status=LaptopStatus.INACTIVE.value, go_live_held=True)
                if new_laptop.price_rm > 0:
                    new_laptop.price_checked_at = datetime.now(timezone.utc)
                new_laptop.manufacturer_sku = sku
                # Family: adopt the one its already-grouped siblings agree on,
                # or stay null. laptop_data deliberately carries no family_id,
                # so the update branch above never touches an admin's manual
                # grouping — only a brand new row is placed, and only when the
                # evidence is unambiguous. A null shows up in the
                # /families/regroup backlog; a wrong guess would silently hide
                # the machine behind another family's representative.
                new_laptop.family_id = resolve_family_id(
                    session, new_laptop.product_name
                )
                session.add(new_laptop)
                session.commit()
                session.refresh(new_laptop)

                if new_laptop.price_rm > 0:
                    session.add(LaptopPriceHistory(
                        laptop_id=new_laptop.id, price_rm=new_laptop.price_rm, source=PriceSource.PAGE.value,
                    ))
                    session.commit()
                if sku:
                    _store_sku(session, new_laptop.id, sku, page_colour(_features), variant.price_rm)

                categories_linked += _sync_laptop_categories(
                    session, new_laptop.id, variant.categories, category_map
                )
                saved_count += 1
                writes.append(_write(raw_laptop_id, new_laptop.id, "inserted"))

        if pages_matching_several:
            raw_data.processing_status = "failed"
            session.add(raw_data)
            session.commit()
            return {"status": "error", "message": "The page's specs fit more than one laptop; nothing was written",
                    "writes": writes, "pages_matching_several": pages_matching_several}

        raw_data.processing_status = "completed"

        session.add(raw_data)
        session.commit()

        return {
            "status": "success",
            "variants_extracted": len(variants),
            "variants_saved": saved_count,
            "variants_updated": updated_count,
            "categories_linked": categories_linked,
            "prices_not_extracted": prices_not_extracted,
            "model_codes_replaced": model_codes_replaced,
            "fields_kept": fields_kept,
            "writes": writes,
            "skus_attached": skus_attached,
            "sku_price_differences": sku_price_differences,
            "spec_text_to_check": spec_text_to_check,
        }

    except Exception as e:
        raw_data.processing_status = "failed"

        session.add(raw_data)
        session.commit()

        return {
            "status": "error",
            "message": str(e),
            "writes": writes,
        }


_CATEGORIZE_SYSTEM_PROMPT = """
    You are an expert laptop product analyst.

    You will be given the specifications of ONE laptop already in our catalog.
    Pick 1-3 use-case tags in `categories`, judged from the hardware
    (e.g. dedicated GPU + high refresh rate -> Gaming; light weight + long battery -> Business;
    strong media engine / color-accurate display -> Creator). You MUST reuse exact names from
    [AVAILABLE CATEGORIES] whenever one fits; only propose a new tag when none fit, and keep it a
    short Title Case use-case word — never a spec, chip, or brand name.
"""



# Gemma 4 31B free-tier limits (gemma-4-31b-it):
#   16K TPM → the binding limit, and what _EXTRACTION_LIMITER paces against
#   15 RPM  → the secondary ceiling; TPM binds first at these prompt sizes
#   1500 RPD → hard ceiling on batch size, enforced by the router
#
# Pacing used to be a bare `time.sleep(5)` in the batch loop. Two problems:
# it paced requests while the quota that actually bites is tokens, and it only
# covered the one loop it lived in — the single-record route and the 429 retry
# both went straight past it. Measured against the live table, 12 calls/min at
# the median prompt was ~28K TPM, roughly 1.8x over the cap.
#
# The limiter now lives on the LLM (as it does for Pico in agent/graph.py), so
# every call is paced whatever calls it.
# A `failed` record is retried on the next bulk run, same as the scraper's
# `laptop_scrape_urls` queue: most failures are transient (429, truncated
# page, a malformed LLM response), and without this the only way back in was
# the single-record route, one id at a time.
PROCESSABLE_STATUSES = ("pending", "failed")

# Two transient failure families, told apart only so the wait matches the
# cause. Quota needs the minute window to roll over; an overloaded model
# ("This model is currently experiencing high demand", HTTP 503) usually
# clears in seconds, and waiting 65 s for it just burns the batch's clock.
# Anything not listed here is treated as a real failure — the record is marked
# `failed` and picked up by the next run or /processor/retry-failed.
_RATE_LIMIT_KEYWORDS = ("429", "quota", "resource exhausted", "rate limit")
_OVERLOADED_KEYWORDS = ("503", "overloaded", "high demand", "unavailable", "try again later")
_RETRY_WAIT_S = 65
_OVERLOADED_WAIT_S = 20

# The processor is the `processor` use in app/common/llm_config.py: primary
# (`processor.model`, the key this module always used) + ordered backups
# (default: the pre-Phase-2 chain -- 26b, then the two flash-lites), switchable by
# an admin, restricted to MODEL_OPTIONS because the limiter needs each model's
# budget. Fallback is the shared with_fallbacks path in app/common/llm.py --
# this module used to carry its own overload-only `_invoke_with_fallback`.
DEFAULT_EXTRACTION_MODEL = "gemma-4-31b-it"


def resolve_extraction_models() -> tuple[str, tuple[str, ...]]:
    """(primary, backups) specs. Extraction calls this per record, so an admin
    switch applies from the next record; categorisation once per run."""
    return llm_config.resolve_models(llm_config.PROCESSOR)


def _build_processor_llm(models: tuple[str, tuple[str, ...]], feature: str, tokens_per_call: int, schema):
    return build_llm(
        llm_config.PROCESSOR,
        temperature=0,
        feature=feature,
        models=models,
        rate_limiter_for=lambda spec: _limiter_for(llm_config.model_id(spec), tokens_per_call),
    ).with_structured_output(schema)


def _is_overloaded(message: str) -> bool:
    return any(kw in (message or "").lower() for kw in _OVERLOADED_KEYWORDS)


def _retry_wait_for(message: str) -> Optional[int]:
    """Seconds to wait before one retry, or None if the error is not transient."""
    msg = (message or "").lower()
    if any(kw in msg for kw in _RATE_LIMIT_KEYWORDS):
        return _RETRY_WAIT_S
    if _is_overloaded(msg):
        return _OVERLOADED_WAIT_S
    return None


# Bound on the scraped spec blob we send. A request-based limiter can only
# honour a token budget if calls have a known ceiling, and one unbounded record
# breaks the arithmetic for everything: the largest row in the table serialises
# to ~93K chars (~23K tokens), which alone exceeds the entire 16K/min budget —
# that call could never have succeeded no matter how slowly it was paced.
#
# Measured over 209 records: p95 is 4.3K chars, p99 is 7.3K. An 8K cap
# therefore truncates 2 rows (1%) and leaves everything else untouched.
_MAX_SPEC_CHARS = 8_000
_TRUNCATION_NOTE = "\n…[truncated: specs beyond this point were not sent to the model]"

# Worst case after truncation: 2K tokens of specs + ~1.5K of system prompt and
# structured-output schema. Sized from the worst case, not the median, because
# the limiter cannot see token counts (see app/common/rate_limit.py).
_EXTRACTION_TOKENS_PER_CALL = 3_500
_EXTRACTION_LIMITER = build_gemma_limiter(tokens_per_call=_EXTRACTION_TOKENS_PER_CALL)


@lru_cache(maxsize=None)
def _limiter_for(model: str, tokens_per_call: int):
    """
    One limiter per (model, call size), paced against that model's own budget.

    Cached because the bucket IS the state: rebuilding it per call would reset
    the credit and defeat the pacing entirely. An unknown model gets Gemma's
    numbers — the tightest of the set, so the error is on the safe side.
    """
    limits = MODEL_OPTIONS.get(model, MODEL_OPTIONS[DEFAULT_EXTRACTION_MODEL])
    return build_gemma_limiter(
        tokens_per_call=tokens_per_call,
        tpm_budget=limits["tpm"],
        rpm_ceiling=limits["rpm"],
    )

# Categorisation sends a short spec summary plus the category list, so its
# calls are much smaller and it is the RPM ceiling that binds there.
_CATEGORIZE_TOKENS_PER_CALL = 1_200
_CATEGORIZE_LIMITER = build_gemma_limiter(tokens_per_call=_CATEGORIZE_TOKENS_PER_CALL)


def _bounded_json(payload, limit: int = _MAX_SPEC_CHARS) -> str:
    """Serialise for the prompt, truncating anything past `limit` characters."""
    blob = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(blob) <= limit:
        return blob
    return blob[:limit] + _TRUNCATION_NOTE


def go_live_report(session: Session) -> dict:
    """
    The go-live check, run at the end of every processing job: this run's new laptops
    and every one held back before. A check that raises does not fail the job, whose
    laptops are written already; they stay held, and the next run checks them again.
    """
    try:
        return run_go_live_check(session)
    except Exception as e:
        session.rollback()
        logger.exception("go-live check failed")
        return {"error": str(e)}


def process_pending_laptops(
    session: Session,
    limit: int = 100,
    progress=None,
    statuses: tuple[str, ...] = PROCESSABLE_STATUSES,
) -> dict:
    """
    Process pending `raw_scrap_laptops` rows through the LLM, one at a time.

    Lives here rather than in the router because it now runs inside a
    background job: at ~5 s per record a full batch takes minutes, which is far
    too long to hold an HTTP connection open (see app/common/job_service.py).
    *progress* is an optional `JobProgress` — pass it and each record reports as
    it lands, so the admin UI can show a real percentage.

    On a 429 / quota error the record is retried once after a 65 s wait before
    being marked failed.

    *statuses* narrows the queue — ``("failed",)`` is the retry-only run behind
    `POST /processor/retry-failed`.
    """
    pending_records = session.exec(
        select(RawScrapLaptop)
        .where(RawScrapLaptop.processing_status.in_(statuses))
        .limit(limit)
    ).all()

    if progress:
        progress.set_total(len(pending_records))

    if not pending_records:
        return {
            "message": "No pending records found in the queue.",
            "requests_made": 0,
            "total_new_variants_saved": 0,
            "total_variants_updated": 0,
            "pending_remaining": 0,
            "details": [],
            "go_live": go_live_report(session),
        }

    results_summary: list[dict] = []
    total_saved = 0
    total_updated = 0
    prices_not_extracted: list[str] = []
    model_codes_replaced: list[dict] = []
    collected: dict[str, list] = {key: [] for key in _RESULT_LISTS}
    requests_made = 0

    cancelled = False
    for i, record in enumerate(pending_records):
        # No sleep here: _EXTRACTION_LIMITER on the LLM paces every call,
        # including the retry below and the single-record route.
        res = process_raw_laptop_data(str(record.id), session)
        requests_made += 1

        # On a transient error (quota, or the model being overloaded): wait
        # and retry once.
        if res.get("status") == "error":
            wait_s = _retry_wait_for(res.get("message") or "")
            if wait_s is not None:
                time.sleep(wait_s)
                res = process_raw_laptop_data(str(record.id), session)
                requests_made += 1

        succeeded = res.get("status") == "success"
        results_summary.append(
            {
                "raw_id": str(record.id),
                "product_name": record.raw_product_name,
                "status": res.get("status"),
                "variants_extracted": res.get("variants_extracted", 0),
                "variants_saved": res.get("variants_saved", 0),
                "variants_updated": res.get("variants_updated", 0),
                "prices_not_extracted": res.get("prices_not_extracted", []),
                "model_codes_replaced": res.get("model_codes_replaced", []),
                **{key: res.get(key, []) for key in _RESULT_LISTS},
                "error": None if succeeded else res.get("message"),
            }
        )
        # Collected whether or not the record succeeded: a skipped page is listed too.
        for key in _RESULT_LISTS:
            collected[key].extend(res.get(key, []))

        if succeeded:
            total_saved += res.get("variants_saved", 0)
            total_updated += res.get("variants_updated", 0)
            prices_not_extracted.extend(res.get("prices_not_extracted", []))
            model_codes_replaced.extend(res.get("model_codes_replaced", []))

        if progress:
            progress.advance(
                succeeded=succeeded,
                item=record.raw_product_name or str(record.id),
                error=None if succeeded else res.get("message"),
            )
            # Checked straight after advancing: that write is what refreshes
            # the cancel flag. Stopping here means this record is fully
            # committed and the next one has not started.
            if progress.cancel_requested:
                cancelled = True
                break

    pending_remaining = len(
        session.exec(
            select(RawScrapLaptop.id).where(
                RawScrapLaptop.processing_status.in_(statuses)
            )
        ).all()
    )

    return {
        "message": (
            f"Cancelled after {len(results_summary)} of {len(pending_records)} record(s)."
            if cancelled
            else f"Bulk processing complete. {len(pending_records)} record(s) attempted."
        ),
        "cancelled": cancelled,
        "requests_made": requests_made,
        "total_new_variants_saved": total_saved,
        "total_variants_updated": total_updated,
        # Laptops whose stored price was kept because extraction found none.
        "prices_not_extracted": prices_not_extracted,
        # Names whose LLM-invented code was swapped for the raw one.
        "model_codes_replaced": model_codes_replaced,
        **collected,
        "pending_remaining": pending_remaining,
        "details": results_summary,
        "go_live": go_live_report(session),
    }


def categorize_untagged_laptops(session: Session, limit: int = 100, progress=None) -> dict:
    """
    Backfill step for laptops processed before category tagging existed (or
    whose tags were removed): finds laptops with no laptop_categories link
    and asks the LLM to tag each one from its stored specs — no raw scrape
    row needed. Tags missing from the DB are created, exactly like the main
    processor flow. Safe to re-run: already-tagged laptops are never selected.
    """
    # Deferred import to avoid constructing the embeddings client whenever
    # the processor module is merely imported.
    from app.embeddings.service import build_laptop_embedding_text

    untagged = session.exec(
        select(Laptop)
        .where(Laptop.id.not_in(select(LaptopCategory.laptop_id)))  # type: ignore[union-attr]
        .limit(limit)
    ).all()

    if not untagged:
        return {
            "status": "success",
            "message": "No untagged laptops found.",
            "attempted": 0,
            "tagged": 0,
            "links_added": 0,
            "untagged_remaining": 0,
            "errors": [],
        }

    # The caller's estimate was based on `limit`; the real queue is usually
    # smaller, so correct the total before any progress is reported.
    if progress:
        progress.set_total(len(untagged))

    brands = session.exec(select(LaptopBrand)).all()
    brand_map = {b.id: b.name for b in brands}

    all_categories = session.exec(select(Category)).all()
    category_map: dict[str, Category] = {
        c.name.strip().lower(): c for c in all_categories
    }

    # Once per run, not per laptop: a model change mid-run would mean two
    # models tagging one batch, and the run is minutes long at most.
    chosen_models = resolve_extraction_models()

    prompt_template = ChatPromptTemplate.from_messages(
        [
            ("system", _CATEGORIZE_SYSTEM_PROMPT),
            (
                "human",
                """
                [AVAILABLE CATEGORIES]
                {available_categories}

                [LAPTOP SPECS]
                {laptop_specs}

                Pick the category tags for this laptop.
                """,
            ),
        ]
    )
    # Same chain as extraction, on its own (smaller-call) limiters.
    chain = prompt_template | _build_processor_llm(
        chosen_models, LLMFeature.PROCESSOR_CATEGORIZE, _CATEGORIZE_TOKENS_PER_CALL,
        ExtractedLaptopCategories,
    )

    tagged = 0
    links_added = 0
    errors: list[dict] = []

    cat_cancelled = False
    # No sleep between iterations: _CATEGORIZE_LIMITER on the LLM paces every
    # call, so the single-laptop path and any retry are covered too.
    for laptop in untagged:
        try:
            # Rebuilt each iteration: a tag created for laptop 1 is offered
            # to laptop 2 instead of being re-proposed under a variant name.
            available_categories = (
                ", ".join(
                    sorted(c.name for c in category_map.values() if c.is_active)
                )
                or "(none defined yet — propose suitable tags)"
            )
            spec_text = build_laptop_embedding_text(
                laptop, brand_map.get(laptop.brand_id, "Unknown")
            )
            # Release the connection across the LLM call. Both prompt inputs
            # are plain strings by this point; the previous iteration's commit
            # expired `laptop` and the `category_map` rows, so building them
            # just re-opened a transaction that would otherwise stay open for
            # the whole throttled call. `laptop.product_name` below refreshes
            # on a fresh connection, after the slow work.
            session.commit()
            result = cast(
                ExtractedLaptopCategories,
                chain.invoke(
                    {
                        "available_categories": available_categories,
                        "laptop_specs": spec_text,
                    }
                ),
            )
            added = _sync_laptop_categories(
                session, laptop.id, result.categories, category_map
            )
            links_added += added
            if added:
                tagged += 1
            if progress:
                progress.advance(succeeded=True, item=laptop.product_name)
        except Exception as e:
            errors.append(
                {
                    "laptop_id": str(laptop.id),
                    "product_name": laptop.product_name,
                    "error": str(e),
                }
            )
            if progress:
                progress.advance(
                    succeeded=False, item=laptop.product_name, error=str(e)
                )

        # Outside the try: a cancel must stop the run whether the item
        # succeeded or failed. Checked after advancing, which is the write
        # that refreshes the flag.
        if progress and progress.cancel_requested:
            cat_cancelled = True
            break

    untagged_remaining = len(
        session.exec(
            select(Laptop.id).where(
                Laptop.id.not_in(select(LaptopCategory.laptop_id))  # type: ignore[union-attr]
            )
        ).all()
    )

    return {
        "status": "cancelled" if cat_cancelled else "success",
        "cancelled": cat_cancelled,
        "attempted": len(untagged),
        "tagged": tagged,
        "links_added": links_added,
        "untagged_remaining": untagged_remaining,
        "errors": errors,
    }
