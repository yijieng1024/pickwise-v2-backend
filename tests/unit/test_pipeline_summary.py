"""The weekly pipeline's summary email (plan step 11, item 9): the pure builder, and the
sender with Brevo stood in. No mail server."""
from tests.unit._adapters import email_module, pipeline_summary as summary

LAPTOP = {"laptop_id": "L1", "model_code": "G614JV", "product_name": "ROG Strix G16"}


def _completed() -> dict:
    return {
        "stopped_at": None,
        "steps": {
            "crawl": {"asus": {"total_found": 40, "added_to_queue": 2, "missing_pages": [
                {"url": "https://rog.asus.com/x/", "laptops": [
                    {"laptop_id": "L5", "model_code": "G814", "product_name": "ROG Strix G18", "status": "active"}]},
                {"url": "https://www.asus.com/gone/", "laptops": []},
                {"url": "https://www.asus.com/layout/", "laptops": []},
                # Not scraped this run: the crawl's own check found the redirect.
                {"url": "https://www.asus.com/checked/", "laptops": [],
                 "error": "Redirected to https://www.asus.com/my/laptops/for-home/vivobook/"},
                {"url": "https://www.asus.com/slow/", "laptops": [], "error": "TimeoutError"},
                {"url": "https://www.asus.com/still/", "laptops": []}]},
                      "hp": {"error": "TimeoutError: crawl"}},
            "scrape": {"rog": {"pages": 5, "succeeded": 4, "failed": 1, "skipped": 0,
                               "failed_pages": [
                                   # Reached as /spec: still the same page as the crawl's.
                                   {"url": "https://rog.asus.com/x/spec/", "error": "HTTP 404 from x"},
                                   {"url": "https://www.asus.com/gone", "error": "Redirected to https://www.asus.com/my/"},
                                   # A changed layout says this too: not a reason to call a page gone.
                                   {"url": "https://www.asus.com/layout/", "error": "No spec rows found on the page"},
                                   {"url": "https://rog.asus.com/y/", "error": "TimeoutError"}]}},
            "guides": {"rog": {"filled": 4, "confirmed": 7, "differs_from_guide": 11, "awaiting_confirmation": 5},
                       "business": {"error": "ValueError: no rows"}},
            "process": {"requests_made": 3, "total_new_variants_saved": 2, "total_variants_updated": 1,
                        "skus_attached": [],
                        "pages_matching_several": [{
                            "url": "https://www.hp.com/p.html", "sku": "E15ZYPA", "page_name": "HP 14 14-em0298AU Silver",
                            "laptops": [{"laptop_id": "L3", "model_code": "hp-a", "product_name": "HP 14", "status": "active"},
                                        {"laptop_id": "L4", "model_code": "hp-b", "product_name": "HP 14", "status": "inactive"}]}],
                        "prices_not_extracted": ["G834-A", "G834-A", "GU605-B"],
                        "writes": [{"laptop_id": "L1", "action": "inserted"},
                                   {"laptop_id": "L2", "action": "inserted"},
                                   {"laptop_id": "L9", "action": "updated"}],
                        "sku_price_differences": [{**LAPTOP, "kept_price": 5999.0,
                                                   "other_skus": {"G614JV-N3": 6299.0}}]},
            "go_live": {"checked": 3, "activated": [LAPTOP],
                        "held": [{"laptop_id": "L2", "model_code": "FX608JM", "product_name": "TUF A16",
                                  "failed": ["price", "gpu_benchmark"]}],
                        "no_family": [{"laptop_id": "L2", "model_code": "FX608JM", "product_name": "TUF A16"},
                                      {"laptop_id": "L7", "model_code": "OLD1", "product_name": "Old one"}]},
            "pick_scores": {"laptops": 370, "written": True},
        },
        "went_live": [LAPTOP],
        "price_changes": [
            {"laptop_id": "L9", "model_code": "UX3405", "product_name": "Zenbook 14",
             "old_price": 5000.0, "new_price": 3500.0, "source": "page"},  # 30%: at the threshold
            {"laptop_id": "L8", "model_code": "B9406", "product_name": "ExpertBook",
             "old_price": 10000.0, "new_price": 10500.0, "source": "guide"},  # 5%
        ],
    }


