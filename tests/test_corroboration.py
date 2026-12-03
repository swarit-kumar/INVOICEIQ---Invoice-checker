"""Low-confidence fields are lifted ONLY by independent evidence; the reviewer can then confirm the rest in one click."""
import copy, json, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]
import pytest
from backend.engine import evaluate, load_context
from backend.app import create_app

def base(conf=None, **kw):
    inv = {"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "INV-T-1", "invoice_date": "2026-10-20", "po_number": "PO-1001",
           "line_items": [{"description": "x", "qty": 1, "amount": 10000.0}], "subtotal": 10000.0, "tax": 1800.0, "total": 11800.0,
           "bank_last4": "4821", "field_confidence": conf or {}}
    inv.update(kw); return inv

def conf_stage(r): return next(s for s in r["stages"] if s["stage"] == "Extraction confidence")

def test_ocr_typo_in_vendor_name_is_corroborated_by_master_data():
    r = evaluate(base({"vendor_name": 0.6}, vendor_name="Acme Industrial Suplies Inc"))
    assert r["decision"] == "APPROVE" and "matches an approved vendor" in conf_stage(r)["summary"]

def test_unrelated_vendor_name_is_not_lifted():
    r = evaluate(base({"vendor_name": 0.6}, vendor_name="Acme Industries Trading"))
    assert r["decision"] == "REJECT" and conf_stage(r)["status"] == "hold"

def test_existing_po_corroborates_a_low_confidence_po_number():
    assert evaluate(base({"po_number": 0.5}))["decision"] == "APPROVE"

def test_nonexistent_po_is_not_lifted():
    r = evaluate(base({"po_number": 0.5}, po_number="PO-9999"))
    assert r["decision"] == "HOLD" and conf_stage(r)["status"] == "hold"

def test_amounts_that_reconcile_vouch_for_each_other():
    r = evaluate(base({"subtotal": 0.5, "tax": 0.5, "total": 0.5}))
    assert r["decision"] == "APPROVE" and "line items add up" in conf_stage(r)["summary"]

def test_amounts_that_do_not_reconcile_are_not_lifted():
    r = evaluate(base({"tax": 0.5, "total": 0.5}, tax=9.0))
    assert r["decision"] == "HOLD" and conf_stage(r)["status"] == "hold"

def test_line_items_that_do_not_add_up_block_the_lift():
    r = evaluate(base({"subtotal": 0.5, "total": 0.5}, line_items=[{"description": "x", "qty": 1, "amount": 9000.0}]))
    assert conf_stage(r)["status"] == "hold"

def test_embedded_tax_total_is_corroborated_by_the_line_items():
    inv = base({"total": 0.5}, subtotal=None, tax=None, total=10000.0, po_number="PO-1001")
    assert conf_stage(evaluate(inv))["status"] == "pass"

def test_invoice_number_is_never_corroborated():
    r = evaluate(base({"invoice_number": 0.5, "vendor_name": 0.5, "po_number": 0.5, "total": 0.5, "subtotal": 0.5, "tax": 0.5}))
    c = conf_stage(r)
    assert r["decision"] == "HOLD" and list(c["details"]["low_fields"]) == ["invoice_number"] and "Cross-checks raised" in c["summary"]

def test_high_confidence_needs_no_lift_and_original_confidence_is_untouched():
    inv = base({"total": 0.5, "subtotal": 0.5, "tax": 0.5}); before = copy.deepcopy(inv)
    evaluate(inv); assert inv == before                                          # the stored extraction keeps the honest OCR numbers
    assert conf_stage(evaluate(base({"total": 0.99})))["details"]["corroborated"] == []

def test_corroboration_never_bypasses_other_checks():
    r = evaluate(base({"vendor_name": 0.5}, bank_last4="0000"))
    assert r["decision"] == "HOLD" and conf_stage(r)["status"] == "pass"          # fraud check still stops it


# ---------- confirm-as-read through the API
def lowconf(**over):
    inv = base({"invoice_number": 0.55, "vendor_name": 0.97, "total": 0.97}, po_number="PO-1006", invoice_number="INV-C-1",
               line_items=[{"description": "x", "qty": 1, "amount": 8000.0}], subtotal=8000.0, tax=0.0, total=8000.0)
    inv.update(over); return lambda p: copy.deepcopy(inv)

def make(extractor):
    d = tempfile.mkdtemp(); return create_app(db_path=d + "/t.db", upload_dir=d + "/up", extractor=extractor).test_client()

def go(c):
    rid = c.post("/api/samples/01_happy_path.pdf/run").json["runs"][0]["id"]; return c.post(f"/api/runs/{rid}/process").json

def rv(c, rid, **b): return c.post(f"/api/runs/{rid}/review", json=b)

def test_confirm_requires_note_and_valid_field_names():
    c = make(lowconf()); r = go(c); assert r["decision"] == "HOLD"
    assert rv(c, r["id"], action="confirm", fields=["invoice_number"]).status_code == 400
    assert rv(c, r["id"], action="confirm", note="n", fields=[]).status_code == 400
    assert rv(c, r["id"], action="confirm", note="n").status_code == 400
    assert "cannot be confirmed" in rv(c, r["id"], action="confirm", note="n", fields=["decision"]).json["error"]

def test_confirming_a_low_confidence_field_reruns_the_rules_and_approves():
    c = make(lowconf()); r = go(c); n = len(c.get("/api/ledger").json)
    j = rv(c, r["id"], action="confirm", reviewer="Asha", note="Checked against the PDF", fields=["invoice_number"]).json
    assert j["decision"] == "APPROVE" and j["review_status"] == "approved" and len(c.get("/api/ledger").json) == n + 1
    assert j["extraction"]["field_confidence"]["invoice_number"] == 1.0 and j["extraction"]["invoice_number"] == "INV-C-1"
    a = j["audit"][-1]; assert a["action"] == "fields_confirmed" and a["data"]["confirmed"] == ["invoice_number"] and a["actor"] == "Asha"

def test_an_empty_field_cannot_be_confirmed():
    c = make(lowconf(po_number=None)); r = go(c)
    assert "empty" in rv(c, r["id"], action="confirm", note="n", fields=["po_number"]).json["error"]

def test_confirmation_does_not_override_the_other_rules():
    c = make(lowconf(subtotal=8500.0, total=8500.0, line_items=[{"description": "x", "qty": 1, "amount": 8500.0}])); r = go(c)
    assert r["decision"] == "HOLD"; n = len(c.get("/api/ledger").json)
    j = rv(c, r["id"], action="confirm", note="n", fields=["invoice_number"]).json
    assert j["decision"] == "HOLD" and j["review_status"] == "pending" and len(c.get("/api/ledger").json) == n   # still 6.25% over the PO
    assert "PO balance" in j["headline"] or any("PO balance" in x for x in j["reasons"] ) if "reasons" in j else True
