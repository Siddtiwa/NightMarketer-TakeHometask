# Local invoice importer

Runs Tesseract on each image, extracts labelled fields, validates totals, and stores
valid invoices and scan provenance in SQLite. The four supplied images are in
`fixtures/`. Sample results, raw OCR text and the SQLite database are included.

## Setup

Use Python 3.10 or newer. No third party Python packages are required.

- macOS: `brew install tesseract`
- Debian/Ubuntu: `sudo apt-get update && sudo apt-get install tesseract-ocr tesseract-ocr-eng`
- Verify installation: `tesseract --version` and `tesseract --list-langs`

From this directory:

```sh
python3 importer.py fixtures --output output --database invoices.sqlite3
python3 -m unittest discover -s tests
```

To generate a fresh independent sample without modifying the included database:

```sh
python3 importer.py fixtures --output /tmp/invoice-output --database /tmp/invoice-demo.sqlite3
```

Use a new database path if that demo database already exists. Repeating the import
against the same database updates scan entries and leaves the invoice count unchanged.

## Outputs and decisions

- `output/results.json`: extracted fields, status and review reasons per scan.
- `output/ocr/<filename>.txt`: unmodified Tesseract stdout for each image.
- `invoices.sqlite3`: invoice and scan tables, created from `schema.sql`.
- Amount fields are integer minor units (paise for INR); 120050 means INR 1200.50.
  Supported currencies are INR, USD, EUR and GBP, all with two decimal places.

The unique key is the whitespace-normalized, case-folded vendor name plus invoice
number. Invoice numbers can repeat across vendors. Matching keys must also agree
on date, currency and amounts; conflicts go to review. Each scan is tracked by
its path relative to the working directory, with raw text and an invoice reference where applicable. Moving a
file creates a new scan entry. Reimporting the same path replaces its scan
record; previously stored invoices are retained.

ISO dates are accepted. A slash date is resolved only if one interpretation
matches an existing validated invoice with the same key, currency and amounts.
Otherwise it goes to review. Unambiguous records are processed first so the
copy can be corroborated on the first import. Raw text preserves the original
date. OCR failures are recorded for review and processing continues.

## Assumptions and limitations

This parser expects English, one label and value per line, and plain decimal
amounts with optional comma thousands separators. It does not infer missing
fields, tax rates, currencies or dates. OCR errors can still produce plausible
but incorrect values. Vendor aliases and invoice number reuse by the same vendor
are not resolved automatically. The sample contains two invoices, one linked
copy and one record requiring review for a missing date and inconsistent total.

A production review screen should display the image, raw OCR and extracted
values, record the reviewer and correction history, and revalidate before
posting. Add bounded OCR retries with image preprocessing for low quality scans.
Concurrent writers and crash-safe output publication would need additional
coordination. Database writes for a batch use one transaction; output files are
written separately.

## Python/database issue

During this implementation, sorting filenames put the copy before the original.
Its slash date could not safely be interpreted alone. I changed the import to
process validated ISO dates first and then corroborate the copy against the
stored invoice. I wrote the parser and database changes for this project; no team
contribution or prior employment experience is claimed here.
