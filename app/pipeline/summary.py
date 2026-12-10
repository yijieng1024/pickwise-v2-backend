"""
The summary email of a weekly pipeline run (plan step 11, item 9; decisions 8 and 13).

`build_summary` is pure: it reads the run's result and returns the subject and the
text and HTML bodies. `send_summary` sends them through the Brevo client the auth
emails use, from the configured sender (noreply@ngyijie.com), to the admin's report
email. An empty setting sends nothing, and the run's result says so.

The email shows counts, not every URL; the full detail stays in the stored job result.
Table layout and inline styles only (email clients strip the rest); the design is
docs/pipeline-report-email.html.
"""
import html as html_lib
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.scraper.bulk_scraper import page_key

# A fetch that says the page is gone, not that the site was slow (decision 8). Not
# "No spec rows found": a changed layout or a block page says that too, and would
# report every page of the site as gone.
_GONE_ERRORS = ("HTTP 404", "Redirected to")


# Links in the email point at the public site, never at FRONTEND_URL (localhost by default).
DEFAULT_SITE_URL = "https://pickwise.ngyijie.com"
_MYT = timezone(timedelta(hours=8))
_GUIDE_NAMES = {"rog": "ROG"}


def site_url(override: str = "") -> str:
    return (override or os.environ.get("PICKWISE_SITE_URL") or DEFAULT_SITE_URL).rstrip("/")


def _money(value) -> str:
    return f"RM{value:,.0f}" if value else "no price"


def _laptop(entry: dict) -> str:
    return f"{entry.get('model_code') or entry.get('laptop_id')} {entry.get('product_name') or ''}".strip()


def jump_percent(change: dict) -> Optional[float]:
    old, new = change.get("old_price"), change.get("new_price")
    if not old or new is None:
        return None
    return abs(new - old) / old * 100


def _brand(name: str) -> str:
    return name.upper() if name.lower() in {"asus", "hp", "rog", "acer"} else name.title()


def _name(entry: dict) -> str:
    """'Product name · model code', the mockup's row label."""
    parts = [entry.get("product_name"), entry.get("model_code")]
    return " · ".join(str(p) for p in parts if p) or str(entry.get("laptop_id"))


def _join(parts: list[str]) -> str:
    return " · ".join(parts)


def _step_rows(steps: dict) -> list[tuple[str, str]]:
    """(label, value) per step that ran, compact."""
    def per_brand(group: dict, ok) -> str:
        return _join([f"{_brand(b)} failed: {v['error']}" if "error" in v else f"{_brand(b)} {ok(v)}"
                      for b, v in group.items()])

    rows = []
    if steps.get("crawl"):
        rows.append(("Crawl", per_brand(steps["crawl"], lambda v: f"{v.get('total_found', 0)} pages ({v.get('added_to_queue', 0)} new)")))
    if steps.get("scrape"):
        rows.append(("Scrape", per_brand(steps["scrape"], lambda v: f"{v.get('succeeded', 0)} ok, {v.get('failed', 0)} failed")))
    p = steps.get("process")
    if p is not None:
        rows.append(("Process", f"{p.get('requests_made', 0)} rows · {p.get('total_new_variants_saved', 0)} new · "
                                f"{p.get('total_variants_updated', 0)} updated"))
    if steps.get("passmark"):
        rows.append(("PassMark", _join([f"{k.upper()} failed: {v['error']}" if "error" in v
                                        else f"{k.upper()} {v.get('rows_written', 0):,} rows"
                                        for k, v in steps["passmark"].items()])))
    e = steps.get("embeddings")
    if e is not None:
        rows.append(("Embeddings", f"{e.get('embedded', 0)} built · {len(e.get('failed') or [])} failed"))
    sc = steps.get("pick_scores")
    if sc is not None:
        rows.append(("Pick Score", f"{sc.get('laptops', 0)} laptops scored"))
    return rows


def _last_go_live(steps: dict) -> dict:
    """The re-check's report when it ran, else the one at the end of processing."""
    return steps.get("go_live") or (steps.get("process") or {}).get("go_live") or {}


