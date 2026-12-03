"""OCR layer: engine selection/fallback, RapidOCR output handling, page rendering, multi-page. RapidOCR is simulated
(it cannot be installed in every environment); Tesseract-dependent tests run only where Tesseract exists."""
import os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]
import pytest
from backend import extractor_local as el
from backend.engine import evaluate
from backend.extractor import ExtractionError

SCAN = ROOT / "sample_invoices" / "06_scanned_low_confidence.pdf"
TEXTPDF = ROOT / "sample_invoices" / "01_happy_path.pdf"
HAVE_TESS = el._tesseract() is not None


def seg(x0, y0, x1, y1, text, score):   # RapidOCR item: [4-point box, text, score]; older versions give the score as a string
    return [[[x0, y0], [x1, y0], [x1, y1], [x0, y1]], text, str(score)]

def rows(conf_default=0.97, **over):
    """A scanned invoice as RapidOCR would return it: separate label and value fragments on each row."""
    c = lambda k: over.get(k, conf_default)
    spec = [("", "Orion Office Solutions Inc", c("vendor")), ("Invoice No:", "ORN-5541", c("number")),
            ("Invoice Date:", "2026-10-27", c("date")), ("PO Reference:", "PO-1005", c("po")),
            ("Currency:", "USD", c("currency")),
            ("Description", "Qty Amount", 0.99), ("Stationery and printer supplies", "1 2,480.00", c("amount")),
            ("Subtotal", over.get("subtotal_text", "2,480.00"), c("subtotal")), ("Tax", over.get("tax_text", "0.00"), c("tax")),
            ("TOTAL DUE", "2,480.00", c("total"))]
    out = []
    for i, (label, value, sc) in enumerate(spec):
        y = 40 + 40 * i
        if label: out.append(seg(40, y, 300, y + 20, label, 0.98))
        out.append(seg(320 if label else 40, y + (2 if label else 0), 520, y + 22, value, sc))
    return out

def fake_rapid(raw):
    return lambda: (lambda im: el.group_segments(el._rapid_to_segments(raw)))

class Patch:
    """Tiny monkeypatch: swap module attributes, restore afterwards."""
    def __init__(self, **kw): self.kw, self.old = kw, {}
    def __enter__(self):
        for k, v in self.kw.items(): self.old[k] = getattr(el, k); setattr(el, k, v)
    def __exit__(self, *a):
        for k, v in self.old.items(): setattr(el, k, v)
        os.environ.pop("INVOICEIQ_OCR", None)


# ---------- grouping fragments into lines
def test_fragments_on_one_row_merge_in_reading_order():
    lines = el.group_segments(el._rapid_to_segments([seg(150, 100, 230, 115, "INV-1", 0.8), seg(40, 101, 140, 116, "Invoice No:", 0.99)]))
    assert [l["text"] for l in lines] == ["Invoice No: INV-1"]
    assert lines[0]["words"] == [("Invoice", 0.99), ("No:", 0.99), ("INV-1", 0.8)]

def test_different_rows_stay_separate_and_sorted_top_to_bottom():
    lines = el.group_segments(el._rapid_to_segments([seg(0, 200, 90, 220, "second", 0.9), seg(0, 100, 90, 120, "first", 0.9)]))
    assert [l["text"] for l in lines] == ["first", "second"]

def test_slightly_skewed_row_still_merges():
    lines = el.group_segments(el._rapid_to_segments([seg(0, 100, 80, 120, "Total", 0.9), seg(100, 108, 200, 128, "5.00", 0.9)]))
    assert len(lines) == 1

def test_a_tilted_page_keeps_label_and_value_on_one_line():
    import math
    t = math.tan(math.radians(1.4)); segs = []
    for i in range(6):
        y = 100 + 50 * i
        segs.append((40, y + 40 * t, 200, y + 20 + 40 * t, f"Label{i}:", 0.9))            # left fragment
        segs.append((700, y + 700 * t, 860, y + 20 + 700 * t, f"Value{i}", 0.9))          # right fragment sits lower on a tilted page
    lines = el.group_segments([(a, b, c, d, e, f) for a, b, c, d, e, f in segs])
    assert [l["text"] for l in lines] == [f"Label{i}: Value{i}" for i in range(6)]

def test_two_column_layout_is_not_merged_across_lines():
    segs = [(40, 100, 200, 120, "L1", 0.9), (40, 140, 200, 160, "L2", 0.9), (600, 100, 760, 120, "R1", 0.9), (600, 140, 760, 160, "R2", 0.9)]
    assert [l["text"] for l in el.group_segments(segs)] == ["L1 R1", "L2 R2"]

