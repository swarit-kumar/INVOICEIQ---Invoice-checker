"""Template-based (free) drafts of the message to send for a HOLD or REJECT. Nothing is ever sent automatically.

Safety rule: if the problem is a changed bank account, the draft goes to INTERNAL staff, never to the sender,
because the sender of a fraudulent invoice must not be told how we verify.
"""
NAMES = {"vendor_name": "vendor name", "invoice_number": "invoice number", "invoice_date": "invoice date",
         "total": "total amount", "subtotal": "subtotal", "tax": "tax", "po_number": "PO number", "bank_last4": "bank details"}


def _n(f):
    return NAMES.get(f, f.replace("_", " "))


def draft_email(run):
    final, inv = run.get("final") or {}, run.get("extraction") or {}
    if final.get("decision") not in ("HOLD", "REJECT"):
        return None
    st = {s["stage"]: s for s in final.get("stages", [])}
    bad = lambda n: st.get(n) if st.get(n, {}).get("status") in ("hold", "fail") else None
    issues, asks, internal = [], [], False

    if inv.get("extraction_error"):
        issues.append("the attached file could not be read automatically")
        asks.append("Please resend the invoice as a clear, text-based PDF (not a photo or low-quality scan).")
    if (s := bad("Completeness")) and not inv.get("extraction_error"):
        if s["details"].get("not_invoice"):
            issues.append("the attached document does not appear to be an invoice")
            asks.append("Please send the actual invoice, or ignore this message if the file was sent in error.")
        else:
            miss = [_n(f) for f in s["details"].get("missing", [])]
            issues.append("required information is missing: " + ", ".join(miss))
            asks.append("Please resend the invoice including the " + ", ".join(miss) + ".")
    if s := bad("Extraction confidence"):
        low = [_n(f) for f in s["details"].get("low_fields", {})]
        issues.append("we could not read these fields reliably: " + ", ".join(low))
        asks.append("Please send a clearer or text-based copy so we can confirm: " + ", ".join(low) + ".")
    if s := bad("Arithmetic"):
        issues.append(s["summary"])
        asks.append("Please send a corrected invoice whose line items, tax and total add up.")
    if s := bad("Vendor check"):
        if s["details"].get("fraud_signal"):
            internal = True
            issues.append("the bank account on the invoice differs from the one on file (possible payment fraud)")
            asks.append("Verify by calling the vendor on the phone number already in our records. Do NOT reply to the invoice sender "
                        "or use contact details printed on the invoice. Pay nothing until verified.")
        else:
            issues.append("your company is not on our approved vendor list")
            asks.append("Please contact our procurement team to complete vendor onboarding before we can pay.")
    if s := bad("Duplicate check"):
        m = s["details"].get("match") or {}
        issues.append(f"it appears to duplicate invoice {m.get('invoice_number')} dated {m.get('invoice_date')} "
                      f"for {m.get('total'):,.2f}, which we have already processed")
        asks.append("No action is needed if this is a re-send. If it is a different invoice, please tell us how it differs.")
    if s := bad("PO match"):
        c = s["details"].get("candidates")
        issues.append("no matching purchase order could be confirmed" if c or not inv.get("po_number") else s["summary"])
        asks.append("Please tell us the purchase order number this invoice relates to.")
    dup_confirmed = (st.get("Duplicate check") or {}).get("status") == "fail"
    if (s := bad("PO balance & tolerance")) and not dup_confirmed:  # a confirmed duplicate explains the overrun; do not confuse the vendor
        d = s["details"]
        issues.append(f"it brings billing against {inv.get('po_number')} to {d['billed_after']:,.2f}, "
                      f"{d['over_pct']:.1f}% above the PO of {d['po_amount']:,.2f}")
        if s["status"] == "hold":
            internal = True
            asks.append("Approve the extra spend (or have the PO amended), then release the invoice for payment.")
        else:
            asks.append("Please reissue the invoice within the PO amount, or ask your contact to request a PO amendment.")

    vendor, ref = inv.get("vendor_name") or "Vendor", inv.get("invoice_number") or run.get("filename")
    bullets = lambda xs: "\n".join(f"  - {x[0].upper() + x[1:]}" for x in xs)
    if internal:
        subject = f"Review needed: invoice {ref} from {vendor}"
        body = (f"Hello,\n\nInvoice {ref} from {vendor} ({inv.get('total') or 'amount unknown'}) is on hold:\n\n{bullets(issues)}\n\n"
                f"Recommended action:\n{bullets(asks)}\n\nThe full reasoning is in InvoiceIQ (run #{run['id']}).\n\nAccounts Payable")
    else:
        subject = f"Action needed: invoice {ref}"
        body = (f"Hello {vendor},\n\nThank you for your invoice {ref}. We are not able to process it yet because:\n\n{bullets(issues)}\n\n"
                f"To move forward:\n{bullets(asks)}\n\nKind regards,\nAccounts Payable")
    return {"audience": "internal" if internal else "vendor", "subject": subject, "body": body, "issues": issues}
