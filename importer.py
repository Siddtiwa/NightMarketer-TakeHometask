"""Import labelled invoice images using local Tesseract and SQLite."""
import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path

MIGRATIONS = Path(__file__).with_name("migrations")
SCHEMA = MIGRATIONS / "001_init.sql"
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


def migrate(db):
    """Apply SQL migrations in order, including the pre-migration schema."""
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
               "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    db.commit()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        version = migration.stem
        if db.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone():
            continue
        with db:
            db.execute("BEGIN")
            legacy = migration.name == "001_init.sql" and bool(
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scans'").fetchone())
            if legacy:
                db.execute("ALTER TABLE scans RENAME TO scans_legacy")
                db.execute("ALTER TABLE invoices RENAME TO invoices_legacy")
            # Migration files contain simple SQL statements.
            for statement in migration.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    db.execute(statement)
            if legacy:
                db.execute("INSERT INTO invoices(id,vendor_key,number_key,vendor,invoice_number,"
                           "invoice_date,currency,subtotal,tax,total) SELECT id,vendor_key,number_key,"
                           "vendor,invoice_number,invoice_date,currency,subtotal,tax,total FROM invoices_legacy")
                for path, name, raw, status, reason, invoice_id in db.execute(
                        "SELECT source_path,source_filename,raw_text,status,reason,invoice_id FROM scans_legacy"):
                    resolved = Path(path).resolve()
                    digest = hashlib.sha256(resolved.read_bytes()).hexdigest() if resolved.is_file() else None
                    db.execute("INSERT INTO scans(source_path,source_filename,sha256,raw_text,status,reason,invoice_id) "
                               "VALUES(?,?,?,?,?,?,?)", (str(resolved), name, digest, raw, status, reason, invoice_id))
                db.execute("DROP TABLE scans_legacy")
                db.execute("DROP TABLE invoices_legacy")
            db.execute("INSERT INTO schema_migrations(version) VALUES(?)", (version,))


def validation(fields, reasons):
    required = all(fields.get(k) is not None for k in LABELS)
    try:
        date_valid = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields.get("invoice_date") or "")
                          and date.fromisoformat(fields["invoice_date"]))
    except ValueError:
        date_valid = False
    currency_valid = fields.get("currency") in CURRENCIES
    amounts = [fields.get(k) for k in ("subtotal", "tax", "total")]
    totals_match = all(isinstance(v, int) for v in amounts) and amounts[0] + amounts[1] == amounts[2]
    checks = dict(required_fields=required, date_valid=date_valid,
                  currency_valid=currency_valid, totals_match=totals_match)
    return {"passed": all(checks.values()) and not reasons, "checks": checks}


def save_scan(db, path, raw, fields, reasons, digest=None):
    corroborate_date(db, fields, reasons)
    status, invoice_id = "needs_review", None
    source_path = str(path.resolve())
    if not reasons:
        identity = (key(fields["vendor"]), key(fields["invoice_number"]))
        payload = tuple(fields[k] for k in
                        ("invoice_date", "currency", "subtotal", "tax", "total"))
        row = db.execute(
            "SELECT id, invoice_date, currency, subtotal, tax, total FROM invoices "
            "WHERE vendor_key=? AND number_key=?", identity).fetchone()
        if row:
            if tuple(row[1:]) == payload:
                original = db.execute("SELECT 1 FROM scans WHERE source_path=? AND status='valid' "
                                      "AND invoice_id=?", (source_path, row[0])).fetchone()
                status, invoice_id = ("valid" if original else "duplicate"), row[0]
            else:
                reasons.append("duplicate key conflicts with stored invoice")
        else:
            cur = db.execute(
                "INSERT INTO invoices(vendor_key, number_key, vendor, invoice_number, "
                "invoice_date, currency, subtotal, tax, total) VALUES(?,?,?,?,?,?,?,?,?)",
                (*identity, fields["vendor"], fields["invoice_number"], *payload))
            status, invoice_id = "valid", cur.lastrowid
    db.execute(
        "INSERT INTO scans(source_path,source_filename,sha256,raw_text,status,reason,invoice_id) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(source_path) DO UPDATE SET "
        "source_filename=excluded.source_filename, sha256=excluded.sha256, raw_text=excluded.raw_text, "
        "status=excluded.status, reason=excluded.reason, invoice_id=excluded.invoice_id",
        (source_path, path.name, digest, raw, status, "; ".join(reasons) or None, invoice_id))
    return {"source_filename": path.name, "fields": fields, "status": status,
            "review_reasons": reasons, "invoice_id": invoice_id}


