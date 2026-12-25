"""Offline tests for the domain lookup. Run with: python -m unittest discover tests"""
import asyncio
import gzip
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from jinja2 import Environment, FileSystemLoader, select_autoescape

import domain
from domain import dns, names, net, registration, tls, web

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
HTML = Path(net.__file__).parent.parent / "html"


def run(coro):
    return asyncio.run(coro)


class Names(unittest.TestCase):
    def test_accepts_urls_and_finds_registrable_domain(self):
        for raw, host, zone in [
            ("https://www.Example.com:443/a?b#c", "www.example.com", "example.com"),
            ("blog.example.co.uk.", "blog.example.co.uk", "example.co.uk"),
            ("someone@example.com", "example.com", "example.com"),
            ("münchen.de", "xn--mnchen-3ya.de", "xn--mnchen-3ya.de"),
            ("me.github.io", "me.github.io", "github.io"),
        ]:
            with self.subTest(raw):
                n = names.parse(raw)
                self.assertEqual((n.host, n.zone), (host, zone))

    def test_rejects_everything_else(self):
        for raw in ("", "foo", "co.uk", "com", "1.1.1.1", "[::1]", "::1", "localhost", "db.default.svc.cluster.local",
                    "a b.com", "-a.com", "a..com", "x" * 64 + ".com", "a.com\r\nHost: b", "_dmarc.example.com"):
            with self.subTest(raw), self.assertRaises(names.InvalidName):
                names.parse(raw)


class Addresses(unittest.TestCase):
    def test_internal_addresses_are_not_public(self):
        for ip in ("10.0.0.1", "172.16.0.1", "192.168.1.1", "127.0.0.1", "0.0.0.0", "169.254.169.254", "100.64.0.1",
                   "224.0.0.1", "255.255.255.255", "::", "::1", "fe80::1", "fc00::1", "ff02::1", "::ffff:127.0.0.1",
                   "::ffff:169.254.169.254", "::7f00:1", "64:ff9b::7f00:1", "2002:7f00:1::", "junk"):
            with self.subTest(ip):
                self.assertFalse(net.is_public(ip))

    def test_public_addresses(self):
        for ip in ("8.8.8.8", "2606:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"):
            with self.subTest(ip):
                self.assertTrue(net.is_public(ip))

    def test_connect_refuses_internal_address_and_other_ports(self):
        with mock.patch("asyncio.open_connection") as opened:
            for host, port in (("127.0.0.1", 80), ("[::1]", 443), ("8.8.8.8", 22)):
                with self.subTest(host), self.assertRaises(net.LookupFailed):
                    run(net.connect(host, port))
            opened.assert_not_called()

    def test_url_rules(self):
        for url in ("ftp://example.com/", "file:///etc/passwd", "http://example.com:8080/", "https://example.com:80/",
                    "http://example.com:99999/", "http:///x"):
            with self.subTest(url), self.assertRaises(net.LookupFailed):
                net.check_url(url)
        self.assertEqual(net.check_url("https://u:p@Example.com:443")[1], "https://example.com/")


class Resolving(unittest.TestCase):
    def addresses(self, a, aaaa):
        async def query(host, rdtype):
            raise a if rdtype == "A" else aaaa

        with mock.patch.object(net, "query", query), self.assertRaises(net.LookupFailed) as caught:
            run(net.public_addresses("example.com"))
        return str(caught.exception)

    def test_timeout_is_not_reported_as_missing_address(self):
        empty, timeout = net.dns.resolver.NoAnswer(), net.dns.exception.Timeout()
        self.assertIn("failed", self.addresses(timeout, empty))
        self.assertIn("no IP address", self.addresses(empty, empty))

    def test_identical_running_queries_are_shared_but_not_kept(self):
        calls = []

        class Resolver:
            async def resolve(self, name, rdtype, search):
                calls.append(name)
                await asyncio.sleep(0)
                return "answer"

        async def go():
            await asyncio.gather(*(net.query("example.com", "A") for _ in range(3)))
            await net.query("example.com", "A")

        with mock.patch.object(net, "resolver", Resolver):
            run(go())
        self.assertEqual(calls, ["example.com."] * 2)
        self.assertEqual(net._running, {})


