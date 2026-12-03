"""Step 4 tests: upload validation, live streaming, persistence, ledger consistency, review actions, settings."""
import io, json, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]
import pytest
from backend.app import create_app
from backend import engine
from backend.extractor import ExtractionError

SAMPLES = ROOT / "sample_invoices"
INFO = json.loads((ROOT / "data" / "samples.json").read_text())
EXPECT = {s["file"]: s["expected"] for s in INFO}
TEXT_FILES = [s["file"] for s in INFO if "scanned" not in s["file"]]
F = {k: next(s["file"] for s in INFO if s["file"].startswith(k)) for k in ["01", "02", "03", "04", "05", "06", "07", "08", "09", "10"]}


def make_app(**kw):
    d = tempfile.mkdtemp()
    return create_app(db_path=d + "/t.db", upload_dir=d + "/up", **kw)

@pytest.fixture
def client():
    return make_app().test_client()

def run_sample(c, name):
    rid = c.post(f"/api/samples/{name}/run").json["runs"][0]["id"]
    return c.post(f"/api/runs/{rid}/process").json

def events(text):
    return [json.loads(l[6:]) for l in text.splitlines() if l.startswith("data: ")]

def upload(c, data, name="x.pdf"):
    return c.post("/api/runs", data={"file": (io.BytesIO(data), name)}, content_type="multipart/form-data")

def pdf_bytes(name="01_happy_path.pdf"):
    return (SAMPLES / name).read_bytes()

def ledger_len(c):
    return len(c.get("/api/ledger").json)

def review(c, rid, **body):
    return c.post(f"/api/runs/{rid}/review", json=body)


# ---------- basics
def test_health_index_and_samples(client):
    assert client.get("/api/health").json["ok"] is True
    assert client.get("/").status_code == 200
    s = client.get("/api/samples").json
    assert len(s) == 10 and all({"file", "label", "expected"} <= set(x) for x in s)

def test_unknown_routes_return_json_404(client):
    for url in ["/api/nope", "/api/runs/abc", "/api/runs/999", "/api/runs/999/file"]:
        r = client.get(url)
        assert r.status_code == 404 and "error" in r.json


# ---------- upload validation
def test_valid_pdf_upload_creates_queued_run(client):
    r = upload(client, pdf_bytes())
    assert r.status_code == 201
    rid = r.json["runs"][0]["id"]
    assert client.get(f"/api/runs/{rid}").json["status"] == "queued"

@pytest.mark.parametrize("data,name,msg", [
    (b"hello", "notes.txt", "Only PDF"),
    (b"just text pretending", "fake.pdf", "not a valid PDF"),
    (b"", "empty.pdf", "empty"),
])
def test_bad_uploads_rejected(client, data, name, msg):
    r = upload(client, data, name)
    assert r.status_code == 400 and msg.lower() in r.json["error"].lower()
    assert client.get("/api/runs").json == []

def test_upload_without_file_is_400(client):
    assert client.post("/api/runs").status_code == 400

def test_batch_upload_accepts_good_and_reports_bad(client):
    r = client.post("/api/runs", data={"file": [(io.BytesIO(pdf_bytes()), "a.pdf"), (io.BytesIO(b"nope"), "b.pdf")]},
                    content_type="multipart/form-data")
    assert r.status_code == 201 and len(r.json["runs"]) == 1 and r.json["rejected"][0]["filename"] == "b.pdf"

def test_path_traversal_filename_is_neutralised():
    app = make_app(); c = app.test_client()
    rid = upload(c, pdf_bytes(), "../../evil.pdf").json["runs"][0]["id"]
    stored = Path(app.S.db.get_run(rid)["stored_path"]).resolve()
    assert stored.parent == app.S.upload_dir.resolve() and ".." not in stored.name

def test_oversize_upload_is_413():
    c = make_app(max_upload_mb=0.001).test_client()
    r = upload(c, pdf_bytes())
    assert r.status_code == 413 and "too large" in r.json["error"].lower()

