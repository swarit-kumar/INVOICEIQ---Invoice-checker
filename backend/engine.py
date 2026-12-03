"""InvoiceIQ decision engine.

Design principle: the LLM only EXTRACTS. Every money decision below is
deterministic code, so each outcome is reproducible and explainable.
`stream()` yields one stage at a time so the UI can render a live run view.
"""
import json
import re
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATUS_RANK = {"pass": 0, "skip": 0, "warn": 1, "hold": 2, "fail": 3}   # "skip" = nothing to check; never counts as a pass
DECISION = {"pass": "APPROVE", "skip": "APPROVE", "warn": "APPROVE_WITH_FLAG", "hold": "HOLD", "fail": "REJECT"}
STAGE_NAMES = ["Completeness", "Extraction confidence", "Arithmetic", "Vendor check", "Duplicate check",
               "PO match", "Currency check", "PO balance & tolerance", "Date sanity"]
NEXT_ACTION = {
    "APPROVE": "Schedule for payment.",
    "APPROVE_WITH_FLAG": "Schedule for payment; note the flagged variance in the audit log.",
    "HOLD": "Route to AP reviewer. Contact the vendor or requester for the items listed.",
    "REJECT": "Do not pay. Notify the vendor with the reason and ask for a corrected invoice if applicable.",
}


def load_context():
    d = ROOT / "data"
    return {
        "vendors": json.loads((d / "vendors.json").read_text()),
        "pos": {p["po_number"]: p for p in json.loads((d / "purchase_orders.json").read_text())},
        "ledger": json.loads((d / "ledger.json").read_text()),
    }


def load_rules():
    return json.loads((ROOT / "config" / "rules.json").read_text())


def _stage(name, status, summary, **details):
    return {"stage": name, "status": status, "summary": summary, "details": details}


def _norm_inv(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _norm_name(s):
    s = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())
    s = re.sub(r"\b(inc|llc|ltd|pvt|corp|co|limited|incorporated)\b", " ", s)
    return " ".join(s.split())


def _sim(a, b):
    return SequenceMatcher(None, a, b).ratio()


def _money(x):
    return f"{x:,.2f}"


# ---------------------------------------------------------------- stages
def check_completeness(inv, rules):
    if inv.get("extraction_error"):
        return _stage("Completeness", "hold", f"Could not read this invoice automatically: {inv['extraction_error']}",
                      missing=["all"])
    missing = [f for f in rules["required_fields"] if inv.get(f) in (None, "")]
    if not any(inv.get(f) not in (None, "") for f in ("invoice_number", "invoice_date", "total", "subtotal", "po_number")):
        return _stage("Completeness", "hold", "This does not look like an invoice: no invoice number, date, PO or amounts could be found.",
                      missing=missing, not_invoice=True,
                      vendor_ask="This document does not appear to be an invoice. Please send the actual invoice.")
    if missing:
        return _stage("Completeness", "hold", f"Missing required field(s): {', '.join(missing)}",
                      missing=missing, vendor_ask=f"Please resend the invoice including: {', '.join(missing)}.")
    return _stage("Completeness", "pass", "All required fields present")


def corroborate(inv, ctx, rules):
    """A field read with low OCR confidence is lifted to 90% ONLY when independent evidence agrees:
    the vendor name matches a master-data vendor, the PO exists, or subtotal + tax = total and the line items add up.
    Invoice number is never corroborated: nothing else can vouch for it."""
    conf = dict(inv.get("field_confidence") or {})
    thr, tol, notes = rules["min_field_confidence"], rules["math_tolerance_abs"], []

    def lift(f, why):
        if f in conf and conf[f] < thr and inv.get(f) is not None:
            notes.append(f"{f} {conf[f]:.0%} -> 90% ({why})")
            conf[f] = 0.9

    name = _norm_name(inv.get("vendor_name"))
    if name and max((_sim(name, _norm_name(v["name"])) for v in ctx["vendors"]), default=0) >= 0.92:
        lift("vendor_name", "matches an approved vendor")
    if inv.get("po_number") in ctx["pos"]:
        lift("po_number", "is an existing PO")
    items = [i.get("amount") for i in inv.get("line_items") or []]
    sub, tax, tot = inv.get("subtotal"), inv.get("tax"), inv.get("total")
    items_ok = all(a is not None for a in items)
    if sub is not None and tot is not None and abs(sub + (tax or 0) - tot) <= tol and (not items or (items_ok and abs(sum(items) - sub) <= tol)):
        for f in ("subtotal", "tax", "total"):
            lift(f, "subtotal + tax = total and line items add up")
    elif sub is None and tot is not None and items and items_ok and abs(sum(items) - tot) <= tol:
        lift("total", "line items add up to the total")
    return conf, notes


