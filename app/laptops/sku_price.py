"""A laptop's price from its SKUs (plan step 11, decision 16, changed 2026-12-09): the lowest
price among the SKUs still on sale. Pure: no database."""
from typing import Iterable, Optional


def rule_price(current: float, skus: Iterable[tuple[Optional[float], bool]]) -> float:
    """*skus* is (price, gone) per SKU. A SKU with no price or one that is gone is left out;
    when none is left (every SKU gone, or none priced) the laptop keeps *current*."""
    on_sale = [price for price, gone in skus if price and not gone]
    return min(on_sale) if on_sale else current