def test_unknown_sample_is_404(client):
    assert client.post("/api/samples/../../etc/passwd/run").status_code == 404
    assert client.post("/api/samples/nothing.pdf/run").status_code == 404

def test_internal_paths_never_leak(client):
    rid = run_sample(client, F["01"])["id"]
    assert "stored_path" not in json.dumps(client.get(f"/api/runs/{rid}").json)
    assert "stored_path" not in json.dumps(client.get("/api/runs").json)


# ---------- processing & persistence
def test_sync_process_happy_path_persists_everything(client):
    before = ledger_len(client)
    run = run_sample(client, F["01"])
    assert run["decision"] == "APPROVE" and run["status"] == "done" and run["review_status"] == "none"
    assert ledger_len(client) == before + 1
    detail = client.get(f"/api/runs/{run['id']}").json
    assert detail["extraction"]["invoice_number"] == "INV-A-2041" and len(detail["final"]["stages"]) == 9
    assert [a["action"] for a in detail["audit"]] == ["auto_approved"]

def test_processing_twice_is_idempotent(client):
    rid = client.post(f"/api/samples/{F['01']}/run").json["runs"][0]["id"]
    client.post(f"/api/runs/{rid}/process"); n = ledger_len(client)
    client.post(f"/api/runs/{rid}/process")
    assert ledger_len(client) == n and len(client.get(f"/api/runs/{rid}").json["audit"]) == 1

def test_process_unknown_run_is_404(client):
    assert client.post("/api/runs/999/process").status_code == 404

def test_second_submission_of_same_invoice_is_rejected_as_duplicate(client):
    assert run_sample(client, F["01"])["decision"] == "APPROVE"
    second = run_sample(client, F["01"])
    assert second["decision"] == "REJECT" and "duplicate" in second["headline"].lower()

def test_approved_invoice_reduces_po_remaining(client):
    run_sample(client, F["01"])
    po = next(p for p in client.get("/api/pos").json if p["po_number"] == "PO-1001")
    assert po["billed"] == 11800.0 and po["remaining"] == 0.0

@pytest.mark.parametrize("name", TEXT_FILES)
def test_every_text_sample_gets_expected_decision_through_the_api(name):
    c = make_app().test_client()  # fresh ledger per sample, so order cannot matter
    assert run_sample(c, name)["decision"] == EXPECT[name]

def test_whole_demo_sequence_in_order_on_one_ledger(client):
    for name in TEXT_FILES:
        assert run_sample(client, name)["decision"] == EXPECT[name], name

def test_scanned_sample_never_confidently_wrong(client):
    run = run_sample(client, F["06"])
    assert run["status"] == "done"
    if run["decision"] in ("APPROVE", "APPROVE_WITH_FLAG"):
        assert run["extraction"]["total"] == 2480.0 and run["extraction"]["subtotal"] == 2480.0
    else:
        assert run["decision"] == "HOLD"

def test_extraction_failure_becomes_hold_and_moves_no_money():
    def bad(path): raise ExtractionError("could not read the scan")
    c = make_app(extractor=bad).test_client(); n = ledger_len(c)
    r = run_sample(c, F["01"])
    assert r["decision"] == "HOLD" and "could not read" in r["headline"].lower() and ledger_len(c) == n

def test_unexpected_extractor_crash_is_contained():
    def boom(path): raise ValueError("parser bug")
    c = make_app(extractor=boom).test_client()
    r = run_sample(c, F["01"])
    assert r["decision"] == "HOLD" and "Unexpected" in r["headline"]

def test_engine_crash_fails_safe_to_hold():
    c = make_app().test_client(); n = ledger_len(c)
    real = engine.stream
    def broken(*a, **k):
        raise RuntimeError("engine exploded")
        yield
    engine.stream = broken
    try: r = run_sample(c, F["01"])
    finally: engine.stream = real
    assert r["decision"] == "HOLD" and "Internal error" in r["headline"] and ledger_len(c) == n


