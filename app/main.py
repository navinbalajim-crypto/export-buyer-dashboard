"""Export buyer dashboard: web API."""
import csv
import io
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field


def load_env(path=Path(__file__).resolve().parent.parent / ".env"):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and value.strip() and not key.strip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


load_env()

from . import classify, db, emails, finder, mailer  # noqa: E402

basic = HTTPBasic(auto_error=False)


def allowed(request: Request, login: HTTPBasicCredentials | None = Depends(basic),
            x_dashboard: str = Header("")):
    password = os.getenv("DASHBOARD_PASSWORD", "")
    if password and not (login and secrets.compare_digest(login.password.encode(), password.encode())):
        raise HTTPException(401, "Password needed", {"WWW-Authenticate": "Basic"})
    # Other websites cannot add this header, so they cannot trigger actions here.
    if request.method != "GET" and x_dashboard != "1":
        raise HTTPException(403, "Request did not come from the dashboard")


app = FastAPI(title="Export buyer dashboard", dependencies=[Depends(allowed)], docs_url=None,
              redoc_url=None, openapi_url=None)


class Search(BaseModel):
    product: str = Field("Singing bowls", min_length=1, max_length=80)
    city: str = Field(min_length=1, max_length=80)
    state: str = Field("", max_length=80)
    country: str = Field("United States", max_length=80)
    group: str = "Wellness and gift shops"
    limit: int = Field(30, ge=1, le=100)


class Ids(BaseModel):
    ids: list[int] = Field(max_length=500)


class Message(Ids):
    subject: str = Field(min_length=3, max_length=150)
    body: str = Field(min_length=20, max_length=5000)
    live: bool = False


def rows(con, ids):
    marks = ",".join("?" * len(ids))
    return [dict(r) for r in con.execute(f"SELECT * FROM buyers WHERE id IN ({marks})", ids)]


def process(only_new=True):
    """Fill contacts from websites, check emails, then classify."""
    with db.connect() as con:
        todo = [dict(r) for r in con.execute(
            "SELECT * FROM buyers" + (" WHERE classified_by = ''" if only_new else ""))]
    need = [b for b in todo if b["website"] and not (b["email"] and b["phone"])]
    with ThreadPoolExecutor(12) as pool:
        for b, got in zip(need, pool.map(lambda b: finder.extract_contacts(b["website"]), need)):
            b["email"], b["phone"] = b["email"] or got["email"], b["phone"] or got["phone"]
        for b, (status, note) in zip(todo, pool.map(lambda b: emails.validate(b["email"]), todo)):
            b["email_status"], b["email_note"] = status, note
    results, warning = classify.classify(todo)
    duplicates = 0
    with db.connect() as con:
        for b in todo:
            other = b["email"] and con.execute("SELECT id FROM buyers WHERE email = ? AND id <> ?",
                                               (b["email"], b["id"])).fetchone()
            if other:  # The website showed an email we already have, so this is the same buyer.
                con.execute("DELETE FROM buyers WHERE id = ? AND id NOT IN (SELECT buyer_id FROM history)",
                            (b["id"],))
                duplicates += 1
                continue
            new = {k: b[k] for k in ("email", "phone", "email_status", "email_note")} | results[b["id"]]
            new["phone_key"] = db.phone_key(b["phone"])
            con.execute(f"UPDATE buyers SET {','.join(k + '=?' for k in new)} WHERE id = ?",
                        [*new.values(), b["id"]])
    return duplicates, warning


def add_all(found):
    count = {"added": 0, "merged": 0, "skipped": 0}
    with db.connect() as con:
        for b in found:
            count[db.save_buyer(con, b)] += 1
    duplicates, warning = process()
    count["added"] -= duplicates
    count["merged"] += duplicates
    return {**count, "warning": warning}


@app.get("/")
def home():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/api/overview")
def overview():
    with db.connect() as con:
        one = lambda sql: con.execute(sql).fetchone()[0]
        return {
            "buyers": one("SELECT count(*) FROM buyers"),
            "valid": one("SELECT count(*) FROM buyers WHERE email_status='valid'"),
            "phones": one("SELECT count(*) FROM buyers WHERE phone<>''"),
            "sent": one("SELECT count(DISTINCT email) FROM history WHERE status='sent'"),
            "types": [dict(r) for r in con.execute("SELECT buyer_type AS label, count(*) AS n FROM buyers "
                                                   "WHERE buyer_type<>'' GROUP BY 1 ORDER BY 2 DESC")],
            "groups": list(finder.SHOP_TYPES), "missing": mailer.missing_settings(),
            "gemini": bool(os.getenv("GEMINI_API_KEY")), "limit": mailer.daily_limit(),
            "pdf": (db.DATA_DIR / mailer.PDF).exists()}


