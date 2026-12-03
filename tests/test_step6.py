"""Step 6 tests: email drafts, reviewer field correction, exports, new sample invoices."""
import csv, io, json, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]
import pytest
from backend.app import create_app

INFO = json.loads((ROOT / "data" / "samples.json").read_text())
F = {s["file"][:2]: s["file"] for s in INFO}

def make_app(**kw):
    d = tempfile.mkdtemp(); return create_app(db_path=d + "/t.db", upload_dir=d + "/up", **kw)

@pytest.fixture
def client():
    return make_app().test_client()

def run_sample(c, name):
    rid = c.post(f"/api/samples/{name}/run").json["runs"][0]["id"]
    return c.post(f"/api/runs/{rid}/process").json

def email(c, key):
    return c.get(f"/api/runs/{run_sample(c, F[key])['id']}/email").json

def review(c, rid, **b): return c.post(f"/api/runs/{rid}/review", json=b)

def fake(**over):
    base = {"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "INV-X-1", "invoice_date": "2026-10-20", "po_number": "PO-1006",
            "currency": "USD", "subtotal": 8000.0, "tax": 0.0, "total": 8000.0, "bank_last4": "4821",
            "line_items": [{"description": "x", "qty": 1, "amount": 8000.0}], "field_confidence": {}}
    base.update(over); return lambda path: dict(base, line_items=list(base["line_items"]))


# ---------- new sample invoices
def test_missing_number_and_date_sample_is_held_and_asks_for_both(client):
    r = run_sample(client, F["09"])
    assert r["decision"] == "HOLD" and "invoice_number" in r["headline"] and "invoice_date" in r["headline"]
    e = client.get(f"/api/runs/{r['id']}/email").json
    assert e["audience"] == "vendor" and "invoice number" in e["body"] and "invoice date" in e["body"]

def test_embedded_tax_sample_is_approved_and_says_why(client):
    r = run_sample(client, F["10"])
    assert r["decision"] == "APPROVE"
    assert "embedded" in next(s for s in r["final"]["stages"] if s["stage"] == "Arithmetic")["summary"]


# ---------- email drafts
def test_split_po_email_goes_to_internal_approver_not_the_vendor(client):
    e = email(client, "03")
    assert e["audience"] == "internal" and "PO-1002" in e["body"] and "6.7%" in e["body"] and "approve" in e["body"].lower()

def test_duplicate_email_explains_only_the_duplicate(client):
    e = email(client, "04")
    assert e["audience"] == "vendor" and "INV-7781" in e["body"] and "INV7781" in e["subject"]
    assert "PO-1003" not in e["body"] and "reissue" not in e["body"].lower()   # the overrun is a side effect, not the story

def test_missing_po_email_asks_for_the_po_number(client):
    e = email(client, "05")
    assert e["audience"] == "vendor" and "purchase order number" in e["body"]

def test_bank_change_email_is_internal_and_warns_not_to_reply_to_sender(client):
    e = email(client, "07")
    assert e["audience"] == "internal" and "call" in e["body"].lower() and "Do NOT reply" in e["body"]
    assert "6612" not in e["body"] and "4821" not in e["body"] and "9150" not in e["body"]   # no account digits in any email

def test_unapproved_vendor_email_points_to_onboarding(client):
    e = email(client, "08")
    assert e["audience"] == "vendor" and "onboarding" in e["body"]

def test_arithmetic_and_over_limit_emails_to_vendor():
    c = make_app(extractor=fake(total=8100.0, subtotal=8000.0)).test_client()
    assert "add up" in email_for(c)["body"]
    c = make_app(extractor=fake(total=9500.0, subtotal=9500.0, line_items=[{"description": "x", "qty": 1, "amount": 9500.0}])).test_client()
    e = email_for(c)
    assert e["audience"] == "vendor" and "reissue" in e["body"]

def email_for(c):
    return c.get(f"/api/runs/{run_sample(c, F['01'])['id']}/email").json

def test_unreadable_file_email_asks_for_a_clearer_pdf():
    from backend.extractor import ExtractionError
    def bad(p): raise ExtractionError("blurry")
    e = email_for(make_app(extractor=bad).test_client())
    assert "text-based PDF" in e["body"]

def test_no_email_for_approved_invoices_and_unknown_runs(client):
    rid = run_sample(client, F["01"])["id"]
    assert client.get(f"/api/runs/{rid}/email").status_code == 409
    assert client.get("/api/runs/999/email").status_code == 404

def test_email_never_contains_raw_html_injection_unescaped_in_json_but_is_plain_text():
    c = make_app(extractor=fake(vendor_name="<b>Evil</b> Co", total=None)).test_client()
    e = email_for(c)
    assert e["body"].startswith("Hello <b>Evil</b> Co")   # plain text: the UI puts it in a textarea via textContent-safe escaping


# ---------- reviewer corrects extracted fields
def ocr_misread(path):   # what the real OCR did to the scan: Tax 0.00 -> 9.00
    return fake(tax=9.0, total=8000.0, field_confidence={"tax": 0.5})(path)

