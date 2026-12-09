"""Only the latest guide of a kind is applied: an older one must never overwrite a price."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session

import app.all_models  # noqa: F401
from app.laptops.price_guide_model import PriceGuide
from app.laptops.price_guide_service import GuideSuperseded, apply_guide, check_latest


def _guide(kind, month, name):
    return PriceGuide(kind=kind, filename=name, pdf_sha256=name, row_count=0,
                      uploaded_at=datetime(2026, month, 1, tzinfo=timezone.utc))


def test_an_older_guide_of_a_kind_is_refused_before_anything_is_read():
    engine = create_engine("sqlite://")
    PriceGuide.__table__.create(engine)
    with Session(engine) as session:
        q3, q4, other = _guide("consumer", 9, "q3"), _guide("consumer", 12, "q4"), _guide("rog", 1, "rog")
        session.add_all([q3, q4, other])
        session.commit()
        check_latest(session, q4)
        check_latest(session, other)  # the latest of its own kind, however old
        with pytest.raises(GuideSuperseded, match="q4"):
            apply_guide(session, q3.id)  # only price_guides exists here, so nothing else was touched