def _pages(steps: dict) -> tuple[list[str], int, int]:
    """(brand of each page likely gone, count of pages not seen but still working, count of
    other failed fetches). A missing page is likely gone when its fetch failed this run with a
    404 or a redirect to another page, or, for a page this run did not scrape, the crawl's own
    check of it did (`error`); both sides are compared as the crawler normalises a page."""
    failed = {page_key(p["url"]): (brand, p) for brand, scrape in (steps.get("scrape") or {}).items()
              for p in scrape.get("failed_pages") or []}
    gone, working, checked = [], 0, 0
    for brand, crawl in (steps.get("crawl") or {}).items():
        for page in crawl.get("missing_pages") or []:
            _, fetch = failed.get(page_key(page["url"]), (None, page))
            if any(e in (fetch.get("error") or "") for e in _GONE_ERRORS):
                failed.pop(page_key(page["url"]), None)
                gone.append(brand)
            elif fetch is page and page.get("error"):  # the crawl's check failed some other way
                checked += 1
            elif not fetch.get("error"):  # a scrape that failed otherwise is under "other"
                working += 1
    return gone, working, len(failed) + checked


def _tag(check: str) -> str:
    return {"gpu_benchmark": "GPU benchmark", "cpu_benchmark": "CPU benchmark"}.get(check, check.replace("_", " "))


def _headline(result: dict, went: int, held: list[dict], to_confirm: int) -> tuple[str, str]:
    if result.get("skipped"):
        return f"This run was skipped: {result['skipped']}.", ""
    if result.get("stopped_at"):
        return (f"The run stopped at {result['stopped_at']}: {result.get('error')}.",
                "Steps after it did not run: " + (", ".join(result.get("not_run") or []) or "none") + ".")
    line = f"{went} laptop{'s' if went != 1 else ''} went live this week." if went else "No laptops went live this week."
    waiting = sum(1 for h in held if "price" in h.get("failed", []))
    if held:
        line += (f" All {len(held)} held laptops are waiting for a price." if waiting == len(held) and len(held) > 1
                 else f" {waiting} of the {len(held)} held laptops {'is' if waiting == 1 else 'are'} waiting for a price.")
    sub = "Confirming the price guides should clear most of them on the next run." if waiting and to_confirm else ""
    return line, sub


def build_report(result: dict, threshold_percent: int, base_url: str = "") -> dict:
    """Everything the email says, as data, so the text and HTML bodies cannot disagree."""
    steps = result.get("steps") or {}
    go_live = _last_go_live(steps)
    held = go_live.get("held") or []
    changes = result.get("price_changes") or []
    guides = [{"label": f"{_GUIDE_NAMES.get(k, k.title())} guide", "error": "error" in g,
               "confirm": g.get("awaiting_confirmation", 0), "differ": g.get("differs_from_guide", 0)}
              for k, g in (steps.get("guides") or {}).items()]
    several = [{"count": len(p.get("laptops") or []), "name": p.get("page_name") or p.get("sku") or p["url"]}
               for p in (steps.get("process") or {}).get("pages_matching_several") or []]
    to_confirm = sum(g["confirm"] for g in guides)
    inserted = {w["laptop_id"] for w in (steps.get("process") or {}).get("writes") or [] if w.get("action") == "inserted"}
    no_family = sum(1 for l in go_live.get("no_family") or [] if l["laptop_id"] in inserted)
    spec_text = len((steps.get("process") or {}).get("spec_text_to_check") or [])

    hp = steps.get("hp_status") or {}
    status = [("Discontinued", _name(l)) for l in hp.get("discontinued") or []]
    status += [("Re-activated", _name(l)) for l in hp.get("reactivated") or []]

    gone, working, other = _pages(steps)
    by_brand: dict[str, int] = {}
    for b in gone:
        by_brand[_brand(b)] = by_brand.get(_brand(b), 0) + 1
    seen_gone = result.get("skus_gone") or []
    never = sum(1 for g in seen_gone if not g.get("last_seen"))
    no_price = len(set((steps.get("process") or {}).get("prices_not_extracted") or []))
    always = [("Pages gone (404 or redirected)", len(gone),
               "total" + (" · " + ", ".join(f"{b} {n}" for b, n in by_brand.items()) if by_brand else "")),
              ("HP marked discontinued, page still opens", working, "total"),
              ("Other failed pages", other, "this run")]
    sometimes = [("SKUs never seen on their page", never, "total"),
                 ("SKUs no longer on their page", len(seen_gone) - never, "total"),
                 ("Pages with no price (old price kept)", no_price, "this run")]
    headline, sub = _headline(result, len(result.get("went_live") or []), held, to_confirm)
    return {
        "outcome": "Skipped" if result.get("skipped") else "Failed" if result.get("stopped_at") else "Completed",
        "headline": headline, "sub": sub,
        "jumps": sum(1 for c in changes if (jump_percent(c) or 0) >= threshold_percent),
        "kpis": [("Went live", len(result.get("went_live") or [])), ("Held back", len(held)),
                 ("Price changes", len(changes)), ("Prices to confirm", to_confirm)],
        "guides": guides, "several": several, "spec_text": spec_text, "no_family": no_family,
        "igpu_unmapped": len((steps.get("process") or {}).get("igpu_unmapped") or []), "guides_url": f"{site_url(base_url)}/admin/price-guides",
        "held": [(_name(h), [_tag(c) for c in h.get("failed", [])]) for h in held],
        "changes": [(_name(c), c.get("old_price"), c.get("new_price")) for c in changes],
        "status": status, "kept": len(hp.get("kept") or []),
        "health": always + [h for h in sometimes if h[1]],
        "steps": _step_rows(steps),
    }


