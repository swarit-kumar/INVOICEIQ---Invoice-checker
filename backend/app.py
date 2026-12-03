"""InvoiceIQ API (Flask). One invoice is processed at a time so the ledger stays consistent."""
import copy
import hashlib
import json
import os
import queue
import shutil
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file
from werkzeug.utils import secure_filename

import csv
import io

from backend import engine
from backend.emails import draft_email
from backend.extractor import _date, _num
from backend.db import Db
from backend.extractor import ExtractionError

ROOT = Path(__file__).resolve().parent.parent
APPROVE_CLASS = {"APPROVE", "APPROVE_WITH_FLAG"}
CORRECTABLE = {"vendor_name": "str", "invoice_number": "str", "invoice_date": "date", "po_number": "po", "currency": "currency", "bank_last4": "bank",
               "subtotal": "num", "tax": "num", "total": "num"}
TUNABLE = {"tolerance_auto_pct": (0, 100), "tolerance_hold_pct": (0, 100), "min_field_confidence": (0.01, 1)}


def default_extractor():
    if os.environ.get("INVOICEIQ_EXTRACTOR", "local") == "claude":
        from backend.extractor import extract_invoice
        return extract_invoice
    from backend.extractor_local import extract_invoice_local
    return extract_invoice_local


class State:
    def __init__(self, db, upload_dir, extractor, allow_reset):
        self.db, self.upload_dir, self.extractor, self.allow_reset = db, Path(upload_dir), extractor, allow_reset
        self.lock = threading.RLock()

    def rules(self):
        r = engine.load_rules()
        r.update(self.db.get_setting("rules_override", {}))
        return r

    def context(self):
        ctx = engine.load_context()
        ctx["ledger"] = self.db.ledger_rows()
        return ctx


# ------------------------------------------------------------------ core pipeline
def _commit_if_approved(S, run_id, inv, final):
    if final["decision"] not in APPROVE_CLASS:
        return
    res = final.get("resolved") or {}
    if res.get("vendor_id") and res.get("po_number"):
        S.db.add_ledger(res["vendor_id"], inv.get("invoice_number"), inv.get("invoice_date"),
                        res["po_number"], inv.get("total"), run_id)


def extraction_snapshot(inv):
    """Keep the first machine-read values immutable for later reviewer comparison."""
    keys = ("vendor_name", "invoice_number", "invoice_date", "po_number", "currency",
            "subtotal", "tax", "total", "bank_last4", "line_items", "field_confidence", "_meta")
    return {k: copy.deepcopy(inv.get(k)) for k in keys if k in inv}


def execute_run(S, run_id, emit=lambda e: None):
    """Extract -> decide -> persist. Emits events live. Returns (run, ran_now)."""
    with S.lock:
        run = S.db.get_run(run_id)
        if run["status"] == "done":
            return run, False
        t0, events = time.perf_counter(), []

        def push(ev):
            ev = {**ev, "t_ms": int((time.perf_counter() - t0) * 1000)}
            events.append(ev)
            emit(ev)
            return ev

        S.db.update_run(run_id, status="processing")
        push({"type": "start", "run_id": run_id, "filename": run["filename"]})
        try:
            inv = S.extractor(run["stored_path"])
        except ExtractionError as e:
            inv = {"extraction_error": str(e)}
        except Exception as e:  # never let a parser bug crash the run
            inv = {"extraction_error": f"Unexpected extraction error: {type(e).__name__}: {e}"}
        # Preserve what the machine originally read. Human corrections update the
        # active extraction but never overwrite this baseline.
        inv.setdefault("_original_extraction", extraction_snapshot(inv))
        push({"type": "extraction", "ok": "extraction_error" not in inv, "invoice": inv})

        final = None
        try:
            for ev in engine.stream(inv, S.context(), S.rules()):
                if ev["type"] == "final":
                    final = ev
                else:
                    push(ev)
        except Exception as e:  # fail safe: a human looks at it, money never moves
            final = {"type": "final", "decision": "HOLD", "headline": f"Internal error, sent to a human: {type(e).__name__}",
                     "reasons": [str(e)], "next_action": engine.NEXT_ACTION["HOLD"], "vendor_requests": [],
                     "stages": [], "resolved": {}}
        duration = int((time.perf_counter() - t0) * 1000)
        final_ev = {**final, "t_ms": duration, "run_id": run_id}
        events.append(final_ev)
        dec = final["decision"]
        S.db.update_run(
            run_id, status="done", decision=dec, headline=final["headline"], vendor_name=inv.get("vendor_name"),
            invoice_number=inv.get("invoice_number"), total=inv.get("total"), currency=inv.get("currency"),
            po_number=inv.get("po_number"), review_status="pending" if dec == "HOLD" else "none",
            extraction=inv, events=events, final=final_ev, duration_ms=duration)
        _commit_if_approved(S, run_id, inv, final)
        S.db.add_audit(run_id, "system", {"APPROVE": "auto_approved", "APPROVE_WITH_FLAG": "auto_approved_with_flag",
                                          "HOLD": "sent_to_review", "REJECT": "auto_rejected"}[dec], final["headline"])
        emit(final_ev)  # only after everything is saved, so the UI can safely fetch the run
        return S.db.get_run(run_id), True


