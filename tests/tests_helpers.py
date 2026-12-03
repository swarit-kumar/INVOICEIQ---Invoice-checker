"""Small helper for UI tests: writes an ID-card-style PDF and returns its path."""
import tempfile
from pathlib import Path

def id_card():
    from reportlab.pdfgen import canvas
    p = Path(tempfile.mkdtemp()) / "College_id_card.pdf"
    c = canvas.Canvas(str(p)); c.setFont("Helvetica-Bold", 18); c.drawString(72, 750, "Delhi Institute of Technology")
    c.setFont("Helvetica", 12)
    for i, t in enumerate(["STUDENT IDENTITY CARD", "Name: Swarit Kumar", "Roll No: 21CS1042"]): c.drawString(72, 720 - 20 * i, t)
    c.save(); return str(p)
