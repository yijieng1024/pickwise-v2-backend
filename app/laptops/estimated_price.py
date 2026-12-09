"""
Estimated prices: a reference price (a retailer, a sibling configuration) for a laptop no
maker price exists for. The lowest priority source (price_source = "estimated"):

- any guide, page, website or manual price replaces it (`decide` fills over it, the processor
  and PUT /laptops/{id} write over it), and
- it never overwrites another source's price: `set_estimated_price` refuses unless the laptop
  has no price or its newest price is itself an estimate.
"""
from typing import Optional

from sqlmodel import Session, select

from app.laptops.laptop_models import Laptop, LaptopPriceHistory, PriceSource


class EstimateRefused(Exception):
    """The laptop already has a price from another source."""


def latest_source(session: Session, laptop_id) -> Optional[str]:
    return session.exec(
        select(LaptopPriceHistory.source).where(LaptopPriceHistory.laptop_id == laptop_id)
        .order_by(LaptopPriceHistory.recorded_at.desc()).limit(1)  # type: ignore[attr-defined]
    ).first()


def may_estimate(price_rm: Optional[float], newest_source: Optional[str]) -> bool:
    return not price_rm or newest_source == PriceSource.ESTIMATED.value


def set_estimated_price(session: Session, laptop: Laptop, price: float, url: Optional[str] = None,
                        note: Optional[str] = None, replace_current: bool = False) -> LaptopPriceHistory:
    """Write an estimate and its history row. *replace_current* is the admin's explicit
    decision to put an estimate over another source's price; nothing sets it by default."""
    if not (url or note):
        raise ValueError("an estimated price needs a reference URL or a note")
    if price <= 0:
        raise ValueError("an estimate must be above 0")
    if not replace_current and not may_estimate(laptop.price_rm, latest_source(session, laptop.id)):
        raise EstimateRefused(f"{laptop.model_code} already has a price from another source")
    laptop.price_rm = price
    session.add(laptop)
    row = LaptopPriceHistory(laptop_id=laptop.id, price_rm=price, source=PriceSource.ESTIMATED.value,
                             source_url=url, source_note=note)
    session.add(row)
    return row
