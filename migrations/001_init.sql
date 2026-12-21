CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    vendor_key TEXT NOT NULL,
    number_key TEXT NOT NULL,
    vendor TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    invoice_date TEXT NOT NULL CHECK(invoice_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    currency TEXT NOT NULL CHECK(currency IN ('INR','USD','EUR','GBP')),
    subtotal INTEGER NOT NULL CHECK(subtotal >= 0),
    tax INTEGER NOT NULL CHECK(tax >= 0),
    total INTEGER NOT NULL CHECK(total = subtotal + tax),
    UNIQUE(vendor_key, number_key)
);
CREATE TABLE IF NOT EXISTS scans (
    source_path TEXT PRIMARY KEY,
    source_filename TEXT NOT NULL,
    sha256 TEXT,
    raw_text TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('valid', 'duplicate', 'needs_review')),
    reason TEXT,
    invoice_id INTEGER REFERENCES invoices(id)
);
