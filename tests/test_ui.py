"""Step 5: real-browser tests (Playwright + Chromium). Skipped automatically if Playwright is not installed.
Setup once:  pip install playwright   then   playwright install chromium"""
import json, sys, tempfile, threading, time
from contextlib import contextmanager
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]
import logging
from backend.app import create_app
sys.path.insert(0, str(Path(__file__).resolve().parent))
logging.getLogger('werkzeug').setLevel(logging.ERROR)

try:
    from playwright.sync_api import sync_playwright
    HAVE = True
except ImportError:
    HAVE = False
SAMPLES = ROOT / "sample_invoices"
_pw = _browser = None


def browser():
    global _pw, _browser
    if _browser is None:
        _pw = sync_playwright().start(); _browser = _pw.chromium.launch()
    return _browser


@contextmanager
def ui(extractor=None, width=1280):
    from werkzeug.serving import make_server
    d = tempfile.mkdtemp()
    app = create_app(db_path=d + "/t.db", upload_dir=d + "/up", extractor=extractor)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    page = browser().new_page(viewport={"width": width, "height": 900})
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and page.errors.append(m.text))
    page.on("dialog", lambda dlg: dlg.accept())
    page.goto(f"http://127.0.0.1:{srv.server_port}/")
    page.wait_for_selector("#samples .chip")
    try:
        yield page, app
        assert page.errors == [], f"browser errors: {page.errors}"
    finally:
        page.close(); srv.shutdown()


def fast(page): page.uncheck("#slow")
def sample(page, text): page.locator("#samples .chip", has_text=text).click()
def final(page, t=15000): page.wait_for_selector("#decision .badge", timeout=t); return page.inner_text("#decision .badge")
def run(page, text): fast(page); sample(page, text); return final(page)
def tab(page, n): page.click(f'nav button[data-tab="{n}"]')
def steps(page): return page.eval_on_selector_all("#steps li", "e=>e.map(x=>x.className)")
def toast(page): page.wait_for_selector("#toast", state="visible"); return page.inner_text("#toast")
def reset_view(page): page.evaluate("document.querySelector('#decision').innerHTML=''")


def test_page_loads_with_all_ten_demo_invoices_and_three_tabs():
    with ui() as (p, _):
        assert p.locator("#samples .chip").count() == 10
        assert p.locator("nav button").count() == 3 and p.inner_text("h1") == "InvoiceIQ"

def test_happy_path_runs_all_nine_steps_and_approves():
    with ui() as (p, _):
        assert run(p, "Happy path") == "APPROVE"
        assert steps(p) == ["pass"] * 9
        assert "INV-A-2041" in p.inner_text("#fields") and "11,800.00" in p.inner_text("#fields")

def test_stages_appear_live_not_all_at_once():
    with ui() as (p, _):       # slow motion left ON: ~0.35 s between stages
        sample(p, "Happy path"); seen_mixed = False; t0 = time.time()
        while time.time() - t0 < 12 and not p.locator("#decision .badge").count():
            s = steps(p)
            if "pass" in s and ("pending" in s or "running" in s): seen_mixed = True
            time.sleep(0.05)
        assert seen_mixed, "stages should complete one by one while others are still pending"
        assert final(p) == "APPROVE"

def test_each_demo_invoice_shows_its_expected_decision_in_the_browser():
    exp = {s["file"]: s["expected"].replace("_", " ") for s in json.load(open(ROOT / "data" / "samples.json")) if "scanned" not in s["file"]}
    for f, want in exp.items():
        with ui() as (p, _):
            fast(p); p.locator("#samples .chip", has_text=f).click()
            assert final(p) == want, f

