# InvoiceIQ: demo script (live interview and 5-minute video)

Before you start: `python scripts/preflight.py`, then `python run.py`, open http://127.0.0.1:5000, go to **Dashboard -> Reset demo data**.
Leave "Slow motion" ticked so the stages are easy to follow.

## The pitch in one breath (say this first, 20 s)
"AP teams open every invoice, find the PO, check the numbers and decide. InvoiceIQ does that end to end. A small amount of AI/OCR
**reads** the invoice; plain, testable rules **decide**, so every outcome is repeatable and explainable. Anything uncertain goes to a human."

## Run order (5 minutes)
| Time | Click | What to say | What they see |
|---|---|---|---|
| 0:20 | **Happy path** | Nine steps run live: read the PDF, check completeness, confidence, arithmetic, vendor, duplicate, PO match, PO balance, dates. | All green, APPROVE. Point at the PO table: PO-1001 is now fully billed. |
| 1:10 | **Split PO** | One PO billed in three parts. The engine knows 20,000 was already billed, so this 12,000 invoice pushes the PO 6.7% over. | HOLD. Open **Draft email**: it goes to the *internal approver*, not the vendor. |
| 2:00 | **Duplicate** | Same invoice resent with the number reformatted (INV7781 vs INV-7781). | REJECT as a duplicate. The email explains only the duplicate, not the side effects. |
| 2:40 | **Missing PO reference** | No PO on the invoice. It suggests PO-1004 (100%) and PO-1005 (99%) but **never auto-approves an inferred match**. | HOLD. Go to **Review queue**, assign PO-1004: the same rules re-run, APPROVE, audit trail written. |
| 3:40 | **Scanned/low-quality** | Image-only PDF, so OCR. The OCR misread tax 0.00 as 9.00 and *knew* it was unsure. | HOLD for two independent reasons: low confidence and totals not adding up. In review, fix the tax value, add a note, re-run. |
| 4:30 | **Dashboard**, set auto tolerance to 0.5, Save. Run **Near-miss** | A buyer can change policy without code. | The 1.5%-over invoice that was auto-approved is now HOLD. |

Close (4:50): "Touchless rate, audit trail, CSV export and a downloadable decision record per invoice are on the dashboard."

## Backup edge cases (if asked "what else?")
- **Changed bank details**: HOLD; the draft is *internal* and says to call the vendor on file. It never tells the sender how we verify.
- **Unapproved vendor**: REJECT with onboarding instructions.
- **Missing number and date**: HOLD; the email lists exactly what is missing.
- **Tax embedded in one total**: reconciles and approves; the reason says tax was embedded.

## Questions to expect, and honest answers
- *Why not let the LLM decide?* Money decisions must be repeatable and explainable; rules are testable. AI is only for reading messy input.
- *Is the live view real?* Yes: stages run as they stream. "Slow motion" only paces the display.
- *What breaks it?* Unusual layouts, amounts without decimals, multi-currency. Those fall to HOLD, never to a guess.
- *What next?* 3-way match with goods receipts, credit notes, multi-currency, email inbox ingestion, learning from reviewer corrections.
- *How did you test it?* Unit tests for every rule boundary, real-browser tests, and deliberately breaking the code to check the tests catch it.