def test_correcting_a_misread_value_reruns_the_rules_and_approves():
    c = make_app(extractor=ocr_misread).test_client()
    r = run_sample(c, F["01"]); assert r["decision"] == "HOLD" and r["review_status"] == "pending"
    j = review(c, r["id"], action="correct", reviewer="Asha", note="Tax is 0.00 on the PDF", fields={"tax": "0.00"}).json
    assert j["decision"] == "APPROVE" and j["review_status"] == "approved"
    assert j["extraction"]["tax"] == 0.0 and j["extraction"]["field_confidence"]["tax"] == 1.0
    a = j["audit"][-1]
    assert a["action"] == "fields_corrected" and a["actor"] == "Asha"
    assert a["data"]["changes"] == {"tax": {"from": 9.0, "to": 0.0}} and a["data"]["before"] == "HOLD" and a["data"]["after"] == "APPROVE"
    assert c.get("/api/ledger").json[-1]["total"] == 8000.0 and j["events"][-1]["action"] == "fields_corrected"

def test_correction_requires_note_and_a_real_change():
    c = make_app(extractor=ocr_misread).test_client(); rid = run_sample(c, F["01"])["id"]
    assert review(c, rid, action="correct", fields={"tax": "0"}).status_code == 400
    assert "changed" in review(c, rid, action="correct", note="n", fields={"tax": "9.00"}).json["error"]
    assert review(c, rid, action="correct", note="n").status_code == 400
    assert review(c, rid, action="correct", note="n", fields={}).status_code == 400

@pytest.mark.parametrize("fields,msg", [
    ({"tax": "abc"}, "number"), ({"invoice_date": "03/04/2026"}, "clear date"), ({"bank_last4": "12"}, "4 digits"),
    ({"hacker": "x"}, "cannot be corrected"), ({"status": "approved"}, "cannot be corrected"), ({"decision": "APPROVE"}, "cannot be corrected"),
])
def test_invalid_corrections_are_refused(fields, msg):
    c = make_app(extractor=ocr_misread).test_client(); rid = run_sample(c, F["01"])["id"]
    r = review(c, rid, action="correct", note="n", fields=fields)
    assert r.status_code == 400 and msg in r.json["error"]
    assert c.get(f"/api/runs/{rid}").json["review_status"] == "pending"      # nothing half-applied

def test_corrections_are_still_subject_to_the_rules():
    c = make_app(extractor=ocr_misread).test_client(); rid = run_sample(c, F["01"])["id"]
    j = review(c, rid, action="correct", note="typo fix", fields={"tax": "0", "total": "8900", "subtotal": "8900"}).json
    assert j["decision"] == "REJECT" and j["review_status"] == "rejected"   # 11.25% over the PO: a human cannot type past the limit
    j2 = run_sample(c, F["01"]); assert c.get("/api/ledger").json[-1]["invoice_number"] != "INV-X-1"

def test_correction_that_reveals_a_duplicate_is_rejected_not_paid():
    c = make_app(extractor=fake(invoice_number=None, vendor_name="Nimbus Cloud Services Ltd", po_number="PO-1007",
                                subtotal=3000.0, tax=0.0, total=3000.0, bank_last4="9150")).test_client()
    rid = run_sample(c, F["01"])["id"]; n = len(c.get("/api/ledger").json)
    assert c.get(f"/api/runs/{rid}").json["decision"] == "HOLD"                       # number missing
    j = review(c, rid, action="correct", note="Number keyed in from the paper copy", fields={"invoice_number": "INV7781"}).json
    assert j["decision"] == "REJECT" and "duplicate" in j["headline"].lower() and len(c.get("/api/ledger").json) == n


def test_manual_entry_rescues_an_unreadable_invoice():
    from backend.extractor import ExtractionError
    def bad(p): raise ExtractionError("blurry")
    c = make_app(extractor=bad).test_client(); rid = run_sample(c, F["01"])["id"]
    j = review(c, rid, action="correct", reviewer="Ravi", note="Keyed in from the paper copy", fields={
        "vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "INV-M-1", "invoice_date": "2026-10-20",
        "po_number": "po-1006", "subtotal": "8,000.00", "tax": "0", "total": "8,000.00"}).json
    assert j["decision"] == "APPROVE" and j["extraction"]["po_number"] == "PO-1006" and "extraction_error" not in j["extraction"]

def test_cannot_correct_a_run_that_is_not_pending(client):
    rid = run_sample(client, F["01"])["id"]
    assert review(client, rid, action="correct", note="n", fields={"tax": "1"}).status_code == 409


# ---------- exports
def test_csv_export_has_every_run_and_escapes_formulas():
    c = make_app(extractor=fake(vendor_name='=HYPERLINK("http://evil","click")', invoice_number="@SUM(A1)")).test_client()
    run_sample(c, F["01"]); run_sample(c, F["01"])
    r = c.get("/api/export.csv")
    assert r.status_code == 200 and r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
    rows = list(csv.DictReader(io.StringIO(r.data.decode())))
    assert len(rows) == 2 and rows[0]["vendor_name"].startswith("'=") and rows[0]["invoice_number"].startswith("'@")
    assert not any(v.startswith(("=", "@", "+")) for row in rows for v in row.values() if v)

def test_csv_export_when_empty_is_just_headers(client):
    assert len(client.get("/api/export.csv").data.decode().strip().splitlines()) == 1

def test_decision_record_download_is_complete(client):
    rid = run_sample(client, F["03"])["id"]
    r = client.get(f"/api/runs/{rid}/report")
    assert "attachment" in r.headers["Content-Disposition"] and str(rid) in r.headers["Content-Disposition"]
    rec = json.loads(r.data)
    assert rec["decision"] == "HOLD" and len(rec["final"]["stages"]) == 9 and rec["audit"] and rec["email_draft"]["audience"] == "internal"
    assert "stored_path" not in r.data.decode()
    assert client.get("/api/runs/999/report").status_code == 404