def _delta(old, new) -> Optional[tuple[str, float]]:
    return None if not old or new is None or new == old else ("▲" if new > old else "▼", abs(new - old))


def _needs(r: dict) -> list[tuple[str, str, str]]:
    """(label, html value, text value) per line of the Needs you box."""
    out = []
    for g in r["guides"]:
        if g["error"]:
            out.append((g["label"], "failed", "failed"))
        else:
            d = f" · <b>{g['differ']}</b> differ" if g["differ"] else ""
            out.append((g["label"], f"<b>{g['confirm']}</b> to confirm{d}",
                        f"{g['confirm']} to confirm" + (f", {g['differ']} differ" if g["differ"] else "")))
    out += [(f"Page matching {s['count']} laptops", _E(s["name"]), s["name"]) for s in r["several"]]
    if r["no_family"]:
        out.append(("New laptops with no family", f"<b>{r['no_family']}</b>", str(r["no_family"])))
    if r["spec_text"]:
        out.append(("Spec text to check", f"<b>{r['spec_text']}</b>", str(r["spec_text"])))
    if r["igpu_unmapped"]:
        out.append(("CPUs missing from the integrated-GPU map (laptops)",
                    f"<b>{r['igpu_unmapped']}</b>", str(r["igpu_unmapped"])))
    return out


def _render_text(r: dict, date: str, job_id: str) -> str:
    needs = [f"- {l}: {t}" for l, _, t in _needs(r)]
    if r["guides"] or r["several"]:
        needs.append(f"Open price guides: {r['guides_url']}")
    needs = needs or ["- Nothing this run."]
    changes = []
    for n, old, new in r["changes"]:
        d = _delta(old, new)
        changes.append(f"- {n}: {_money(old)} -> {_money(new)}" + (f" ({'up' if d[0] == '▲' else 'down'} {d[1]:,.0f})" if d else ""))
    status = [f"- {k}: {n}" for k, n in r["status"]]
    if r["kept"]:
        status.append(f"- Kept active, some SKUs still on sale: {r['kept']}")
    out = [f"Weekly pipeline report\n{date} - {r['outcome']}", r["headline"] + (f"\n{r['sub']}" if r["sub"] else ""),
           "\n".join(f"{label}: {n}" for label, n in r["kpis"]),
           "Needs you\n" + "\n".join(needs),
           f"Held back ({len(r['held'])})\n" + ("\n".join(f"- {n}: {', '.join(t)}" for n, t in r["held"]) or "- None."),
           f"Price changes ({len(r['changes'])})\n" + ("\n".join(changes) or "- None."),
           "Status changes\n" + ("\n".join(status) or "- None this run."),
           "Page health\n" + "\n".join(f"- {label}: {n} ({note})" for label, n, note in r["health"])]
    if r["steps"]:
        out.append("Run steps\n" + "\n".join(f"- {k}: {v}" for k, v in r["steps"]))
    out.append("Sent by the PickWise weekly pipeline" + (f" - job {job_id}" if job_id else ""))
    return "\n\n".join(out)