# ---------- live streaming
def test_stream_event_order_and_content(client):
    rid = client.post(f"/api/samples/{F['01']}/run").json["runs"][0]["id"]
    ev = events(client.get(f"/api/runs/{rid}/stream").data.decode())
    assert [e["type"] for e in ev] == ["start", "extraction"] + ["stage"] * 9 + ["final", "end"]
    assert ev[1]["ok"] and ev[1]["invoice"]["invoice_number"] == "INV-A-2041"
    assert ev[-2]["decision"] == "APPROVE" and ev[-1] == {"type": "end"}
    ts = [e["t_ms"] for e in ev[:-1]]
    assert ts == sorted(ts)

def test_final_event_is_sent_only_after_data_is_saved():
    app = make_app(); c = app.test_client()
    rid = c.post(f"/api/samples/{F['01']}/run").json["runs"][0]["id"]
    seen = False
    for chunk in c.get(f"/api/runs/{rid}/stream", buffered=False).response:
        if b"event: final" in chunk:
            assert app.S.db.get_run(rid)["status"] == "done"; seen = True
    assert seen

def test_closing_the_browser_mid_stream_still_completes_the_run():
    app = make_app(); c = app.test_client()
    rid = c.post(f"/api/samples/{F['01']}/run").json["runs"][0]["id"]
    resp = c.get(f"/api/runs/{rid}/stream", buffered=False)
    next(iter(resp.response)); resp.close()
    for _ in range(50):
        if app.S.db.get_run(rid)["status"] == "done": break
        time.sleep(0.1)
    assert app.S.db.get_run(rid)["status"] == "done" and app.S.db.get_run(rid)["decision"] == "APPROVE"

def test_streaming_a_finished_run_replays_without_side_effects(client):
    rid = client.post(f"/api/samples/{F['01']}/run").json["runs"][0]["id"]
    first = events(client.get(f"/api/runs/{rid}/stream").data.decode()); n = ledger_len(client)
    second = events(client.get(f"/api/runs/{rid}/stream").data.decode())
    assert [e["type"] for e in first] == [e["type"] for e in second] and ledger_len(client) == n
    assert len(client.get(f"/api/runs/{rid}").json["audit"]) == 1

@pytest.mark.parametrize("delay", ["abc", "-5", "0.01"])
def test_delay_parameter_is_forgiving(client, delay):
    rid = client.post(f"/api/samples/{F['03']}/run").json["runs"][0]["id"]
    assert client.get(f"/api/runs/{rid}/stream?delay={delay}").status_code == 200

def test_stream_unknown_run_is_404(client):
    assert client.get("/api/runs/999/stream").status_code == 404

def test_two_simultaneous_copies_of_one_invoice_approve_only_one():
    app = make_app(); c = app.test_client()
    real = app.S.context
    def slow_context():                  # read the ledger, then dawdle: forces a stale-ledger race without the lock
        ctx = real(); time.sleep(0.4); return ctx
    app.S.context = slow_context
    ids = [c.post(f"/api/samples/{F['01']}/run").json["runs"][0]["id"] for _ in range(2)]
    out = []
    def go(i): out.append(app.test_client().post(f"/api/runs/{i}/process").json["decision"])
    ts = [threading.Thread(target=go, args=(i,)) for i in ids]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(out) == ["APPROVE", "REJECT"] and ledger_len(c) == 4


# ---------- history, queue, files
def test_list_filters_and_review_queue(client):
    for k in ["01", "03", "04"]: run_sample(client, F[k])
    assert [r["decision"] for r in client.get("/api/runs?decision=HOLD").json] == ["HOLD"]
    q = client.get("/api/review").json
    assert len(q) == 1 and q[0]["decision"] == "HOLD" and q[0]["review_status"] == "pending"
    assert len(client.get("/api/runs").json) == 3

def test_original_pdf_can_be_downloaded(client):
    rid = run_sample(client, F["01"])["id"]
    r = client.get(f"/api/runs/{rid}/file")
    assert r.status_code == 200 and r.mimetype == "application/pdf" and r.data.startswith(b"%PDF")