class Fetching(unittest.TestCase):
    """Real fetch() code with a fake network underneath httpx."""

    def fetch(self, handler, resolve=None, **kw):
        seen = []

        def record(request):
            seen.append(request)
            return handler(request)

        real = httpx.AsyncClient

        def client(**options):
            options.pop("verify")
            return real(transport=httpx.MockTransport(record), **options)

        async def addresses(host):
            ip = (resolve or {}).get(host, "93.184.216.34")
            if not net.is_public(ip):
                raise net.LookupFailed("private")
            return [ip]

        with mock.patch.object(net.httpx, "AsyncClient", client), mock.patch.object(net, "public_addresses", addresses):
            try:
                return run(net.fetch("http://example.com/", **kw)), seen
            except net.LookupFailed as e:
                return e, seen

    @staticmethod
    def raw(status=200, headers=None, body=b""):
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield body
        return httpx.Response(status, headers=headers or {}, stream=Stream())

    def test_connects_to_checked_ip_with_original_name(self):
        r, seen = self.fetch(lambda q: self.raw(body=b"hi"))
        self.assertEqual(r.body, b"hi")
        self.assertEqual(seen[0].url.host, "93.184.216.34")
        self.assertEqual(seen[0].headers["host"], "example.com")
        self.assertEqual(seen[0].extensions["sni_hostname"], "example.com")

    def test_redirect_to_internal_address_is_refused(self):
        for location in ("http://127.0.0.1/", "http://internal.example/", "http://example.com:6379/", "file:///etc/passwd"):
            with self.subTest(location):
                r, seen = self.fetch(lambda q: self.raw(302, {"location": location}),
                                     {"internal.example": "10.0.0.5", "127.0.0.1": "127.0.0.1"})
                self.assertIsInstance(r, net.LookupFailed)
                self.assertEqual(len(seen), 1)

    def test_redirect_loop_stops(self):
        r, seen = self.fetch(lambda q: self.raw(302, {"location": "/"}))
        self.assertIsInstance(r, net.LookupFailed)
        self.assertEqual(len(seen), net.MAX_REDIRECTS + 1)

    def test_body_cap_applies_after_decompression(self):
        bomb = gzip.compress(b"0" * 20_000_000)
        r, _ = self.fetch(lambda q: self.raw(headers={"content-encoding": "gzip"}, body=bomb), max_body=1000)
        self.assertTrue(r.truncated)
        self.assertEqual(len(r.body), 1000)


RDAP = {
    "status": ["client transfer prohibited"],
    "events": [{"eventAction": "registration", "eventDate": "2016-01-01T00:00:00Z"},
               {"eventAction": "expiration", "eventDate": "2026-01-31T00:00:00Z"}],
    "nameservers": [{"ldhName": "NS1.EXAMPLE.COM."}],
    "secureDNS": {"delegationSigned": True},
    "entities": [
        {"roles": ["registrar"], "publicIds": [{"type": "IANA Registrar ID", "identifier": "292"}],
         "vcardArray": ["vcard", [["version", {}, "text", "4.0"], ["fn", {}, "text", "Good Registrar"]]],
         "entities": [{"roles": ["abuse"], "vcardArray": ["vcard", [["email", {}, "text", "abuse@r.example"],
                                                                    ["tel", {}, "uri", "tel:+1.555"]]]}]},
        {"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "REDACTED FOR PRIVACY"],
                                                           ["adr", {}, "text", ["", "", "", "Paris", "", "", "FR"]]]]},
    ],
}
WHOIS_GTLD = """\
Domain Name: EXAMPLE.IO
Creation Date: 2016-01-01T00:00:00Z
Registry Expiry Date: 2026-01-31T00:00:00Z
Registrar: Good Registrar
Registrar IANA ID: 292
Domain Status: clientTransferProhibited https://icann.org/epp#clientTransferProhibited
Name Server: NS1.EXAMPLE.IO
Name Server: NS2.EXAMPLE.IO
DNSSEC: unsigned
>>> Last update of WHOIS database: 2026-01-01T00:00:00Z <<<
"""
WHOIS_INDENTED = """\
    Domain name:
        example.co.uk

    Registrar:
        Good Registrar [Tag = GOOD]

    Relevant dates:
        Registered on: 01-Jan-2016
        Expiry date:  31-Jan-2026

    Name servers:
        ns1.example.net   192.0.2.1
        ns2.example.net
"""


