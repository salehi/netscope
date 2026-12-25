"""DNS records, IP addresses and email setup."""
import asyncio
import re

import dns.exception
import dns.resolver
import dns.reversename

from .names import Name, to_unicode
from .net import LookupFailed, NotFound, is_public, query

# What a nameserver or mail server hostname says about who runs it.
DNS_PROVIDERS = {
    "cloudflare.com": "Cloudflare", "awsdns": "Amazon Route 53", "azure-dns": "Azure DNS",
    "googledomains.com": "Google", "google.com": "Google", "domaincontrol.com": "GoDaddy",
    "registrar-servers.com": "Namecheap", "nsone.net": "NS1", "akam.net": "Akamai", "akamaiedge": "Akamai",
    "dynect.net": "Oracle Dyn", "ultradns": "UltraDNS", "digitalocean.com": "DigitalOcean",
    "hetzner": "Hetzner", "ovh.net": "OVHcloud", "gandi.net": "Gandi", "dnsimple": "DNSimple",
    "vercel-dns.com": "Vercel", "wixdns.net": "Wix", "squarespacedns.com": "Squarespace",
    "ui-dns": "IONOS", "arvancdn": "ArvanCloud", "linode.com": "Linode", "name-services.com": "Enom",
}
MAIL_PROVIDERS = {
    "google.com": "Google Workspace", "googlemail.com": "Google Workspace", "outlook.com": "Microsoft 365",
    "protonmail.ch": "Proton Mail", "zoho": "Zoho Mail", "messagingengine.com": "Fastmail",
    "icloud.com": "iCloud Mail", "pphosted.com": "Proofpoint", "ppe-hosted.com": "Proofpoint",
    "mimecast": "Mimecast", "yandex": "Yandex Mail", "mailgun.org": "Mailgun", "sendgrid.net": "SendGrid",
    "amazonaws.com": "Amazon SES", "secureserver.net": "GoDaddy", "privateemail.com": "Namecheap",
    "registrar-servers.com": "Namecheap", "mx.cloudflare.net": "Cloudflare Email Routing",
    "barracudanetworks.com": "Barracuda", "messagelabs.com": "Symantec Email Security", "gandi.net": "Gandi", "ovh.net": "OVHcloud",
}
SPF_ALL = {
    "-": "Mail from any other server should be rejected",
    "~": "Mail from any other server is treated as suspicious",
    "?": "No statement about other servers",
    "+": "Any server may send mail (no protection)",
}
DMARC_POLICY = {
    "none": "Monitor only, nothing is blocked",
    "quarantine": "Send failing mail to spam",
    "reject": "Reject failing mail",
}


def provider(hosts: list[str], table: dict) -> str | None:
    found = []
    for host in hosts:
        for needle, label in table.items():
            if host.endswith("." + needle) or host == needle or ("." not in needle and needle in host):
                if label not in found:
                    found.append(label)
                break
    return ", ".join(found) or None


def _text(rdata) -> str:
    if hasattr(rdata, "strings"):
        return b"".join(rdata.strings).decode("utf-8", "replace")
    return rdata.to_text()


async def _records(name: str, rdtype: str) -> dict:
    """{"state": ok|empty|nxdomain|error, "records": [...]}"""
    try:
        answer = await query(name, rdtype)
    except dns.resolver.NXDOMAIN:
        return {"state": "nxdomain", "records": []}
    except dns.resolver.NoAnswer:
        return {"state": "empty", "records": []}
    except (dns.exception.DNSException, OSError):
        return {"state": "error", "records": []}
    ttl = answer.rrset.ttl if answer.rrset is not None else None
    return {"state": "ok", "records": [
        {"type": rdtype, "name": name, "value": _text(r), "ttl": ttl, "rdata": r} for r in answer
    ]}


async def _reverse(ip: str) -> str | None:
    found = await _records(dns.reversename.from_address(ip).to_text(), "PTR")
    return found["records"][0]["value"].rstrip(".") if found["records"] else None


# --- Email policies ---