# ---------- human review
def test_approve_requires_a_note(client):
    rid = run_sample(client, F["03"])["id"]
    r = review(client, rid, action="approve")
    assert r.status_code == 400 and "note" in r.json["error"].lower()

def test_approve_with_note_commits_ledger_and_audits(client):
    rid = run_sample(client, F["03"])["id"]; n = ledger_len(client)
    r = review(client, rid, action="approve", reviewer="Asha", note="Milestone 3 confirmed with PM; PO amendment raised")
    assert r.status_code == 200 and r.json["review_status"] == "approved" and ledger_len(client) == n + 1
    last = r.json["audit"][-1]
    assert last["action"] == "human_approved" and last["actor"] == "Asha" and "PM" in last["note"]
    assert client.get("/api/ledger").json[-1]["total"] == 12000.0

def test_bank_change_can_be_approved_only_with_a_note(client):
    rid = run_sample(client, F["07"])["id"]
    assert review(client, rid, action="approve").status_code == 400
    blocked = review(client, rid, action="approve", note="Call-back to known number confirmed new account")
    assert blocked.status_code == 409
    approved = review(client, rid, action="approve", note="Call-back to known number confirmed new account", bank_callback_verified=True)
    assert approved.status_code == 200

def test_reject_requires_note_and_moves_no_money(client):
    rid = run_sample(client, F["03"])["id"]; n = ledger_len(client)
    assert review(client, rid, action="reject").status_code == 400
    r = review(client, rid, action="reject", note="Over PO, vendor to reissue")
    assert r.json["review_status"] == "rejected" and ledger_len(client) == n

def test_cannot_review_twice_or_review_auto_decisions(client):
    hold = run_sample(client, F["03"])["id"]
    review(client, hold, action="reject", note="x")
    assert review(client, hold, action="approve", note="y").status_code == 409
    assert review(client, run_sample(client, F["01"])["id"], action="approve", note="y").status_code == 409
    assert review(client, run_sample(client, F["08"])["id"], action="approve", note="y").status_code == 409

def test_invalid_review_action_and_unknown_run(client):
    rid = run_sample(client, F["03"])["id"]
    assert review(client, rid, action="delete", note="x").status_code == 400
    assert review(client, 999, action="approve", note="x").status_code == 404
    assert client.post(f"/api/runs/{rid}/review", data="not json").status_code == 400

def test_cannot_approve_while_po_is_unresolved(client):
    rid = run_sample(client, F["05"])["id"]
    r = review(client, rid, action="approve", note="looks fine")
    assert r.status_code == 400 and "assign a po" in r.json["error"].lower()

def test_assigning_a_po_reruns_the_same_rules_and_approves(client):
    rid = run_sample(client, F["05"])["id"]; n = ledger_len(client)
    r = review(client, rid, action="assign_po", reviewer="Ravi", po_number="po-1004")  # lowercase is fine
    j = r.json
    assert r.status_code == 200 and j["decision"] == "APPROVE" and j["review_status"] == "approved"
    assert ledger_len(client) == n + 1 and client.get("/api/ledger").json[-1]["po_number"] == "PO-1004"
    a = j["audit"][-1]
    assert a["action"] == "po_assigned" and a["data"] == {"po_number": "PO-1004", "before": "HOLD", "after": "APPROVE"}
    assert j["events"][-1]["type"] == "rerun"

def test_assigned_po_is_still_subject_to_the_rules(client):
    client.put("/api/rules", json={"tolerance_auto_pct": 0.1})
    rid = run_sample(client, F["05"])["id"]
    j = review(client, rid, action="assign_po", po_number="PO-1005").json  # 2,495 vs 2,480 = 0.6% over
    assert j["decision"] == "HOLD" and j["review_status"] == "pending"

@pytest.mark.parametrize("po,msg", [("PO-1001", "different vendor"), ("PO-9999", "does not exist"), ("", "does not exist")])
def test_assign_po_validation(client, po, msg):
    rid = run_sample(client, F["05"])["id"]
    r = review(client, rid, action="assign_po", po_number=po)
    assert r.status_code == 400 and msg in r.json["error"]

