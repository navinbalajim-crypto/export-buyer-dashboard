"""Outreach email through Gmail, with a test mode that sends nothing."""
import os
import smtplib
import time
from email.message import EmailMessage

from . import db

NEEDED = ["GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SENDER_NAME", "SENDER_COMPANY", "SENDER_ADDRESS"]
PDF = "presentation.pdf"


def missing_settings():
    return [k for k in NEEDED if not os.getenv(k)]


def daily_limit():
    return int(os.getenv("DAILY_LIMIT", "30"))


def fill(template, b):
    for key, value in {"company": b["name"], "contact": b["contact_person"] or f"{b['name']} team",
                       "city": b["city"], "product": b["product"] or "our products"}.items():
        template = template.replace("{" + key + "}", value)
    return template


def build(b, subject, body):
    msg = EmailMessage()
    msg["From"] = f"{os.getenv('SENDER_NAME', 'Your name')} <{os.getenv('GMAIL_ADDRESS', 'you@example.com')}>"
    msg["To"] = b["email"]
    msg["Subject"] = " ".join(fill(subject, b).split())
    msg.set_content(f"{fill(body, b)}\n\n--\n{os.getenv('SENDER_NAME', 'Your name')}\n"
                    f"{os.getenv('SENDER_COMPANY', 'Your company')}\n"
                    f"{os.getenv('SENDER_ADDRESS', 'Your business address')}\n\n"
                    "Not interested? Reply with STOP and we will not email you again.\n")
    pdf = db.DATA_DIR / PDF
    if pdf.exists():
        msg.add_attachment(pdf.read_bytes(), maintype="application", subtype="pdf",
                           filename="Product-presentation.pdf")
    return msg


def blocked_reason(con, b):
    if b["do_not_contact"]:
        return "Marked do not contact"
    if b["email_status"] != "valid":
        return "Email not valid"
    if con.execute("SELECT 1 FROM history WHERE email = ? AND status = 'sent'", (b["email"],)).fetchone():
        return "Already emailed"
    return ""


def send(ids, subject, body, live):
    """Send to each buyer once. With live=False, only record what would have been sent."""
    results = {"sent": 0, "test": 0, "failed": 0, "skipped": []}
    smtp = None
    try:
        for buyer_id in dict.fromkeys(ids):
            with db.connect() as con:
                b = con.execute("SELECT * FROM buyers WHERE id = ?", (buyer_id,)).fetchone()
                if not b:
                    continue
                reason = blocked_reason(con, b)
                sent_today = con.execute("SELECT count(*) FROM history WHERE status='sent' AND at >= ?",
                                         (db.now()[:10],)).fetchone()[0]
                if live and not reason and sent_today >= daily_limit():
                    reason = "Daily limit reached"
            if reason:
                results["skipped"].append({"name": b["name"], "reason": reason})
                continue
            msg, status, detail = build(b, subject, body), "test", "Test run, not sent"
            if live:
                try:
                    if smtp is None:
                        smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20)
                        smtp.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
                    elif results["sent"]:
                        time.sleep(float(os.getenv("SEND_GAP_SECONDS", "3")))
                    smtp.send_message(msg)
                    status, detail = "sent", ""
                except (smtplib.SMTPException, OSError) as err:
                    status, detail, smtp = "failed", type(err).__name__, None
            results[status] += 1
            with db.connect() as con:
                con.execute("INSERT INTO history (buyer_id,email,subject,status,detail,at) VALUES (?,?,?,?,?,?)",
                            (b["id"], b["email"], msg["Subject"], status, detail, db.now()))
            if detail == "SMTPAuthenticationError":
                break
    finally:
        if smtp:
            smtp.close()
    return results