# ------------------------------------------------------------------ helpers
def sse(ev):
    return f"event: {ev['type']}\ndata: {json.dumps(ev, default=str)}\n\n"


def clean_field(k, v):
    """(value, error). Empty clears the field; anything invalid is refused rather than guessed."""
    if v is None or str(v).strip() == "":
        return None, None
    kind, v = CORRECTABLE[k], str(v).strip()
    if kind == "num":
        n = _num(v)
        return (n, None) if n is not None else (None, f"'{k}' must be a number")
    if kind == "date":
        d = _date(v)
        return (d, None) if d else (None, "invoice_date must be a clear date such as 2026-10-20")
    if kind == "po":
        return v.upper(), None
    if kind == "bank":
        digits = "".join(ch for ch in v if ch.isdigit())[-4:]
        return (digits, None) if len(digits) == 4 else (None, "bank_last4 needs at least 4 digits")
    if kind == "currency":
        code = v.upper()
        return (code, None) if len(code) == 3 and code.isalpha() else (None, "currency must be a three-letter ISO code such as USD or INR")
    return v, None


def rerun(S, run, inv2, reviewer, action, note, data):
    """Re-evaluate a reviewed invoice with the SAME rules, then save the outcome and audit it."""
    # Older database records may not have a baseline; create it before the first edit.
    inv2.setdefault("_original_extraction", (run.get("extraction") or {}).get("_original_extraction")
                    or extraction_snapshot(run.get("extraction") or {}))
    new = engine.evaluate(inv2, S.context(), S.rules())
    new_ev = {**new, "type": "final", "run_id": run["id"]}
    status = {"APPROVE": "approved", "APPROVE_WITH_FLAG": "approved", "REJECT": "rejected"}.get(new["decision"], "pending")
    events = (run["events"] or []) + [{"type": "rerun", "by": reviewer, "action": action, "po_number": inv2.get("po_number"),
                                       "decision": new["decision"], "stages": new["stages"], "headline": new["headline"]}]
    S.db.update_run(run["id"], extraction=inv2, po_number=inv2.get("po_number"), vendor_name=inv2.get("vendor_name"),
                    invoice_number=inv2.get("invoice_number"), total=inv2.get("total"), decision=new["decision"],
                    headline=new["headline"], final=new_ev, events=events, review_status=status)
    _commit_if_approved(S, run["id"], inv2, new)
    S.db.add_audit(run["id"], reviewer, action, note, {**data, "before": run["decision"], "after": new["decision"]})


