# Export buyer dashboard

Finds shops abroad that may buy an Indian export product, checks their contact details, and sends each one a single introduction email. The example product is singing bowls.

## What it does

| Part | How it works |
|---|---|
| Buyer discovery | Searches one city at a time on OpenStreetMap; imports CSV leads from LinkedIn, ImportYeti or directories |
| Data extraction | Reads emails and phone numbers from company websites and follows robots.txt |
| Email validation | Checks the format, removes placeholders, and checks that the domain accepts mail |
| Classification | Gemini marks business or individual, buyer type and fit; simple rules are used without a key |
| Gmail sender | Personal message, PDF attachment, opt-out line, daily limit |
| Duplicate prevention | Matches on email, website and phone; a buyer is never emailed twice |
| History and reports | Email history, totals, filters and CSV export |

## Run it

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app
```

Open http://127.0.0.1:8000. Everything except real sending works without any keys. To turn on Gemini or Gmail, copy `.env.example` to `.env` and fill it in.

Run the tests with `.venv\Scripts\python -m pytest`.

## Limits

- OpenStreetMap does not list every shop, and many shops do not publish an email.
- "Valid" means the domain accepts mail. It does not prove the inbox exists.
- The free map service is sometimes busy, so a search may need a second try.
- LinkedIn is not scraped. Save leads by hand and import them.
- Check the marketing email rules of each country before sending.

Map data © OpenStreetMap contributors, ODbL.
