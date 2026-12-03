"""Free, offline extraction (no API key, no cost).

  text-layer PDF -> pdfplumber text -> rules parser
  scanned PDF    -> Tesseract OCR (per-word confidence) -> same rules parser

The parser cannot be prompt-injected: it only matches labelled patterns.
Output is the same shape as the Claude extractor, so the engine is unchanged.
"""
import os
import re
import shutil
from pathlib import Path

from backend.extractor import ExtractionError, detect_pdf_type, normalize

MONEY = r"[$€£₹]?\s?\d[\d.,]*"
DATE = (r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{4}|\d{1,2}[ -][A-Za-z]{3,9}[ -]\d{4}"
        r"|[A-Za-z]{3,9}\.? \d{1,2}, \d{4})")
LABELLED, FALLBACK, VENDOR = 0.98, 0.70, 0.90


# ------------------------------------------------------------------ OCR (pure-pip engine first, Tesseract as a fallback)
NO_OCR = ("This is a scanned PDF and no OCR engine is installed. Run `pip install rapidocr-onnxruntime` "
          "(free, nothing else to download), or install Tesseract and `pip install pytesseract`.")
_CACHE = {}


def _line(text, words=None):
    return {"text": text, "words": words if words is not None else [(t, 1.0) for t in text.split()]}


def text_layer_lines(path):
    import pdfplumber
    lines = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            lines += [_line(t.strip()) for t in (page.extract_text() or "").splitlines() if t.strip()]
    return lines


def _cluster_rows(segs, slope):
    """Group fragments into visual rows after removing a page tilt (slope = dy/dx)."""
    rows = []
    for s in sorted(segs, key=lambda s: (s[1] + s[3]) / 2 - slope * (s[0] + s[2]) / 2):
        cy, h = (s[1] + s[3]) / 2 - slope * (s[0] + s[2]) / 2, max(1.0, s[3] - s[1])
        for r in rows:
            if abs(cy - r["cy"]) <= 0.6 * min(h, r["h"]):
                r["segs"].append(s); n = len(r["segs"]); r["cy"] = (r["cy"] * (n - 1) + cy) / n
                break
        else:
            rows.append({"cy": cy, "h": h, "segs": [s]})
    return rows


def group_segments(segs):
    """OCR engines return text FRAGMENTS with boxes. Merge fragments on the same visual row into reading-order lines.
    Scans and phone photos are tilted, so the tilt (up to +-2.5 degrees) is estimated first: the one that
    explains the fragments with the fewest rows wins, and 0 degrees wins unless a tilt clearly helps.
    segs: (x0, y0, x1, y1, text, confidence 0..1)."""
    import math
    segs = [s for s in segs if s[4].strip()]
    if not segs:
        return []
    best, best_n = 0.0, len(_cluster_rows(segs, 0.0))
    for k in range(-10, 11):
        slope = math.tan(math.radians(k * 0.25))
        n = len(_cluster_rows(segs, slope))
        if n < best_n:
            best, best_n = slope, n
    out = []
    for r in sorted(_cluster_rows(segs, best), key=lambda r: r["cy"]):
        words = [(t, s[5]) for s in sorted(r["segs"], key=lambda s: s[0]) for t in s[4].split()]
        if words:
            out.append(_line(" ".join(w for w, _ in words), words))
    return out


def _rapid_to_segments(result):
    segs = []
    for item in result or []:
        try:
            box, text, score = item[0], str(item[1]), float(item[2])
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            segs.append((min(xs), min(ys), max(xs), max(ys), text, max(0.0, min(1.0, score))))
        except (TypeError, ValueError, IndexError):
            continue  # a malformed item must not lose the rest of the page
    return segs


def _rapid():
    """A callable (PIL image) -> lines using RapidOCR, or None if it is not installed. Cached."""
    if "rapid" in _CACHE:
        return _CACHE["rapid"]
    run = None
    try:
        import numpy as np
        try:
            from rapidocr_onnxruntime import RapidOCR
            eng = RapidOCR()
            call = lambda arr: (eng(arr)[0] or [])
        except ImportError:
            from rapidocr import RapidOCR  # newer package name
            eng = RapidOCR()
            def call(arr):
                o = eng(arr)
                return list(zip(o.boxes, o.txts, o.scores)) if getattr(o, "txts", None) is not None else []
        run = lambda im: group_segments(_rapid_to_segments(call(np.array(im.convert("RGB")))))
    except Exception:
        run = None
    _CACHE["rapid"] = run
    return run


