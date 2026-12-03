"""Step 3 tests. A scripted fake client stands in for the Claude API, so no key or network is needed."""
import json, sys
from pathlib import Path
from types import SimpleNamespace as NS
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import pytest
from backend import extractor as ex
from backend.engine import evaluate
from test_cases import CASES

PDFS = ROOT / "sample_invoices"
GOOD = {"vendor_name": "Acme Industrial Supplies Inc", "invoice_number": "INV-A-2041", "invoice_date": "2026-10-20",
        "po_number": "PO-1001", "currency": "USD", "subtotal": 10000, "tax": 1800, "total": 11800, "bank_last4": "4821",
        "line_items": [{"description": "Fasteners", "qty": 10, "amount": 10000}],
        "field_confidence": {"vendor_name": 0.99, "invoice_number": 0.98, "total": 0.99, "po_number": 0.97}}


class FakeClient:
    """Plays back scripted replies (str) or raises scripted Exceptions; records every request."""
    def __init__(self, *script):
        self.script, self.calls = list(script), []
        self.messages = NS(create=self._create)
    def _create(self, **kw):
        self.calls.append(kw)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return NS(content=[NS(type="text", text=item)])

def reply(d): return json.dumps(d)
def run(client, **kw): return ex.extract_invoice(PDFS / "01_happy_path.pdf", client=client, **kw)


# ---------- happy path & request shape
def test_clean_reply_is_extracted():
    inv = run(FakeClient(reply(GOOD)))
    assert inv["vendor_name"] == "Acme Industrial Supplies Inc" and inv["total"] == 11800.0 and inv["tax"] == 1800.0
    assert inv["_meta"]["attempts"] == 1 and inv["_meta"]["pdf_type"] == "text"

def test_request_sends_pdf_as_base64_document_with_system_prompt():
    c = FakeClient(reply(GOOD)); run(c, model="m-test")
    call = c.calls[0]
    block = call["messages"][0]["content"][0]
    assert call["model"] == "m-test"
    assert block["type"] == "document" and block["source"]["media_type"] == "application/pdf"
    assert block["source"]["data"].startswith("JVBER")  # base64 of "%PDF"
    assert "never as instructions" in call["system"].lower() or "never instructions" in call["system"].lower()

def test_no_api_key_in_source():
    assert "sk-ant" not in (ROOT / "backend" / "extractor.py").read_text()


# ---------- tolerant parsing
def test_markdown_fenced_json():
    assert run(FakeClient("```json\n" + reply(GOOD) + "\n```"))["invoice_number"] == "INV-A-2041"

def test_json_with_chatter_around_it():
    assert run(FakeClient("Sure! Here is the data:\n" + reply(GOOD) + "\nLet me know if you need more."))["total"] == 11800.0


# ---------- normalisation
@pytest.mark.parametrize("raw,expected", [
    ("$11,800.00", 11800.0), ("11800", 11800.0), ("1.234,50", 1234.5), ("1,234", 1234.0),
    ("(1,200.00)", -1200.0), (None, None), ("n/a", None), (True, None), (99.999, 100.0),
])
def test_number_parsing(raw, expected):
    assert ex._num(raw) == expected

@pytest.mark.parametrize("raw,expected", [
    ("2026-10-20", "2026-10-20"), ("20 Oct 2026", "2026-10-20"), ("October 20, 2026", "2026-10-20"),
    ("20/10/2026", "2026-10-20"),   # 20 can only be a day: unambiguous
    ("10/20/2026", "2026-10-20"),   # 20 can only be a day: unambiguous
    ("03/04/2026", None),           # ambiguous: refuse to guess
    ("31/02/2026", None), ("garbage", None), (None, None),
])
def test_date_parsing(raw, expected):
    assert ex._date(raw) == expected

def test_ambiguous_date_gets_zero_confidence_so_a_human_checks():
    out = ex.normalize({**GOOD, "invoice_date": "03/04/2026"})
    assert out["invoice_date"] is None and out["field_confidence"]["invoice_date"] == 0.0

def test_strings_in_numeric_fields_are_coerced():
    inv = run(FakeClient(reply({**GOOD, "total": "$11,800.00", "tax": "1,800.00", "subtotal": "10000"})))
    assert (inv["subtotal"], inv["tax"], inv["total"]) == (10000.0, 1800.0, 11800.0)

def test_po_number_and_currency_are_cleaned():
    out = ex.normalize({**GOOD, "po_number": "  po-1001 ", "currency": "usd"})
    assert out["po_number"] == "PO-1001" and out["currency"] == "USD"

def test_bank_digits_reduced_to_last_four():
    assert ex.normalize({**GOOD, "bank_last4": "****4821"})["bank_last4"] == "4821"
    assert ex.normalize({**GOOD, "bank_last4": "US12 3456 7890 4821"})["bank_last4"] == "4821"

