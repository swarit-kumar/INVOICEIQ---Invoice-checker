# Assumptions and limits (reference these in the live pitch)
1. **Currency:** single currency (USD). No multi-currency, no credit notes (negative totals).
2. **Matching:** two-way (invoice vs PO). No goods-receipt (three-way) data.
3. **Tolerance:** up to 2% over PO auto-approves with a flag; 2-10% holds; over 10% rejects. Cumulative across split invoices. Editable live.
4. **Inferred PO matches** are suggestions only. A human confirms; they are never auto-approved.
5. **Duplicates:** same vendor and invoice number after ignoring case, spaces and punctuation; or same vendor, date and amount under a new number (hold).
6. **Bank details:** any mismatch with the vendor master is a fraud signal: HOLD, internal email only, verify by call-back.
7. **Dates:** ambiguous formats (03/04/2026) are never guessed; they go to review.
8. **Extraction:** rules parser for text PDFs, Tesseract OCR for scans. Per-field confidence; low confidence on a critical field means HOLD. Low OCR confidence is lifted only when independent evidence agrees (vendor matches master data, PO exists, amounts reconcile); the invoice number is never lifted. Anything still uncertain goes to a human who confirms it in one click. Unusual layouts fall back to a human, not a guess.
9. **Incomplete data** (missing invoice number, date, total, vendor) is HOLD, never REJECT, because a rejection would rest on unreliable fields.
10. **Humans can correct data**, but corrected invoices pass through the same rules; nobody can type past the 10% limit.
11. **Emails** are drafts only. Nothing is sent automatically.
12. **Scale:** one server, one invoice at a time, so the ledger stays consistent. Fine for a demo, not for thousands per hour.