def _sections(text: str) -> dict:
    out = {}
    for block in text.split("\n\n"):
        title, *lines = block.split("\n")
        out[title] = lines
    return out


def test_each_section_of_a_completed_run():
    subject, text, html = summary.build_summary(_completed(), threshold_percent=30, job_id="9004000e-1111")
    s = _sections(text)
    assert s["Weekly pipeline report"][0].endswith("- Completed")
    assert "Went live: 1\nHeld back: 1\nPrice changes: 2\nPrices to confirm: 5" in text
    assert text.index("Needs you") < text.index("Held back (1)") < text.index("Price changes (2)") \
        < text.index("Status changes") < text.index("Page health") < text.index("Run steps")
    assert s["Held back (1)"] == ["- TUF A16 · FX608JM: price, GPU benchmark"]
    assert s["Price changes (2)"] == ["- Zenbook 14 · UX3405: RM5,000 -> RM3,500 (down 1,500)",
                                      "- ExpertBook · B9406: RM10,000 -> RM10,500 (up 500)"]
    assert s["Status changes"] == ["- None this run."]
    assert "- Crawl: ASUS 40 pages (2 new) · HP failed: TimeoutError: crawl" in s["Run steps"]
    assert "- Process: 3 rows · 2 new · 1 updated" in s["Run steps"]
    assert "- Pick Score: 370 laptops scored" in s["Run steps"]
    assert text.endswith("Sent by the PickWise weekly pipeline - job 9004000e")
    assert "<!DOCTYPE html>" in html and "Weekly pipeline report" in html and "#042e61" in html


def test_headline_is_generated_from_the_data():
    r = _completed()
    r["steps"]["go_live"]["held"] = [{"laptop_id": str(i), "failed": ["price"]} for i in range(3)] + \
                                    [{"laptop_id": "g", "failed": ["gpu_benchmark"]}]
    r["went_live"] = []
    _, text, _ = summary.build_summary(r, 30)
    assert "No laptops went live this week. 3 of the 4 held laptops are waiting for a price." in text
    assert "Confirming the price guides should clear most of them" in text


def test_the_guide_section_shows_what_needs_a_person():
    _, text, html = summary.build_summary(_completed(), 30, admin_url="https://pw.test")
    needs = _sections(text)["Needs you"]
    assert "- ROG guide: 5 to confirm, 11 differ" in needs
    assert "- Business guide: failed" in needs
    assert "- Page matching 2 laptops: HP 14 14-em0298AU Silver" in needs
    assert "Open price guides: https://pw.test/admin/price-guides" in needs
    assert '<a href="https://pw.test/admin/price-guides"' in html


def test_new_laptops_with_no_family_are_a_count_in_needs_you():
    # L2 was inserted this run and has no family; L7 has none either but is not new.
    _, text, html = summary.build_summary(_completed(), 30)
    assert "- New laptops with no family: 1" in _sections(text)["Needs you"]
    assert "New laptops with no family" in html and "FX608JM" not in html.split("Needs you")[1].split("Held back")[0]
    r = _completed()
    r["steps"]["go_live"]["no_family"] = []
    assert "no family" not in summary.build_summary(r, 30)[1]


def test_links_default_to_production_and_never_localhost(monkeypatch):
    monkeypatch.delenv("PICKWISE_SITE_URL", raising=False)
    _, text, html = summary.build_summary(_completed(), 30)
    assert "https://pickwise.ngyijie.com/admin/price-guides" in text and "localhost" not in html
    monkeypatch.setenv("PICKWISE_SITE_URL", "https://staging.example/")
    assert "https://staging.example/admin/price-guides" in summary.build_summary(_completed(), 30)[1]


def test_page_health_counts_are_labelled_this_run_or_total():
    _, text, _ = summary.build_summary(_completed(), 30)
    health = _sections(text)["Page health"]
    assert "- Pages gone (404 or redirected): 3 (total · ASUS 3)" in health
    assert "- HP marked discontinued, page still opens: 1 (total)" in health
    assert "- Other failed pages: 3 (this run)" in health
    assert "- Pages with no price (old price kept): 2 (this run)" in health
    assert "Not seen by the crawl" not in text and "https://" not in "\n".join(health)


