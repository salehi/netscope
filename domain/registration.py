"""Who registered a domain and when: RDAP first, port 43 WHOIS as the fallback."""
import asyncio
import json
import re
import time
from datetime import datetime, timezone

from .names import Name, to_unicode
from .net import LookupFailed, NotFound, fetch, whois

BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
BOOTSTRAP_TTL = 24 * 3600
RDAP_ACCEPT   = "application/rdap+json, application/json"
RDAP_TIMEOUT  = 9.0   # leaves room for the WHOIS fallback

STATUS_TEXT = {
    "active":                   "Active",
    "connect":                  "Active",
    "ok":                       "Active, no restrictions",
    "addperiod":                "Recently registered",
    "autorenewperiod":          "Recently auto-renewed",
    "renewperiod":              "Recently renewed",
    "transferperiod":           "Recently transferred",
    "inactive":                 "No nameservers set",
    "clientdeleteprohibited":   "Deletion locked by registrar",
    "clienthold":               "Suspended by registrar",
    "clientrenewprohibited":    "Renewal locked by registrar",
    "clienttransferprohibited": "Transfer locked by registrar",
    "clientupdateprohibited":   "Changes locked by registrar",
    "serverdeleteprohibited":   "Deletion locked by registry",
    "serverhold":               "Suspended by registry",
    "serverrenewprohibited":    "Renewal locked by registry",
    "servertransferprohibited": "Transfer locked by registry",
    "serverupdateprohibited":   "Changes locked by registry",
    "pendingcreate":            "Registration pending",
    "pendingdelete":            "About to be deleted",
    "pendingrenew":             "Renewal pending",
    "pendingrestore":           "Restore pending",
    "pendingtransfer":          "Transfer pending",
    "pendingupdate":            "Change pending",
    "redemptionperiod":         "Expired, can still be restored by the owner",
}


# --- Shared helpers ---

def parse_date(text) -> datetime | None:
    s = re.sub(r"\s*\(.*\)$", "", str(text or "").strip())
    s = re.sub(r"\s+(UTC|GMT|CLST|CLT|JST|KST)$", "", s).rstrip(".")
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%d-%b-%Y", "%d-%b-%Y %H:%M:%S", "%Y/%m/%d", "%Y/%m/%d %H:%M:%S", "%Y.%m.%d", "%Y.%m.%d %H:%M:%S",
                "%Y. %m. %d", "%d.%m.%Y", "%d.%m.%Y %H:%M:%S", "%d/%m/%Y", "%d/%m/%Y %H:%M:%S", "%Y%m%d", "%B %d %Y",
                "%d %B %Y", "%d %b %Y", "%a %b %d %Y", "%a %b %d %H:%M:%S %Y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _iso(text):
    d = parse_date(text)
    return d.isoformat() if d else None


def describe_status(raw: str) -> dict:
    code = re.sub(r"\s*\(?https?://\S*", "", raw).strip()
    key = re.sub(r"[^a-z]", "", code.lower())
    return {"code": code, "text": STATUS_TEXT.get(key, code[:1].upper() + code[1:])}


def empty_record() -> dict:
    return {
        "source": None, "source_server": None,
        "registrar": None, "registrar_iana_id": None, "registrar_url": None,
        "abuse_email": None, "abuse_phone": None,
        "created": None, "updated": None, "expires": None,
        "statuses": [], "nameservers": [], "dnssec_signed": None,
        "registrant": {}, "raw": None,
    }


# --- RDAP ---

_bootstrap: tuple[float, dict] = (0.0, {})


async def rdap_base(zone: str) -> str | None:
    """IANA's public list of registry servers, kept in memory for a day."""
    global _bootstrap
    if not _bootstrap[1] or time.monotonic() - _bootstrap[0] > BOOTSTRAP_TTL:
        r = await fetch(BOOTSTRAP_URL, "application/json")
        try:
            servers = {
                tld.lower(): sorted(urls, key=lambda u: not u.startswith("https:"))[0]
                for tlds, urls in json.loads(r.body)["services"] if urls for tld in tlds
            }
        except (ValueError, KeyError, TypeError):
            raise LookupFailed("IANA's registry list could not be read")
        _bootstrap = (time.monotonic(), servers)
    labels = zone.split(".")
    for i in range(1, len(labels)):
        if base := _bootstrap[1].get(".".join(labels[i:])):
            return base.rstrip("/") + "/"
    return None


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _vcard(entity: dict) -> dict:
    card = entity.get("vcardArray")
    out = {}
    if not (isinstance(card, list) and len(card) > 1 and isinstance(card[1], list)):
        return out
    for item in card[1]:
        if not (isinstance(item, list) and len(item) >= 4 and isinstance(item[0], str)):
            continue
        key, params, value = item[0].lower(), item[1] if isinstance(item[1], dict) else {}, item[3]
        if key == "adr":
            if isinstance(value, list) and len(value) >= 7:
                flat = [", ".join(map(str, v)) if isinstance(v, list) else str(v or "") for v in value]
                out["city"], out["state"], out["country"] = flat[3], flat[4], flat[6] or str(params.get("cc") or "")
            continue
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v)
        if key == "tel":
            value = str(value).removeprefix("tel:")
        if value and key in ("fn", "org", "email", "tel"):
            out.setdefault(key, str(value))
    return {k: v for k, v in out.items() if v}