def csv_safe(v):
    """Stop spreadsheet formula injection from text that came out of a vendor's PDF."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def err(msg, code=400):
    return jsonify({"error": msg}), code


def public_run(run, detail=False):
    inv = run.get("extraction") or {}
    out = {k: run[k] for k in ("id", "created_at", "filename", "status", "decision", "headline", "vendor_name",
                               "invoice_number", "total", "currency", "po_number", "review_status", "duration_ms", "source")}
    out["method"] = (inv.get("_meta") or {}).get("method")
    out["file_url"] = f"/api/runs/{run['id']}/file"
    if detail:
        out.update(extraction=inv, events=run.get("events"), final=run.get("final"))
    return out


def create_app(db_path=None, upload_dir=None, extractor=None, max_upload_mb=10, allow_reset=True):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = int(max_upload_mb * 1024 * 1024)
    upload_dir = Path(upload_dir or ROOT / "uploads")
    upload_dir.mkdir(parents=True, exist_ok=True)
    S = State(Db(db_path or ROOT / "invoiceiq.db"), upload_dir, extractor or default_extractor(), allow_reset)
    app.S = S
    db = S.db

    @app.errorhandler(404)
    def _404(e): return err("Not found", 404)

    @app.errorhandler(405)
    def _405(e): return err("Method not allowed", 405)

    @app.errorhandler(413)
    def _413(e): return err(f"File too large (limit {max_upload_mb} MB)", 413)

    # ---- misc
    @app.get("/")
    def index():
        page = ROOT / "frontend" / "index.html"
        if page.exists():
            return send_file(page)
        return "<h1>InvoiceIQ backend is running</h1><p>UI arrives in step 5. Try <a href='/api/health'>/api/health</a>.</p>"

    @app.get("/api/health")
    def health():
        return jsonify({"ok": True, "extractor": getattr(S.extractor, "__name__", "custom")})

    @app.get("/api/samples")
    def samples():
        return jsonify(json.loads((ROOT / "data" / "samples.json").read_text()))

    @app.get("/api/pos")
    def pos():
        ctx, out = S.context(), []
        for p in ctx["pos"].values():
            billed = engine.billed_to_date(ctx, p["po_number"])
            out.append({**p, "billed": billed, "remaining": round(p["amount"] - billed, 2),
                        "vendor_name": next((v["name"] for v in ctx["vendors"] if v["id"] == p["vendor_id"]), None)})
        return jsonify(out)

    @app.get("/api/ledger")
    def ledger():
        return jsonify(db.ledger_rows())

    @app.get("/api/stats")
    def stats():
        return jsonify(db.stats())

    # ---- rules (the buyer can tune these live)
    @app.get("/api/rules")
    def get_rules():
        return jsonify({"effective": S.rules(), "defaults": engine.load_rules(), "tunable": list(TUNABLE)})

    @app.put("/api/rules")
    def put_rules():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body:
            return err("Send a JSON object of rule values")
        cur = S.rules()
        new = {}
        for k, v in body.items():
            if k not in TUNABLE:
                return err(f"'{k}' is not a tunable rule")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not (TUNABLE[k][0] <= v <= TUNABLE[k][1]):
                return err(f"'{k}' must be a number between {TUNABLE[k][0]} and {TUNABLE[k][1]}")
            new[k] = float(v)
        merged = {**cur, **new}
        if merged["tolerance_auto_pct"] > merged["tolerance_hold_pct"]:
            return err("tolerance_auto_pct cannot be larger than tolerance_hold_pct")
        db.set_setting("rules_override", {k: merged[k] for k in TUNABLE})
        return jsonify({"effective": S.rules()})

    # ---- creating runs
    def _new_run(filename, data, source="upload"):
        stored = S.upload_dir / f"{uuid.uuid4().hex[:10]}_{filename}"
        stored.write_bytes(data)
        return db.create_run(filename, stored, hashlib.sha256(data).hexdigest(), source)

    @app.post("/api/runs")
    def upload():
        files = request.files.getlist("file") + request.files.getlist("files")
        if not files:
            return err("No file received. Send one or more PDFs in the 'file' field.")
        runs, rejected = [], []
        for f in files:
            name = secure_filename(f.filename or "") or "invoice.pdf"
            data = f.read()
            if not name.lower().endswith(".pdf"):
                rejected.append({"filename": name, "reason": "Only PDF files are accepted"})
            elif not data:
                rejected.append({"filename": name, "reason": "File is empty"})
            elif b"%PDF" not in data[:1024]:
                rejected.append({"filename": name, "reason": "File is not a valid PDF"})
            else:
                runs.append({"id": _new_run(name, data), "filename": name})
        if not runs:
            return jsonify({"error": rejected[0]["reason"], "rejected": rejected}), 400
        return jsonify({"runs": runs, "rejected": rejected}), 201

    @app.post("/api/samples/<name>/run")
    def run_sample(name):
        known = {s["file"] for s in json.loads((ROOT / "data" / "samples.json").read_text())}
        if name not in known:
            return err("Unknown sample", 404)
        rid = _new_run(name, (ROOT / "sample_invoices" / name).read_bytes(), "sample")
        return jsonify({"runs": [{"id": rid, "filename": name}], "rejected": []}), 201

    # ---- running + streaming
    @app.post("/api/runs/<int:run_id>/process")
    def process_sync(run_id):
        if not db.get_run(run_id):
            return err("Run not found", 404)
        run, _ = execute_run(S, run_id)
        return jsonify(public_run(run, detail=True))

    @app.get("/api/runs/<int:run_id>/stream")
    def stream(run_id):
        if not db.get_run(run_id):
            return err("Run not found", 404)
        try:
            delay = max(0.0, min(float(request.args.get("delay", 0)), 2.0))
        except ValueError:
            delay = 0.0
        q = queue.Queue()

        def worker():  # runs to completion even if the browser disconnects
            try:
                run, ran = execute_run(S, run_id, emit=q.put)
                if not ran:
                    for ev in run["events"] or []:
                        q.put(ev)
            except Exception as e:
                q.put({"type": "error", "message": f"{type(e).__name__}: {e}"})
            q.put(None)

        threading.Thread(target=worker, daemon=True).start()

        def gen():
            while True:
                ev = q.get()
                if ev is None:
                    yield sse({"type": "end"})
                    return
                yield sse(ev)
                if delay and ev["type"] in ("extraction", "stage"):
                    time.sleep(delay)  # cosmetic pacing only; stages already ran for real

        return Response(gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- reading history
    @app.get("/api/runs")
    def list_runs():
        rows = db.list_runs(request.args.get("decision"), request.args.get("review"), request.args.get("limit", 200))
        return jsonify([public_run(r) for r in rows])

    @app.get("/api/review")
    def review_queue():
        return jsonify([public_run(r) for r in db.list_runs("HOLD", "pending")])

    @app.get("/api/runs/<int:run_id>")
    def run_detail(run_id):
        run = db.get_run(run_id)
        if not run:
            return err("Run not found", 404)
        return jsonify({**public_run(run, detail=True), "audit": db.audits(run_id)})

    @app.get("/api/runs/<int:run_id>/file")
    def run_file(run_id):
        run = db.get_run(run_id)
        if not run or not Path(run["stored_path"]).exists():
            return err("File not found", 404)
        return send_file(run["stored_path"], mimetype="application/pdf")

    @app.get("/api/runs/<int:run_id>/email")
    def run_email(run_id):
        run = db.get_run(run_id)
        if not run or run["status"] != "done":
            return err("Run not found", 404)
        d = draft_email(run)
        return jsonify(d) if d else err("No email is needed: this invoice was approved", 409)

    @app.get("/api/runs/<int:run_id>/report")
    def run_report(run_id):
        run = db.get_run(run_id)
        if not run:
            return err("Run not found", 404)
        rec = {**public_run(run, detail=True), "audit": db.audits(run_id), "email_draft": draft_email(run) if run["status"] == "done" else None}
        return Response(json.dumps(rec, indent=2, default=str), mimetype="application/json",
                        headers={"Content-Disposition": f"attachment; filename=invoice-run-{run_id}.json"})

    @app.get("/api/export.csv")
    def export_csv():
        cols = ["id", "created_at", "filename", "status", "decision", "review_status", "vendor_name", "invoice_number",
                "total", "currency", "po_number", "headline", "duration_ms"]
        out = io.StringIO(); w = csv.writer(out); w.writerow(cols)
        for r in db.list_runs(limit=100000)[::-1]:
            w.writerow([csv_safe(r.get(c)) if c != "total" else r.get(c) for c in cols])
        return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=invoiceiq-runs.csv"})

    # ---- human in the loop
    @app.post("/api/runs/<int:run_id>/review")
    def review(run_id):
        body = request.get_json(silent=True) or {}
        action = body.get("action")
        reviewer = str(body.get("reviewer") or "reviewer").strip()[:60]
        note = str(body.get("note") or "").strip()
        with S.lock:
            run = db.get_run(run_id)
            if not run:
                return err("Run not found", 404)
            if run["status"] != "done" or run["decision"] != "HOLD" or run["review_status"] != "pending":
                return err("Only a run that is on HOLD and awaiting review can be reviewed", 409)
            inv, final = run["extraction"], run["final"]
            res = final.get("resolved") or {}
            if action not in ("approve", "reject", "assign_po", "correct", "confirm"):
                return err("action must be approve, reject, assign_po, correct or confirm")
            if action in ("approve", "reject", "correct", "confirm") and not note:
                return err("A note is required so the audit trail explains the decision")

            if action == "reject":
                db.update_run(run_id, review_status="rejected")
                db.add_audit(run_id, reviewer, "human_rejected", note)

            elif action == "approve":
                # Re-run the rules against the latest ledger/master data. A human
                # may sign off a reviewable hold (e.g. <=10% PO tolerance), but
                # cannot override missing data, arithmetic/duplicate/vendor/PO/
                # currency failures, or a PO over the configured hard limit.
                latest = engine.evaluate(inv, S.context(), S.rules())
                stages = {x["stage"]: x for x in latest["stages"]}
                required_pass = ("Completeness", "Extraction confidence", "Arithmetic", "Duplicate check", "PO match", "Currency check")
                for name in required_pass:
                    st = stages.get(name)
                    if st and st["status"] not in ("pass", "skip"):
                        if name == "PO match":
                            return err("No confirmed PO is linked. Assign a PO and re-run the rules before approval.")
                        return err(f"Approval blocked: {name} must pass before approval. {st['summary']}")
                vendor_stage = stages.get("Vendor check", {})
                if vendor_stage.get("status") == "fail":
                    return err("Approval blocked: vendor is not approved or active.", 409)
                if vendor_stage.get("details", {}).get("fraud_signal") and body.get("bank_callback_verified") is not True:
                    return err("Approval blocked: verify changed bank details by callback to a previously known number and set bank_callback_verified=true.", 409)
                po_stage = stages.get("PO balance & tolerance", {})
                if po_stage.get("status") == "fail":
                    return err("Approval blocked: the PO hard tolerance limit has been exceeded. Obtain a formally amended PO and reprocess; this action cannot override the limit.", 409)
                if latest["decision"] == "REJECT":
                    return err("Approval blocked by a rejection rule: " + latest["headline"], 409)

                # Record the reviewer sign-off as an explicit flagged approval;
                # preserve the original validation stages and explanation.
                manual_final = dict(latest)
                manual_final["decision"] = "APPROVE_WITH_FLAG"
                manual_final["headline"] = "Human-approved after documented review: " + latest["headline"]
                manual_final["reasons"] = list(latest.get("reasons", [])) + [f"Human approval by {reviewer}: {note}"]
                manual_final["type"] = "final"
                manual_final["run_id"] = run_id
                manual_final["stages"] = list(latest["stages"]) + [{"stage": "Human review", "status": "pass",
                    "summary": "Reviewer signed off after checking the supporting evidence.",
                    "details": {"reviewer": reviewer, "note": note, "bank_callback_verified": body.get("bank_callback_verified") is True}}]
                db.update_run(run_id, decision="APPROVE_WITH_FLAG", headline=manual_final["headline"], final=manual_final,
                              review_status="approved", events=(run.get("events") or []) + [{"type": "human_approval", "by": reviewer, "note": note}])
                _commit_if_approved(S, run_id, inv, manual_final)
                db.add_audit(run_id, reviewer, "human_approved", note,
                             {"revalidated": True, "previous_decision": run["decision"],
                              "bank_callback_verified": body.get("bank_callback_verified") is True})

            elif action == "confirm":  # the reviewer checked the PDF and vouches for values the extractor was unsure about
                names = body.get("fields")
                if not isinstance(names, list) or not names:
                    return err("Send the field names you checked in 'fields'")
                inv2 = copy.deepcopy(inv)
                for k in names:
                    if k not in CORRECTABLE:
                        return err(f"'{k}' cannot be confirmed")
                    if inv2.get(k) is None:
                        return err(f"'{k}' is empty; type the value in instead of confirming it")
                    inv2.setdefault("field_confidence", {})[k] = 1.0
                rerun(S, run, inv2, reviewer, "fields_confirmed", note, {"confirmed": names})

            elif action == "correct":  # the reviewer fixes what the extractor got wrong, then the SAME rules re-run
                fields = body.get("fields")
                if not isinstance(fields, dict) or not fields:
                    return err("Send the corrected values in 'fields'")
                inv2, changes = copy.deepcopy(inv), {}
                inv2.pop("extraction_error", None)
                for k, v in fields.items():
                    if k not in CORRECTABLE:
                        return err(f"'{k}' cannot be corrected")
                    val, bad = clean_field(k, v)
                    if bad:
                        return err(bad)
                    if val != inv.get(k):
                        changes[k] = {"from": inv.get(k), "to": val}
                    inv2[k] = val
                    inv2.setdefault("field_confidence", {})[k] = 1.0  # human-verified
                if not changes:
                    return err("Nothing was changed")
                rerun(S, run, inv2, reviewer, "fields_corrected", note, {"changes": changes})

            else:  # assign_po
                po = str(body.get("po_number") or "").strip().upper()
                ctx = S.context()
                if po not in ctx["pos"]:
                    return err(f"PO '{po}' does not exist")
                if not res.get("vendor_id"):
                    return err("The vendor could not be identified, so a PO cannot be assigned")
                if ctx["pos"][po]["vendor_id"] != res["vendor_id"]:
                    return err(f"{po} belongs to a different vendor")
                inv2 = copy.deepcopy(inv)
                inv2["po_number"] = po
                inv2.setdefault("field_confidence", {})["po_number"] = 1.0  # human-verified
                rerun(S, run, inv2, reviewer, "po_assigned", note or f"Assigned {po}", {"po_number": po})
            return jsonify({**public_run(db.get_run(run_id), detail=True), "audit": db.audits(run_id)})

    # ---- demo reset
    @app.post("/api/reset")
    def reset():
        if not S.allow_reset:
            return err("Reset is disabled on this server", 403)
        with S.lock:
            for p in db.reset():
                try:
                    Path(p).unlink()
                except OSError:
                    pass
        return jsonify({"ok": True})

    return app


app_factory = create_app
