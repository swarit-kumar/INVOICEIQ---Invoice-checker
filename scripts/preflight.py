"""Run before the interview or before recording:  python scripts/preflight.py
Checks the environment, runs the tests, and does a real end-to-end smoke run on a throwaway database."""
import shutil, subprocess, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
results = []

def check(name, fn, required=True):
    try:
        msg = fn() or "ok"; results.append(("PASS", name, msg))
    except Exception as e:
        results.append(("FAIL" if required else "WARN", name, str(e)[:160]))

def py():
    assert sys.version_info >= (3, 10), f"Python {sys.version.split()[0]}; need 3.10+"; return sys.version.split()[0]
def imports():
    import flask, pdfplumber, pypdf, PIL  # noqa
    return "flask, pdfplumber, pypdf, pillow"
def ocr():
    from backend.extractor_local import _engines
    names = [n for n, _ in _engines()]
    assert names, "No OCR engine: scanned PDFs cannot be read. Fix: pip install rapidocr-onnxruntime"
    return "scanned-PDF OCR ready via " + " + ".join(names)
def samples():
    import json; n = json.loads((ROOT / "data" / "samples.json").read_text())
    missing = [s["file"] for s in n if not (ROOT / "sample_invoices" / s["file"]).exists()]
    assert not missing, f"missing sample PDFs: {missing}"; return f"{len(n)} sample invoices present"
def tests():
    try:
        import pytest  # noqa
    except ImportError:
        raise AssertionError("pytest not installed (pip install pytest)")
    r = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-x", "--ignore=tests/test_ui.py"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, "tests failed:\n" + r.stdout[-600:]
    return r.stdout.strip().splitlines()[-1]
def smoke():
    from backend.app import create_app
    d = tempfile.mkdtemp(); c = create_app(db_path=d + "/p.db", upload_dir=d + "/u").test_client()
    def go(f):
        rid = c.post(f"/api/samples/{f}/run").json["runs"][0]["id"]; return rid, c.post(f"/api/runs/{rid}/process").json
    _, a = go("01_happy_path.pdf"); assert a["decision"] == "APPROVE", a["headline"]
    _, b = go("01_happy_path.pdf"); assert b["decision"] == "REJECT", "duplicate not caught"
    rid, h = go("05_missing_po_ref.pdf"); assert h["decision"] == "HOLD"
    assert c.get(f"/api/runs/{rid}/email").json["audience"] == "vendor"
    j = c.post(f"/api/runs/{rid}/review", json={"action": "assign_po", "po_number": "PO-1004"}).json
    assert j["decision"] == "APPROVE", j
    assert c.get("/api/stats").json["total_runs"] == 3 and c.post("/api/reset").json["ok"]
    return "approve, duplicate, hold, email, assign-PO, stats, reset all work"

check("Python version", py); check("Required packages", imports); check("Sample invoices", samples)
check("OCR for scanned PDFs", ocr, required=True); check("Test suite", tests); check("End-to-end smoke run", smoke)
w = max(len(r[1]) for r in results)
for st, name, msg in results:
    print(f"[{st}] {name.ljust(w)}  {msg}")
bad = [r for r in results if r[0] == "FAIL"]
print("\n" + ("READY. Start the app with:  python run.py" if not bad else f"NOT READY: fix the {len(bad)} FAIL item(s) above."))
sys.exit(1 if bad else 0)