def _tesseract():
    try:
        import pytesseract
        from pytesseract import Output
    except ImportError:
        return None
    cmd = os.environ.get("TESSERACT_CMD") or shutil.which("tesseract")
    if not cmd and os.path.exists(r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
        cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if not cmd:
        return None
    pytesseract.pytesseract.tesseract_cmd = cmd

    def run(im):
        d = pytesseract.image_to_data(im, output_type=Output.DICT)
        groups = {}
        for i, w in enumerate(d["text"]):
            if w.strip() and float(d["conf"][i]) >= 0:
                groups.setdefault((d["block_num"][i], d["par_num"][i], d["line_num"][i]), []).append((d["top"][i], w.strip(), float(d["conf"][i]) / 100))
        lines = []
        for ws in sorted(groups.values(), key=lambda g: sorted(t for t, _, _ in g)[len(g) // 2]):
            words = [(w, c) for _, w, c in ws]
            lines.append(_line(" ".join(w for w, _ in words), words))
        return lines
    return run


def _engines():
    """[(name, run)] in priority order. INVOICEIQ_OCR=tesseract|rapidocr forces one."""
    want, found = os.environ.get("INVOICEIQ_OCR", "").lower(), []
    for name, make in (("rapidocr", _rapid), ("tesseract", _tesseract)):
        if want and want != name:
            continue
        run = make()
        if run:
            found.append((name, run))
    return found


def ocr_available():
    return bool(_engines())


def _page_images(path):
    """Exact scan pixels when the page embeds an image; otherwise render the page (works for any PDF)."""
    from pypdf import PdfReader
    for i, page in enumerate(PdfReader(str(path)).pages):
        try:
            imgs = [x.image.convert("L") for x in page.images]
        except Exception:
            imgs = []
        if imgs:
            yield from imgs
            continue
        try:
            import pypdfium2 as pdfium
            yield pdfium.PdfDocument(str(path))[i].render(scale=200 / 72).to_pil().convert("L")
        except Exception:
            continue


def ocr_lines(path):
    if not ocr_available():
        raise ExtractionError(NO_OCR)
    problems = []
    for name, run in _engines():
        try:
            lines = []
            for im in _page_images(path):
                if im.width < 1600:  # small scans read far better when upscaled
                    im = im.resize((im.width * 2, im.height * 2))
                lines += run(im)
            if lines:
                return lines
            problems.append(f"{name}: no text found")
        except Exception as e:  # one engine failing must not stop the next one
            problems.append(f"{name}: {type(e).__name__}: {e}")
    raise ExtractionError("OCR could not read any text from this scan (" + "; ".join(problems) + ")")


# ------------------------------------------------------------------ rules parser
def _conf(line, value, base):
    """base x the LOWEST word confidence among the words that make up `value`."""
    parts = [p for p in value.split() if p]
    cs = [c for t, c in line["words"] if any(p in t or (len(t) >= 2 and t in p) for p in parts)]
    if not cs:
        cs = [c for _, c in line["words"]] or [1.0]
    return round(base * min(cs), 3)


def _items(lines, start, end):
    """Extract conservative line-item rows from common invoice table layouts.

    Supported examples:
      Description | Qty | Amount
      Item | Quantity | Rate | Line Total
      Description 2 500.00 1,000.00  (qty, unit price, line total)

    The final numeric value is treated as the line amount. Quantity is only
    inferred from a clearly positioned column or a single numeric value before
    the amount; ambiguous rows are not assigned a guessed quantity.
    """
    from backend.extractor import _num

    skip = re.compile(
        r"^\W*(invoice|date|terms|bill\s*to|remit|p\.?o\.?\b|phone|email|"
        r"total|sub\s*-?\s*total|grand\s*total|amount\s*due|balance\s*due|"
        r"tax|vat|gst|cgst|sgst|igst|taxable\s+(?:value|amount)|net\s+amount|"
        r"round\s*off|amount\s*in\s*words)\b", re.I)
    money_re = re.compile(MONEY)
    header_text = " ".join(l["text"] for l in lines[max(0, start - 1):start + 1]).lower()
    has_qty_column = bool(re.search(r"\b(qty|quantity|units)\b", header_text))
    has_rate_column = bool(re.search(r"\b(rate|unit\s*price|price\s*/\s*unit|unit\s*cost)\b", header_text))
    has_serial_column = bool(re.search(r"\b(?:s\.?\s*no\.?|sr\.?\s*no\.?|serial\s*no\.?|item\s*no\.?)\b", header_text))
    out = []

    for line in lines[start:end]:
        text = line["text"].strip().strip("|")
        if not text or skip.search(text):
            continue
        matches = list(money_re.finditer(text))
        if not matches:
            continue

        # The last numeric token is the extended line amount, not the unit rate.
        amount_match = matches[-1]
        amount = _num(amount_match.group(0))
        if amount is None:
            continue

        preceding = matches[:-1]
        qty = None
        desc_end = amount_match.start()
        if has_qty_column and preceding:
            # If a unit-price column exists, it sits immediately before the
            # line amount; quantity is the value before it. If the table only
            # has Qty + Amount, use the single preceding value.
            q_match = preceding[-2] if has_rate_column and len(preceding) >= 2 else preceding[-1]
            qty = _num(q_match.group(0))
            desc_end = q_match.start()
        elif len(preceding) == 1:
            # Backward-compatible handling for simple/headerless OCR rows.
            q_match = preceding[0]
            qty = _num(q_match.group(0))
            desc_end = q_match.start()
        elif len(preceding) >= 2 and has_rate_column:
            # A table may lose its Qty header in OCR. Only infer it when the
            # explicit rate column makes the column order reasonably clear.
            q_match = preceding[-2]
            qty = _num(q_match.group(0))
            desc_end = q_match.start()

        description = text[:desc_end].strip(" \t|:-—–.")
        if has_serial_column:
            description = re.sub(r"^\s*\d+\s+", "", description)
        # Ignore empty descriptions and rows that are clearly not products.
        if len(re.findall(r"[A-Za-z]", description)) < 2:
            continue
        if skip.search(description):
            continue
        # A trailing currency code/symbol is not part of the description.
        description = re.sub(r"\s+(?:USD|EUR|GBP|INR|CAD|AUD)$", "", description, flags=re.I).strip()
        if not description:
            continue
        out.append({"description": description, "qty": qty, "amount": amount_match.group(0)})
    return out


def parse_lines(lines):
    raw, conf = {}, {}
    texts = [l["text"] for l in lines]

    def put(field, value, c):
        raw[field], conf[field] = value, c

    # vendor: first meaningful line at the top
    for l in lines[:6]:
        if re.fullmatch(r"\W*(TAX\s+)?INVOICE\W*", l["text"], re.I):
            continue
        t = re.sub(r"(\s+\S{1,2})?\s+INVOICE\s*$", "", l["text"]).strip(" |-—.")
        if len(re.findall(r"[A-Za-z]", t)) >= 3 and not re.fullmatch(r"(TAX\s+)?INVOICE", t, re.I) \
                and not re.match(r"(bill|invoice|date|page)\b", t, re.I):
            put("vendor_name", t, _conf(l, t, VENDOR))
            break

    # invoice number
    # Suppliers use several names for the same identifier. Keep this label-led:
    # never guess an invoice number from an arbitrary long number on the page.
    pat = re.compile(
        r"(?:\b(?:tax\s+)?inv(?:oice)?\.?\s*(?:no\.?|number|num|#|id)"
        r"|\bbill\s*(?:no\.?|number|#)"
        r"|\bdocument\s*(?:reference|ref\.?|no\.?|number|id))"
        r"\s*[:.#-]?\s*([A-Za-z0-9][A-Za-z0-9\-/_.]*)", re.I)
    for l in lines:
        m = pat.search(l["text"])
        if m:
            v = m[1].rstrip(".-")
            put("invoice_number", v, _conf(l, v, LABELLED))
            break

    # invoice date (never the due date)
    for l in lines:
        if re.search(r"\bdue\s+date", l["text"], re.I):
            continue
        m = re.search(rf"(?:\b(?:invoice|document|bill)\s*)?\bdate\s*[:.\-]?\s*{DATE}", l["text"], re.I)
        if m:
            put("invoice_date", m[1], _conf(l, m[1], LABELLED))
            break
    else:
        for l in lines:
            m = re.search(r"\d{4}-\d{2}-\d{2}", l["text"])
            if m and not re.search(r"\bdue\b", l["text"], re.I):
                put("invoice_date", m[0], _conf(l, m[0], FALLBACK))
                break

    # PO number
    lab = re.compile(
        r"(?:\bP\.?O\b\.?|Purchase\s*Order|Order)"
        r"\s*(?:Reference|Ref\.?|No\.?|Number|ID|#)?\s*[:.]?", re.I)
    val = re.compile(r"[\s—–:-]*((?:PO)?[\s-]{0,2}\d[\w\-/]*|[A-Z][A-Z0-9\-/]*\d[\w\-/]*)", re.I)
    for l in lines:
        m = lab.search(l["text"])
        m2 = m and val.match(l["text"][m.end():])
        if m2:
            v = re.sub(r"\s+", "", m2[1])
            put("po_number", v, _conf(l, m2[1], LABELLED))
            break
    else:
        for l in lines:
            m = re.search(r"\bPO-?\s?\d{3,}\b", l["text"])
            if m:
                put("po_number", re.sub(r"\s+", "", m[0]), _conf(l, m[0], FALLBACK))
                break

    # amounts
    best_total, tax_parts = None, []
    for l in lines:
        t, toks = l["text"], [m.strip() for m in re.findall(MONEY, l["text"])]
        if not toks:
            continue
        if re.match(r"^\W*(?:sub\s*-?\s*total|net\s+amount|taxable\s+(?:value|amount))\b", t, re.I):
            put("subtotal", toks[-1], _conf(l, toks[-1], LABELLED))
        elif re.match(r"^\W*(?:sales\s+)?(?:tax|vat|gst|igst|cgst|sgst)\b", t, re.I):
            tax_parts.append((toks[-1], _conf(l, toks[-1], LABELLED)))
        else:
            m = re.match(
                r"^\W*(total\s*due|amount\s*due|balance\s*due|grand\s*total|"
                r"total\s*amount|invoice\s*total|total\s*payable|amount\s*payable|"
                r"net\s*payable|total)\b", t, re.I)
            if m:
                rank = 1 if m[1].lower() == "total" else 2
                if not best_total or rank >= best_total[0]:
                    best_total = (rank, toks[-1], _conf(l, toks[-1], LABELLED))
    if best_total:
        put("total", best_total[1], best_total[2])
    if tax_parts:  # CGST + SGST style: sum every tax line
        from backend.extractor import _num
        put("tax", str(round(sum(_num(v) or 0 for v, _ in tax_parts), 2)), min(c for _, c in tax_parts))

    # bank account (last 4 digits only): only digits AFTER an explicit bank keyword count,
    # so "Accounts Payable, 500 Industrial Way" or a PO number is never mistaken for an account.
    kw = re.compile(r"\b(?:remit(?:\s*to)?|iban|acct\.?|a/c|bank|account\s*(?:no\.?|number|num|#|ending|ends|:))", re.I)
    for l in lines:
        m = kw.search(l["text"])
        runs = re.findall(r"\d{4}(?:[ -]\d{4})+(?:[ -]\d{1,4})?|\d{4,}", l["text"][m.end():]) if m else []
        if runs:
            put("bank_last4", re.sub(r"\D", "", runs[-1])[-4:], _conf(l, runs[-1], 0.95))
            break

    # currency
    blob = " ".join(texts)
    m = re.search(r"\b(USD|EUR|GBP|INR|CAD|AUD)\b", blob)
    sym = {"€": "EUR", "£": "GBP", "₹": "INR"}
    put_cur = m[1] if m else next((v for k, v in sym.items() if k in blob), None)
    if put_cur:
        put("currency", put_cur, 0.9)

    # line items: after the header if there is one, up to the subtotal/total line
    hdr = next((i for i, t in enumerate(texts) if re.search(r"descr", t, re.I) and re.search(r"amount|price|total", t, re.I)), -1)
    end = next((i for i, t in enumerate(texts) if re.match(r"^\W*(sub\s*-?\s*total|total)\b", t, re.I)), len(texts))
    raw["line_items"] = _items(lines, hdr + 1, end)
    return raw, conf


# ------------------------------------------------------------------ entry point
def extract_invoice_local(pdf_path):
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise ExtractionError(f"File not found: {pdf_path.name}")
    ptype = detect_pdf_type(pdf_path)
    if ptype == "unknown":
        raise ExtractionError(f"{pdf_path.name} could not be opened as a PDF")
    lines = text_layer_lines(pdf_path) if ptype == "text" else ocr_lines(pdf_path)
    if not lines:
        raise ExtractionError("No readable text found in this PDF")
    raw, conf = parse_lines(lines)
    raw["field_confidence"] = conf
    inv = normalize(raw)
    inv["_meta"] = {"pdf_type": ptype, "method": "text-layer" if ptype == "text" else "ocr",
                    "attempts": 1, "model": "local-rules", "file": pdf_path.name}
    return inv
