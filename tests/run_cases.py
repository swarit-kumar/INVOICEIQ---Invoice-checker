"""Feed every demo case through the engine and assert the expected decision."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
from backend.engine import evaluate
from test_cases import CASES

ok = True
for c in CASES:
    r = evaluate(c)
    good = r["decision"] == c["expected"]; ok &= good
    print(f"{'PASS' if good else 'FAIL'}  {c['file']:34} {r['decision']:18} (expected {c['expected']})")
    print(f"      {r['headline']}")
sys.exit(0 if ok else 1)
