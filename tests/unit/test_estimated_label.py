"""The ranking and the shortlist card say when a price is an estimate."""
from types import SimpleNamespace

import pytest

from tests.unit._adapters import laptop_pickscore_router, rag_router


def _laptop(source):
    return SimpleNamespace(id="00000000-0000-0000-0000-000000000001", product_name="L", price_rm=4399.0,
                           price_source=source, image_urls=[])


@pytest.mark.parametrize("source, estimated", [("estimated", True), ("guide", False), (None, False)])
def test_ranking_and_card_carry_the_price_source(monkeypatch, source, estimated):
    laptop = _laptop(source)
    score = SimpleNamespace(score=70, flags={})
    monkeypatch.setattr(laptop_pickscore_router, "get_ranking_for_use_case", lambda *a: [(score, laptop, "ASUS")])
    [ranked] = laptop_pickscore_router.get_use_case_ranking("gaming", 1, None).results

    conversation = SimpleNamespace(id=laptop.id)
    monkeypatch.setattr(rag_router.service, "get_conversation", lambda *a: conversation)
    row = SimpleNamespace(laptop_id=laptop.id, pick_score=70, similarity_score=0.9)
    session = SimpleNamespace(exec=lambda stmt: SimpleNamespace(all=lambda: [(row, laptop)]))
    [card] = rag_router.get_conversation_laptops(laptop.id, session, None)

    for item in (ranked.model_dump(), card.model_dump()):
        assert (item["price_source"], item["price_is_estimated"]) == (source, estimated)