class Registration(unittest.TestCase):
    def test_rdap(self):
        r = registration.add_ages(registration.parse_rdap(RDAP), NOW)
        self.assertEqual((r["registrar"], r["registrar_iana_id"]), ("Good Registrar", "292"))
        self.assertEqual((r["abuse_email"], r["abuse_phone"]), ("abuse@r.example", "+1.555"))
        self.assertEqual((r["age_days"], r["days_until_expiry"]), (3653, 30))
        self.assertEqual(r["statuses"][0]["text"], "Transfer locked by registrar")
        self.assertEqual(r["nameservers"], ["ns1.example.com"])
        self.assertIs(r["dnssec_signed"], True)
        self.assertEqual(r["registrant"], {"city": "Paris", "country": "FR"})

    def test_rdap_with_missing_or_odd_values(self):
        for data in ({}, {"events": None, "entities": "x", "status": None, "secureDNS": []},
                     {"events": [{"eventAction": "registration"}], "entities": [{"roles": ["registrar"], "vcardArray": ["vcard"]}]}):
            with self.subTest(data):
                r = registration.add_ages(registration.parse_rdap(data), NOW)
                self.assertIsNone(r["age_days"])
                self.assertIsNone(r["days_until_expiry"])

    def test_whois_layouts(self):
        for text in (WHOIS_GTLD, WHOIS_INDENTED):
            with self.subTest(text[:20]):
                r = registration.add_ages(registration.parse_whois(text), NOW)
                self.assertTrue(r["registrar"].startswith("Good Registrar"))
                self.assertEqual((r["age_days"], r["days_until_expiry"]), (3653, 30))
                self.assertEqual(len(r["nameservers"]), 2)
        self.assertIs(registration.parse_whois(WHOIS_GTLD)["dnssec_signed"], False)

    def test_not_found_answers(self):
        async def answer(server, text):
            return "whois: whois.nic.xx" if server == "whois.iana.org" else reply

        for reply in ("No match for \"NOPE.XX\".", "Domain nope.xx not found", "Status: free", "% nothing found", "NOT FOUND"):
            with self.subTest(reply), mock.patch.object(registration, "whois", answer), self.assertRaises(net.NotFound):
                run(registration.from_whois("nope.xx"))

    def test_falls_back_to_whois(self):
        async def broken(zone):
            raise net.LookupFailed("down")

        async def works(zone):
            return registration.parse_whois(WHOIS_GTLD)

        with mock.patch.object(registration, "from_rdap", broken), mock.patch.object(registration, "from_whois", works):
            self.assertEqual(run(domain.collect("registration", names.parse("example.io")))["status"], "ok")

    def test_reports_rdap_failure_when_registry_has_no_whois(self):
        async def broken(zone):
            raise TimeoutError

        async def none(zone):
            raise net.LookupFailed("no public registration lookups")

        with mock.patch.object(registration, "from_rdap", broken), mock.patch.object(registration, "from_whois", none):
            r = run(domain.collect("registration", names.parse("example.co.uk")))
        self.assertIn("did not answer in time", r["error"])

    def test_dates(self):
        for text in ("2026-01-31", "31-Jan-2026", "2026/01/31", "31.01.2026", "20260131", "2026-01-31T00:00:00.0Z",
                     "2026/01/31 00:00:00 (JST)"):
            with self.subTest(text):
                self.assertEqual(registration.parse_date(text).date().isoformat(), "2026-01-31")
        self.assertIsNone(registration.parse_date("soon"))


class Email(unittest.TestCase):
    def test_policies(self):
        self.assertIn("rejected", dns.parse_spf(["other", "v=spf1 include:x -all"])["meaning"])
        self.assertIn("another domain", dns.parse_spf(["v=spf1 redirect=_spf.x"])["meaning"])
        self.assertIsNone(dns.parse_spf(["v=spf10 -all"]))
        self.assertEqual(dns.parse_dmarc(["v=DMARC1; p=Reject; rua=mailto:a@b"])["policy"], "reject")
        self.assertIsNone(dns.parse_dmarc(["nope"]))

    def test_provider(self):
        self.assertEqual(dns.provider(["ns-1.awsdns-32.org"], dns.DNS_PROVIDERS), "Amazon Route 53")
        self.assertEqual(dns.provider(["aspmx.l.google.com"], dns.MAIL_PROVIDERS), "Google Workspace")
        self.assertEqual(dns.provider(["dns1.p08.nsone.net", "dns2.p08.nsone.net", "ns-1.awsdns-32.org"], dns.DNS_PROVIDERS),
                         "NS1, Amazon Route 53")
        self.assertIsNone(dns.provider(["mx.notgoogle.com"], dns.MAIL_PROVIDERS))


