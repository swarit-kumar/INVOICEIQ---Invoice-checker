# InvoiceIQ – extraction reliability improvements

This update keeps the project fully local by default. It does not add Gemini, Claude, or any other API dependency.

## What changed

- Added common supplier aliases for invoice identifiers: `Document Reference`, `Document ID`, `Bill No`, and `Tax Invoice No`.
- Added purchase-order aliases: `Order ID`, `Order Number`, and `Order Ref`.
- Added date aliases: `Document Date` and `Bill Date`.
- Added payable-total aliases: `Net Payable`, `Amount Payable`, `Total Payable`, and `Invoice Total`.
- Recognizes `Taxable Value` and `Taxable Amount` as subtotal labels.
- Improved amount parsing for whole-number amounts and common US/European separators (for example `1,234.56` and `1.234,56`).
- Kept ambiguous dates and unclear fields conservative: the parser does not guess; the decision engine can route the invoice to HOLD for review.
- Updated simulated OCR test data to include an explicit currency. The currency validation stage intentionally holds an invoice when its currency cannot be confirmed against the PO.

## How to verify

From the project folder, activate the virtual environment and install dependencies first:

```bat
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q
python tests\run_cases.py
```

The extraction, decision-engine, and simulated OCR test groups were run in the development environment: **227 passed**. The 10 bundled end-to-end sample invoice scenarios also produced their expected decisions. The full Flask/API/UI suite could not be run in that environment because Flask was not installed there; Flask is listed in `requirements.txt` and should be installed by the command above.

## Important limitation

This remains a deterministic, label-based extractor, not a universal invoice-understanding model. New suppliers may use unfamiliar labels, layouts, or line-item tables. If a critical field is missing or uncertain, the correct behavior is HOLD and human verification—not silently guessing. Add a representative test invoice whenever a new supplier layout is supported.


## Line-item table parsing update

The local parser now handles additional common table structures:

- `Description | Quantity | Amount`
- `Item | Qty | Unit Price / Rate | Line Total`
- Optional serial-number columns such as `S.No` / `Sr. No.`
- Headerless OCR rows when the quantity and amount are unambiguous
- Summary rows such as tax, taxable value, net amount, subtotal, and grand total are excluded from the item list

When the row contains multiple numeric values but the column order is unclear, quantity is left blank rather than guessed. The line amount is taken from the final numeric column. This is still a rules-based parser: unusual multi-line descriptions, merged cells, or irregular tables may need supplier-specific handling and should be verified against the source PDF.

## Improvement 3 — reviewer evidence and correction transparency

The review panel now presents a reviewer-friendly evidence view:

- **Original extraction baseline:** the first values read by the system are stored in `_original_extraction` when processing finishes.
- **Confidence:** original field confidence is shown beside each first-read value; missing confidence is labelled as unavailable rather than silently treated as high confidence.
- **Corrections:** changed values are displayed separately as the current reviewed value, while the original value remains intact.
- **Validation issues:** non-passing validation stages from the latest decision are listed with their status and explanation.
- **Review activity:** corrections, confirmations and PO assignments are shown with reviewer and note when available.
- **After completion:** once the invoice leaves the pending queue, the panel remains available in read-only mode so the reviewer can inspect the final evidence.

The snapshot is stored inside the run's extraction JSON, so no SQLite schema migration is required. Existing runs without a snapshot receive a baseline the first time they are edited.

### Local verification

1. Run an invoice that goes to HOLD because a required field is missing or uncertain.
2. Open **Review queue** and select the invoice.
3. Compare the original value and its confidence with the PDF preview.
4. Correct the field and add a reviewer note.
5. Re-run the rules. The validation issues should refresh, and the original value should remain visible next to the corrected value.
6. If the invoice is approved or rejected, the evidence view remains visible but read-only.