def check_confidence(inv, rules, ctx=None):
    conf0 = inv.get("field_confidence") or {}
    if not any(f in conf0 for f in rules["critical_confidence_fields"]):
        return _stage("Extraction confidence", "skip", "Skipped: no critical fields were machine-read, so there is no confidence to judge")
    conf, notes = corroborate(inv, ctx or load_context(), rules)
    low = {f: c for f, c in conf.items() if f in rules["critical_confidence_fields"] and c < rules["min_field_confidence"]}
    if low:
        worst = ", ".join(f"{f} ({c:.0%})" for f, c in low.items())
        return _stage("Extraction confidence", "hold",
                      f"Low-confidence extraction on critical field(s): {worst}. A human should verify against the PDF."
                      + (f" Cross-checks raised: {'; '.join(notes)}." if notes else ""), low_fields=low, corroborated=notes)
    return _stage("Extraction confidence", "pass", "All critical fields extracted with high confidence"
                  + (f". Raised by cross-checks: {'; '.join(notes)}" if notes else ""), corroborated=notes)


def check_arithmetic(inv, rules):
    tol, issues, checked = rules["math_tolerance_abs"], [], 0
    items = inv.get("line_items") or []
    sub, tax, total = inv.get("subtotal"), inv.get("tax"), inv.get("total")
    if items and (sub is not None or total is not None):
        checked += 1
        if any(i.get("amount") is None for i in items):
            issues.append("One or more line items have no amount, so line totals cannot be verified")
        else:
            target, name = (sub, "subtotal") if sub is not None else (total, "total")
            s_ = round(sum(i["amount"] for i in items), 2)
            if abs(s_ - target) > tol:
                issues.append(f"Line items sum to {_money(s_)} but {name} is {_money(target)}")
    if sub is not None and total is not None:
        checked += 1
        expected = round(sub + (tax or 0), 2)
        if abs(expected - total) > tol:
            issues.append(f"Subtotal {_money(sub)} + tax {_money(tax or 0)} = {_money(expected)}, but total is {_money(total)}")
    if issues:
        return _stage("Arithmetic", "hold", "; ".join(issues), issues=issues)
    if not checked:
        return _stage("Arithmetic", "skip", "Skipped: not enough amounts were found to reconcile (need line items or a subtotal with a total)")
    return _stage("Arithmetic", "pass", "Totals reconcile" + ("" if tax is not None else " (tax embedded in line items)"))


def check_vendor(inv, ctx, rules, state):
    if not inv.get("vendor_name"):
        return _stage("Vendor check", "hold", "Cannot verify vendor: no vendor name was extracted.")
    name = _norm_name(inv.get("vendor_name"))
    best, score = None, 0.0
    for v in ctx["vendors"]:
        sc = _sim(name, _norm_name(v["name"]))
        if sc > score:
            best, score = v, sc
    if not best or score < rules["vendor_name_match_threshold"]:
        return _stage("Vendor check", "fail",
                      f"'{inv.get('vendor_name')}' is not on the approved vendor list.", closest=best and best["name"])
    state["vendor"] = best
    if best["status"] != "active":
        return _stage("Vendor check", "fail", f"{best['name']} is {best['status']}.")
    b = inv.get("bank_last4")
    if b and b != best["bank_last4"]:
        return _stage("Vendor check", "hold",
                      f"Bank account ending {b} does not match the one on file for {best['name']} "
                      f"(ending {best['bank_last4']}). Possible payment-fraud signal; verify by call-back to a known number.",
                      fraud_signal=True, vendor_id=best["id"])
    return _stage("Vendor check", "pass", f"Matched approved vendor {best['name']} ({best['id']}, {score:.0%} name match)",
                  vendor_id=best["id"])