def certificate(cn="example.com", with_key=False):
    key = ec.generate_private_key(ec.SECP256R1())
    start = (datetime.now(timezone.utc) if with_key else NOW) - timedelta(days=60)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(255).not_valid_before(start).not_valid_after(start + timedelta(days=90))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(cn), x509.DNSName("www." + cn)]), False)
            .sign(key, hashes.SHA256()))
    der = cert.public_bytes(serialization.Encoding.DER)
    if not with_key:
        return der
    return der, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


class Certificates(unittest.TestCase):
    def test_parse(self):
        c = tls.parse_certificate(certificate(), NOW)
        self.assertEqual((c["days_left"], c["lifetime_days"], c["serial"]), (30, 90, "ff"))
        self.assertEqual(c["names"], ["example.com", "www.example.com"])
        self.assertEqual((c["key"], c["signature"], c["issued_on"][:10]), ("ECDSA P-256", "SHA256", "2025-11-02"))

    def test_untrusted_certificate_is_still_shown(self):
        async def handshake(host, context):
            if context.verify_mode != ssl.CERT_NONE:
                e = ssl.SSLCertVerificationError()
                e.verify_code, e.verify_message = 10, "certificate has expired"
                raise e
            return {"issuer": "X"}

        with mock.patch.object(tls, "_handshake", handshake):
            r = run(tls.collect(names.parse("example.com")))
        self.assertEqual((r["trusted"], r["problem"], r["issuer"]), (False, "The certificate has expired", "X"))


class Handshakes(unittest.TestCase):
    """Real TLS handshakes with a local server on port 443."""

    def look_up(self, cn, reset_first=False):
        async def go():
            der, key = certificate(cn, with_key=True)
            with tempfile.NamedTemporaryFile() as pem:
                pem.write(key + ssl.DER_cert_to_PEM_cert(der).encode())
                pem.flush()
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(pem.name)

            async def local(host):
                return ["127.0.0.1"]

            async def on_connect(reader, writer):
                writer.close()

            server = await asyncio.start_server(on_connect, "127.0.0.1", 443, ssl=context)
            real, tries = asyncio.open_connection, []

            async def flaky(*args, **kw):
                tries.append(1)
                if reset_first and len(tries) == 1:
                    raise ConnectionResetError
                return await real(*args, **kw)

            with mock.patch.object(net, "public_addresses", local), mock.patch("asyncio.open_connection", flaky):
                async with server:
                    return await domain.collect("ssl", names.parse("example.com"))

        return run(go())

    def test_self_signed(self):
        for reset_first in (False, True):
            with self.subTest(reset_first=reset_first):
                r = self.look_up("example.com", reset_first)
                self.assertEqual((r["status"], r["trusted"], r["subject"]), ("ok", False, "example.com"))
                self.assertEqual(r["problem"], "The certificate is self-signed")
                self.assertEqual(r["tls_version"], "TLSv1.3")

    def test_wrong_name(self):
        der, key = certificate("other.example", with_key=True)
        trusting = ssl.create_default_context(cadata=ssl.DER_cert_to_PEM_cert(der))
        real = net.tls_context
        with mock.patch(f"{__name__}.certificate", lambda *a, **k: (der, key)), \
                mock.patch.object(tls, "tls_context", lambda verify: trusting if verify else real(False)):
            r = self.look_up("other.example")
        self.assertEqual((r["trusted"], r["problem"]), (False, "The certificate is for a different name"))


PAGE = """<!doctype html><html lang="en"><head><title>Hi &amp; <b>bye</b></title>
<meta name="Description" content="About"><meta name="robots" content="noindex"><meta name="generator" content="WordPress 6.9">
<link rel="canonical" href="/home"></head><body><svg><title>icon</title></svg><h1>One <i>two</i></h1><h1></h1>
<script src="/wp-includes/js/jquery/jquery.min.js"></script></body></html>"""


