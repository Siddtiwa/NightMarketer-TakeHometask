from contextlib import closing
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from importer import SCHEMA, extract, run, save_scan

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
        with closing(sqlite3.connect(":memory:")) as db:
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
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA.read_text())
            result = save_scan(db, Path("bad.png"), "", fields, reasons)
            self.assertEqual(result["status"], "needs_review")

    def test_corroborated_date(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA.read_text())
            fields, reasons = extract(TEXT)
            save_scan(db, Path("a.png"), TEXT, fields, reasons)
            copy, errors = extract(TEXT.replace("2026-10-01", "01/10/2026"))
            result = save_scan(db, Path("b.png"), "", copy, errors)
            self.assertEqual(result["status"], "duplicate")
            self.assertEqual(result["fields"]["invoice_date"], "2026-10-01")


# Integration tests use the committed OCR text, without invoking Tesseract.
ROOT = Path(__file__).resolve().parents[1]


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.db = self.base / "test.sqlite3"
        self.out = self.base / "output"
        self.fixtures = ROOT / "fixtures"
        self.texts = {p.name: (ROOT / "output" / "ocr" / (p.name + ".txt")).read_text()
                      for p in self.fixtures.glob("*.png")}
        self.which = patch("importer.shutil.which", return_value="/usr/bin/tesseract")
        self.which.start()
        self.addCleanup(self.which.stop)

    def execute(self, side_effect=None):
        with patch("importer.ocr_image", side_effect=side_effect or (lambda p: self.texts[p.name])):
            return run(self.fixtures, self.out, self.db)

    def scans(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT * FROM scans ORDER BY source_filename, sha256").fetchall()

    def test_repeat_and_cwd(self):
        first = self.execute()
        data = (self.out / "results.json").read_bytes()
        scans = self.scans()
        previous = Path.cwd()
        try:
            os.chdir(self.base)
            with patch.object(self, "fixtures", Path(os.path.relpath(self.fixtures, self.base.resolve()))):
                second = self.execute()
        finally:
            os.chdir(previous)
        self.assertEqual(first, second)
        self.assertEqual(data, (self.out / "results.json").read_bytes())
        self.assertEqual(scans, self.scans())
        self.assertEqual(len(scans), 4)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoices").fetchone()[0], 2)

    def test_failure_isolated_and_preserved(self):
        self.execute()
        name = "invoice-101.png"
        raw_path = self.out / "ocr" / (name + ".txt")
        before = raw_path.read_bytes()
        with closing(sqlite3.connect(self.db)) as db:
            old = db.execute("SELECT raw_text, invoice_id FROM scans WHERE source_filename=?", (name,)).fetchone()

        def fail_one(path):
            if path.name == name:
                raise RuntimeError("bad image")
            return self.texts[path.name]

        records = self.execute(fail_one)
        self.assertEqual(len(records), 4)
        self.assertTrue(next(r for r in records if r["source_filename"] == name)["processing_error"])
        self.assertEqual(raw_path.read_bytes(), before)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT raw_text, invoice_id, status, reason FROM scans WHERE source_filename=?", (name,)).fetchone()
        self.assertEqual(row[:2], old)
        self.assertEqual(row[2], "needs_review")
        self.assertIn("RuntimeError: bad image", row[3])

    def test_failure_on_first_import(self):
        def fail_one(path):
            if path.name == "invoice-102.png":
                raise OSError("unreadable")
            return self.texts[path.name]

        records = self.execute(fail_one)
        self.assertEqual(sum(r["status"] == "valid" for r in records), 1)
        self.assertTrue(next(r for r in records if r["source_filename"] == "invoice-102.png")["processing_error"])
        self.assertFalse((self.out / "ocr" / "invoice-102.png.txt").exists())
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoices").fetchone()[0], 1)

    def test_transient_failure_restores_original_status(self):
        first = self.execute()
        def fail_one(path):
            if path.name == "invoice-101.png":
                raise RuntimeError("temporary OCR failure")
            return self.texts[path.name]

        self.execute(fail_one)
        third = self.execute()
        self.assertEqual(first, third)
        statuses = {r["source_filename"]: r["status"] for r in third}
        self.assertEqual(statuses["invoice-101.png"], "valid")
        self.assertEqual(statuses["invoice-101-copy.png"], "duplicate")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoices").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM scans").fetchone()[0], 4)

    def test_portable_scan_identity(self):
        self.execute()
        before = (self.out / "results.json").read_bytes()
        scans = self.scans()
        other = self.base / "other" / "fixtures"
        shutil.copytree(self.fixtures, other)
        with patch.object(self, "fixtures", other):
            self.execute()
        self.assertEqual(before, (self.out / "results.json").read_bytes())
        self.assertEqual(scans, self.scans())
        self.assertEqual(len(self.scans()), 4)

    def test_database_contains_no_absolute_paths(self):
        self.execute()
        with closing(sqlite3.connect(self.db)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            for (table,) in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                columns = db.execute(f"PRAGMA table_info({quoted})").fetchall()
                for _, name, kind, *_ in columns:
                    if kind.upper() != "TEXT":
                        continue
                    column = '"' + name.replace('"', '""') + '"'
                    for (value,) in db.execute(f"SELECT {column} FROM {quoted}"):
                        if value is not None:
                            self.assertFalse(value.startswith("/"), (table, name))
                            self.assertIsNone(re.search(r"[A-Za-z]:[\\/]", value), (table, name))

    def test_missing_tesseract_does_not_write(self):
        with patch("importer.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "README"):
                run(self.fixtures, self.out, self.db)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
