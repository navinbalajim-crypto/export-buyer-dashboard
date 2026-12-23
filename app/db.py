"""SQLite storage: buyers, email history, and duplicate prevention."""
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS buyers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    contact_person TEXT DEFAULT '', email TEXT DEFAULT '', phone TEXT DEFAULT '',
    website TEXT DEFAULT '', domain TEXT DEFAULT '', phone_key TEXT DEFAULT '',
    city TEXT DEFAULT '', state TEXT DEFAULT '', country TEXT DEFAULT '',
    category TEXT DEFAULT '', product TEXT DEFAULT '', source TEXT DEFAULT '',
    email_status TEXT DEFAULT 'missing', email_note TEXT DEFAULT '',
    buyer_kind TEXT DEFAULT '', buyer_type TEXT DEFAULT '', fit INTEGER DEFAULT 0,
    reason TEXT DEFAULT '', classified_by TEXT DEFAULT '',
    do_not_contact INTEGER DEFAULT 0, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_email ON buyers(email) WHERE email <> '';
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY, buyer_id INTEGER NOT NULL REFERENCES buyers(id),
    email TEXT NOT NULL, subject TEXT NOT NULL, status TEXT NOT NULL,
    detail TEXT DEFAULT '', at TEXT NOT NULL
);
"""
FIELDS = ["name", "contact_person", "email", "phone", "website", "city", "state",
          "country", "category", "product", "source"]
# Many businesses share these sites, so they cannot identify one buyer.
SHARED_DOMAINS = {"facebook.com", "instagram.com", "linkedin.com", "etsy.com", "yelp.com",
                  "google.com", "amazon.com", "ebay.com", "linktr.ee"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DATA_DIR / "buyers.db", timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.executescript(SCHEMA)
        with con:
            yield con
    finally:
        con.close()


def domain_of(url):
    host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower()
    host = host.removeprefix("www.")
    return "" if any(host == d or host.endswith("." + d) for d in SHARED_DOMAINS) else host


def phone_key(phone):
    digits = re.sub(r"\D", "", phone.split(";")[0])
    return digits[-10:] if len(digits) >= 10 else ""


def save_buyer(con, raw):
    """Insert a buyer, or fill the gaps in a matching one. Returns 'added', 'merged' or 'skipped'."""
    b = {f: str(raw.get(f) or "").strip()[:300] for f in FIELDS}
    b["email"] = b["email"].lower()
    if not b["name"]:
        return "skipped"
    b["domain"] = domain_of(b["website"]) if b["website"] else ""
    b["phone_key"] = phone_key(b["phone"])
    match = None
    for col in ("email", "domain", "phone_key"):
        if b[col]:
            match = con.execute(f"SELECT * FROM buyers WHERE {col} = ? LIMIT 1", (b[col],)).fetchone()
            if match:
                break
    if not match:  # Branches of one chain in the same city count as one buyer.
        match = con.execute("SELECT * FROM buyers WHERE lower(name)=lower(?) AND lower(city)=lower(?)",
                            (b["name"], b["city"])).fetchone()
    if match:
        for col, value in b.items():
            if value and not match[col]:
                con.execute(f"UPDATE OR IGNORE buyers SET {col} = ? WHERE id = ?", (value, match["id"]))
        return "merged"
    cols = list(b) + ["created_at"]
    con.execute(f"INSERT INTO buyers ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [*b.values(), now()])
    return "added"
