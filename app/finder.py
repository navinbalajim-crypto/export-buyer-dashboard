"""Buyer discovery (OpenStreetMap) and contact extraction from company websites."""
import ipaddress
import re
import socket
import time
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from .emails import pick_email

AGENT = "buyer-finder-dashboard/1.0"
OVERPASS = "https://overpass-api.de/api/interpreter"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
# Shop types on the map that are likely to stock each kind of product.
SHOP_TYPES = {
    "Wellness and gift shops": "gift|esoteric|herbalist|houseware|interior_decoration",
    "Home decor showrooms": "interior_decoration|houseware|furniture|gift|antiques",
    "Lighting showrooms": "lighting|interior_decoration|furniture",
}
PHONE = re.compile(r"(?:\+?1[\s.-]?)?\(?\b[2-9]\d{2}\)?[\s.-]\d{3}[\s.-]\d{4}\b")


class SearchError(Exception):
    """A discovery problem that is safe to show to the user."""


def shops_from_overpass(web, box, shops, limit):
    """The full map database. Best results, but the free server is often full."""
    south, north, west, east = box
    query = (f'[out:json][timeout:20];nwr["shop"~"^({shops})$"]["name"]'
             f"({south},{west},{north},{east});out center tags {limit * 5};")
    for wait in (0, 3):
        time.sleep(wait)
        try:
            r = web.post(OVERPASS, data={"data": query}, timeout=25).raise_for_status()
            return [i.get("tags", {}) for i in r.json()["elements"]]
        except (httpx.HTTPError, ValueError, KeyError):
            continue
    return []


def shops_from_nominatim(web, place, shops):
    """Backup source: up to 40 shops of each type. Its rules allow one request a second."""
    tags = {}
    for shop in shops.split("|"):
        time.sleep(1.1)
        try:
            found = web.get(NOMINATIM, params={"q": f"[shop={shop}] {place}", "format": "jsonv2", "limit": 40,
                                               "extratags": 1, "addressdetails": 1}).raise_for_status().json()
        except (httpx.HTTPError, ValueError):
            continue
        for i in found:
            if i.get("name") and i.get("category") == "shop":
                town = (i.get("address") or {}).get("city", "")
                tags[i["osm_type"], i["osm_id"]] = {**(i.get("extratags") or {}), "name": i["name"],
                                                    "shop": i["type"], "addr:city": town}
    return list(tags.values())


def search_map(city, state, country, group, limit=60):
    """Find shops in one city. A narrow search (city, not country) gives better results."""
    place = ", ".join(p for p in (city, state, country) if p)
    with httpx.Client(headers={"User-Agent": AGENT}, timeout=15) as web:
        try:
            found = web.get(NOMINATIM, params={"q": place, "format": "json", "limit": 1}).raise_for_status().json()
        except (httpx.HTTPError, ValueError) as err:
            raise SearchError("The map service did not answer. Try again in a minute.") from err
        if not found:
            raise SearchError(f"Could not find {place} on the map. Check the spelling.")
        box = tuple(map(float, found[0]["boundingbox"]))
        if box[1] - box[0] > 2.5 or box[3] - box[2] > 2.5:
            raise SearchError("That area is too large. Search one city at a time.")
        shops = SHOP_TYPES[group]
        items = shops_from_overpass(web, box, shops, limit) or shops_from_nominatim(web, place, shops)
    if not items:
        raise SearchError("No shops found, or the map service is busy. Try again in a minute.")
    buyers = []
    for t in items:
        first = lambda *keys: next((t[k] for k in keys if t.get(k)), "")
        buyers.append({
            "name": t["name"], "email": first("email", "contact:email").split(";")[0],
            "phone": first("phone", "contact:phone"),
            "website": first("website", "contact:website", "url"),
            "city": t.get("addr:city") or city, "state": state, "country": country,
            "category": t.get("shop", "").replace("_", " "), "source": "OpenStreetMap"})
    # Shops we can actually reach come first.
    buyers.sort(key=lambda b: -(bool(b["email"]) * 4 + bool(b["website"]) * 2 + bool(b["phone"])))
    return buyers[:limit]


def is_public(url):
    """Refuse addresses on this computer or a private network."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443)
    except (OSError, ValueError):
        return False
    return all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


def fetch(web, url, stop_at):
    """Get one page, checking every redirect. Returns (final_url, text) or None."""
    for _ in range(4):
        if time.monotonic() > stop_at or not is_public(url):
            return None
        with web.stream("GET", url) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location", ""))
                continue
            if r.status_code != 200 or "text" not in r.headers.get("content-type", "text"):
                return None
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > 1_500_000 or time.monotonic() > stop_at:
                    break
            return url, body.decode(r.encoding or "utf-8", "replace")
    return None


def contacts_in(html):
    soup = BeautifulSoup(html, "html.parser")
    mails = [a["href"][7:].split("?")[0] for a in soup.select('a[href^="mailto:"]')]
    tels = [a["href"][4:] for a in soup.select('a[href^="tel:"]')]
    links = [a["href"] for a in soup.select("a[href]")
             if re.search(r"contact|about|wholesale", a["href"] + a.get_text(), re.I)]
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text(" ")
    mails += re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+\w", text)
    return mails, tels + PHONE.findall(text), links


def extract_contacts(website):
    """Read a company's home page and up to two contact pages. Obeys robots.txt."""
    start = website if "://" in website else "https://" + website
    mails, phones = [], []
    stop_at = time.monotonic() + 15
    try:
        with httpx.Client(headers={"User-Agent": AGENT}, timeout=5) as web:
            rules = RobotFileParser()
            robots = fetch(web, urljoin(start, "/robots.txt"), stop_at)
            rules.parse(robots[1].splitlines() if robots else [])
            queue, seen = [start], set()
            while queue and len(seen) < 3:
                url = queue.pop(0)
                if url in seen or not rules.can_fetch(AGENT, url):
                    continue
                seen.add(url)
                page = fetch(web, url, stop_at)
                if not page:
                    continue
                m, p, links = contacts_in(page[1])
                mails += m
                phones += p
                host = urlparse(page[0]).hostname
                queue += [u for u in (urljoin(page[0], x) for x in links)
                          if urlparse(u).hostname == host]
                if pick_email(mails) and phones:
                    break
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError):
        pass
    return {"email": pick_email(mails), "phone": phones[0].strip() if phones else ""}
