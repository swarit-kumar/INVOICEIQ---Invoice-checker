"""Verify OCR on YOUR machine:  python scripts/check_ocr.py
Draws a test invoice image, runs every installed OCR engine on it and shows what each one read."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw, ImageFont
from backend import extractor_local as el

try:
    font = ImageFont.load_default(size=28)
except TypeError:
    font = ImageFont.load_default()
im = Image.new("L", (1100, 420), 245); d = ImageDraw.Draw(im)
for i, t in enumerate(["Orion Office Solutions Inc", "Invoice No: ORN-5541    Date: 2026-10-27", "PO Reference: PO-1005",
                       "Stationery and printer supplies   1   2,480.00", "TOTAL DUE   2,480.00"]):
    d.text((30, 25 + 70 * i), t, fill=20, font=font)
engines = el._engines()
if not engines:
    sys.exit("NO OCR ENGINE FOUND.\nFix: pip install rapidocr-onnxruntime\n(on Python 3.13: pip install rapidocr onnxruntime)")
ok = True
for name, run in engines:
    print(f"\n=== {name} ===")
    try:
        lines = run(im)
        for l in lines:
            c = [w[1] for w in l["words"]]
            print(f"  {sum(c)/len(c):4.0%}  {l['text']}")
        raw, conf = el.parse_lines(lines)
        got = (raw.get("invoice_number"), raw.get("po_number"), raw.get("total"))
        good = got == ("ORN-5541", "PO-1005", "2,480.00")
        ok &= good
        print("  parsed:", got, "->", "READS THE KEY FIELDS" if good else "SOME FIELDS WRONG (usual for a plain test font; try a real invoice)")
    except Exception as e:
        ok = False; print("  FAILED:", type(e).__name__, e)
print("\nOCR is ready." if ok else "\nAn engine misbehaved. The app will fall back to the next engine automatically.")