_E = html_lib.escape


def _section(title: str, note: str = "") -> str:
    return (f'<tr><td style="padding:24px 28px 4px;"><div style="font-size:16px;font-weight:700;">{title}</div>{note}</td></tr>')


def _rows(rows: list[tuple[str, str]], size: int = 14, pad: str = "8px 28px") -> str:
    """A two-column table (html, html); the last row has no rule."""
    def rule(i: int) -> str:
        return "" if i == len(rows) - 1 else "border-bottom:1px solid #eef1f5;"
    body = "".join(f'<tr><td style="padding:8px 0;{rule(i)}">{l}</td><td align="right" style="{rule(i)}white-space:nowrap;">{v}</td></tr>'
                   for i, (l, v) in enumerate(rows))
    return (f'<tr><td style="padding:{pad};"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="font-size:{size}px;">{body}</table></td></tr>')


def _chip(text: str) -> str:
    red = text == "price"
    return (f'<span style="background:{"#fdecec" if red else "#eaf0fb"};color:{"#b42318" if red else "#24508f"};'
            f'border-radius:6px;padding:2px 8px;font-size:12px;">{_E(text)}</span>')


def _render_html(r: dict, date: str, job_id: str) -> str:
    pill = {"Completed": "#1f8f5a", "Failed": "#b42318"}.get(r["outcome"], "#8a94a3")
    note = lambda t: f'<div style="font-size:13px;color:#5b6778;margin-top:2px;">{t}</div>'
    kpis = "".join(
        f'<td width="25%" style="padding:14px 12px;text-align:center;{"border-left:1px solid #e3e8ef;" if i else ""}'
        f'{"background:#fff7e6;" if i == 3 else ""}"><div style="font-size:28px;font-weight:700;color:{"#b26a00" if i == 3 else "#042e61"};">{n}</div>'
        f'<div style="font-size:12px;color:{"#8a5a12" if i == 3 else "#5b6778"};">{label}</div></td>'
        for i, (label, n) in enumerate(r["kpis"]))
    needs = _needs(r)
    needs_rows = "".join(
        f'<tr><td style="padding:6px 0;{"border-top:1px solid #f1dfba;" if i else ""}">{_E(l)}</td>'
        f'<td align="right" style="padding:6px 0;{"border-top:1px solid #f1dfba;" if i else ""}white-space:nowrap;">{v}</td></tr>'
        for i, (l, v, _) in enumerate(needs)) or '<tr><td style="padding:6px 0;">Nothing this run.</td></tr>'
    button = (f'<a href="{_E(r["guides_url"])}" style="display:inline-block;margin-top:14px;background:#042e61;color:#ffffff;'
              'text-decoration:none;font-size:14px;font-weight:600;padding:11px 20px;border-radius:8px;">Open price guides</a>') if r["guides"] or r["several"] else ""
    changes = []
    for n, old, new in r["changes"]:
        d = _delta(old, new)
        arrow = (f' <span style="color:{"#b42318" if d[0] == "▲" else "#1f8f5a"};font-size:12px;">{d[0]} {d[1]:,.0f}</span>') if d else ""
        changes.append((_E(n), f'<span style="color:#8a94a3;">{_money(old)} →</span> <b>{_money(new)}</b>{arrow}'))
    status = [(_E(k), _E(n)) for k, n in r["status"]]
    if r["kept"]:
        status.append(("Kept active, some SKUs still on sale", f"<b>{r['kept']}</b>"))
    health = [(_E(l), f'<b>{n}</b> <span style="color:#8a94a3;font-size:12px;">{_E(t)}</span>') for l, n, t in r["health"]]
    sub = f'<div style="font-size:14px;color:#5b6778;margin-top:6px;">{_E(r["sub"])}</div>' if r["sub"] else ""
    steps = _rows([(_E(k), _E(v)) for k, v in r["steps"]], 13, "8px 28px 24px") if r["steps"] else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Weekly pipeline report</title>