def test_widely_spaced_lines_never_collapse_even_with_a_far_right_column():
    segs = [(40, 100 + 30 * i, 200, 120 + 30 * i, f"A{i}", 0.9) for i in range(5)] + [(900, 130 + 30 * i, 1000, 150 + 30 * i, f"B{i}", 0.9) for i in range(5)]
    assert len(el.group_segments(segs)) >= 5

@pytest.mark.parametrize("raw", [None, [], [["junk"]], [[None, "x", "0.9"]], [[[[0, 0]], "x", "abc"]], ["not a list"]])
def test_garbage_ocr_output_never_crashes(raw):
    assert el.group_segments(el._rapid_to_segments(raw)) == []

def test_one_bad_item_does_not_lose_the_rest():
    segs = el._rapid_to_segments([["junk"], seg(0, 0, 50, 20, "good", 0.9)])
    assert [s[4] for s in segs] == ["good"]

def test_scores_are_clamped_to_zero_one_and_accept_strings_or_floats():
    s = el._rapid_to_segments([seg(0, 0, 9, 9, "a", 1.7), [[[0, 0], [9, 9]], "b", 0.4], seg(0, 0, 9, 9, "c", -2)])
    assert [x[5] for x in s] == [1.0, 0.4, 0.0]


# ---------- reading a scan through a (simulated) RapidOCR
def test_scan_is_read_with_per_field_confidence():
    with Patch(_rapid=fake_rapid(rows(number=0.62))):
        inv = el.extract_invoice_local(SCAN)
    assert inv["_meta"]["method"] == "ocr"
    assert (inv["vendor_name"], inv["invoice_number"], inv["po_number"], inv["total"], inv["invoice_date"]) == \
           ("Orion Office Solutions Inc", "ORN-5541", "PO-1005", 2480.0, "2026-10-27")
    c = inv["field_confidence"]
    assert c["invoice_number"] < 0.65 and c["total"] > 0.9
    assert [i["amount"] for i in inv["line_items"]] == [2480.0]

def test_clean_scan_is_fully_processed_and_approved_without_a_human():
    with Patch(_rapid=fake_rapid(rows())):
        r = evaluate(el.extract_invoice_local(SCAN))
    assert r["decision"] == "APPROVE", r["reasons"]

def test_unsure_invoice_number_holds_but_everything_else_is_already_extracted():
    with Patch(_rapid=fake_rapid(rows(number=0.62))):
        inv = el.extract_invoice_local(SCAN); r = evaluate(inv)
    assert r["decision"] == "HOLD" and "invoice_number" in r["headline"]
    assert inv["vendor_name"] and inv["po_number"] and inv["total"] == 2480.0          # the reviewer only has to confirm one field
    assert [s["status"] for s in r["stages"] if s["stage"] in ("Vendor check", "PO match", "Arithmetic")] == ["pass"] * 3

def test_low_confidence_everywhere_is_rescued_by_cross_checks_except_the_invoice_number():
    with Patch(_rapid=fake_rapid(rows(vendor=0.6, po=0.6, subtotal=0.6, tax=0.6, total=0.6))):
        r = evaluate(el.extract_invoice_local(SCAN))
    assert r["decision"] == "APPROVE" and "Raised by cross-checks" in r["stages"][1]["summary"]

def test_a_misread_amount_is_not_rescued():
    with Patch(_rapid=fake_rapid(rows(tax_text="9.00", tax=0.5, subtotal=0.45))):
        r = evaluate(el.extract_invoice_local(SCAN))
    assert r["decision"] == "HOLD" and [s["status"] for s in r["stages"] if s["stage"] == "Arithmetic"] == ["hold"]

def test_multi_page_scan_reads_every_page():
    from PIL import Image
    d = Path(tempfile.mkdtemp()); p = d / "two.pdf"
    ims = [Image.new("L", (900, 600), 240) for _ in range(2)]; ims[0].save(p, "PDF", save_all=True, append_images=ims[1:], resolution=100)
    pages = [[seg(0, 10, 200, 30, "Page one text", 0.9)], [seg(0, 10, 200, 30, "Page two text", 0.9)]]; n = {"i": 0}
    def run(im):
        out = el.group_segments(el._rapid_to_segments(pages[n["i"]])); n["i"] += 1; return out
    with Patch(_rapid=lambda: run):
        lines = el.ocr_lines(p)
    assert [l["text"] for l in lines] == ["Page one text", "Page two text"]


# ---------- engine choice and fallback
def test_rapidocr_is_preferred_when_both_engines_exist():
    with Patch(_rapid=fake_rapid(rows()), _tesseract=lambda: (lambda im: [])):
        assert [n for n, _ in el._engines()] == ["rapidocr", "tesseract"]

