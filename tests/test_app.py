import smtplib

import pytest
from fastapi.testclient import TestClient

from app import classify, db, emails, finder, mailer, main

H = {"X-Dashboard": "1"}
MSG = {"subject": "Singing bowls for {company}", "body": "Hello {contact}, we export {product} from India."}


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    for key in [*mailer.NEEDED, "GEMINI_API_KEY", "DASHBOARD_PASSWORD"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(emails, "accepts_mail", lambda d: d != "dead.com")
    monkeypatch.setattr(finder, "extract_contacts", lambda url: {"email": "", "phone": ""})
    return TestClient(main.app, headers=H)


def load(web, text):
    return web.post("/api/import", files={"file": ("a.csv", text.encode())})


ONE = "company,email id,contact number,website\nZen Shop,info@zen.com,+1 713-555-0101,https://zen.com\n"


def test_import_removes_duplicates_and_fills_gaps(web):
    r = load(web, ONE + "ZEN shop,INFO@zen.com,,\nZen Two,,,http://www.zen.com/x\nOther,,,https://o.com\n").json()
    assert (r["added"], r["merged"]) == (2, 2)
    assert load(web, ONE).json()["added"] == 0


def test_shared_sites_are_not_duplicates(web):
    assert load(web, "name,website\nA,facebook.com/a\nB,facebook.com/b\n").json()["added"] == 2


def test_email_status(web):
    load(web, "name,email\nA,a@good.com\nB,b@dead.com\nC,logo@2x.png\nD,\n")
    assert {b["name"]: b["email_status"] for b in web.get("/api/buyers").json()} == {
        "A": "valid", "B": "invalid", "C": "invalid", "D": "missing"}


def test_pick_email_prefers_wholesale():
    assert emails.pick_email(["info@a.com", "x@example.com", "wholesale@a.com"]) == "wholesale@a.com"


def test_contacts_found_in_page():
    m, p, links = finder.contacts_in('<a href="mailto:Hi@a.com?subject=x">m</a> (713) 555-0101 '
                                     '<a href="/contact">c</a><script>bad@b.com</script>')
    assert m == ["Hi@a.com"] and p == ["(713) 555-0101"] and links == ["/contact"]


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://192.168.1.1/", "file:///c:/x"])
def test_private_addresses_refused(url):
    assert not finder.is_public(url)


def test_rules_split_business_and_individual():
    base = {"category": "", "website": "", "phone": ""}
    assert classify.by_rules({**base, "name": "Sam", "email": "sam@gmail.com"})["buyer_kind"] == "individual"
    shop = classify.by_rules({**base, "name": "Lotus Yoga Store", "email": "a@l.com", "website": "l.com"})
    assert (shop["buyer_kind"], shop["buyer_type"]) == ("business", "wellness store")


def test_bad_gemini_answer_falls_back_to_rules(web, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(classify, "by_gemini", lambda *a: (_ for _ in ()).throw(ValueError()))
    assert "rules" in load(web, ONE).json()["warning"]
    assert web.get("/api/buyers").json()[0]["classified_by"] == "rules"


def test_test_mode_never_connects(web, monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: pytest.fail("connected"))
    load(web, ONE)
    assert web.post("/api/send", json={**MSG, "ids": [1]}).json()["test"] == 1
    assert web.post("/api/send", json={**MSG, "ids": [1], "live": True}).status_code == 422


def test_live_send_once_with_pdf_and_opt_out(web, monkeypatch):
    sent = []

    class Fake:
        def __init__(self, *a, **k): pass
        def login(self, *a): pass
        def send_message(self, m): sent.append(m)
        def close(self): pass
    monkeypatch.setattr(smtplib, "SMTP_SSL", Fake)
    for key in mailer.NEEDED:
        monkeypatch.setenv(key, "me@a.com")
    load(web, ONE + "Stop Co,s@stop.com,,\nDead,x@dead.com,,\n")
    web.post("/api/presentation", files={"file": ("p.pdf", b"%PDF-1.4 x")})
    stop = next(b["id"] for b in web.get("/api/buyers").json() if b["name"] == "Stop Co")
    web.post("/api/do-not-contact", json={"ids": [stop]})
    r = web.post("/api/send", json={**MSG, "ids": [1, 1, 2, 3], "live": True}).json()
    assert r["sent"] == 1 and {s["reason"] for s in r["skipped"]} == {"Marked do not contact", "Email not valid"}
    assert "STOP" in sent[0].get_body().get_content() and len(list(sent[0].iter_attachments())) == 1
    again = web.post("/api/send", json={**MSG, "ids": [1], "live": True}).json()
    assert again["sent"] == 0 and again["skipped"][0]["reason"] == "Already emailed"


def test_daily_limit(web, monkeypatch):
    class Fake:
        def __init__(self, *a, **k): pass
        def login(self, *a): pass
        def send_message(self, m): pass
        def close(self): pass
    monkeypatch.setattr(smtplib, "SMTP_SSL", Fake)
    for key in mailer.NEEDED:
        monkeypatch.setenv(key, "x")
    monkeypatch.setenv("DAILY_LIMIT", "1")
    monkeypatch.setenv("SEND_GAP_SECONDS", "0")
    load(web, "name,email\nA,a@a.com\nB,b@b.com\n")
    web.post("/api/presentation", files={"file": ("p.pdf", b"%PDF-1.4 x")})
    r = web.post("/api/send", json={**MSG, "ids": [1, 2], "live": True}).json()
    assert r["sent"] == 1 and r["skipped"][0]["reason"] == "Daily limit reached"


def test_export_blocks_formulas(web):
    load(web, "name,phone\n=HYPERLINK(1),+1 713 555 0101\n")
    text = web.get("/api/export").text
    assert "'=HYPERLINK" in text and "'+1" not in text


def test_password_and_header(web, monkeypatch):
    assert web.post("/api/send", json={}, headers={"X-Dashboard": "0"}).status_code == 403
    monkeypatch.setenv("DASHBOARD_PASSWORD", "secret")
    assert web.get("/api/buyers").status_code == 401
    assert web.get("/api/buyers", auth=("a", "secret")).status_code == 200


def test_backup_source_used_when_main_map_is_full(monkeypatch):
    shop = {"name": "Zen", "shop": "gift", "website": "https://zen.com"}
    place = [{"boundingbox": ["29", "30", "-96", "-95"]}]
    monkeypatch.setattr(finder, "shops_from_overpass", lambda *a: [])
    monkeypatch.setattr(finder, "shops_from_nominatim", lambda *a: [{"name": "No contact"}, shop])
    reply = finder.httpx.Response(200, json=place, request=finder.httpx.Request("GET", "http://x"))
    monkeypatch.setattr(finder.httpx.Client, "get", lambda *a, **k: reply)
    found = finder.search_map("Houston", "Texas", "", "Wellness and gift shops")
    assert [b["name"] for b in found] == ["Zen", "No contact"]


def test_branches_in_one_city_are_one_buyer(web):
    r = load(web, "name,phone,city\nHomeGoods,713-807-8890,Houston\nHomeGoods,713-662-3534,Houston\n"
                  "HomeGoods,214-555-0100,Dallas\n").json()
    assert (r["added"], r["merged"]) == (2, 1)
