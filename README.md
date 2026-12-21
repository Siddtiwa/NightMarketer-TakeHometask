# Local invoice importer

Runs local Tesseract OCR, extracts labelled invoice fields, validates totals,
and stores invoices and scan provenance in SQLite. The supplied images live in
`fixtures/` and sample results are included.

## Setup

Use Python 3.10 or newer. Python dependencies are standard library only.

- macOS requires `brew install tesseract`.
- Debian/Ubuntu requires `sudo apt-get update && sudo apt-get install tesseract-ocr tesseract-ocr-eng`.
- Check installation with `tesseract --version` and `tesseract --list-langs`.

From the repository root, run

```sh
python3 importer.py fixtures --output output --database invoices.sqlite3
python3 -m unittest discover -s tests -v
```

If pytest is installed, `pytest -q` also runs the tests. Tests use fixed OCR text
and do not require Tesseract.

## Outputs and repeatability

`invoices.sqlite3` and `output/` are generated sample artifacts from running the importer on `fixtures/`. Delete and regenerate them with the run command above.

- `output/results.json` contains fields, status, review reasons, validation checks
  and the OCR file path relative to the output directory.
- `output/needs_review.json` contains only records requiring review.
- `output/ocr/<filename>.txt` contains the raw OCR text. A failed attempt preserves
  any previous text file.
- `invoices.sqlite3` contains invoices, scans and migration history.

A repeat import keeps the original scan valid and the other matching scans
marked duplicate. With unchanged inputs and OCR text, results and scan rows
remain unchanged. Scan identity is the filename and SHA-256 hash of the image
bytes. Moving the repository or image does not change this identity. The
invoice records the filename and hash of its first scan, so a successful retry
restores its original status. A changed image with the same filename creates a
separate scan entry.

Exit code 0 means all files were processed, including records needing review for
data reasons. Exit code 1 indicates an OCR or processing error or a missing
Tesseract executable. Missing Tesseract leaves the database and outputs untouched.
Per-file failures retain previous raw text and invoice links and record the
error for review.

## Database and validation

SQL migrations live in `migrations/` and are applied in filename order.
`schema_migrations` records each version and application time. The initial
migration defines the current schema. Databases created with the earlier
prototype must be regenerated from the fixtures.

The unique key is the whitespace-normalized, case-folded vendor name plus
invoice number. Matching keys must agree on date, currency and amounts.
Conflicts go to review. Money is stored in integer minor units, including paise
for INR. Supported currencies are INR, USD, EUR and GBP.

ISO dates are accepted. A slash date is resolved only if an interpretation
matches a stored validated invoice with the same key, currency and amounts.
Unambiguous records are processed first to allow corroboration on the first
import.

## Assumptions and limitations

The parser expects English labels and values on separate lines, with plain
decimal amounts and optional comma thousands separators. OCR can produce
plausible but incorrect values. Vendor aliases and invoice number reuse by the
same vendor require review. A production review screen should show the image,
OCR and extracted values, record corrections and revalidate before posting.
Bounded retries with image preprocessing could improve poor scans. Concurrent
writers and crash-safe publication of output files need additional coordination.

## Design notes

- The duplicate key combines the case-folded, whitespace-normalized vendor and invoice number.
- Money is stored as integer minor units (paise for INR), never as float.
- A slash date is accepted only when it matches a validated invoice with the same key, currency and amounts. Otherwise it goes to `needs_review`.
- Scans are keyed by filename and SHA-256. Repeat runs keep the duplicate copy linked to the same invoice.

## Python/database issue

TODO (author): one real past issue - problem, root cause, what I did myself,
what my team did, outcome.