def test_stage_icons_use_distinct_status_colours():
    with ui() as (p, _):
        run(p, "Missing PO reference")
        cols = dict(zip(steps(p), p.eval_on_selector_all("#steps li i", "e=>e.map(x=>getComputedStyle(x).backgroundColor)")))
        assert len({cols["pass"], cols["hold"], cols["skip"]}) == 3, cols
        assert cols["pass"] != "rgb(201, 209, 221)"            # a pass is never the neutral grey of "skipped"
        assert p.inner_text('#steps li.skip span') .startswith("Skipped")

def test_uploading_a_non_invoice_shows_a_clear_message_and_no_false_ticks():
    from tests_helpers import id_card
    with ui() as (p, _):
        fast(p); p.set_input_files("#file", id_card()); assert final(p) == "HOLD"
        assert "does not look like an invoice" in p.inner_text("#decision")
        by = dict(zip([x.split("\n")[0] for x in p.eval_on_selector_all("#steps li", "e=>e.map(x=>x.innerText)")], steps(p)))
        assert by["Arithmetic"] != "pass" and by["Date sanity"] != "pass" and by["Extraction confidence"] != "pass"

def test_held_invoice_shows_reasons_and_what_to_ask_the_vendor():
    with ui() as (p, _):
        run(p, "Missing PO reference")
        t = p.inner_text("#decision")
        assert "PO-1004" in t and "Ask the vendor" in t and "never auto-approved" in t
        assert "hold" in steps(p)

def test_low_confidence_fields_are_highlighted_for_scanned_invoices():
    with ui() as (p, app):
        run(p, "Scanned/low-quality")
        if "ocr" in p.inner_text("#fields"):         # only when Tesseract is installed
            assert p.locator("#fields .low").count() >= 1
        assert "HOLD" in p.inner_text("#decision .badge")

def test_extraction_failure_is_shown_clearly():
    from backend.extractor import ExtractionError
    def bad(path): raise ExtractionError("scan unreadable")
    with ui(extractor=bad) as (p, _):
        assert run(p, "Happy path") == "HOLD"
        assert steps(p)[0] == "fail" and "scan unreadable" in p.inner_text("#steps")

def test_upload_through_the_file_picker_and_rejection_of_bad_files():
    with ui() as (p, _):
        fast(p); p.set_input_files("#file", str(SAMPLES / "01_happy_path.pdf"))
        assert final(p) == "APPROVE"
        p.set_input_files("#file", {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"hi"})
        assert "Only PDF" in toast(p); p.errors.clear()   # the browser logs the expected 400

def test_uploading_several_files_processes_them_one_after_another():
    with ui() as (p, app):
        fast(p); p.set_input_files("#file", [str(SAMPLES / "01_happy_path.pdf"), str(SAMPLES / "02_near_miss_tolerance.pdf")])
        for _ in range(100):
            if len([r for r in app.test_client().get("/api/runs").json if r["status"] == "done"]) == 2: break
            time.sleep(0.1)
        assert sorted(r["decision"] for r in app.test_client().get("/api/runs").json) == ["APPROVE", "APPROVE_WITH_FLAG"]

def test_hostile_text_in_an_invoice_is_shown_as_text_never_executed():
    evil = '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>'
    def bad_vendor(path):
        return {"vendor_name": evil, "invoice_number": evil, "invoice_date": "2026-10-20", "total": 5.0, "subtotal": 5.0,
                "tax": 0.0, "po_number": None, "line_items": [{"description": evil, "qty": 1, "amount": 5.0}], "field_confidence": {}}
    with ui(extractor=bad_vendor) as (p, _):
        run(p, "Happy path"); time.sleep(0.3)
        assert p.evaluate("window.__xss") is None
        assert "<img src=x" in p.inner_text("#fields") and p.locator("#fields img").count() == 0
        tab(p, "dash"); p.wait_for_selector("#hist tr.click"); time.sleep(0.2)
        assert p.evaluate("window.__xss") is None and p.locator("#hist img").count() == 0