<style>body{{margin:0;background:#eef1f5}}@media (max-width:600px){{.kpi td{{display:block;width:100%!important;border-left:0!important;border-top:1px solid #e3e8ef}}.kpi td:first-child{{border-top:0}}}}</style>
</head>
<body style="margin:0;background:#eef1f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a2433;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef1f5;"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px;background:#ffffff;border-radius:14px;overflow:hidden;">
<tr><td style="background:#042e61;padding:28px 28px 24px;"><div style="font-size:13px;color:#a9bdd6;">PickWise</div>
<div style="font-size:26px;line-height:1.2;font-weight:700;color:#ffffff;margin-top:4px;">Weekly pipeline report</div>
<div style="margin-top:12px;font-size:14px;color:#d5e0ee;">{_E(date)} &nbsp;·&nbsp; <span style="display:inline-block;background:{pill};color:#fff;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:600;">{r["outcome"]}</span></div></td></tr>
<tr><td style="padding:24px 28px 8px;"><div style="font-size:18px;line-height:1.4;font-weight:600;">{_E(r["headline"])}</div>{sub}</td></tr>
<tr><td style="padding:16px 28px;"><table role="presentation" class="kpi" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e3e8ef;border-radius:10px;"><tr>{kpis}</tr></table></td></tr>
<tr><td style="padding:8px 28px 8px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#fff7e6;border-radius:10px;"><tr><td style="padding:18px 20px;">
<div style="font-size:16px;font-weight:700;color:#7a4a00;">Needs you</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:10px;font-size:14px;">{needs_rows}</table>{button}</td></tr></table></td></tr>
{_section(f"Held back ({len(r['held'])})", note("Not live yet. The tag shows which check failed."))}
{_rows([(_E(n), " ".join(_chip(t) for t in tags)) for n, tags in r["held"]])}
{_section(f"Price changes ({len(r['changes'])})")}
{_rows(changes)}
{_section("Status changes", "" if status else '<div style="font-size:14px;color:#5b6778;margin-top:6px;">None this run.</div>')}
{_rows(status) if status else ""}
{_section("Page health", note('"This run" counts only pages fetched this run. "Total" builds up across runs.'))}
{_rows(health)}
{_section("Run steps") if r["steps"] else ""}
{steps}
<tr><td style="background:#f6f8fb;padding:16px 28px;font-size:12px;color:#8a94a3;">Sent by the PickWise weekly pipeline{f" · job {_E(job_id)}" if job_id else ""}</td></tr>
</table></td></tr></table></body></html>"""


def build_summary(result: dict, threshold_percent: int, admin_url: str = "", job_id: str = "",
                  now: Optional[datetime] = None) -> tuple[str, str, str]:
    """(subject, text, html) for one run. *result* is the run's job result. *admin_url*
    overrides the site's base URL for links (default: PICKWISE_SITE_URL, else production)."""
    r = build_report(result, threshold_percent, admin_url)
    d = (now or datetime.now(_MYT)).astimezone(_MYT)
    date, job = f"{d:%a} {d.day} {d:%b %Y}", job_id[:8]
    flag = f", {r['jumps']} price jump{'s' if r['jumps'] != 1 else ''}" if r["jumps"] else ""
    subject = f"PickWise weekly run {'stopped' if r['outcome'] == 'Failed' else r['outcome'].lower()}{flag}"
    return subject, _render_text(r, date, job), _render_html(r, date, job)


def send_summary(result: dict, report_email: str, threshold_percent: int, admin_url: str = "", job_id: str = "") -> dict:
    """Send the run's email; what happened goes into the run's result."""
    if not report_email:
        return {"sent": False, "reason": "no report email is set in admin"}
    from app.users.email import _send
    subject, text, html = build_summary(result, threshold_percent, admin_url, job_id)
    sent = _send(report_email, subject, html, text)
    return {"sent": sent, "to": report_email} if sent else {"sent": False, "to": report_email,
                                                            "reason": "Brevo refused it or could not be reached; see the log"}
