"""Single source of truth for the demo/test invoices. The generator renders these
to PDFs; the tests feed them straight into the engine (bypassing extraction)."""

def inv(vendor, num, date, po, items, tax=0.0, bank=None, conf=None, style="clean", label="", expected="", file="", embedded=False):
    sub = round(sum(i[2] for i in items), 2)
    if embedded:  # tax is bundled into the line items: no separate subtotal/tax rows on the invoice
        tax, total, sub = None, sub, None
    return {
        "file": file, "label": label, "expected": expected, "style": style,
        "vendor_name": vendor, "invoice_number": num, "invoice_date": date, "po_number": po,
        "line_items": [{"description": d, "qty": q, "amount": a} for d, q, a in items],
        "subtotal": sub, "tax": tax, "total": total if embedded else round(sub + tax, 2), "currency": "USD",
        "bank_last4": bank, "field_confidence": conf or {},
    }

CASES = [
    inv("Acme Industrial Supplies Inc", "INV-A-2041", "2026-10-20", "PO-1001",
        [("M8 stainless fasteners (box of 500)", 10, 5000.00), ("Torque tooling kit", 2, 5000.00)], tax=1800.00, bank="4821",
        label="Happy path: clean PDF, exact PO match", expected="APPROVE", file="01_happy_path.pdf"),
    inv("Acme Industrial Supplies Inc", "INV-A-2042", "2026-10-22", "PO-1006",
        [("Safety helmets", 40, 4200.00), ("Hi-vis vests + freight surcharge", 60, 3920.00)], bank="4821",
        label="Near-miss: 1.5% over PO, inside tolerance", expected="APPROVE_WITH_FLAG", file="02_near_miss_tolerance.pdf"),
    inv("BrightPath Logistics LLC", "LG-0093", "2026-11-05", "PO-1002",
        [("Milestone 3: final delivery and customs", 1, 12000.00)], bank="7733",
        label="Split PO: 3rd invoice pushes cumulative billing over PO", expected="HOLD", file="03_split_po_overrun.pdf"),
    inv("Nimbus Cloud Services Ltd", "INV7781", "2026-10-28", "PO-1003",
        [("Cloud hosting, October", 1, 5400.00)], bank="9150",
        label="Duplicate: same invoice resent, number reformatted", expected="REJECT", file="04_fuzzy_duplicate.pdf"),
    inv("Orion Office Solutions Inc", "ORN-5530", "2026-10-25", None,
        [("Ergonomic chairs", 5, 2495.00)], bank="2064",
        label="Missing PO reference: infer candidates, never auto-approve", expected="HOLD", file="05_missing_po_ref.pdf"),
    inv("Orion Office Solutions Inc", "ORN-5541", "2026-10-27", "PO-1005",
        [("Stationery and printer supplies", 1, 2480.00)], bank="2064",
        conf={"invoice_number": 0.78, "total": 0.62, "vendor_name": 0.95, "po_number": 0.9}, style="scanned",
        label="Scanned/low-quality PDF: uncertain fields go to a human", expected="HOLD", file="06_scanned_low_confidence.pdf"),
    inv("Nimbus Cloud Services Ltd", "NCS-9921", "2026-10-30", "PO-1007",
        [("Premium support retainer", 1, 3000.00)], bank="6612",
        label="Changed bank details: classic payment-fraud signal", expected="HOLD", file="07_bank_details_changed.pdf"),
    inv("Zenith Trading Co", "ZT-554", "2026-10-26", "PO-1001",
        [("Consulting services", 1, 4000.00)],
        label="Unapproved vendor", expected="REJECT", file="08_unapproved_vendor.pdf"),
    inv("Orion Office Solutions Inc", None, None, "PO-1004",
        [("Office furniture", 1, 2500.00)], bank="2064",
        label="Missing data: no invoice number and no date", expected="HOLD", file="09_missing_number_and_date.pdf"),
    inv("Nimbus Cloud Services Ltd", "NCS-9930", "2026-10-31", "PO-1007",
        [("Premium support retainer (tax included)", 1, 3000.00)], bank="9150", embedded=True,
        label="Bundled invoice: tax embedded, no subtotal row", expected="APPROVE", file="10_tax_embedded.pdf"),
]