def test_env_var_forces_one_engine():
    with Patch(_rapid=fake_rapid(rows()), _tesseract=lambda: (lambda im: [])):
        os.environ["INVOICEIQ_OCR"] = "tesseract"; assert [n for n, _ in el._engines()] == ["tesseract"]
        os.environ["INVOICEIQ_OCR"] = "rapidocr"; assert [n for n, _ in el._engines()] == ["rapidocr"]

def test_if_the_first_engine_crashes_the_next_one_is_used():
    def boom(im): raise RuntimeError("model file missing")
    with Patch(_rapid=lambda: boom, _tesseract=lambda: (lambda im: el.group_segments(el._rapid_to_segments(rows())))):
        inv = el.extract_invoice_local(SCAN)
    assert inv["vendor_name"] == "Orion Office Solutions Inc"

def test_if_the_first_engine_finds_nothing_the_next_one_is_used():
    with Patch(_rapid=lambda: (lambda im: []), _tesseract=lambda: (lambda im: el.group_segments(el._rapid_to_segments(rows())))):
        assert el.extract_invoice_local(SCAN)["po_number"] == "PO-1005"

def test_no_engine_gives_a_one_line_fix():
    with Patch(_rapid=lambda: None, _tesseract=lambda: None):
        assert not el.ocr_available()
        try: el.extract_invoice_local(SCAN)
        except ExtractionError as e: assert "pip install rapidocr-onnxruntime" in str(e) and "Tesseract" in str(e)
        else: raise AssertionError("expected ExtractionError")

def test_every_engine_failing_reports_each_reason():
    def boom(im): raise RuntimeError("boom")
    with Patch(_rapid=lambda: boom, _tesseract=lambda: (lambda im: [])):
        try: el.extract_invoice_local(SCAN)
        except ExtractionError as e: assert "rapidocr: RuntimeError: boom" in str(e) and "tesseract: no text found" in str(e)
        else: raise AssertionError("expected ExtractionError")


# ---------- page images (embedded scan, or rendered page)
def test_embedded_scan_image_is_used_directly():
    imgs = list(el._page_images(SCAN)); assert len(imgs) == 1 and imgs[0].width < 1200

def test_pages_without_an_embedded_image_are_rendered():
    try: import pypdfium2  # noqa
    except ImportError: return
    imgs = list(el._page_images(TEXTPDF)); assert len(imgs) == 1 and imgs[0].width > 1200

def test_if_image_extraction_fails_the_page_is_rendered_instead():
    try: import pypdfium2  # noqa
    except ImportError: return
    from pypdf._page import PageObject
    orig = PageObject.images
    PageObject.images = property(lambda self: (_ for _ in ()).throw(ValueError("unsupported image filter")))
    try: imgs = list(el._page_images(SCAN))
    finally: PageObject.images = orig
    assert len(imgs) == 1 and imgs[0].width > 1200


# ---------- real Tesseract (skipped where it is not installed)
def test_tesseract_words_regrouped_by_geometry_give_the_same_fields_as_tesseract_lines():
    if not HAVE_TESS: return
    import pytesseract
    from pytesseract import Output
    im = next(el._page_images(SCAN)); im = im.resize((im.width * 2, im.height * 2))
    d = pytesseract.image_to_data(im, output_type=Output.DICT)
    segs = [(d["left"][i], d["top"][i], d["left"][i] + d["width"][i], d["top"][i] + d["height"][i], w, float(d["conf"][i]) / 100)
            for i, w in enumerate(d["text"]) if w.strip() and float(d["conf"][i]) >= 0]
    a, _ = el.parse_lines(el.group_segments(segs)); b, _ = el.parse_lines(el._tesseract()(im))
    for k in ("vendor_name", "invoice_number", "po_number", "total"):
        assert a.get(k) == b.get(k), k

def test_rendered_text_pdf_can_be_read_by_ocr():
    if not HAVE_TESS: return
    try: import pypdfium2  # noqa
    except ImportError: return
    im = next(el._page_images(TEXTPDF))
    text = " ".join(l["text"] for l in el._tesseract()(im))
    assert "INV-A-2041" in text and "11,800.00" in text

def test_real_tesseract_fallback_when_rapidocr_is_unavailable():
    if not HAVE_TESS: return
    with Patch(_rapid=lambda: None):
        inv = el.extract_invoice_local(SCAN)
    assert inv["_meta"]["method"] == "ocr" and "Orion" in (inv["vendor_name"] or "")
