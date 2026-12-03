"""Extract one invoice PDF and show the decision trace. FREE by default (no API key).
Usage:
  python scripts/try_extract.py sample_invoices/01_happy_path.pdf
  python scripts/try_extract.py sample_invoices/01_happy_path.pdf --claude   (optional, paid API)"""
import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backend.extractor import ExtractionError
from backend.engine import stream

args = [a for a in sys.argv[1:] if not a.startswith("--")]
if not args:
    sys.exit(__doc__)
try:
    if "--claude" in sys.argv:
        from backend.extractor import extract_invoice as extract
    else:
        from backend.extractor_local import extract_invoice_local as extract
    inv = extract(args[0])
except ExtractionError as e:
    print("EXTRACTION FAILED:", e)
    inv = {"extraction_error": str(e)}
print("\n--- Extracted ---")
print(json.dumps(inv, indent=2))
print("\n--- Decision trace ---")
for ev in stream(inv):
    if ev["type"] == "stage":
        print(f"[{ev['status'].upper():4}] {ev['stage']}: {ev['summary']}")
    else:
        print(f"\nDECISION: {ev['decision']}  ->  {ev['next_action']}")
