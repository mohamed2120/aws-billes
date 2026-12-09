"""SQLite storage: invoice list (synced from the generator's summary CSVs),
payment status, and company groups."""
import csv
import os
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = Path(os.environ.get("DB_PATH", DATA_DIR / "billing.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    invoice_no  TEXT PRIMARY KEY,
    month       TEXT NOT NULL,             -- YYYY-MM
    client_tag  TEXT NOT NULL,
    client_name TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    file        TEXT NOT NULL,             -- relative to INVOICES_DIR
    paid        INTEGER NOT NULL DEFAULT 0,
    paid_date   TEXT,
    note        TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_inv_month  ON invoices(month);
CREATE INDEX IF NOT EXISTS ix_inv_client ON invoices(client_tag);
CREATE TABLE IF NOT EXISTS groups (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id   INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    client_tag TEXT NOT NULL,
    PRIMARY KEY (group_id, client_tag)
);
CREATE TABLE IF NOT EXISTS runs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    month      TEXT,
    trigger    TEXT,                       -- schedule | manual
    status     TEXT,                       -- ok | error
    message    TEXT
);
"""


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init():
    with connect() as con:
        con.executescript(SCHEMA)


def now():
    return datetime.now().isoformat(timespec="seconds")


def sync_from_reports(invoices_dir: Path) -> int:
    """Upsert every invoice listed in invoices/_reports/YYYY-MM/summary.csv.
    Amounts and names are refreshed; paid status, date and note are kept."""
    n = 0
    with connect() as con:
        reports = invoices_dir / "_reports"
        for summary in sorted([*reports.glob("*/summary.csv"), *reports.glob("*/other_summary.csv")]):
            month = summary.parent.name
            with open(summary, newline="") as f:
                for row in csv.DictReader(f):
                    if not row.get("invoice_no") or not row.get("file"):
                        continue  # blank line / TOTAL row
                    amount_col = next(k for k in row if k.startswith("total_"))
                    cents = int((Decimal(row[amount_col]) * 100).to_integral_value())
                    con.execute(
                        """INSERT INTO invoices (invoice_no, month, client_tag, client_name,
                                                 total_cents, file, updated_at)
                           VALUES (?,?,?,?,?,?,?)
                           ON CONFLICT(invoice_no) DO UPDATE SET
                             month=excluded.month, client_tag=excluded.client_tag,
                             client_name=excluded.client_name, total_cents=excluded.total_cents,
                             file=excluded.file, updated_at=excluded.updated_at""",
                        (row["invoice_no"], month, row["client_tag"], row["client_name"],
                         cents, row["file"], now()))
                    n += 1
    return n