def ocr_image(path):
    proc = subprocess.run(["tesseract", str(path.resolve()), "stdout", "--psm", "6"],
                          capture_output=True, text=True, timeout=60, check=True)
    return proc.stdout


def write_raw(path, raw):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            f.write(raw)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def record_error(db, path, exc, digest=None):
    reason = f"{type(exc).__name__}: {exc}"
    db.execute(
        "INSERT INTO scans(source_path,source_filename,sha256,raw_text,status,reason,invoice_id) "
        "VALUES(?,?,?,'','needs_review',?,NULL) ON CONFLICT(source_path) DO UPDATE SET "
        "status=excluded.status, reason=excluded.reason",
        (str(path.resolve()), path.name, digest, reason))
    fields = dict.fromkeys(LABELS)
    return {"source_filename": path.name, "fields": fields, "status": "needs_review",
            "review_reasons": [reason], "invoice_id": None, "processing_error": True}


def run(input_dir, output_dir, database):
    if shutil.which("tesseract") is None:
        raise RuntimeError("Tesseract not found. See README.md for installation steps.")
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "ocr"
    raw_dir.mkdir(exist_ok=True)
    results, pending = [], []
    with closing(sqlite3.connect(database)) as db, db:
        migrate(db)
        db.execute("BEGIN")
        for path in sorted(input_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".tif", ".tiff"}:
                continue
            db.execute("SAVEPOINT file_processing")
            digest = None
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                raw = ocr_image(path)
                if not raw.strip():
                    raise ValueError("OCR returned empty text")
                fields, reasons = extract(raw)
                pending.append((path, digest, raw, fields, reasons))
                db.execute("RELEASE file_processing")
            except Exception as exc:
                db.execute("ROLLBACK TO file_processing")
                db.execute("RELEASE file_processing")
                results.append(record_error(db, path, exc, digest))
        # Process unambiguous dates first so copies can be corroborated.
        for path, digest, raw, fields, reasons in sorted(pending, key=lambda item: bool(item[4])):
            db.execute("SAVEPOINT file_processing")
            try:
                result = save_scan(db, path, raw, fields, reasons, digest)
                write_raw(raw_dir / (path.name + ".txt"), raw)
                db.execute("RELEASE file_processing")
                results.append(result)
            except Exception as exc:
                db.execute("ROLLBACK TO file_processing")
                db.execute("RELEASE file_processing")
                results.append(record_error(db, path, exc, digest))
    for result in results:
        name = result["source_filename"] + ".txt"
        result["ocr_file"] = str(Path("ocr") / name) if (raw_dir / name).is_file() else None
        result["validation"] = validation(result["fields"], result["review_reasons"])
    results.sort(key=lambda r: r["source_filename"])
    (output_dir / "results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    review = [{k: r[k] for k in ("source_filename", "fields", "review_reasons")}
              for r in results if r["status"] == "needs_review"]
    (output_dir / "needs_review.json").write_text(json.dumps(review, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path, default=Path("output"))
    parser.add_argument("--database", type=Path, default=Path("invoices.sqlite3"))
    args = parser.parse_args()
    try:
        records = run(args.input, args.output, args.database)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    for record in records:
        print(record["source_filename"], record["status"])
    sys.exit(int(any(r.get("processing_error") for r in records)))
