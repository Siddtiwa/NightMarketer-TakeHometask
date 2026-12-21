"""Import labelled invoice images using local Tesseract and SQLite."""
import argparse
import json
import os
import re
import sqlite3
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")
LABELS = {
    "invoice_number": r"invoice(?:\s+(?:number|no\.?))?",
    "vendor": r"vendor",
    "invoice_date": r"(?:invoice\s+)?date",
    "currency": r"currency",
    "subtotal": r"subtotal",
    "tax": r"tax",
    "total": r"total",
}
CURRENCIES = {"INR", "USD", "EUR", "GBP"}
# Integer minor units for the supported two-decimal currencies.
def money(value):
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", value):
        raise ValueError("invalid amount")
    n = int(Decimal(value.replace(",", "")) * 100)
    if n > 10**15:
        raise ValueError("amount too large")
    return n


def extract(raw):
    fields, reasons = {}, []
    for field, label in LABELS.items():
        matches = re.findall(r"^\s*" + label + r"\s*:[ \t]*([^\r\n]*)",
                             raw, re.I | re.M)
        values = {v.strip() for v in matches if v.strip() and v.strip().lower() not in {"[not supplied]", "unknown", "n/a", "?"}}
        if len(values) != 1:
            fields[field] = None
            reasons.append(f"{field}: {'ambiguous' if values else 'missing'}")
        else:
            fields[field] = values.pop()
    if fields["invoice_date"]:
        try:
            # Only ISO dates are accepted; slash dates require human review.
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields["invoice_date"]):
                raise ValueError()
            fields["invoice_date"] = date.fromisoformat(fields["invoice_date"]).isoformat()
        except ValueError:
            reasons.append("invoice_date: invalid or ambiguous; expected YYYY-MM-DD")
    if fields["currency"]:
        fields["currency"] = fields["currency"].upper()
        if fields["currency"] not in CURRENCIES:
            reasons.append("currency: unsupported or ambiguous")
    for key in ("subtotal", "tax", "total"):
        if fields[key] is not None:
            try:
                fields[key] = money(fields[key])
            except ValueError:
                reasons.append(f"{key}: invalid amount")
                fields[key] = None
    if all(fields[k] is not None for k in ("subtotal", "tax", "total")):
        if fields["subtotal"] + fields["tax"] != fields["total"]:
            reasons.append("subtotal + tax does not equal total")
    return fields, reasons


def key(value):
    return " ".join(value.split()).casefold()


def corroborate_date(db, fields, reasons):
    """Resolve a slash date only against a matching validated invoice."""
    if reasons != ["invoice_date: invalid or ambiguous; expected YYYY-MM-DD"]:
        return
    match = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", fields["invoice_date"])
    if not match:
        return
    a, b, year = map(int, match.groups())
    candidates = set()
    for month, day in ((a, b), (b, a)):
        try:
            candidates.add(date(year, month, day).isoformat())
        except ValueError:
            pass
    row = db.execute(
        "SELECT invoice_date, currency, subtotal, tax, total FROM invoices "
        "WHERE vendor_key=? AND number_key=?",
        (key(fields["vendor"]), key(fields["invoice_number"]))).fetchone()
    if row and row[0] in candidates and tuple(row[1:]) == tuple(
            fields[k] for k in ("currency", "subtotal", "tax", "total")):
        fields["invoice_date"] = row[0]
        reasons.clear()


def save_scan(db, path, raw, fields, reasons):
    corroborate_date(db, fields, reasons)
    status, invoice_id = "needs_review", None
    if not reasons:
        identity = (key(fields["vendor"]), key(fields["invoice_number"]))
        payload = tuple(fields[k] for k in
                        ("invoice_date", "currency", "subtotal", "tax", "total"))
        row = db.execute(
            "SELECT id, invoice_date, currency, subtotal, tax, total FROM invoices "
            "WHERE vendor_key=? AND number_key=?", identity).fetchone()
        if row:
            if tuple(row[1:]) == payload:
                status, invoice_id = "duplicate", row[0]
            else:
                reasons.append("duplicate key conflicts with stored invoice")
        else:
            cur = db.execute(
                "INSERT INTO invoices(vendor_key, number_key, vendor, invoice_number, "
                "invoice_date, currency, subtotal, tax, total) VALUES(?,?,?,?,?,?,?,?,?)",
                (*identity, fields["vendor"], fields["invoice_number"], *payload))
            status, invoice_id = "valid", cur.lastrowid
    db.execute(
        "INSERT INTO scans VALUES(?,?,?,?,?,?) ON CONFLICT(source_path) DO UPDATE SET "
        "source_filename=excluded.source_filename, raw_text=excluded.raw_text, "
        "status=excluded.status, reason=excluded.reason, invoice_id=excluded.invoice_id",
        (os.path.relpath(path.resolve()), path.name, raw, status, "; ".join(reasons) or None, invoice_id))
    return {"source_filename": path.name, "fields": fields, "status": status,
            "review_reasons": reasons, "invoice_id": invoice_id}


def run(input_dir, output_dir, database):
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "ocr"
    raw_dir.mkdir(exist_ok=True)
    results = []
    with sqlite3.connect(database) as db:
        db.executescript(SCHEMA.read_text())
        pending = []
        for path in sorted(input_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".tif", ".tiff"}:
                continue
            raw, fields, reasons = "", {}, []
            try:
                proc = subprocess.run(
                    ["tesseract", str(path.resolve()), "stdout", "--psm", "6"],
                    capture_output=True, text=True, timeout=60, check=True)
                raw = proc.stdout
                fields, reasons = extract(raw)
            except (OSError, subprocess.SubprocessError) as exc:
                reasons = [f"OCR failed: {type(exc).__name__}"]
            (raw_dir / (path.name + ".txt")).write_text(raw, encoding="utf-8")
            pending.append((path, raw, fields, reasons))
        # Import unambiguous records before attempting corroboration.
        for item in sorted(pending, key=lambda x: bool(x[3])):
            results.append(save_scan(db, *item))
    (output_dir / "results.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path, default=Path("output"))
    parser.add_argument("--database", type=Path, default=Path("invoices.sqlite3"))
    args = parser.parse_args()
    for record in run(args.input, args.output, args.database):
        print(record["source_filename"], record["status"])
