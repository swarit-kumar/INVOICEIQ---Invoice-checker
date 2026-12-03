# InvoiceIQ (100% free stack)

PDF invoice -> extract -> validate -> match PO -> decision (Approve / Approve with flag / Hold / Reject) with reasons.

## Setup (Windows CMD)
    python -m venv venv
    venv\Scripts\activate
    pip install -r requirements.txt

## Test (no API key needed)
    python -m pytest -q
    python tests/run_cases.py # 10 bundled invoice scenarios

See `docs/IMPROVEMENTS.md` for the latest parser improvements, test coverage, and known limitations.

## Try one invoice
    python scripts/try_extract.py sample_invoices\01_happy_path.pdf
    python scripts/try_extract.py sample_invoices\05_missing_po_ref.pdf

## Browser (UI) tests - optional
    pip install playwright
    playwright install chromium
    pytest tests/test_ui.py -q

## Scanned PDFs and photos (free, pure pip)
`pip install -r requirements.txt` installs RapidOCR (included). Check it on your machine:
    python scripts/check_ocr.py
Tesseract is an optional second engine; if RapidOCR is missing or fails, the app falls back to it automatically.
Force one engine with  set INVOICEIQ_OCR=rapidocr  or  set INVOICEIQ_OCR=tesseract.

## Layout
backend/engine.py           deterministic decision rules (the part that decides)
backend/extractor_local.py  free extractor: rules parser + RapidOCR/Tesseract OCR
backend/extractor.py        shared cleanup; optional paid Claude extractor (--claude)
backend/app.py              Flask API: upload, live stream (SSE), history, review actions, live rule tuning
backend/db.py               SQLite: runs, ledger, audit trail, settings
config/rules.json           tolerances and thresholds