def check_duplicate(inv, ctx, state):
    v = state.get("vendor")
    if not v or not inv.get("invoice_number"):
        return _stage("Duplicate check", "skip", "Skipped: vendor or invoice number unavailable")
    n = _norm_inv(inv["invoice_number"])
    for e in ctx["ledger"]:
        if e["vendor_id"] != v["id"]:
            continue
        if _norm_inv(e["invoice_number"]) == n:
            return _stage("Duplicate check", "fail",
                          f"Duplicate: invoice '{inv['invoice_number']}' matches already-processed '{e['invoice_number']}' "
                          f"({e['invoice_date']}, {_money(e['total'])}). Formatting differences were ignored.", match=e)
        if abs(e["total"] - (inv.get("total") or -1)) < 0.01 and e["invoice_date"] == inv.get("invoice_date"):
            return _stage("Duplicate check", "hold",
                          f"Possible duplicate: same vendor, date and amount as '{e['invoice_number']}' under a different number.", match=e)
    return _stage("Duplicate check", "pass", "No duplicate found in ledger")


def billed_to_date(ctx, po_number):
    return round(sum(e["total"] for e in ctx["ledger"] if e["po_number"] == po_number), 2)


def match_po(inv, ctx, state):
    v, total = state.get("vendor"), inv.get("total")
    ref = inv.get("po_number")
    if ref:
        po = ctx["pos"].get(ref)
        if not po:
            return _stage("PO match", "hold", f"Referenced PO '{ref}' does not exist.")
        if v and po["vendor_id"] != v["id"]:
            return _stage("PO match", "hold", f"{ref} belongs to a different vendor than the one on the invoice.")
        if po["status"] != "open":
            return _stage("PO match", "hold", f"{ref} is {po['status']}, not open.")
        state["po"] = po
        return _stage("PO match", "pass", f"Explicit reference matched {ref} ({po['description']})", po=po)
    if not v:
        return _stage("PO match", "skip", "Skipped: no PO reference and no identified vendor to propose candidates from")
    # No reference: infer candidates, but NEVER auto-approve an inferred match.
    cands = []
    for po in ctx["pos"].values():
        if not v or po["vendor_id"] != v["id"] or po["status"] != "open":
            continue
        remaining = po["amount"] - billed_to_date(ctx, po["po_number"])
        if remaining <= 0 or total is None:
            continue
        score = max(0.0, 1 - abs(total - remaining) / remaining)
        cands.append({"po_number": po["po_number"], "remaining": remaining,
                      "description": po["description"], "score": round(score, 3)})
    cands.sort(key=lambda c: -c["score"])
    if not cands:
        return _stage("PO match", "hold", "No PO reference and no open PO for this vendor (possible non-PO invoice).")
    top = ", ".join(f"{c['po_number']} ({c['score']:.0%})" for c in cands[:3])
    return _stage("PO match", "hold",
                  f"No PO reference on invoice. Likely candidates by vendor and amount: {top}. "
                  "Inferred matches are never auto-approved; a reviewer must confirm.",
                  candidates=cands[:3], vendor_ask="Please provide the PO number this invoice relates to.")


def check_currency(inv, state):
    """Require invoice and confirmed PO currencies to match before comparing amounts.

    This prototype deliberately does not perform FX conversion. A missing or
    different currency is routed to a human instead of comparing unlike values.
    """
    po = state.get("po")
    if not po:
        return _stage("Currency check", "skip", "Skipped: no confirmed PO to compare currency against")

    invoice_currency = (inv.get("currency") or "").strip().upper()
    po_currency = (po.get("currency") or "").strip().upper()

    if not invoice_currency:
        state["currency_ok"] = False
        return _stage("Currency check", "hold",
                      "Invoice currency is missing. Confirm the currency from the original document before approval.",
                      invoice_currency=None, po_currency=po_currency or None)
    if not po_currency:
        state["currency_ok"] = False
        return _stage("Currency check", "hold",
                      f"The purchase order {po['po_number']} has no currency configured. Update procurement master data before approval.",
                      invoice_currency=invoice_currency, po_currency=None)
    if invoice_currency != po_currency:
        state["currency_ok"] = False
        return _stage("Currency check", "hold",
                      f"Currency mismatch: invoice is {invoice_currency}, but {po['po_number']} is {po_currency}. No automatic FX conversion is performed.",
                      invoice_currency=invoice_currency, po_currency=po_currency)

    state["currency_ok"] = True
    return _stage("Currency check", "pass",
                  f"Invoice and {po['po_number']} currencies match ({invoice_currency}).",
                  invoice_currency=invoice_currency, po_currency=po_currency)