def parse_spf(texts: list[str]) -> dict | None:
    spf = [t for t in texts if re.match(r"v=spf1(\s|$)", t, re.I)]
    if not spf:
        return None
    m = re.search(r"(?:^|\s)([-~?+]?)all(?:\s|$)", spf[0], re.I)
    if m:
        meaning = SPF_ALL[m[1] or "+"]
    elif "redirect=" in spf[0].lower():
        meaning = "Uses the policy of another domain"
    else:
        meaning = "No rule for other servers"
    return {"record": spf[0], "meaning": meaning, "multiple": len(spf) > 1}


def parse_dmarc(texts: list[str]) -> dict | None:
    record = next((t for t in texts if re.match(r"v=DMARC1\s*(;|$)", t, re.I)), None)
    if not record:
        return None
    tags = dict(
        (k.strip().lower(), v.strip()) for k, _, v in (p.partition("=") for p in record.split(";")) if k.strip()
    )
    policy = tags.get("p", "").lower()
    return {"record": record, "policy": policy or None,
            "meaning": DMARC_POLICY.get(policy, "No valid policy"), "reports_to": tags.get("rua")}


# --- Section ---

async def collect(name: Name) -> dict:
    host, zone = name.host, name.zone
    # Addresses belong to the exact name typed; everything else to the registrable domain.
    wanted = [(host, "A"), (host, "AAAA"), (host, "CNAME"), (zone, "NS"), (zone, "MX"), (zone, "TXT"),
              (zone, "SOA"), (zone, "CAA"), (zone, "DS"), (f"_dmarc.{zone}", "TXT"), (f"_mta-sts.{zone}", "TXT")]
    results = await asyncio.gather(*(_records(n, t) for n, t in wanted))
    a, aaaa, cname, ns, mx, txt, soa, caa, ds, dmarc, sts = results

    if ns["state"] == "nxdomain":
        raise NotFound(f"{to_unicode(zone)} does not exist in DNS")
    main = (a, aaaa, cname, ns, mx, txt, soa, caa)
    if all(r["state"] == "error" for r in main):
        raise LookupFailed(f"The nameservers for {to_unicode(zone)} did not answer")

    addresses = [r["value"] for r in a["records"] + aaaa["records"]]
    reverse = await asyncio.gather(*(_reverse(ip) for ip in addresses))
    nameservers = sorted(r["value"].rstrip(".").lower() for r in ns["records"])
    mail = sorted(
        ({"priority": r["rdata"].preference, "host": r["rdata"].exchange.to_text().rstrip(".").lower()}
         for r in mx["records"]), key=lambda m: (m["priority"], m["host"]),
    )
    null_mx = [m["host"] for m in mail] == [""]
    texts = [r["value"] for r in txt["records"]]

    def policy(found, parsed):
        return None if found["state"] == "error" else parsed

    return {
        "host_exists": a["state"] != "nxdomain",
        "ips": [{"ip": ip, "version": 6 if ":" in ip else 4, "reverse_dns": ptr, "public": is_public(ip)}
                for ip, ptr in zip(addresses, reverse)],
        "records": [{k: r[k] for k in ("type", "name", "value", "ttl")} for group in main for r in group["records"]],
        "failed": [t for (_, t), r in zip(wanted, main) if r["state"] == "error"],
        "nameservers": nameservers,
        "dns_provider": provider(nameservers, DNS_PROVIDERS),
        "dnssec": None if ds["state"] == "error" else bool(ds["records"]),
        "email": {
            "domain": zone,
            "servers": [] if null_mx else mail,
            "refuses_mail": null_mx,
            "provider": provider([m["host"] for m in mail], MAIL_PROVIDERS),
            "mx_failed": mx["state"] == "error",
            "spf": policy(txt, parse_spf(texts)), "spf_failed": txt["state"] == "error",
            "dmarc": policy(dmarc, parse_dmarc([r["value"] for r in dmarc["records"]])),
            "dmarc_failed": dmarc["state"] == "error",
            "mta_sts": any(r["value"].lower().startswith("v=stsv1") for r in sts["records"]),
        },
    }