class Website(unittest.TestCase):
    def test_page(self):
        p = web.parse_page(PAGE, "https://example.com/x")
        self.assertEqual((p["title"], p["description"], p["language"]), ("Hi & <b>bye</b>", "About", "en"))
        self.assertEqual((p["canonical"], p["h1"], p["meta_robots"]), ("https://example.com/home", ["One two"], "noindex"))
        self.assertEqual(web.technologies({}, PAGE, p["generator"]), ["WordPress", "jQuery"])

    def test_slow_optional_files_do_not_lose_the_home_page(self):
        async def fetch(url, *args, **kw):
            if url.endswith(".txt") or url.endswith(".xml"):
                await asyncio.sleep(5)
            return net.Response(url, 200, httpx.Headers({"content-type": "text/html"}), PAGE.encode())

        with mock.patch.object(web, "fetch", fetch), mock.patch.object(web, "EXTRA_TIME", 0.01):
            r = run(domain.collect("web", names.parse("example.com")))
        self.assertEqual((r["status"], r["seo"]["h1"]), ("ok", ["One two"]))
        self.assertTrue(r["seo"]["robots_txt_failed"] and r["seo"]["sitemap"]["failed"] and r["security_txt_failed"])
        html = Templates().render("web", r)
        self.assertEqual(html.count("Could not be checked"), 3)
        self.assertNotIn("Not found", html)

    def test_github_itself_is_not_github_pages(self):
        self.assertEqual(web.technologies({"server": "github.com"}, "", None), [])
        self.assertEqual(web.technologies({"server": "GitHub.com"}, "", None), ["GitHub Pages"])

    def test_broken_html(self):
        for html in ("", "<title>never closed", "<h1", "<html lang><meta name=x>", "<![if x]>"):
            with self.subTest(html):
                web.parse_page(html, "https://example.com/")

    def test_robots(self):
        r = web.parse_robots("User-agent: *\nDisallow: / # all\nSitemap: https://x/s.xml")
        self.assertEqual(r, {"sitemaps": ["https://x/s.xml"], "blocks_all": True})
        self.assertFalse(web.parse_robots("User-agent: Bad\nDisallow: /\n\nUser-agent: *\nDisallow: /tmp")["blocks_all"])


class Templates(unittest.TestCase):
    def render(self, section, r):
        env = Environment(loader=FileSystemLoader(HTML), autoescape=select_autoescape())
        return env.get_template(f"domain/_{section}.html").render(name=names.parse("example.com"), r=r)

    def test_remote_text_is_escaped(self):
        evil = "<script>alert(1)</script>"
        r = registration.add_ages(registration.parse_whois(f"Registrar: {evil}\nRegistrar URL: javascript:alert(1)\nName Server: {evil}.x"))
        html = self.render("registration", {"status": "ok", **r})
        self.assertNotIn("<script", html)
        self.assertNotIn('href="javascript', html)
        self.assertIn("&lt;script&gt;", html)

        seo = web.parse_page(f"<title>{evil}</title><link rel=canonical href='javascript:alert(1)'><h1>&lt;img src=x&gt;</h1>", "https://e.com/")
        page = {"status": "ok", "final_url": "https://e.com/\"onx=1", "status_code": 200, "redirects": [{"url": evil, "status": 301}],
                "response_ms": 1, "https_works": True, "http_redirects_to_https": None, "server": evil, "compression": None,
                "technologies": [evil], "security_headers": [{"label": "x", "value": '"><script>'}], "security_txt": None,
                "content_type": "text/html",
                "seo": {**seo, "is_html": True, "x_robots_tag": evil, "noindex": False, "robots_txt": None, "robots_blocks_all": False,
                        "sitemap": {"url": "javascript:alert(1)", "found": True, "entries": 1, "is_index": False}}}
        html = self.render("web", page)
        for bad in ("<script", "<img", 'href="javascript', '"onx'):
            self.assertNotIn(bad, html)

    def test_failed_sections_render(self):
        for section in domain.SECTIONS:
            for status in ("not_found", "unavailable"):
                with self.subTest(section):
                    self.assertIn("went wrong", self.render(section, {"status": status, "error": "went wrong"}))


if __name__ == "__main__":
    unittest.main()
