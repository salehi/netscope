"""Turns whatever a visitor typed into a hostname that is safe to look up."""
import ipaddress
import re

import idna
from publicsuffixlist import PublicSuffixList

# only_icann: treat "me.github.io" as part of github.io, which is what a registry knows about.
# accept_unknown=False: names without a real public suffix (localhost, *.cluster.local) are rejected.
_PSL = PublicSuffixList(only_icann=True, accept_unknown=False)
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class InvalidName(ValueError):
    pass


class Name:
    """host: exact name typed. zone: the registrable domain above it. Both in ASCII form."""

    def __init__(self, host: str, zone: str):
        self.host = host
        self.zone = zone

    @property
    def display(self) -> str:
        return to_unicode(self.host)

    @property
    def is_subdomain(self) -> bool:
        return self.host != self.zone


def to_unicode(host: str) -> str:
    try:
        return idna.decode(host)
    except idna.IDNAError:
        return host


def strip_url(raw: str) -> str:
    """https://user@Example.com:443/path?x -> Example.com"""
    s = re.sub(r"^[a-z][a-z0-9+.\-]*:/+", "", raw.strip(), flags=re.I)
    s = re.split(r"[/?#\\]", s, maxsplit=1)[0].rsplit("@", 1)[-1]
    if s.count(":") == 1:
        s = s.split(":")[0]
    return s.rstrip(".")


def parse(raw: str) -> Name:
    s = strip_url(raw)
    if not s:
        raise InvalidName("Enter a domain name, for example example.com")
    try:
        ipaddress.ip_address(s.strip("[]"))
    except ValueError:
        pass
    else:
        raise InvalidName(f"{s} is an IP address, not a domain")
    try:
        host = idna.encode(s, uts46=True).decode("ascii").lower()
    except (idna.IDNAError, UnicodeError):
        raise InvalidName(f"{s[:100]} is not a valid domain name")
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(p) for p in labels):
        raise InvalidName(f"{s[:100]} is not a valid domain name")
    zone = _PSL.privatesuffix(host)
    if not zone:
        if _PSL.publicsuffix(host) == host:
            raise InvalidName(f"{host} is a public suffix that domains are registered under, not a domain")
        raise InvalidName(f"{host} does not end in a known public domain ending")
    return Name(host, zone)