def _hidden(value: str) -> bool:
    return bool(re.search(r"redacted|privacy|not disclosed|data protected|withheld|statutory masking|^\W*$", value, re.I))


def _registrant(fields: dict) -> dict:
    return {k: v for k, v in fields.items() if v and not _hidden(v)}


def parse_rdap(data: dict) -> dict:
    out = empty_record()
    events = {}
    for e in _dicts(data.get("events")):
        events.setdefault(str(e.get("eventAction", "")).lower(), e.get("eventDate"))
    out["created"] = _iso(events.get("registration"))
    out["updated"] = _iso(events.get("last changed"))
    out["expires"] = _iso(events.get("expiration"))
    out["statuses"] = [describe_status(s) for s in data.get("status") or [] if isinstance(s, str)]
    out["nameservers"] = sorted({
        str(n["ldhName"]).lower().rstrip(".") for n in _dicts(data.get("nameservers")) if n.get("ldhName")
    })
    secure = data.get("secureDNS")
    if isinstance(secure, dict) and isinstance(secure.get("delegationSigned"), bool):
        out["dnssec_signed"] = secure["delegationSigned"]

    for entity in _dicts(data.get("entities")):
        roles = entity.get("roles") or []
        card = _vcard(entity)
        if "registrar" in roles and not out["registrar"]:
            out["registrar"] = card.get("fn") or card.get("org") or entity.get("handle")
            for pid in _dicts(entity.get("publicIds")):
                if "iana" in str(pid.get("type", "")).lower():
                    out["registrar_iana_id"] = str(pid.get("identifier"))
            for link in _dicts(entity.get("links")):
                if link.get("rel") == "about":
                    out["registrar_url"] = link.get("href")
            for sub in _dicts(entity.get("entities")):
                if "abuse" in (sub.get("roles") or []):
                    abuse = _vcard(sub)
                    out["abuse_email"], out["abuse_phone"] = abuse.get("email"), abuse.get("tel")
        if "registrant" in roles:
            out["registrant"] = _registrant({
                "name": card.get("fn"), "organization": card.get("org"), "email": card.get("email"),
                "city": card.get("city"), "state": card.get("state"), "country": card.get("country"),
            })
    return out


def _related(data: dict) -> str | None:
    for link in _dicts(data.get("links")):
        if link.get("rel") == "related" and "rdap" in str(link.get("type", "")):
            return link.get("href")
    return None


