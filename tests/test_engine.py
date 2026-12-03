"""Unit tests for the decision engine: each rule, its boundaries, and malformed input."""
import copy, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pytest
from backend.engine import evaluate, stream, load_context, load_rules


@pytest.fixture
def ctx():
    return copy.deepcopy(load_context())

@pytest.fixture
def rules():
    return load_rules()

def base(**kw):
    """A clean, approvable invoice (Acme / PO-1001 / 11,800.00)."""
    inv = {"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "INV-T-1", "invoice_date": "2026-10-20",
           "po_number": "PO-1001", "currency": "USD", "line_items": [{"description": "x", "qty": 1, "amount": 10000.0}],
           "subtotal": 10000.0, "tax": 1800.0, "total": 11800.0, "bank_last4": "4821", "field_confidence": {}}
    inv.update(kw)
    return inv

def stage(result, name):
    return next(s for s in result["stages"] if s["stage"] == name)


# ---------- baseline & streaming
def test_clean_invoice_approves(ctx):
    r = evaluate(base(), ctx)
    assert r["decision"] == "APPROVE" and r["reasons"] == []

def test_stream_yields_nine_stages_then_final(ctx):
    events = list(stream(base(), ctx))
    assert [e["type"] for e in events] == ["stage"] * 9 + ["final"]


# ---------- tolerance boundaries (PO-1006 = 8,000.00; auto 2%, hold 10%)
@pytest.mark.parametrize("total,expected", [
    (8000.00, "APPROVE"),            # exact
    (7000.00, "APPROVE"),            # under PO: partial billing
    (8160.00, "APPROVE_WITH_FLAG"),  # exactly 2.00% -> still inside auto tolerance
    (8161.00, "HOLD"),               # 2.0125% -> just outside
    (8800.00, "HOLD"),               # exactly 10.00% -> still hold, not reject
    (8801.00, "REJECT"),             # just beyond 10%
])
def test_tolerance_boundaries(ctx, total, expected):
    inv = base(po_number="PO-1006", line_items=[{"description": "x", "qty": 1, "amount": total}],
               subtotal=total, tax=0.0, total=total)
    assert evaluate(inv, ctx)["decision"] == expected

def test_tolerance_is_configurable(ctx, rules):
    rules["tolerance_auto_pct"] = 5.0
    inv = base(po_number="PO-1006", line_items=[{"description": "x", "qty": 1, "amount": 8300.0}],
               subtotal=8300.0, tax=0.0, total=8300.0)  # 3.75% over
    assert evaluate(inv, ctx, rules)["decision"] == "APPROVE_WITH_FLAG"


# ---------- cumulative / split PO behaviour
def test_cumulative_billing_uses_ledger(ctx):
    inv = base(vendor_name="BrightPath Logistics LLC", po_number="PO-1002", bank_last4="7733",
               line_items=[{"description": "m", "qty": 1, "amount": 10000.0}], subtotal=10000.0, tax=0.0, total=10000.0)
    r = evaluate(inv, ctx)  # 20,000 billed + 10,000 = exactly 30,000
    assert r["decision"] == "APPROVE" and "fully billed" in stage(r, "PO balance & tolerance")["summary"]

def test_second_invoice_sees_first_once_committed(ctx):
    # Simulates the app committing an approved invoice to the ledger, then a second one arriving.
    first = base(po_number="PO-1006", line_items=[{"description": "x", "qty": 1, "amount": 5000.0}], subtotal=5000.0, tax=0.0, total=5000.0)
    assert evaluate(first, ctx)["decision"] == "APPROVE"
    ctx["ledger"].append({"vendor_id": "V001", "invoice_number": "INV-T-1", "invoice_date": "2026-10-20", "po_number": "PO-1006", "total": 5000.0})
    second = base(invoice_number="INV-T-2", po_number="PO-1006", line_items=[{"description": "x", "qty": 1, "amount": 4000.0}], subtotal=4000.0, tax=0.0, total=4000.0)
    r = evaluate(second, ctx)  # 5,000 + 4,000 = 9,000 vs 8,000 -> 12.5% over
    assert r["decision"] == "REJECT"


