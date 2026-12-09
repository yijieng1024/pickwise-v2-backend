"""
One-off, Jack 2026-12-10: the pending prices, and two prices nothing supports.

    python -m app.scripts.pending_prices_2026_12            # prints the plan, writes nothing
    python -m app.scripts.pending_prices_2026_12 --apply    # one transaction, snapshots in backups/

Official prices are written with source "website"; estimates with `set_estimated_price`
(replace_current, because Jack named them over a price another source set); the M3607 Ryzen AI 5 330
takes the Q3 guide's price through `use_guide_price`, exactly as the admin button does (its commit
is the last step); the two unsupported prices go to 0, and the mapper event moves them to
`inactive`, waiting for a price. Statuses are otherwise left alone: restoring a price does not
re-activate (an admin's call).

Reads and writes TEST_DATABASE_URL unless DATA_FIX_TARGET=production is set (app/common/db_target.py).
"""
import app.all_models  # noqa: F401  every table, so a flush can resolve every foreign key
import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlmodel import Session, select

from app.common.db_target import host_of, write_target
from app.laptops.estimated_price import set_estimated_price
from app.laptops.laptop_models import Laptop, LaptopPriceHistory, PriceSource
from app.laptops.price_guide_model import PriceGuide
from app.laptops.price_guide_service import use_guide_price

REPO = Path(__file__).resolve().parents[2]
U = uuid.UUID

OFFICIAL = {  # laptop id -> RM, source "website"
    U("d96d7c15-f79f-4d25-a670-724bbebbd928"): 5299.0,  # Zenbook 14 UM3406 Ryzen AI 5 430
    U("fe5ec209-1791-4ec2-8405-65b9b36cdd25"): 6299.0,  # Zenbook 14 UM3406 Ryzen AI 7 445
    U("fb234efd-7d33-4a39-b074-2addddf721dc"): 6999.0,  # TUF A16 FA608WV
}
ESTIMATED = {  # laptop id -> RM
    U("71be7e97-ac43-405a-88a6-6e1e8cedbca6"): 6599.0,  # TUF F16 FX608JMI
    U("cc782620-ed2b-4a30-89bd-11e39d550154"): 4399.0,  # Vivobook S16 S5606 Ultra 5 125H
    U("484eb059-2045-4ac0-a10a-29e6dc634569"): 5299.0,  # Vivobook S16 S5606 Ultra 7 155H
    U("366d2d95-834e-4920-8100-6745266b11ea"): 7999.0,  # ROG Strix G16 G614P-HTS159W
}
ESTIMATE_NOTE = "Estimated price set by an admin: no maker price is available yet."
GUIDE_Q3 = U("b25b6e21-8a4f-4c54-a697-c44039e9cc6d")
GUIDE_LAPTOP = U("570867e6-7b83-4697-a125-32eb37f67f01")  # Vivobook S16 M3607 Ryzen AI 5 330, Q3 p79: RM 5,199
REMOVED = {  # laptop id -> why
    U("41a0aa96-139a-48b0-b64c-7a7bbbda955c"):
        "Price removed: RM 4,875 was a bulk copy from 29 June 2026, and no guide lists a 1TB configuration.",
    U("f50b9705-7ce5-4fb5-9edb-26158b405d24"):
        "Price removed: RM 4,999 was a bulk fill from 29 June 2026, and no guide has a row for 32GB/1TB.",
}
ALL = [*OFFICIAL, *ESTIMATED, GUIDE_LAPTOP, *REMOVED]


def _state(session: Session) -> list[dict]:
    out = []
    for lap in session.exec(select(Laptop).where(Laptop.id.in_(ALL))).all():  # type: ignore[attr-defined]
        hist = session.exec(select(LaptopPriceHistory).where(LaptopPriceHistory.laptop_id == lap.id)
                            .order_by(LaptopPriceHistory.recorded_at)).all()
        out.append({"id": lap.id, "model_code": lap.model_code, "status": lap.status, "price_rm": lap.price_rm,
                    "price_checked_at": lap.price_checked_at,
                    "history": [h.model_dump() for h in hist]})
    return sorted(out, key=lambda r: r["model_code"])


def _snapshot(session: Session, label: str) -> Path:
    path = REPO / "backups" / f"pending_prices_{datetime.now():%Y-%m-%d_%H%M%S_%f}_{label}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = _state(session)
    path.write_text(json.dumps(rows, default=str, indent=2), encoding="utf-8")
    print(f"snapshot: {path} ({len(rows)} laptops)")
    return path


def run(session: Session, write: bool) -> list[str]:
    lines: list[str] = []
    get = lambda i: session.get(Laptop, i)  # noqa: E731
    missing = [i for i in ALL if get(i) is None]
    if missing:
        raise RuntimeError(f"unknown laptop ids: {missing}")
    if not write:
        for r in _state(session):
            lines.append(f"{r['model_code']}: RM {r['price_rm']} ({r['status']})")
        return lines
    _snapshot(session, "pre")
    now = datetime.now(timezone.utc)
    for i, price in OFFICIAL.items():
        lap = get(i)
        lap.price_rm, lap.price_checked_at = price, now
        session.add(lap)
        session.add(LaptopPriceHistory(laptop_id=i, price_rm=price, source=PriceSource.WEBSITE.value))
    for i, price in ESTIMATED.items():
        set_estimated_price(session, get(i), price, note=ESTIMATE_NOTE, replace_current=True)
    for i, why in REMOVED.items():
        lap = get(i)
        lap.price_rm = 0.0  # the mapper event moves it from active to inactive
        session.add(lap)
        session.add(LaptopPriceHistory(laptop_id=i, price_rm=0.0, source=PriceSource.MANUAL.value, source_note=why))
    session.flush()

    for i, price in {**OFFICIAL, **ESTIMATED}.items():
        assert get(i).price_rm == price, i
    for i in REMOVED:
        assert get(i).price_rm == 0 and get(i).status == "inactive", (i, get(i).status)

    # Commits everything above with it, so it goes last; NotSelectable aborts the whole run.
    use_guide_price(session, session.get(PriceGuide, GUIDE_Q3), {GUIDE_LAPTOP})
    assert get(GUIDE_LAPTOP).price_rm == 5199.0
    _snapshot(session, "post")
    return [f"{r['model_code']}: RM {r['price_rm']} ({r['status']})" for r in _state(session)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write; without it nothing changes")
    args = parser.parse_args()
    load_dotenv()
    url = write_target("DATA_FIX_TARGET")
    print(f"{'WRITING TO' if args.apply else 'dry run, reading'} {host_of(url)}")
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            try:
                for line in run(session, write=args.apply):
                    print(" ", line)
            except Exception as e:  # noqa: BLE001  nothing is committed before the last step
                session.rollback()
                print(f"ROLLED BACK: {type(e).__name__}: {e}")
                return 1
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
