import sqlite3
import unittest
from pathlib import Path

from importer import SCHEMA, extract, save_scan

TEXT = """Invoice: TEST-1
Vendor: Example Ltd
Date: 2026-10-01
Currency: INR
Subtotal: 100.25
Tax: 18.05
Total: 118.30
"""


class ImportTests(unittest.TestCase):
    def test_valid_fields(self):
        fields, reasons = extract(TEXT)
        self.assertEqual(reasons, [])
        self.assertEqual(fields["total"], 11830)
        self.assertEqual(fields["invoice_date"], "2026-10-01")
        _, reasons = extract(TEXT.replace("118.30", "118.31"))
        self.assertIn("subtotal + tax does not equal total", reasons)

    def test_duplicate_and_repeat(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript(SCHEMA.read_text())
            fields, reasons = extract(TEXT)
            save_scan(db, Path("a.png"), TEXT, fields, reasons)
            save_scan(db, Path("b.png"), TEXT, fields, reasons)
            save_scan(db, Path("a.png"), TEXT, fields, reasons)
            self.assertEqual(db.execute("SELECT count(*) FROM invoices").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM scans").fetchone()[0], 2)
            changed, errors = extract(TEXT.replace("118.30", "119.30").replace("100.25", "101.25"))
            result = save_scan(db, Path("c.png"), TEXT, changed, errors)
            self.assertEqual(result["status"], "needs_review")

    def test_incomplete_and_ambiguous(self):
        fields, reasons = extract(TEXT.replace("2026-10-01", "01/10/2026").replace("Tax: 18.05", "Tax: [not supplied]"))
        self.assertIsNone(fields["tax"])
        self.assertTrue(any("invoice_date" in r for r in reasons))
        self.assertTrue(any("tax: missing" in r for r in reasons))
        with sqlite3.connect(":memory:") as db:
            db.executescript(SCHEMA.read_text())
            result = save_scan(db, Path("bad.png"), "", fields, reasons)
            self.assertEqual(result["status"], "needs_review")

    def test_corroborated_date(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript(SCHEMA.read_text())
            fields, reasons = extract(TEXT)
            save_scan(db, Path("a.png"), TEXT, fields, reasons)
            copy, errors = extract(TEXT.replace("2026-10-01", "01/10/2026"))
            result = save_scan(db, Path("b.png"), "", copy, errors)
            self.assertEqual(result["status"], "duplicate")
            self.assertEqual(result["fields"]["invoice_date"], "2026-10-01")


if __name__ == "__main__":
    unittest.main()