# ---------- completeness
@pytest.mark.parametrize("field", ["invoice_number", "invoice_date", "total", "vendor_name"])
def test_missing_required_field_holds_and_asks_vendor(ctx, field):
    r = evaluate(base(**{field: None}), ctx)
    assert r["decision"] == "HOLD", r["headline"]
    assert any(field in ask for ask in r["vendor_requests"])


# ---------- arithmetic
def test_total_does_not_equal_subtotal_plus_tax(ctx):
    assert evaluate(base(total=11900.0), ctx)["decision"] == "HOLD"

def test_line_items_do_not_sum_to_subtotal(ctx):
    inv = base(line_items=[{"description": "x", "qty": 1, "amount": 9000.0}])
    assert stage(evaluate(inv, ctx), "Arithmetic")["status"] == "hold"

def test_one_cent_rounding_is_tolerated(ctx):
    assert stage(evaluate(base(total=11800.01), ctx), "Arithmetic")["status"] == "pass"

def test_tax_embedded_is_reconciled(ctx):
    inv = base(tax=None, subtotal=11800.0, total=11800.0, line_items=[{"description": "x", "qty": 1, "amount": 11800.0}])
    r = evaluate(inv, ctx)
    assert r["decision"] == "APPROVE" and "embedded" in stage(r, "Arithmetic")["summary"]


# ---------- vendor
@pytest.mark.parametrize("name", ["Acme Industrial Supplies, Inc.", "ACME INDUSTRIAL SUPPLIES INC", "Acme Industrial Supplies"])
def test_vendor_name_formatting_variants_match(ctx, name):
    assert stage(evaluate(base(vendor_name=name), ctx), "Vendor check")["status"] == "pass"

def test_lookalike_vendor_is_not_matched(ctx):
    assert evaluate(base(vendor_name="Acme Industries Trading"), ctx)["decision"] == "REJECT"

def test_inactive_vendor_rejected(ctx):
    ctx["vendors"][0]["status"] = "blocked"
    assert evaluate(base(), ctx)["decision"] == "REJECT"

def test_bank_mismatch_flagged_as_fraud_signal(ctx):
    r = evaluate(base(bank_last4="0000"), ctx)
    assert r["decision"] == "HOLD" and stage(r, "Vendor check")["details"]["fraud_signal"]

def test_no_bank_on_invoice_is_not_a_failure(ctx):
    assert evaluate(base(bank_last4=None), ctx)["decision"] == "APPROVE"


# ---------- duplicates
@pytest.mark.parametrize("num", ["INV-7781", "inv7781", "INV 7781", "INV-7781 "])
def test_duplicate_number_variants_rejected(ctx, num):
    inv = base(vendor_name="Nimbus Cloud Services Ltd", po_number="PO-1003", bank_last4="9150", invoice_number=num,
               line_items=[{"description": "x", "qty": 1, "amount": 100.0}], subtotal=100.0, tax=0.0, total=100.0)
    assert stage(evaluate(inv, ctx), "Duplicate check")["status"] == "fail"

def test_same_number_different_vendor_is_not_duplicate(ctx):
    assert stage(evaluate(base(invoice_number="INV-7781"), ctx), "Duplicate check")["status"] == "pass"

def test_same_amount_and_date_new_number_holds(ctx):
    inv = base(vendor_name="Nimbus Cloud Services Ltd", po_number="PO-1003", bank_last4="9150",
               invoice_number="NCS-0001", invoice_date="2026-10-15",
               line_items=[{"description": "x", "qty": 1, "amount": 5400.0}], subtotal=5400.0, tax=0.0, total=5400.0)
    assert stage(evaluate(inv, ctx), "Duplicate check")["status"] == "hold"


# ---------- PO matching
def test_unknown_po_holds(ctx):
    assert evaluate(base(po_number="PO-9999"), ctx)["decision"] == "HOLD"