def test_review_queue_badge_and_note_is_required():
    with ui() as (p, app):
        run(p, "Split PO")
        p.wait_for_function("document.querySelector('#badge').textContent==='1'")
        tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#bApprove")
        assert p.locator("#rpanel iframe").count() == 1 and "LG-0093" in p.inner_text("#rpanel")
        p.click("#bApprove"); assert "note is required" in toast(p).lower(); p.errors.clear()  # expected 400

def test_reviewer_can_approve_with_a_note_and_queue_empties():
    with ui() as (p, app):
        run(p, "Split PO"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#bApprove")
        p.fill("#who", "Asha"); p.fill("#note", "PM confirmed milestone 3"); p.click("#bApprove")
        p.wait_for_function("document.querySelector('#toast').textContent.includes('approved')")
        p.wait_for_function("document.querySelector('#queue').textContent.includes('Nothing waiting')")
        assert p.inner_text("#badge") == ""
        last = app.test_client().get("/api/runs/1").json["audit"][-1]
        assert last["actor"] == "Asha" and last["action"] == "human_approved"

def test_reviewer_can_reject():
    with ui() as (p, app):
        run(p, "Bank details"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#bReject")
        p.fill("#note", "Call-back failed"); p.click("#bReject")
        p.wait_for_function("document.querySelector('#toast').textContent.includes('rejected')")
        assert app.test_client().get("/api/runs/1").json["review_status"] == "rejected"

def test_assigning_a_po_reruns_the_rules_and_approves():
    with ui() as (p, app):
        run(p, "Missing PO reference"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#poSel")
        assert "match" in p.inner_text("#poSel")                      # candidates show their match %
        p.select_option("#poSel", "PO-1004"); p.click("#bAssign")
        p.wait_for_function("document.querySelector('#toast').textContent.includes('APPROVE')")
        assert app.test_client().get("/api/ledger").json[-1]["po_number"] == "PO-1004"

def test_reopening_a_reviewed_run_shows_the_reviewer_outcome():
    with ui() as (p, app):
        run(p, "Missing PO reference"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#poSel")
        p.select_option("#poSel", "PO-1004"); p.click("#bAssign"); p.wait_for_function("document.querySelector('#toast').textContent.includes('APPROVE')")
        tab(p, "dash"); p.wait_for_selector("#hist tr.click"); fast(p); p.click("#hist tr.click")
        p.wait_for_function("document.querySelector('#decision').textContent.includes('assigned PO-1004')")
        assert "APPROVE" in p.inner_text("#decision .badge")


def test_dashboard_shows_numbers_history_filter_and_replay():
    with ui() as (p, _):
        run(p, "Happy path"); reset_view(p); run(p, "Split PO")
        tab(p, "dash"); p.wait_for_selector("#hist tr.click")
        assert p.locator("#hist tr.click").count() == 2 and "50%" in p.inner_text("#stats")
        assert "Waiting for review" in p.inner_text("#stats") and "PO balance" in p.inner_text("#issues")
        p.select_option("#filter", "HOLD"); p.wait_for_function("document.querySelectorAll('#hist tr.click').length===1")
        p.click("#hist tr.click"); assert final(p) == "HOLD" and steps(p).count("pass") >= 6

def test_purchase_order_table_updates_after_an_approval():
    with ui() as (p, _):
        run(p, "Happy path"); tab(p, "dash"); p.wait_for_selector("#pos tr")
        row = p.locator("#pos tr", has_text="PO-1001").inner_text()
        assert "11,800.00" in row

def test_changing_the_tolerance_in_the_ui_changes_the_next_decision():
    with ui() as (p, _):
        tab(p, "dash"); p.fill("#rAuto", "0.5"); p.click("#saveRules")
        p.wait_for_function("document.querySelector('#ruleMsg').textContent.includes('Saved')")
        tab(p, "process"); assert run(p, "Near-miss") == "HOLD"

def test_invalid_rule_values_show_the_server_error():
    with ui() as (p, _):
        tab(p, "dash"); p.fill("#rAuto", "50"); p.click("#saveRules")
        p.wait_for_function("document.querySelector('#ruleMsg').textContent.length>0")
        assert "tolerance_auto_pct" in p.inner_text("#ruleMsg")
        p.errors.clear()   # the failed request is logged by the browser as a console error; that is expected here

def test_a_dashboard_refresh_never_overwrites_rule_values_you_are_typing():
    with ui() as (p, _):
        tab(p, "dash"); p.wait_for_selector("#pos tr"); p.fill("#rAuto", "7.5")
        for _ in range(3): p.evaluate("loadDash()"); p.wait_for_timeout(250)
        assert p.input_value("#rAuto") == "7.5"
        p.fill("#rHold", "12"); p.click("#saveRules")
        p.wait_for_function("document.querySelector('#ruleMsg').textContent.includes('Saved')"); p.wait_for_timeout(300)
        assert p.input_value("#rAuto") == "7.5" and p.input_value("#rHold") == "12"      # after saving, shows the saved values

def test_saving_before_the_dashboard_has_loaded_sends_only_what_you_changed():
    def slow_rules(route):                       # make the rules GET slow so Save is clicked while the other fields are still empty
        if route.request.method == "GET": time.sleep(0.6)
        route.continue_()
    with ui() as (p, app):
        p.route("**/api/rules", slow_rules)
        tab(p, "dash"); p.fill("#rAuto", "1.5"); p.click("#saveRules")
        p.wait_for_function("document.querySelector('#ruleMsg').textContent.includes('Saved')")
        eff = app.test_client().get("/api/rules").json["effective"]
        assert eff["tolerance_auto_pct"] == 1.5 and eff["tolerance_hold_pct"] == 10.0 and eff["min_field_confidence"] == 0.85
        p.wait_for_timeout(800); p.unroute("**/api/rules", slow_rules)

def test_save_with_nothing_changed_says_so():
    with ui() as (p, _):
        tab(p, "dash"); p.wait_for_selector("#pos tr"); p.click("#saveRules")
        assert "Change a value first" in p.inner_text("#ruleMsg")

def test_reset_button_clears_history_and_restores_the_demo():
    with ui() as (p, app):
        run(p, "Happy path"); tab(p, "dash"); p.wait_for_selector("#hist tr.click")
        p.click("#reset"); p.wait_for_function("document.querySelector('#hist').textContent.includes('No runs yet')")
        assert len(app.test_client().get("/api/ledger").json) == 3

def test_layout_works_on_a_phone_sized_screen():
    with ui(width=390) as (p, _):
        run(p, "Happy path")
        assert p.evaluate("document.documentElement.scrollWidth") <= 392 + 40   # no big sideways scroll
        assert p.locator("#decision .badge").is_visible()


def test_draft_email_button_for_vendor_and_internal_cases():
    with ui() as (p, _):
        run(p, "Duplicate"); p.click("#bEmail"); p.wait_for_selector("#email textarea")
        assert "INV-7781" in p.input_value("#email textarea") and "To the vendor" in p.inner_text("#email .badge")
        reset_view(p); run(p, "Changed bank"); p.click("#bEmail"); p.wait_for_selector("#email textarea")
        assert "INTERNAL" in p.inner_text("#email .badge") and "Do NOT reply" in p.input_value("#email textarea")

def test_approved_invoice_has_no_email_button_but_has_a_downloadable_record():
    with ui() as (p, _):
        run(p, "Happy path")
        assert p.locator("#bEmail").count() == 0
        assert p.get_attribute("#decision a.b", "href").endswith("/report")

def test_reviewer_fixes_missing_values_in_the_form_and_invoice_is_approved():
    with ui() as (p, app):
        run(p, "no invoice number"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#rpanel summary")
        p.click("#rpanel summary")
        p.fill('#rpanel [data-k="invoice_number"]', "INV-9-1"); p.fill('#rpanel [data-k="invoice_date"]', "2026-10-20")
        p.fill("#note", "Keyed in from the paper copy"); p.click("#bFix")
        p.wait_for_function("document.querySelector('#toast').textContent.includes('approved')")
        j = app.test_client().get("/api/runs/1").json
        assert j["decision"] == "APPROVE" and j["extraction"]["invoice_number"] == "INV-9-1"

def test_correction_form_requires_a_change_and_a_note():
    with ui() as (p, _):
        run(p, "no invoice number"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#rpanel summary")
        p.click("#rpanel summary"); p.click("#bFix"); assert "Change at least one" in toast(p)
        p.fill('#rpanel [data-k="invoice_number"]', "X-1"); p.click("#bFix")
        p.wait_for_function("document.querySelector('#toast').textContent.toLowerCase().includes('note is required')"); p.errors.clear()

def test_review_panel_can_draft_the_email_too():
    with ui() as (p, _):
        run(p, "Missing PO"); tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#bEm2")
        p.click("#bEm2"); p.wait_for_selector("#email2 textarea"); assert "purchase order number" in p.input_value("#email2 textarea")

def test_dashboard_has_csv_export_and_assumptions():
    with ui() as (p, _):
        tab(p, "dash"); p.wait_for_selector("#hist")
        assert p.get_attribute('a[href="/api/export.csv"]', "href") == "/api/export.csv"
        assert "Two-way match" in p.inner_text("#dash") and "never auto-approved" in p.inner_text("#dash")


def test_low_confidence_fields_are_highlighted_and_confirmed_in_one_click():
    import copy
    inv = {"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "INV-C-1", "invoice_date": "2026-10-20", "po_number": "PO-1006",
           "subtotal": 8000.0, "tax": 0.0, "total": 8000.0, "bank_last4": "4821", "line_items": [{"description": "x", "qty": 1, "amount": 8000.0}],
           "field_confidence": {"invoice_number": 0.55, "vendor_name": 0.97, "total": 0.97}}
    with ui(extractor=lambda path: copy.deepcopy(inv)) as (p, app):
        assert run(p, "Happy path") == "HOLD"
        tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#bConfirm")
        assert "invoice_number" in p.inner_text("#bConfirm")
        p.click("#rpanel summary"); assert p.locator("#rpanel input.lowc").count() == 1
        p.fill("#note", "Checked the PDF"); p.click("#bConfirm")
        p.wait_for_function("document.querySelector('#toast').textContent.includes('approved')")
        assert app.test_client().get("/api/runs/1").json["audit"][-1]["action"] == "fields_confirmed"

if not HAVE:
    for k in [k for k in list(globals()) if k.startswith("test_")]:
        del globals()[k]
    print("Playwright not installed: UI tests skipped")


def test_review_panel_shows_original_values_confidence_and_validation_issues():
    with ui() as (p, _):
        run(p, "no invoice number")
        tab(p, "review"); p.locator("#queue .q").first.click(); p.wait_for_selector("#rpanel .review-block")
        panel = p.inner_text("#rpanel")
        assert "Original extraction vs reviewed values" in panel
        assert "Original confidence" in panel
        assert "Validation issues" in panel
        assert "Completeness" in panel or "Extraction confidence" in panel
        p.click("#rpanel summary")
        p.fill('#rpanel [data-k="invoice_number"]', "INV-REVIEW-9")
        p.fill('#rpanel [data-k="invoice_date"]', "2026-10-20")
        p.fill("#note", "Verified against the source PDF")
        p.click("#bFix")
        p.wait_for_function("document.querySelector('#toast').textContent.includes('APPROVE')")
        # Even when the corrected invoice leaves the queue, retain a read-only
        # evidence view so the reviewer can see original and corrected values.
        p.wait_for_selector("#rpanel .review-block")
        panel = p.inner_text("#rpanel")
        assert "Original extraction vs reviewed values" in panel
        assert "INV-REVIEW-9" in panel and "This view is read-only" in panel
