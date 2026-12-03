"""Render CASES to realistic invoice PDFs. 'scanned' style becomes an image-only, skewed, noisy PDF."""
import io, random, subprocess, tempfile, sys
from pathlib import Path
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from PIL import Image, ImageFilter

sys.path.insert(0, str(Path(__file__).parent))
from test_cases import CASES

OUT = Path(__file__).resolve().parent.parent / "sample_invoices"

def render(c, path):
    w, h = letter
    cv = canvas.Canvas(str(path), pagesize=letter)
    cv.setFillColor(colors.HexColor("#1f3a5f")); cv.setFont("Helvetica-Bold", 20)
    cv.drawString(50, h - 60, c["vendor_name"])
    cv.setFillColor(colors.black); cv.setFont("Helvetica", 9)
    cv.drawString(50, h - 76, "100 Commerce Park, Suite 12  |  accounts@vendor.example")
    cv.setFont("Helvetica-Bold", 24); cv.drawRightString(w - 50, h - 60, "INVOICE")
    cv.setFont("Helvetica", 10)
    y = h - 120
    for k, v in [("Invoice No:", c["invoice_number"]), ("Invoice Date:", c["invoice_date"]),
                 ("PO Reference:", c["po_number"]), ("Terms:", "Net 30")]:
        if v:
            cv.setFont("Helvetica-Bold", 10); cv.drawString(50, y, k)
            cv.setFont("Helvetica", 10); cv.drawString(140, y, str(v)); y -= 16
    cv.drawString(380, h - 120, "Bill To:"); cv.drawString(380, h - 136, "Meridian Manufacturing Co.")
    cv.drawString(380, h - 152, "Accounts Payable, 500 Industrial Way")
    y -= 30
    cv.setFillColor(colors.HexColor("#e8eef6")); cv.rect(50, y - 4, w - 100, 18, fill=1, stroke=0)
    cv.setFillColor(colors.black); cv.setFont("Helvetica-Bold", 10)
    cv.drawString(56, y, "Description"); cv.drawString(340, y, "Qty"); cv.drawRightString(w - 56, y, "Amount (USD)")
    cv.setFont("Helvetica", 10); y -= 22
    for li in c["line_items"]:
        cv.drawString(56, y, li["description"]); cv.drawString(340, y, str(li["qty"]))
        cv.drawRightString(w - 56, y, f"{li['amount']:,.2f}"); y -= 18
    y -= 10; cv.line(340, y + 6, w - 50, y + 6)
    emb = c["subtotal"] is None
    rows = ([] if emb else [("Subtotal", c["subtotal"]), ("Tax", c["tax"])]) + [("TOTAL DUE" + (" (incl. tax)" if emb else ""), c["total"])]
    for k, v in rows:
        cv.setFont("Helvetica-Bold" if k.startswith("TOTAL") else "Helvetica", 10)
        cv.drawString(340, y - 8, k); cv.drawRightString(w - 56, y - 8, f"{v:,.2f}"); y -= 18
    if c["bank_last4"]:
        cv.setFont("Helvetica", 9); cv.drawString(50, 110, f"Remit to: account ending ****{c['bank_last4']}  |  Wire/ACH")
    cv.drawString(50, 96, "Thank you for your business."); cv.save()

def make_scanned(path):
    random.seed(7)
    with tempfile.TemporaryDirectory() as t:
        subprocess.run(["pdftoppm", "-r", "110", "-png", "-singlefile", str(path), f"{t}/p"], check=True)
        im = Image.open(f"{t}/p.png").convert("L").rotate(1.4, fillcolor=235, expand=False)
        im = im.filter(ImageFilter.GaussianBlur(1.1))
        px = im.load()
        for _ in range(im.width * im.height // 25):
            x, y = random.randrange(im.width), random.randrange(im.height)
            px[x, y] = max(0, min(255, px[x, y] + random.randint(-70, 40)))
        im.save(path, "PDF", resolution=110)

if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for c in CASES:
        p = OUT / c["file"]; render(c, p)
        if c["style"] == "scanned": make_scanned(p)
        print("wrote", p.name)