@app.get("/api/buyers")
def buyers():
    with db.connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT b.*, (SELECT max(at) FROM history h WHERE h.email=b.email AND b.email<>'' "
            "AND h.status='sent') AS sent_at FROM buyers b ORDER BY fit DESC, name")]


@app.post("/api/search")
def search(s: Search):
    if s.group not in finder.SHOP_TYPES:
        raise HTTPException(422, "Unknown shop type")
    try:
        found = finder.search_map(s.city.strip(), s.state.strip(), s.country.strip(), s.group, s.limit)
    except finder.SearchError as err:
        raise HTTPException(502, str(err)) from err
    return {"found": len(found), **add_all([b | {"product": s.product} for b in found])}


@app.post("/api/import")
def import_csv(file: UploadFile):
    data = file.file.read(2_000_001)
    if len(data) > 2_000_000:
        raise HTTPException(413, "The file is larger than 2 MB")
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
        names = {"company": "name", "company name": "name", "contact": "contact_person",
                 "contact number": "phone", "phone number": "phone", "email id": "email", "url": "website"}
        found = []
        for row in reader:
            clean = {(k or "").strip().lower().replace("_", " "): v for k, v in row.items() if isinstance(v, str)}
            b = {names.get(k, k.replace(" ", "_")): v for k, v in clean.items()}
            found.append(b | {"source": b.get("source") or "CSV import"})
    except (UnicodeDecodeError, csv.Error) as err:
        raise HTTPException(422, "Save the file as CSV (UTF-8) and try again") from err
    if not any(b.get("name") for b in found):
        raise HTTPException(422, "The file needs a 'company' or 'name' column")
    return {"found": len(found), **add_all(found[:500])}


@app.get("/api/export")
def export_csv():
    cols = db.FIELDS + ["email_status", "buyer_kind", "buyer_type", "fit", "reason", "classified_by"]
    # A leading = + - @ would run as a formula in Excel. Real phone numbers are left alone.
    safe = lambda v: "'" + v if (isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t")
                                 and not re.fullmatch(r"\+?[\d\s().-]+", v)) else v
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(cols)
    writer.writerows([safe(b[c]) for c in cols] for b in buyers())
    return Response("\ufeff" + out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=buyers.csv"})


@app.post("/api/do-not-contact")
def do_not_contact(body: Ids):
    with db.connect() as con:
        con.executemany("UPDATE buyers SET do_not_contact = 1 WHERE id = ?", [(i,) for i in body.ids])
    return {"updated": len(body.ids)}


@app.post("/api/presentation")
def presentation(file: UploadFile):
    data = file.file.read(8_000_001)
    if len(data) > 8_000_000 or not data.startswith(b"%PDF-"):
        raise HTTPException(422, "Choose a PDF smaller than 8 MB")
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    (db.DATA_DIR / mailer.PDF).write_bytes(data)
    return {"saved": True}


@app.post("/api/preview")
def preview(m: Message):
    with db.connect() as con:
        picked = rows(con, m.ids[:1])
    if not picked:
        raise HTTPException(422, "Select a buyer first")
    msg = mailer.build(picked[0], m.subject, m.body)
    return {"to": msg["To"], "subject": msg["Subject"], "attachment": any(msg.iter_attachments()),
            "body": msg.get_body(("plain",)).get_content()}


@app.post("/api/send")
def send(m: Message):
    if m.live and mailer.missing_settings():
        raise HTTPException(422, "Add these to .env first: " + ", ".join(mailer.missing_settings()))
    if m.live and not (db.DATA_DIR / mailer.PDF).exists():
        raise HTTPException(422, "Upload the presentation PDF first")
    return mailer.send(m.ids[:100], m.subject, m.body, m.live)


@app.get("/api/history")
def history():
    with db.connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT h.*, b.name FROM history h JOIN buyers b ON b.id=h.buyer_id ORDER BY h.id DESC LIMIT 200")]
