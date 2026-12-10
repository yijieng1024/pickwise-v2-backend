"""An integrated GPU is scored from the CPU, whatever the page calls it (2026-12-10)."""
import pytest

from tests.unit._adapters import resolve_gpu

GPUS = [("Radeon 660M", 3087), ("Radeon 680M", 3902), ("GeForce RTX 4050 Laptop GPU", 14000),
        ("Radeon RX 7600S", 13000)]
CPU = "AMD Ryzen 7 170"


@pytest.mark.parametrize("worded", [
    "AMD Radeon 660M", "AMD Radeon™ 680M", "AMD Radeon’ 660M", "AMD Radeon Graphics", "Radeon 660M Graphics",
])
def test_the_page_wording_cannot_move_the_mark(worded):
    result = resolve_gpu(worded, CPU, GPUS)
    # A named part keeps its unflagged place in the gaming sort; an anchorless one stays flagged.
    named = worded != "AMD Radeon Graphics"
    assert (result["score"], result["is_proxy"]) == (3902, not named)


@pytest.mark.parametrize("discrete, mark", [
    ("NVIDIA GeForce RTX 4050 Laptop GPU", 14000), ("AMD Radeon RX 7600S", 13000),
])
def test_a_discrete_gpu_keeps_its_own_mark(discrete, mark):
    assert resolve_gpu(discrete, CPU, GPUS)["score"] == mark


def test_a_cpu_with_no_entry_still_reads_the_string():
    result = resolve_gpu("AMD Radeon 660M", "AMD Ryzen 9 Imaginary", GPUS)
    assert (result["score"], result["resolution"]) == (3087, "direct")