def test_status_changes_hold_both_directions_and_the_kept_count():
    r = _completed()
    r["steps"]["hp_status"] = {"discontinued": [{**LAPTOP, "skus": ["A"]}],
                               "reactivated": [{"model_code": "B", "product_name": "HP 15", "skus": ["B1"]}],
                               "kept": [{**LAPTOP, "skus": ["A", "B"], "discontinued_skus": ["A"]}]}
    _, text, html = summary.build_summary(r, 30)
    assert _sections(text)["Status changes"] == [
        "- Discontinued: ROG Strix G16 · G614JV", "- Re-activated: HP 15 · B",
        "- Kept active, some SKUs still on sale: 1"]
    assert "Re-activated" in html and "Marked discontinued" not in html


def test_html_is_email_safe_and_says_pick_score_in_two_words():
    _, text, html = summary.build_summary(_completed(), 30)
    for banned in ("<script", "<svg", "<link", "stylesheet", "PickScore"):
        assert banned not in html and banned not in text
    assert "max-width:640px" in html and "Pick Score" in html
    assert "▲" in html and "#b42318" in html and "#1f8f5a" in html


def test_a_failed_run_shows_the_failed_pill():
    r = {"steps": {}, "stopped_at": "scrape", "error": "boom", "not_run": ["process"]}
    subject, text, html = summary.build_summary(r, 30)
    assert subject == "PickWise weekly run stopped" and ">Failed<" in html
    assert "The run stopped at scrape: boom." in text


def test_a_skipped_run_says_why():
    subject, text, _ = summary.build_summary({"skipped": "another scrape or processing job is active (job J1)"}, 30)
    assert "This run was skipped: another scrape or processing job is active (job J1)." in text
    assert "Run steps" not in text
    assert subject == "PickWise weekly run skipped"


def test_a_stopped_run_names_the_step_its_error_and_what_did_not_run():
    result = {"steps": {"crawl": {}}, "stopped_at": "scrape", "error": "OperationalError: gone",
              "not_run": ["process", "guides"], "went_live": [], "price_changes": []}
    subject, text, _ = summary.build_summary(result, 30)
    assert "The run stopped at scrape: OperationalError: gone." in text
    assert "Steps after it did not run: process, guides." in text
    assert subject == "PickWise weekly run stopped"


def test_html_escapes_what_the_pages_said():
    result = {**_completed(), "went_live": [{"laptop_id": "L", "model_code": "<b>", "product_name": "x&y"}]}
    result["steps"]["go_live"]["held"] = [{"laptop_id": "L", "model_code": "<b>", "product_name": "x&y", "failed": ["price"]}]
    _, _, html = summary.build_summary(result, 30)
    assert "x&amp;y · &lt;b&gt;" in html and "x&y" not in html


def test_no_report_email_sends_nothing_and_says_so(monkeypatch):
    email = email_module()
    monkeypatch.setattr(email, "_send", lambda *a: (_ for _ in ()).throw(AssertionError("sent")))
    assert summary.send_summary(_completed(), "", 30) == {"sent": False, "reason": "no report email is set in admin"}


def test_the_email_goes_to_the_report_email(monkeypatch):
    email = email_module()
    sent = []
    monkeypatch.setattr(email, "_send", lambda to, subject, html, text: sent.append((to, subject)) or True)
    assert summary.send_summary(_completed(), "jack@example.com", 30) == {"sent": True, "to": "jack@example.com"}
    assert sent == [("jack@example.com", "PickWise weekly run completed, 1 price jump")]


def test_a_refused_email_is_reported(monkeypatch):
    email = email_module()
    monkeypatch.setattr(email, "_send", lambda *a: False)
    assert summary.send_summary(_completed(), "jack@example.com", 30)["sent"] is False


def test_cpus_missing_from_the_igpu_map_are_a_count_in_needs_you():
    assert "integrated-GPU map" not in summary.build_summary(_completed(), 30)[1]
    r = _completed()
    r["steps"]["process"]["igpu_unmapped"] = [{"laptop_id": "L1", "cpu": "X", "gpu": "Intel Graphics"}] * 2
    text = summary.build_summary(r, 30)[1]
    assert "- CPUs missing from the integrated-GPU map (laptops): 2" in _sections(text)["Needs you"]