def check_po_balance(inv, ctx, rules, state):
    po, total = state.get("po"), inv.get("total")
    if state.get("currency_ok") is False:
        return _stage("PO balance & tolerance", "skip", "Skipped: currency must be verified before comparing invoice and PO amounts")
    if not po or total is None:
        return _stage("PO balance & tolerance", "skip", "Skipped: no confirmed PO to compare against")
    billed = billed_to_date(ctx, po["po_number"])
    after = round(billed + total, 2)
    over_pct = (after - po["amount"]) / po["amount"] * 100
    info = dict(po_amount=po["amount"], billed_before=billed, billed_after=after, over_pct=round(over_pct, 2))
    prefix = f"{po['po_number']}: {_money(po['amount'])} approved, {_money(billed)} already billed, this invoice {_money(total)}."
    if over_pct <= 0:
        kind = "partial billing" if after < po["amount"] - 0.01 else "fully billed"
        return _stage("PO balance & tolerance", "pass", f"{prefix} Within PO ({kind}, remaining {_money(po['amount'] - after)}).", **info)
    if over_pct <= rules["tolerance_auto_pct"]:
        return _stage("PO balance & tolerance", "warn", f"{prefix} Over by {over_pct:.1f}%, within the {rules['tolerance_auto_pct']}% auto-approve tolerance.", **info)
    if over_pct <= rules["tolerance_hold_pct"]:
        return _stage("PO balance & tolerance", "hold", f"{prefix} Over by {over_pct:.1f}%, above auto tolerance. Needs approver sign-off or a PO amendment.", **info)
    return _stage("PO balance & tolerance", "fail", f"{prefix} Over by {over_pct:.1f}%, beyond the {rules['tolerance_hold_pct']}% limit.", **info)


def check_dates(inv, state):
    po = state.get("po")
    if not po or not inv.get("invoice_date"):
        return _stage("Date sanity", "skip", "Skipped: needs both a confirmed PO and an invoice date")
    if inv["invoice_date"] < po["date"]:
        return _stage("Date sanity", "warn", f"Invoice dated {inv['invoice_date']} is before PO date {po['date']}.")
    return _stage("Date sanity", "pass", "Invoice date is consistent with the PO")


# ---------------------------------------------------------------- pipeline
def stream(inv, ctx=None, rules=None):
    """Yield each stage result as it completes, then a final decision dict."""
    ctx, rules = ctx or load_context(), rules or load_rules()
    state, stages = {}, []
    steps = [
        lambda: check_completeness(inv, rules),
        lambda: check_confidence(inv, rules, ctx),
        lambda: check_arithmetic(inv, rules),
        lambda: check_vendor(inv, ctx, rules, state),
        lambda: check_duplicate(inv, ctx, state),
        lambda: match_po(inv, ctx, state),
        lambda: check_currency(inv, state),
        lambda: check_po_balance(inv, ctx, rules, state),
        lambda: check_dates(inv, state),
    ]
    why = "the invoice could not be read" if inv.get("extraction_error") else None
    if not why and check_completeness(inv, rules)["details"].get("not_invoice"):
        why = "this document does not look like an invoice"   # a guessed vendor name from an ID card must not be "verified"
    if why:
        steps = steps[:1] + [(lambda n=n: _stage(n, "skip", f"Skipped: {why}")) for n in STAGE_NAMES[1:]]
    for step in steps:
        s = step()
        stages.append(s)
        yield {"type": "stage", **s}
    worst = max(stages, key=lambda s: STATUS_RANK[s["status"]])
    if stages[0]["status"] == "hold" and worst["status"] == "fail":
        # Required data is missing/unreadable, so a REJECT would rest on unreliable fields. Ask a human instead.
        worst = stages[0]
    decision = DECISION[worst["status"]]
    reasons = [f"{s['stage']}: {s['summary']}" for s in stages if s["status"] not in ("pass", "skip")]
    asks = [s["details"]["vendor_ask"] for s in stages if s["details"].get("vendor_ask")]
    yield {"type": "final", "decision": decision,
           "headline": worst["summary"] if decision != "APPROVE" else "All checks passed.",
           "reasons": reasons, "next_action": NEXT_ACTION[decision],
           "vendor_requests": asks, "stages": stages,
           "resolved": {"vendor_id": (state.get("vendor") or {}).get("id"),
                        "po_number": (state.get("po") or {}).get("po_number")}}


def evaluate(inv, ctx=None, rules=None):
    return list(stream(inv, ctx, rules))[-1]
