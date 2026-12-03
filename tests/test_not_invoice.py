"""A document that is not an invoice (e.g. a college ID card) must be held with a clear message,
and checks that had nothing to check must say 'skipped', never show a green pass."""
import io, json, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]
import pytest
from backend import engine, extractor_local as el
from backend.app import create_app

VACUOUS = ["Extraction confidence", "Arithmetic", "Duplicate check", "PO match", "PO balance & tolerance", "Date sanity"]


def id_card_text_pdf(path):
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path)); c.setFont("Helvetica-Bold", 18); c.drawString(72, 750, "Delhi Institute of Technology")
    c.setFont("Helvetica", 12)
    for i, t in enumerate(["STUDENT IDENTITY CARD", "Name: Swarit Kumar", "Roll No: 21CS1042", "Valid till: 2027"]):
        c.drawString(72, 720 - 20 * i, t)
    c.save()

def id_card_scanned_pdf(path):
    from PIL import Image, ImageDraw
    im = Image.new("L", (900, 560), 240); d = ImageDraw.Draw(im)
    for i, t in enumerate(["COLLEGE IDENTITY CARD", "Name: Swarit Kumar", "Roll No: 21CS1042"]):
        d.text((40, 60 + 60 * i), t, fill=20)
    im.save(path, "PDF", resolution=100)

def statuses(result): return {s["stage"]: s["status"] for s in result["stages"]}

def make_app():
    d = tempfile.mkdtemp(); return create_app(db_path=d + "/t.db", upload_dir=d + "/up"), d

def post_pdf(c, path):
    rid = c.post("/api/runs", data={"file": (io.BytesIO(Path(path).read_bytes()), "College_id_card.pdf")},
                 content_type="multipart/form-data").json["runs"][0]["id"]
    return c.post(f"/api/runs/{rid}/process").json


# ---------- engine: nothing to check is never a pass
def test_empty_invoice_has_no_green_ticks_on_vacuous_checks():
    r = engine.evaluate({})
    st = statuses(r)
    assert r["decision"] == "HOLD" and all(st[n] != "pass" for n in VACUOUS), st

def test_only_a_vendor_name_is_not_an_invoice():
    r = engine.evaluate({"vendor_name": "Delhi Institute of Technology"})
    c = next(s for s in r["stages"] if s["stage"] == "Completeness")
    assert r["decision"] == "HOLD" and "does not look like an invoice" in c["summary"] and c["details"]["not_invoice"]

def test_unreadable_invoice_skips_every_later_stage():
    r = engine.evaluate({"extraction_error": "scanned PDF, OCR unavailable"})
    st = statuses(r)
    assert st["Completeness"] == "hold" and all(v == "skip" for k, v in st.items() if k != "Completeness")
    assert r["decision"] == "HOLD" and len(r["reasons"]) == 1       # skipped stages are not "reasons"

def test_skipped_stages_do_not_clutter_the_reasons():
    r = engine.evaluate({"vendor_name": "X"})
    assert all("Skipped" not in x for x in r["reasons"])

def test_total_only_is_skipped_not_reconciled():
    r = engine.evaluate({"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "A", "invoice_date": "2026-10-20", "total": 100.0})
    assert statuses(r)["Arithmetic"] == "skip"

def test_embedded_tax_invoice_still_checks_line_items_against_the_total():
    base = {"vendor_name": "Nimbus Cloud Services Ltd", "invoice_number": "N-1", "invoice_date": "2026-10-31", "po_number": "PO-1007",
            "total": 3000.0, "line_items": [{"description": "x", "qty": 1, "amount": 3000.0}], "bank_last4": "9150"}
    assert engine.evaluate(base)["decision"] == "APPROVE"
    bad = {**base, "line_items": [{"description": "x", "qty": 1, "amount": 2500.0}]}
    r = engine.evaluate(bad); a = next(s for s in r["stages"] if s["stage"] == "Arithmetic")
    assert r["decision"] == "HOLD" and a["status"] == "hold" and "total" in a["summary"]

def test_no_po_means_date_check_is_skipped():
    r = engine.evaluate({"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "A", "invoice_date": "2026-10-20", "total": 10.0})
    assert statuses(r)["Date sanity"] == "skip"


# ---------- real PDFs through the whole app
def test_text_id_card_is_held_as_not_an_invoice_with_no_false_comfort():
    try: import reportlab  # noqa
    except ImportError: return
    app, d = make_app(); p = Path(d) / "id.pdf"; id_card_text_pdf(p)
    r = post_pdf(app.test_client(), p)
    st = statuses(r["final"])
    assert r["decision"] == "HOLD" and "does not look like an invoice" in r["headline"]
    assert all(st[n] != "pass" for n in VACUOUS), st
    e = app.test_client().get(f"/api/runs/{r['id']}/email").json
    assert "does not appear to be an invoice" in e["body"] and e["audience"] == "vendor"

def test_scanned_id_card_without_ocr_is_held_with_everything_else_skipped():
    app, d = make_app(); p = Path(d) / "scan.pdf"; id_card_scanned_pdf(p)
    real = el.ocr_available; el.ocr_available = lambda: False
    try: r = post_pdf(app.test_client(), p)
    finally: el.ocr_available = real
    st = statuses(r["final"])
    assert r["decision"] == "HOLD" and "Tesseract" in r["headline"] + json.dumps(r["extraction"])
    assert all(v == "skip" for k, v in st.items() if k != "Completeness"), st

def test_scanned_id_card_with_ocr_never_looks_approvable():
    app, d = make_app(); p = Path(d) / "scan.pdf"; id_card_scanned_pdf(p)
    r = post_pdf(app.test_client(), p); st = statuses(r["final"])
    assert r["decision"] == "HOLD" and all(st[n] != "pass" for n in ["Arithmetic", "Date sanity", "PO balance & tolerance", "Duplicate check"]), st

def test_nothing_is_added_to_the_ledger_for_a_non_invoice():
    app, d = make_app(); p = Path(d) / "scan.pdf"; id_card_scanned_pdf(p); c = app.test_client(); n = len(c.get("/api/ledger").json)
    post_pdf(c, p); assert len(c.get("/api/ledger").json) == n

def test_dashboard_top_issues_ignore_skipped_stages():
    app, d = make_app(); p = Path(d) / "scan.pdf"; id_card_scanned_pdf(p); c = app.test_client(); post_pdf(c, p)
    names = [i["stage"] for i in c.get("/api/stats").json["top_issues"]]
    assert "Arithmetic" not in names and "Date sanity" not in names