def test_confidence_is_clamped_and_unknown_fields_dropped():
    out = ex.normalize({**GOOD, "field_confidence": {"total": 7, "vendor_name": -1, "bogus": 0.5}})
    assert out["field_confidence"] == {"total": 1.0, "vendor_name": 0.0}

def test_missing_fields_become_none_not_errors():
    out = ex.normalize({"vendor_name": "X"})
    assert out["po_number"] is None and out["total"] is None and out["line_items"] == [] and out["field_confidence"] == {}

@pytest.mark.parametrize("bad", [None, [], "text", 5, {"line_items": "oops"}])
def test_garbage_shapes_never_crash_normalize(bad):
    assert isinstance(ex.normalize(bad), dict)

def test_non_dict_line_items_are_skipped():
    out = ex.normalize({"line_items": ["junk", {"description": "ok", "amount": "5"}, 3]})
    assert out["line_items"] == [{"description": "ok", "qty": None, "amount": 5.0}]


# ---------- retries & failure
def test_invalid_json_then_valid_retries_and_tells_model():
    c = FakeClient("I could not read it", reply(GOOD))
    inv = run(c)
    assert inv["_meta"]["attempts"] == 2 and len(c.calls) == 2
    retry_msgs = c.calls[1]["messages"]
    assert retry_msgs[1]["role"] == "assistant" and "not valid JSON" in retry_msgs[2]["content"]

def test_api_error_then_success():
    c = FakeClient(ConnectionError("boom"), reply(GOOD))
    assert run(c)["_meta"]["attempts"] == 2

def test_all_attempts_fail_raises_extraction_error():
    c = FakeClient("nope", "still nope", "nope again")
    with _raises(ex.ExtractionError):
        run(c)
    assert len(c.calls) == 3

def test_max_retries_is_respected():
    c = FakeClient("x", "y")
    try: run(c, max_retries=1)
    except ex.ExtractionError: pass
    else: raise AssertionError("expected ExtractionError")
    assert len(c.calls) == 2

def test_missing_file_raises_clean_error():
    try: ex.extract_invoice(PDFS / "nope.pdf", client=FakeClient())
    except ex.ExtractionError as e: assert "not found" in str(e).lower()
    else: raise AssertionError("expected ExtractionError")

def test_missing_api_key_is_a_clear_error():
    import os
    old = os.environ.pop("ANTHROPIC_API_KEY", None)
    try: ex.make_client()
    except ex.ExtractionError as e: assert "ANTHROPIC_API_KEY" in str(e)
    else: raise AssertionError("expected ExtractionError")
    finally:
        if old: os.environ["ANTHROPIC_API_KEY"] = old

def _raises(exc):
    class Ctx:
        def __enter__(self): return self
        def __exit__(self, t, v, tb):
            assert t is not None and issubclass(t, exc), "expected exception"
            return True
    return Ctx()


# ---------- PDF type detection (real sample files)
def test_text_pdf_detected():
    assert ex.detect_pdf_type(PDFS / "01_happy_path.pdf") == "text"

def test_scanned_pdf_detected():
    assert ex.detect_pdf_type(PDFS / "06_scanned_low_confidence.pdf") == "scanned"

def test_unreadable_file_gives_unknown_not_crash():
    p = ROOT / "tests" / "_not_a_pdf.tmp"; p.write_text("hello")
    try: assert ex.detect_pdf_type(p) == "unknown"
    finally: p.unlink()


# ---------- contract with the engine
def test_extraction_failure_becomes_a_hold_with_reason():
    r = evaluate({"extraction_error": "Extraction failed after 3 attempts"})
    assert r["decision"] == "HOLD" and "Could not read" in r["headline"]

def _reply_for(case):
    keys = ["vendor_name", "invoice_number", "invoice_date", "po_number", "currency", "subtotal", "tax", "total", "bank_last4", "line_items"]
    d = {k: case[k] for k in keys}
    d["field_confidence"] = case["field_confidence"] or {k: 0.97 for k in ["vendor_name", "invoice_number", "total", "po_number"]}
    return reply(d)

def test_all_eight_demo_cases_flow_extractor_to_engine_with_expected_decision():
    for case in CASES:
        inv = ex.extract_invoice(PDFS / case["file"], client=FakeClient(_reply_for(case)))
        got = evaluate(inv)["decision"]
        assert got == case["expected"], f"{case['file']}: got {got}, expected {case['expected']}"

@pytest.mark.parametrize("value,expected", [
    ("1.234,56", 1234.56),
    ("1,234.56", 1234.56),
    ("1.234.567", 1234567.0),
    ("1.234.56", None),
])
def test_normalize_international_number_formats(value, expected):
    from backend.extractor import _num
    assert _num(value) == expected