def test_po_of_other_vendor_holds(ctx):
    assert evaluate(base(po_number="PO-1004"), ctx)["decision"] == "HOLD"

def test_closed_po_holds(ctx):
    ctx["pos"]["PO-1001"]["status"] = "closed"
    assert evaluate(base(), ctx)["decision"] == "HOLD"

def test_missing_po_ranks_closest_candidate_first(ctx):
    inv = base(vendor_name="Orion Office Solutions Inc", po_number=None, bank_last4="2064",
               line_items=[{"description": "x", "qty": 1, "amount": 2480.0}], subtotal=2480.0, tax=0.0, total=2480.0)
    cands = stage(evaluate(inv, ctx), "PO match")["details"]["candidates"]
    assert cands[0]["po_number"] == "PO-1005" and cands[0]["score"] == 1.0

def test_missing_po_is_never_auto_approved_even_with_perfect_match(ctx):
    inv = base(vendor_name="Orion Office Solutions Inc", po_number=None, bank_last4="2064",
               line_items=[{"description": "x", "qty": 1, "amount": 2480.0}], subtotal=2480.0, tax=0.0, total=2480.0)
    assert evaluate(inv, ctx)["decision"] == "HOLD"

def test_missing_po_and_no_open_pos_for_vendor(ctx):
    for p in ctx["pos"].values():
        p["status"] = "closed"
    assert evaluate(base(po_number=None), ctx)["decision"] == "HOLD"


# ---------- confidence & dates
def test_low_confidence_on_critical_field_holds(ctx):
    assert evaluate(base(field_confidence={"invoice_number": 0.6}), ctx)["decision"] == "HOLD"

def test_low_confidence_on_noncritical_field_ignored(ctx):
    assert evaluate(base(field_confidence={"invoice_date": 0.3}), ctx)["decision"] == "APPROVE"

def test_invoice_before_po_date_is_flagged_not_blocked(ctx):
    assert evaluate(base(invoice_date="2026-09-01"), ctx)["decision"] == "APPROVE_WITH_FLAG"


# ---------- robustness: malformed extraction must never crash the pipeline
def test_empty_invoice_does_not_crash(ctx):
    assert evaluate({}, ctx)["decision"] in {"HOLD", "REJECT"}

def test_missing_vendor_name_holds_rather_than_rejects(ctx):
    r = evaluate(base(vendor_name=None), ctx)
    assert r["decision"] == "HOLD", r["headline"]

def test_line_item_missing_amount_does_not_crash(ctx):
    r = evaluate(base(line_items=[{"description": "x", "qty": 1}]), ctx)
    assert r["decision"] == "HOLD"

def test_engine_does_not_mutate_context(ctx):
    snap = copy.deepcopy(ctx)
    evaluate(base(), ctx)
    assert ctx == snap


def test_unreadable_data_is_never_rejected_only_held(ctx):
    # unapproved vendor name + missing date: the vendor name may itself be a misread, so a human decides
    r = evaluate(base(vendor_name="Zenith Trading Co", invoice_date=None), ctx)
    assert r["decision"] == "HOLD" and any("not on the approved" in x for x in r["reasons"])

def test_complete_invoice_from_unapproved_vendor_is_still_rejected(ctx):
    assert evaluate(base(vendor_name="Zenith Trading Co"), ctx)["decision"] == "REJECT"


# ---------- currency validation
def test_matching_invoice_and_po_currency_passes(ctx):
    r = evaluate(base(currency="USD"), ctx)
    assert stage(r, "Currency check")["status"] == "pass"
    assert r["decision"] == "APPROVE"

def test_currency_mismatch_holds_and_skips_po_amount_comparison(ctx):
    r = evaluate(base(currency="INR"), ctx)
    assert r["decision"] == "HOLD"
    assert stage(r, "Currency check")["status"] == "hold"
    assert stage(r, "PO balance & tolerance")["status"] == "skip"

def test_missing_invoice_currency_holds(ctx):
    r = evaluate(base(currency=None), ctx)
    assert r["decision"] == "HOLD"
    assert stage(r, "Currency check")["status"] == "hold"