async def _rdap_get(url: str) -> dict:
    r = await fetch(url, RDAP_ACCEPT)
    if r.status == 404:
        raise NotFound("not registered")
    if r.status != 200:
        raise LookupFailed(f"The registry server answered with status {r.status}")
    try:
        data = json.loads(r.body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise LookupFailed("The registry server sent an unreadable answer")
    return data


async def from_rdap(zone: str) -> dict | None:
    """None if the registry has no RDAP server."""
    async with asyncio.timeout(RDAP_TIMEOUT):
        base = await rdap_base(zone)
        if not base:
            return None
        url = f"{base}domain/{zone}"
        data = await _rdap_get(url)
    out = parse_rdap(data)
    raw = {"registry": data}
    related = _related(data)
    if related and related.rstrip("/").lower() != url.lower():
        # The registrar often knows more than the registry, but it is optional.
        try:
            async with asyncio.timeout(5):
                extra_raw = await _rdap_get(related)
            extra = parse_rdap(extra_raw)
            raw["registrar"] = extra_raw
            for key, value in extra.items():
                if not out[key] and value:
                    out[key] = value
        except (LookupFailed, TimeoutError):
            pass
    out["source"], out["source_server"] = "RDAP", base
    out["raw"] = json.dumps(raw, indent=2, ensure_ascii=False)
    return out


# --- WHOIS ---

_NOT_FOUND = re.compile(
    r"^\W*(no match|not found|no entries found|no data found|no object found|nothing found|domain not found|"
    r"no such domain|the queried object does not exist|object does not exist|.{0,80}\b(is free|is available|"
    r"not registered|no match|not found|was not found)\b|(domain )?status:\s*(free|available|not registered)\b)",
    re.I | re.M,
)
_KEYS = {
    "registrar":         ("registrar", "registrar name", "registrar organization", "sponsoring registrar", "registrar handle"),
    "registrar_iana_id": ("registrar iana id",),
    "registrar_url":     ("registrar url", "referral url"),
    "abuse_email":       ("registrar abuse contact email",),
    "abuse_phone":       ("registrar abuse contact phone",),
    "created":           ("creation date", "created", "created on", "created date", "registered on", "registered",
                          "registration time", "registration date", "domain registration date", "registered date",
                          "domain record activated"),
    "updated":           ("updated date", "last updated", "last updated on", "last update", "changed", "modified",
                          "last modified", "last-updated", "domain record last updated", "last-update", "last updated date"),
    "expires":           ("registry expiry date", "registrar registration expiration date", "expiry date", "expires",
                          "expires on", "expiration date", "expiration time", "expire", "expire date", "expire-date",
                          "paid-till", "renewal date", "domain expires", "expiry", "validity", "valid until"),
    "dnssec":            ("dnssec",),
}
_NAMESERVER_KEYS = ("name server", "nserver", "nameserver", "name servers", "nameservers", "domain nameservers",
                    "domain servers in listed order")
_STATUS_KEYS = ("domain status", "status", "state", "registration status", "eppstatus")


def whois_fields(text: str) -> dict[str, list[str]]:
    """Reads "Key: value" lines, plus the layout where values sit indented below the key."""
    fields: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        stripped = line.strip().lstrip("[*").strip()
        if not stripped:
            current = None
            continue
        if stripped[0] in "%#>" or stripped.startswith("--"):
            continue
        m = re.match(r"([A-Za-z][A-Za-z0-9 /_\-]{0,50}?)\.*\s*[:\]]+(?:\s+(.*)|$)", stripped)
        if m:
            key, value = re.sub(r"\s+", " ", m[1]).strip().lower(), (m[2] or "").strip()
            fields.setdefault(key, [])
            if value:
                fields[key].append(value)
            current = None if value else key
        elif current:
            fields[current].append(stripped)
    return fields


def parse_whois(text: str) -> dict:
    out = empty_record()
    fields = whois_fields(text)

    def first(names):
        return next((fields[k][0] for k in names if fields.get(k)), None)

    for key in ("registrar", "registrar_iana_id", "registrar_url", "abuse_email", "abuse_phone"):
        out[key] = first(_KEYS[key])
    for key in ("created", "updated", "expires"):
        out[key] = next((d for k in _KEYS[key] for v in fields.get(k, []) if (d := _iso(v))), None)
    signed = first(_KEYS["dnssec"])
    if signed:
        out["dnssec_signed"] = not re.match(r"unsigned|no\b|inactive|false", signed, re.I)
    out["statuses"] = [
        describe_status(p) for k in _STATUS_KEYS for v in fields.get(k, []) for p in v.split(",") if p.strip()
    ]
    hosts = (v.split()[0].lower().rstrip(".,") for k in _NAMESERVER_KEYS for v in fields.get(k, []))
    out["nameservers"] = sorted({h for h in hosts if "." in h})
    out["registrant"] = _registrant({
        "name": first(("registrant name", "registrant", "holder", "owner")),
        "organization": first(("registrant organization", "org", "organization")),
        "city": first(("registrant city",)),
        "state": first(("registrant state/province",)),
        "country": first(("registrant country",)),
    })
    out["raw"] = text.strip()
    return out


def _query_text(server: str, zone: str) -> str:
    if server == "whois.denic.de":
        return f"-T dn {zone}"
    if server == "whois.jprs.jp":
        return f"{zone}/e"
    return zone


async def from_whois(zone: str) -> dict:
    tld = zone.rsplit(".", 1)[-1]
    referral = whois_fields(await whois("whois.iana.org", tld))
    server = next(iter(referral.get("whois") or referral.get("refer") or []), None)
    if not server:
        raise LookupFailed(f"The .{to_unicode(tld)} registry does not offer public registration lookups")
    server = server.lower()
    text = await whois(server, _query_text(server, zone))
    out = parse_whois(text)
    if not (out["created"] or out["registrar"] or out["nameservers"]) and _NOT_FOUND.search(text):
        raise NotFound("not registered")
    if not text.strip():
        raise LookupFailed(f"WHOIS server {server} sent an empty answer")
    out["source"], out["source_server"] = "WHOIS", server
    return out


# --- Section ---

def add_ages(out: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    created, expires = parse_date(out["created"]), parse_date(out["expires"])
    out["age_days"] = (now - created).days if created else None
    out["days_until_expiry"] = (expires - now).days if expires else None
    return out


async def collect(name: Name) -> dict:
    rdap_error = None
    try:
        found = await from_rdap(name.zone)
        if found:
            return add_ages(found)
    except NotFound:
        raise NotFound(f"{to_unicode(name.zone)} does not appear to be registered")
    except (LookupFailed, TimeoutError) as e:
        rdap_error = LookupFailed(str(e) or "The registry server did not answer in time")   # try WHOIS
    try:
        return add_ages(await from_whois(name.zone))
    except NotFound:
        raise NotFound(f"{to_unicode(name.zone)} does not appear to be registered")
    except LookupFailed as e:
        raise rdap_error or e