def test_approving_incomplete_invoice_is_blocked():
    def noinv(path):
        return {"vendor_name": "Acme Industrial Supplies Inc", "invoice_date": "2026-10-20", "total": 100.0,
                "po_number": "PO-1001", "line_items": [], "field_confidence": {}}
    c = make_app(extractor=noinv).test_client()
    rid = run_sample(c, F["01"])["id"]
    r = review(c, rid, action="approve", note="ok")
    assert r.status_code == 400 and "missing" in r.json["error"].lower()


# ---------- dashboard stats
def test_stats_reflect_runs(client):
    for k in ["01", "02", "03", "04"]: run_sample(client, F[k])
    s = client.get("/api/stats").json
    assert s["total_runs"] == 4 and s["pending_review"] == 1 and s["touchless_rate"] == 0.5
    assert {k: v["count"] for k, v in s["by_decision"].items()} == {"APPROVE": 1, "APPROVE_WITH_FLAG": 1, "HOLD": 1, "REJECT": 1}
    assert s["avg_duration_ms"] >= 0 and any(i["stage"] == "PO balance & tolerance" for i in s["top_issues"])

def test_stats_empty(client):
    s = client.get("/api/stats").json
    assert s["total_runs"] == 0 and s["touchless_rate"] == 0.0 and s["top_issues"] == []


# ---------- live rule changes
def test_changing_tolerance_changes_the_decision_live(client):
    assert client.put("/api/rules", json={"tolerance_auto_pct": 0.5}).status_code == 200
    assert run_sample(client, F["02"])["decision"] == "HOLD"   # 1.5% over is no longer inside tolerance

@pytest.mark.parametrize("body", [
    {}, {"bogus": 1}, {"tolerance_auto_pct": "5"}, {"tolerance_auto_pct": -1}, {"tolerance_auto_pct": True},
    {"tolerance_auto_pct": 50}, {"min_field_confidence": 0}, {"min_field_confidence": 2},
])
def test_invalid_rule_changes_are_rejected(client, body):
    assert client.put("/api/rules", json=body).status_code == 400
    assert client.get("/api/rules").json["effective"] == client.get("/api/rules").json["defaults"]

def test_rule_changes_persist_across_restarts():
    d = tempfile.mkdtemp()
    a = create_app(db_path=d + "/t.db", upload_dir=d + "/up"); a.test_client().put("/api/rules", json={"tolerance_hold_pct": 20})
    b = create_app(db_path=d + "/t.db", upload_dir=d + "/up")
    assert b.test_client().get("/api/rules").json["effective"]["tolerance_hold_pct"] == 20.0


# ---------- reset
def test_reset_restores_the_demo_starting_point():
    app = make_app(); c = app.test_client()
    rid = run_sample(c, F["01"])["id"]; c.put("/api/rules", json={"tolerance_auto_pct": 5})
    path = Path(app.S.db.get_run(rid)["stored_path"]); assert path.exists()
    assert c.post("/api/reset").json["ok"]
    assert c.get("/api/runs").json == [] and ledger_len(c) == 3 and not path.exists()
    assert c.get("/api/rules").json["effective"]["tolerance_auto_pct"] == 2.0
    assert run_sample(c, F["01"])["decision"] == "APPROVE"   # same demo can be replayed

def test_reset_can_be_disabled_for_public_deployments():
    assert make_app(allow_reset=False).test_client().post("/api/reset").status_code == 403


def test_original_extraction_snapshot_survives_human_correction(client):
    rid = run_sample(client, F["09"])["id"]
    before = client.get(f"/api/runs/{rid}").json["extraction"]
    original = before.get("_original_extraction")
    assert original is not None and original.get("invoice_number") is None
    corrected = review(client, rid, action="correct", fields={"invoice_number": "INV-RESTORED-1"},
                       note="Read invoice number from the PDF header")
    assert corrected.status_code == 200
    after = corrected.json["extraction"]
    assert after["invoice_number"] == "INV-RESTORED-1"
    assert after["_original_extraction"]["invoice_number"] is None
