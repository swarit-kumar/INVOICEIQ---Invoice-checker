"""SQLite storage: runs (history), ledger (approved invoices), audit trail, settings."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JSON_COLS = {"extraction", "events", "final"}
RUN_COLS = {"status", "decision", "headline", "vendor_name", "invoice_number", "total", "currency", "po_number",
            "review_status", "extraction", "events", "final", "duration_ms"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, filename TEXT, stored_path TEXT, sha256 TEXT, source TEXT,
  status TEXT DEFAULT 'queued', decision TEXT, headline TEXT, vendor_name TEXT, invoice_number TEXT, total REAL,
  currency TEXT, po_number TEXT, review_status TEXT DEFAULT 'none', extraction TEXT, events TEXT, final TEXT,
  duration_ms INTEGER);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, vendor_id TEXT, invoice_number TEXT, invoice_date TEXT, po_number TEXT,
  total REAL, run_id INTEGER, seeded INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, at TEXT, actor TEXT, action TEXT, note TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for c in JSON_COLS:
        d[c] = json.loads(d[c]) if d.get(c) else None
    return d


class Db:
    def __init__(self, path):
        self.path = str(path)
        with self.conn() as c:
            c.executescript(SCHEMA)
        self._seed()

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def _seed(self):
        with self.conn() as c:
            if c.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0:
                for e in json.loads((ROOT / "data" / "ledger.json").read_text()):
                    c.execute("INSERT INTO ledger(vendor_id,invoice_number,invoice_date,po_number,total,seeded) VALUES(?,?,?,?,?,1)",
                              (e["vendor_id"], e["invoice_number"], e["invoice_date"], e["po_number"], e["total"]))

    # ---- runs
    def create_run(self, filename, stored_path, sha256, source="upload"):
        with self.conn() as c:
            return c.execute("INSERT INTO runs(created_at,filename,stored_path,sha256,source) VALUES(?,?,?,?,?)",
                             (now(), filename, str(stored_path), sha256, source)).lastrowid

    def get_run(self, run_id):
        with self.conn() as c:
            return _row(c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())

    def update_run(self, run_id, **fields):
        assert set(fields) <= RUN_COLS, f"unknown run column(s): {set(fields) - RUN_COLS}"
        sets = ",".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v) if k in JSON_COLS else v for k, v in fields.items()]
        with self.conn() as c:
            c.execute(f"UPDATE runs SET {sets} WHERE id=?", vals + [run_id])

    def list_runs(self, decision=None, review=None, limit=200):
        q, args = "SELECT * FROM runs WHERE 1=1", []
        if decision:
            q += " AND decision=?"; args.append(decision)
        if review:
            q += " AND review_status=?"; args.append(review)
        q += " ORDER BY id DESC LIMIT ?"; args.append(int(limit))
        with self.conn() as c:
            return [_row(r) for r in c.execute(q, args).fetchall()]

    # ---- ledger
    def ledger_rows(self):
        with self.conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT vendor_id,invoice_number,invoice_date,po_number,total,run_id FROM ledger ORDER BY id")]

    def add_ledger(self, vendor_id, invoice_number, invoice_date, po_number, total, run_id):
        with self.conn() as c:
            c.execute("INSERT INTO ledger(vendor_id,invoice_number,invoice_date,po_number,total,run_id) VALUES(?,?,?,?,?,?)",
                      (vendor_id, invoice_number, invoice_date, po_number, total, run_id))

    # ---- audit
    def add_audit(self, run_id, actor, action, note="", data=None):
        with self.conn() as c:
            c.execute("INSERT INTO audit(run_id,at,actor,action,note,data) VALUES(?,?,?,?,?,?)",
                      (run_id, now(), actor, action, note, json.dumps(data) if data is not None else None))

    def audits(self, run_id):
        with self.conn() as c:
            rows = c.execute("SELECT * FROM audit WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [{**dict(r), "data": json.loads(r["data"]) if r["data"] else None} for r in rows]

    # ---- settings
    def get_setting(self, key, default=None):
        with self.conn() as c:
            r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def set_setting(self, key, value):
        with self.conn() as c:
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))

    # ---- dashboard
    def stats(self):
        with self.conn() as c:
            by = {r["decision"]: {"count": r["n"], "amount": round(r["amt"] or 0, 2)} for r in c.execute(
                "SELECT decision, COUNT(*) n, SUM(total) amt FROM runs WHERE status='done' GROUP BY decision")}
            rv = {r["review_status"]: r["n"] for r in c.execute(
                "SELECT review_status, COUNT(*) n FROM runs WHERE status='done' GROUP BY review_status")}
            avg = c.execute("SELECT AVG(duration_ms) FROM runs WHERE status='done'").fetchone()[0]
            finals = [json.loads(r["final"]) for r in c.execute("SELECT final FROM runs WHERE status='done' AND final IS NOT NULL")]
        done = sum(v["count"] for v in by.values())
        auto = sum(by.get(k, {}).get("count", 0) for k in ("APPROVE", "APPROVE_WITH_FLAG"))
        issues = {}
        for f in finals:
            for s in f.get("stages", []):
                if s["status"] not in ("pass", "skip"):
                    issues[s["stage"]] = issues.get(s["stage"], 0) + 1
        return {"total_runs": done, "by_decision": by, "review": rv, "pending_review": rv.get("pending", 0),
                "touchless_rate": round(auto / done, 3) if done else 0.0, "avg_duration_ms": int(avg) if avg else 0,
                "top_issues": [{"stage": k, "count": v} for k, v in sorted(issues.items(), key=lambda kv: -kv[1])]}

    def reset(self):
        with self.conn() as c:
            paths = [r["stored_path"] for r in c.execute("SELECT stored_path FROM runs")]
            for t in ("runs", "audit", "ledger", "settings"):
                c.execute(f"DELETE FROM {t}")
        self._seed()
        return paths
