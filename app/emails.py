"""Email cleaning and validation."""
import re
from functools import lru_cache

import dns.exception
import dns.resolver

SYNTAX = re.compile(r"^[a-z0-9][a-z0-9._%+-]{0,63}@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}$")
JUNK = re.compile(r"\.(png|jpe?g|gif|webp|svg|css|js)$|@(example|domain|email|yourdomain|mysite)\."
                  r"|sentry|wixpress|^(no-?reply|donotreply|postmaster|abuse|privacy)@", re.I)


def is_usable(email):
    email = email.strip().lower()
    return bool(SYNTAX.match(email)) and ".." not in email and not JUNK.search(email)


def pick_email(found):
    """Choose the most useful address: buying or wholesale first, then general ones."""
    good = list(dict.fromkeys(e.strip().lower() for e in found if is_usable(e)))
    rank = lambda e: (0 if re.match(r"(buy|purchas|wholesale|import)", e)
                      else 1 if re.match(r"(info|hello|contact|sales|shop)", e) else 2)
    return min(good, key=rank, default="")


@lru_cache(maxsize=2000)
def accepts_mail(domain):
    """True or False when DNS gives a clear answer; raises when it does not."""
    try:
        records = dns.resolver.resolve(domain, "MX", lifetime=5)
        return any(str(r.exchange) != "." for r in records)
    except dns.resolver.NXDOMAIN:
        return False
    except dns.resolver.NoAnswer:
        try:
            return bool(dns.resolver.resolve(domain, "A", lifetime=5))
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return False


def validate(email):
    """Return (status, note). 'valid' means the domain takes mail, not that the inbox exists."""
    if not email:
        return "missing", ""
    if not is_usable(email):
        return "invalid", "Badly formed or a placeholder address"
    try:
        ok = accepts_mail(email.split("@")[1])
    except dns.exception.DNSException:
        return "unknown", "Could not check the domain"
    return ("valid", "Domain accepts mail") if ok else ("invalid", "Domain does not accept mail")
