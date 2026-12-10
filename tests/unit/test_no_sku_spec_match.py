"""A page with no SKU is matched to a laptop by slug, then by specs, before any insert."""
from types import SimpleNamespace

from tests.unit._adapters import sku_match

PAGE = "ASUS Vivobook S16 (M3607); Copilot+ PC (M3607KA)"


def _laptop(slug="m3607-330", name="ASUS Vivobook S16 (M3607)", cpu="AMD Ryzen AI 5 330",
            gpu="AMD Radeon Graphics", ram=16, ssd=512, screen=16.0, status="active"):
    return SimpleNamespace(model_code=slug, product_name=name, processor_model=cpu, gpu_model=gpu, ram_gb=ram,
                           ssd_gb=ssd, display_size_inch=screen, status=status)


def _choose(variant, slug, laptops, name=PAGE):
    by_slug = next((l for l in laptops if l.model_code == slug), None)
    return sku_match.choose_without_sku(name, variant, slug, by_slug, laptops)


def test_a_new_wording_of_a_stored_machine_updates_it():
    stored = _laptop()
    assert _choose(_laptop(gpu="AMD Radeon 820M"), "new-wording", [stored]) == (stored, [], "new-wording")


def test_two_laptops_that_fit_are_reported_and_a_suspended_one_does_not_count():
    a, b, dup = _laptop("a"), _laptop("b"), _laptop("c", status="suspended")
    assert _choose(_laptop(), "new-wording", [a, b, dup])[:2] == (None, [a, b])
    assert _choose(_laptop(), "new-wording", [a, dup])[0] is a


def test_two_pages_with_the_same_llm_name_stay_two_laptops_when_the_specs_differ():
    first = _laptop("vivobook-s16", cpu="AMD Ryzen AI 5 330")
    other_chip = _laptop("vivobook-s16", cpu="AMD Ryzen 5 220")
    assert _choose(other_chip, "vivobook-s16", [first]) == (None, [], "vivobook-s16-2")
    # and the next run of that page finds the second laptop, not the first
    second = _laptop("vivobook-s16-2", cpu="AMD Ryzen 5 220")
    assert _choose(other_chip, "vivobook-s16", [first, second])[0] is second


def test_two_pages_with_the_same_llm_name_and_specs_are_one_laptop():
    first = _laptop("vivobook-s16")
    assert _choose(_laptop("vivobook-s16"), "vivobook-s16", [first])[0] is first


def test_another_model_family_never_matches_on_equal_specs():
    stored = _laptop("b3605", name="ASUS ExpertBook B3 (B3605)")
    assert _choose(_laptop(), "b3606", [stored], name="ASUS ExpertBook B3 (B3606CCA)") == (None, [], "b3606")
    assert _choose(_laptop(), "b3605", [stored], name="ASUS ExpertBook B3 (B3606CCA)")[0] is None


def test_a_different_gpu_screen_or_size_is_another_machine():
    stored = _laptop(gpu="NVIDIA GeForce RTX 4050 Laptop GPU")
    for variant in (_laptop(gpu="NVIDIA GeForce RTX 5060"), _laptop(gpu="NVIDIA GeForce RTX 4050", screen=14.0),
                    _laptop(gpu="NVIDIA GeForce RTX 4050", ram=32)):
        assert _choose(variant, "new", [stored])[0] is None
