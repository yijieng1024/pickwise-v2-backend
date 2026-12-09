"""
The "estimated" price source (lowest priority) and the null-source guide rule (Jack,
2026-12-10). Pure: no database.
"""
from types import SimpleNamespace

import pytest

from tests.unit._adapters import (
    _search_tool, agent_graph, go_live_failed_conditions, laptop_lookup, laptop_models as lm,
    estimated_price as ep, price_guide_service as svc,
)


# ---- priority: a guide, page, website or manual price replaces an estimate ---------------

def test_a_guide_replaces_an_estimate_but_not_other_sources():
    d = svc.decide
    assert d(5000, "estimated", 6000) == svc.Action.FILL
    assert d(5000, "guide", 6000) == svc.Action.FILL
    for source in ("page", "website", "manual", "apple-buy-page"):
        assert d(5000, source, 6000) == svc.Action.DIFFERS
    assert d(5000, None, 6000) == svc.Action.DIFFERS      # the null rule is off by default


def test_an_estimate_never_overwrites_another_sources_price():
    assert ep.may_estimate(0, None) and ep.may_estimate(None, "page")           # no price yet
    assert ep.may_estimate(6599, "estimated")                                   # re-estimating
    for source in (None, "page", "guide", "website", "manual"):
        assert not ep.may_estimate(5899, source)


def test_set_estimated_price_refuses_and_needs_a_reference(monkeypatch):
    laptop = SimpleNamespace(id=1, model_code="x", price_rm=5899.0)
    session = SimpleNamespace(added=[], add=lambda o: session.added.append(o))
    monkeypatch.setattr(ep, "latest_source", lambda s, i: "page")
    with pytest.raises(ep.EstimateRefused):
        ep.set_estimated_price(session, laptop, 6599, note="n")
    with pytest.raises(ValueError):
        ep.set_estimated_price(session, laptop, 6599, replace_current=True)     # no URL or note
    row = ep.set_estimated_price(session, laptop, 6599, url="https://x", replace_current=True)
    assert (laptop.price_rm, row.source, row.source_url) == (6599, "estimated", "https://x")


def test_an_estimate_is_never_an_official_price():
    assert "estimated" not in lm.OFFICIAL_SOURCES and "website" in lm.OFFICIAL_SOURCES
    from datetime import datetime
    history = [(5000.0, datetime(2026, 1, 1), "page"), (5400.0, datetime(2026, 2, 1), "estimated")]
    assert lm.last_official_price(5400.0, None, history)[0] == 5000.0


def test_go_live_treats_an_estimated_price_as_a_valid_price():
    laptop = SimpleNamespace(price_rm=6599.0, processor_model="Intel Core i7-14650HX", gpu_model="GeForce RTX 5060 Laptop GPU",
                             ram_gb=16, ssd_gb=512, display_size_inch=16.0, weight_kg=2.2)
    cpu, gpu = [("Intel Core i7-14650HX", 33467)], [("GeForce RTX 5060 Laptop GPU", 15000)]
    assert go_live_failed_conditions(laptop, 0, cpu, gpu) == []


# ---- exposure -----------------------------------------------------------------------------

def test_laptop_read_flags_an_estimated_price():
    assert "price_source" in lm.Laptop.__mapper__.attrs.keys()
    fields = lm.LaptopRead.model_fields
    assert "price_source" in fields
    assert lm.LaptopRead.model_computed_fields["price_is_estimated"] is not None
    assert lm.LaptopPriceHistoryRead.model_fields.keys() >= {"source", "source_url", "source_note"}


def _rc(source):
    laptop = SimpleNamespace(id="i", model_code="m", processor_model="p", gpu_model="g", ram_gb=16, ssd_gb=512,
                             storage_type="SSD", weight_kg=2.0, battery_wh=50, display_size_inch=16.0, price_source=source)
    return SimpleNamespace(_laptop=laptop, product_name="ASUS X", price_rm=6599.0, similarity_score=0.7)


def test_search_laptops_marks_estimated_results_only():
    assert _search_tool._to_result_dict(_rc("estimated"))["price_is_estimated"] is True
    assert "price_is_estimated" not in _search_tool._to_result_dict(_rc("page"))
    assert "price_is_estimated" not in _search_tool._to_result_dict(_rc(None))


def test_lookup_marks_an_estimated_price():
    row = {"id": "i", "product_name": "n", "status": "active", "price_rm": 5299.0, "price_source": "estimated"}
    assert laptop_lookup._config(row)["price_is_estimated"] is True
    assert "price_is_estimated" not in laptop_lookup._config({**row, "price_source": "page"})


def test_the_prompt_makes_pico_say_the_price_is_estimated():
    prompt = " ".join(agent_graph._SYSTEM_PROMPT.split())
    assert "price_is_estimated" in prompt and "estimated price" in prompt and "not the official ASUS price" in prompt


# ---- the null-source guide rule: off by default, non-ROG only -----------------------------

def test_null_source_is_replaced_only_when_the_rule_is_on():
    d = svc.decide
    assert d(5000, None, 6000, replace_null=True) == svc.Action.FILL
    assert d(5000, "page", 6000, replace_null=True) == svc.Action.DIFFERS
    assert d(5000, "manual", 6000, replace_null=True) == svc.Action.DIFFERS
    assert d(6000, None, 6000, replace_null=True) == svc.Action.CONFIRM


def test_the_switch_is_off_unless_set(monkeypatch):
    monkeypatch.delenv("GUIDE_REPLACES_NULL_SOURCE", raising=False)
    assert svc.replace_null_source_enabled() is False
    monkeypatch.setenv("GUIDE_REPLACES_NULL_SOURCE", "true")
    assert svc.replace_null_source_enabled() is True


def test_rog_page_laptops_keep_the_page_price_rule(monkeypatch):
    monkeypatch.setenv("GUIDE_REPLACES_NULL_SOURCE", "true")
    rog = SimpleNamespace(id=1, price_rm=9995.0, model_code="asus-rog-strix-g16-x", product_name="ROG Strix G16")
    tuf = SimpleNamespace(id=2, price_rm=5899.0, model_code="asus-tuf-gaming-f16-x", product_name="ASUS TUF Gaming F16")
    sources = {1: None, 2: None}
    assert svc._action(rog, sources, 9099.0) == svc.Action.DIFFERS
    assert svc._action(tuf, sources, 6099.0) == svc.Action.FILL
    monkeypatch.delenv("GUIDE_REPLACES_NULL_SOURCE")
    assert svc._action(tuf, sources, 6099.0) == svc.Action.DIFFERS
